"""Send an already multiplexed MPEG-TS generation over SRT."""

import asyncio
from contextlib import ExitStack, contextmanager
from ipaddress import ip_address
import os
import re

from converter.node_sdk import DISCONT, NodeWorker, WorkerDiagnostic
from converter.node_sdk.gst_pipeline import check_bus, link_chain, make, play
from converter.node_sdk.gst_shm import gst
from converter.node_sdk.shm_wakeup import ShmWakeup

if os.name == "nt":
    from .windows_bus import WindowsCaptureWakeup as CaptureWakeup
else:
    from converter.node_sdk.capture_wakeup import CaptureWakeup


HOST_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
RETRY_RESET_SECONDS = 5


def transport_address(address):
    """Normalize an IP literal or validate a bare DNS host name."""
    try:
        return str(ip_address(address))
    except ValueError:
        if all(HOST_LABEL.fullmatch(label) for label in address.removesuffix(".").split(".")):
            return address
        raise WorkerDiagnostic("invalid_config", "Enter a valid SRT host name or IP address.") from None


TS_PAYLOAD_BYTES = 7 * 188
DEFAULT_FLIGHT_PACKETS = 25_600
MIN_BUFFER_BYTES = 16 * 1024 * 1024
MAX_BUFFER_BYTES = 256 * 1024 * 1024
# 500 Mbit/s with 25% headroom, in bytes per millisecond.
BUFFER_BYTES_PER_MS = 78_125
RTT_ALLOWANCE_MS = 100


