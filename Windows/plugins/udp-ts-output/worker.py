"""Send an already multiplexed MPEG-TS generation over UDP or RTP/UDP."""

import asyncio
from contextlib import ExitStack, contextmanager
from ipaddress import ip_address
import os
from time import monotonic_ns

from converter.node_sdk import DISCONT, NodeWorker, WorkerDiagnostic
from converter.node_sdk.gst_pipeline import check_bus, link_chain, make, play
from converter.node_sdk.gst_shm import gst
from converter.node_sdk.shm_wakeup import ShmWakeup

if os.name == "nt":
    from .windows_bus import WindowsCaptureWakeup as CaptureWakeup
else:
    from converter.node_sdk.capture_wakeup import CaptureWakeup


TS_PACKETS_PER_DATAGRAM = 7
TS_PACKET_SIZE = 188
RTP_HEADER_BYTES = 12
SOURCE_MAX_BUFFERS = 8
FRESH_START_NS = 100_000_000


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
    """Own the UDP sink and an independent TS reader."""

    async def validate_config(self, config):
        """Require a concrete IPv4 or IPv6 destination address."""
        try:
            address = ip_address(config["settings"]["address"])
            if address.is_unspecified:
                raise ValueError("Unspecified destination")
        except ValueError:
            return [{"code": "invalid_config", "path": "settings/address", "severity": "error",
                     "message": "Enter a unicast or multicast IPv4 or IPv6 destination address."}]
        return []

    async def start(self):
        """Initialize the sender and wait for its upstream TS contract."""
        self.task = self.reader = None
        self.Gst = gst()
        self.settings = self.context.config["settings"]
        self.metrics = {"shm_skipped": 0, "udp_bytes_sent": 0}
        await self.context.set_state("waiting_source")

    async def on_contract(self, local_port_id, contract):
        """Replace this sender's cursor and pipeline when its TS generation changes."""
        await self.close_media()
        if contract is None:
            await self.context.set_state("waiting_source")
            return
        self.reader = self.context.open_shm(contract)
        await self.context.set_state("waiting_signal")
        self.task = asyncio.create_task(self.consume(contract["mpeg_ts"]["endpoint_id"]))

    def build_pipeline(self, pipeline):
        """Packetize live SHM blocks at their publication cadence without per-packet waits."""
        Gst = self.Gst
        caps = Gst.Caps.from_string(f"video/mpegts,systemstream=true,packetsize={TS_PACKET_SIZE}")
        app = make(Gst, "appsrc", caps=caps, is_live=True, format=Gst.Format.TIME,
                   do_timestamp=True, block=False, max_bytes=0, max_buffers=SOURCE_MAX_BUFFERS)
        if self.settings["mode"] == "rtp":
            mtu = TS_PACKETS_PER_DATAGRAM * TS_PACKET_SIZE + RTP_HEADER_BYTES
            # The payloader splits large aligned blocks and uses the live appsrc timestamp for RTP.
            packetizer = make(Gst, "rtpmp2tpay", pt=33, mtu=mtu)
        else:
            packetizer = make(Gst, "tsparse", alignment=TS_PACKETS_PER_DATAGRAM, set_timestamps=False)
        sink = make(Gst, "udpsink", host=str(ip_address(self.settings["address"])), port=self.settings["port"],
                    auto_multicast=False, ttl_mc=self.settings.get("multicast_ttl", 1),
                    sync=False, **{"async": False})
        link_chain(pipeline, app, packetizer, sink)
        return app, sink

    async def consume(self, endpoint):
        """Run one network pipeline for the lifetime of the active input generation."""
        Gst = self.Gst
        pipeline = Gst.Pipeline.new("udp-transport-output")
        try:
            app, sink = self.build_pipeline(pipeline)
            with watch_ts_output(Gst, self.reader.rings[endpoint], pipeline, app) as wakeup:
                play(Gst, pipeline)
                await self.feed(endpoint, pipeline, app, sink, wakeup)
        finally:
            pipeline.set_state(Gst.State.NULL)

    async def feed(self, endpoint, pipeline, app, sink, wakeup):
        """Forward aligned TS blocks from the independent cursor into the bounded source queue."""
        Gst = self.Gst
        loop = asyncio.get_running_loop()
        next_stats = last_progress = loop.time()
        previous_bytes = 0
        first = True
        while True:
            check_bus(Gst, pipeline)
            available = SOURCE_MAX_BUFFERS - app.get_property("current-level-buffers")
            pushed = False
            for _ in range(available):
                frame = self.read_start(endpoint) if first else self.reader.read(endpoint)
                if frame is None:
                    break
                discontinuity = bool(frame.flags & DISCONT or frame.skipped)
                if discontinuity and not first:
                    self.metrics["shm_skipped"] += frame.skipped or 1
                first = False
                buffer = Gst.Buffer.new_wrapped(frame.data)
                if discontinuity:
                    buffer.set_flags(Gst.BufferFlags.DISCONT)
                if app.emit("push-buffer", buffer) != Gst.FlowReturn.OK:
                    check_bus(Gst, pipeline)
                    raise WorkerDiagnostic("pipeline_error", "UDP/RTP appsrc rejected a transport block.")
                pushed = True
            now = loop.time()
            if now >= next_stats:
                previous_bytes, last_progress = await self.report_progress(sink, previous_bytes, last_progress, now)
                next_stats = now + 0.25
            if pushed:
                wakeup.ready.set()
            await wakeup.wait(next_stats)

    def read_start(self, endpoint):
        """Preserve the initial TS tables of a fresh generation or join an existing live stream."""
        frame = self.reader.read(endpoint)
        if frame is None:
            return None
        if frame.sequence == 1 and monotonic_ns() - frame.pts <= FRESH_START_NS:
            return frame
        latest = self.reader.read(endpoint, newest=True) or frame
        return latest if monotonic_ns() - latest.pts <= FRESH_START_NS else None

    async def report_progress(self, sink, previous_bytes, last_progress, now):
        """Report successful socket writes and reflect a paused stream in the node status."""
        total = sink.get_property("bytes-served")
        self.metrics["udp_bytes_sent"] += total - previous_bytes
        state = self.context.status_snapshot()["state"]
        if total > previous_bytes:
            last_progress = now
            if state != "running":
                await self.context.set_state("running")
        elif state == "running" and now - last_progress >= 1:
            await self.context.set_state("waiting_signal")
        return total, last_progress

    async def get_status(self):
        """Expose network bytes and SHM gaps, and surface terminal pipeline errors."""
        if self.task is not None and self.task.done():
            self.task.result()
        status = await super().get_status()
        status["metrics"] = dict(self.metrics)
        return status

    async def close_media(self):
        """Cancel the sender before closing its SHM reader."""
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if self.reader is not None:
            self.reader.close()
            self.reader = None

    async def stop(self):
        """Release the network and SHM resources owned by this node."""
        await self.close_media()