def socket_buffer_query(latency_ms, *, sending):
    """Size the libSRT buffer and packet window before connect or listen."""
    size = min(MAX_BUFFER_BYTES, max(MIN_BUFFER_BYTES, (latency_ms + RTT_ALLOWANCE_MS) * BUFFER_BYTES_PER_MS))
    flight = max(DEFAULT_FLIGHT_PACKETS, (size + TS_PAYLOAD_BYTES - 1) // TS_PAYLOAD_BYTES)
    if sending:
        return f"fc={flight}&sndbuf={size}&payloadsize={TS_PAYLOAD_BYTES}"
    return f"fc={flight}&rcvbuf={size}"


@contextmanager
def watch_ts_output(Gst, ring, pipeline, app):
    """Wake a TS sender on SHM commits, bus messages and freed appsrc slots."""
    wakeup = CaptureWakeup(Gst)

    def on_dequeue(_pad, _info):
        """Notify the sending loop after appsrc dequeues a transport block."""
        wakeup.notify()
        return Gst.PadProbeReturn.OK

    with ExitStack() as cleanup:
        try:
            commits = ShmWakeup((ring,), wakeup.ready.set)
        except OSError as error:
            raise WorkerDiagnostic("transport_error", f"Cannot watch MPEG-TS input for commits: {error.strerror}.") from error
        cleanup.callback(commits.close)
        wakeup.watch_bus(pipeline)
        cleanup.callback(wakeup.unwatch_bus, pipeline)
        pad = app.get_static_pad("src")
        probe = pad.add_probe(Gst.PadProbeType.BUFFER, on_dequeue)
        cleanup.callback(pad.remove_probe, probe)
        yield wakeup


class Worker(NodeWorker):
    """Own a TS cursor and one Caller or Listener socket."""

    async def validate_config(self, config):
        """Validate the SRT endpoint and the byte length of its optional Stream ID."""
        settings = config["settings"]
        try:
            transport_address(settings["address"])
            stream_id = settings.get("stream_id", "")
            if (stream_id and not stream_id.isprintable()) or len(stream_id.encode("utf-8")) > 512:
                raise WorkerDiagnostic("invalid_config", "Stream ID must be printable and at most 512 UTF-8 bytes.")
        except WorkerDiagnostic as error:
            return [{"code": error.code, "path": "settings", "message": str(error), "severity": "error"}]
        return []

    async def start(self):
        """Initialize the sender and wait for a multiplexed input contract."""
        self.task = self.pipeline = self.reader = self.sink = None
        self.settings = self.context.config["settings"]
        self.metrics = dict.fromkeys(("shm_skipped", "srt_reconnects", "srt_peer_disconnects", "srt_socket_errors"), 0)
        self.Gst = gst()
        import gi

        gi.require_version("GstBase", "1.0")
        from gi.repository import GstBase

        self.GstBase = GstBase
        self.peers = 0
        self.listener = self.settings["mode"] == "listener"
        if not self.listener:
            self.metrics["srt_bytes_sent"] = 0
        await self.context.set_state("waiting_source")

    async def on_contract(self, local_port_id, contract):
        """Attach to one TS output and retire the preceding cursor before reconnecting."""
        await self.close_media()
        await self.context.set_state("waiting_source")
        if contract is not None:
            self.reader = self.context.open_shm(contract)
            self.task = asyncio.create_task(self.consume(contract["mpeg_ts"]["endpoint_id"]))

    def make_sink(self):
        """Bind Listener or connect Caller while preserving the optional Stream ID filter."""
        settings = self.settings
        address, port = transport_address(settings["address"]), settings["port"]
        host = f"[{address}]" if ":" in address else address
        uri = f"srt://:{port}?mode=listener" if self.listener else f"srt://{host}:{port}?mode=caller"
        latency = settings.get("latency_ms", 125)
        uri += "&" + socket_buffer_query(latency, sending=True)
        sink = make(self.Gst, "srtsink", uri=uri, latency=latency,
                    wait_for_connection=False, auto_reconnect=False, sync=False, **{"async": False})
        stream_id = settings.get("stream_id", "")
        if self.listener:
            sink.set_property("localaddress", address)
            sink.set_property("localport", port)
            loop = asyncio.get_running_loop()
            sink.connect("caller-added", self.on_peer_changed, loop, 1)
            sink.connect("caller-removed", self.on_peer_changed, loop, -1)
            if stream_id:
                sink.set_property("authentication", True)
                sink.connect("caller-connecting", self.accept_caller, stream_id)
        elif stream_id:
            sink.set_property("streamid", stream_id)
        return sink

    def accept_caller(self, _sink, _address, stream_id, expected):
        """Accept only the configured Stream ID without logging caller data."""
        return stream_id == expected

    def on_peer_changed(self, sink, _reserved, _address, loop, delta):
        """Transfer native peer notifications to the worker event loop."""
        loop.call_soon_threadsafe(self.record_peer, sink, delta)

    def record_peer(self, sink, delta):
        """Maintain an independent count for the active Listener socket."""
        if sink == self.sink:
            self.peers = max(0, self.peers + delta)
            if delta < 0:
                self.metrics["srt_peer_disconnects"] += 1
                self.context.journal_event("srt-ts-output.peer_disconnected", "SRT Output",
                                           "З’єднання з приймачем Listener завершилося.")

    def build_pipeline(self):
        """Hand live TS blocks to srtsink for native SRT packetization."""
        Gst = self.Gst
        self.pipeline = Gst.Pipeline.new("srt-transport-output")
        caps = Gst.Caps.from_string("video/mpegts,systemstream=true,packetsize=188")
        app = make(Gst, "appsrc", caps=caps, is_live=True, format=Gst.Format.TIME,
                   do_timestamp=True, block=False, max_bytes=0, max_buffers=8)
        self.sink = self.make_sink()
        link_chain(self.pipeline, app, self.sink)
        return app

    async def consume(self, endpoint):
        """Retry transient transport failures and discard history before each socket attempt."""
        loop = asyncio.get_running_loop()
        delay = 0.5
        while True:
            await self.context.set_state("waiting_signal")
            started = loop.time()
            try:
                app = self.build_pipeline()
                with watch_ts_output(self.Gst, self.reader.rings[endpoint], self.pipeline, app) as wakeup:
                    play(self.Gst, self.pipeline)
                    await self.feed(endpoint, app, wakeup)
            except WorkerDiagnostic as error:
                if not str(error).startswith("GStreamer srtsink: gst-resource-error-quark/"):
                    raise
                self.metrics["srt_socket_errors"] += 1
                self.context.journal_event("srt-ts-output.socket_error", "SRT Output",
                                           "Помилка сокета. Воркер повторює підключення.")
            finally:
                self.release_pipeline()
            self.metrics["srt_reconnects"] += 1
            if loop.time() - started >= RETRY_RESET_SECONDS:
                delay = 0.5
            await asyncio.sleep(delay)
            delay = min(delay * 2, 5)

    async def feed(self, endpoint, app, wakeup):
        """Forward packet blocks without changing the encoded TS payload or its PIDs."""
        Gst = self.Gst
        loop = asyncio.get_running_loop()
        last_progress = next_stats = loop.time()
        previous = 0
        first = True
        while True:
            check_bus(Gst, self.pipeline)
            available = 8 - app.get_property("current-level-buffers")
            pushed = False
            for _ in range(max(0, available)):
                frame = self.reader.read(endpoint, newest=first)
                if frame is None:
                    break
                discontinuity = bool(frame.flags & DISCONT or (not first and frame.skipped))
                if not first and discontinuity:
                    self.metrics["shm_skipped"] += frame.skipped or 1
                first = False
                buffer = Gst.Buffer.new_wrapped(frame.data)
                if discontinuity:
                    buffer.set_flags(Gst.BufferFlags.DISCONT)
                if app.emit("push-buffer", buffer) != Gst.FlowReturn.OK:
                    check_bus(Gst, self.pipeline)
                    raise WorkerDiagnostic("pipeline_error", "SRT appsrc rejected a transport block.")
                pushed = True
            now = loop.time()
            if now >= next_stats:
                previous, last_progress = await self.report_progress(previous, last_progress, now)
                next_stats = now + 0.25
            if pushed:
                wakeup.ready.set()
            await wakeup.wait(next_stats)

    async def report_progress(self, previous, last_progress, now):
        """Expose transport progress without querying Listener socket stats on the media thread."""
        if self.listener:
            total = self.GstBase.BaseSink.get_stats(self.sink).get_uint64("rendered")[1]
        else:
            total = self.sink.get_property("stats").get_uint64("bytes-sent-total")[1]
        state = self.context.status_snapshot()["state"]
        has_peer = self.peers > 0 if self.listener else True
        if has_peer and total > previous:
            if not self.listener:
                self.metrics["srt_bytes_sent"] += total - previous
            if state != "running":
                await self.context.set_state("running")
            last_progress = now
        elif state == "running" and (not has_peer or now - last_progress >= 1):
            await self.context.set_state("waiting_signal")
        return total, last_progress

    async def get_status(self):
        """Publish transport counters and propagate fatal worker errors."""
        if self.task is not None and self.task.done():
            self.task.result()
        status = await super().get_status()
        status["metrics"] = dict(self.metrics)
        return status

    def release_pipeline(self):
        """Close the current SRT socket and reset its observer state."""
        self.sink = None
        self.peers = 0
        if self.pipeline is not None:
            self.pipeline.set_state(self.Gst.State.NULL)
            self.pipeline = None

    async def close_media(self):
        """Cancel transport before releasing its input cursor."""
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if self.reader is not None:
            self.reader.close()
            self.reader = None

    async def stop(self):
        """Release the sender resources owned by this node."""
        await self.close_media()
