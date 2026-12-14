"""Encode one SHM generation and publish its synchronized MPEG-TS over SRT."""

import asyncio
from ipaddress import ip_address
import re

from converter.node_sdk import NodeWorker, WorkerDiagnostic
from converter.node_sdk.gst_pipeline import check_bus, link_chain, make, play
from converter.node_sdk.gst_shm import gst, video_flag_map
from converter.node_sdk.mpegts_audio import add_audio, queue
from converter.node_sdk.mpegts_encoder import RawAvPump
from converter.node_sdk.mpegts_mux import mux_bitrate
from converter.node_sdk.mpegts_video import build_video, validate_jpegxs


HOST_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def transport_address(address):
    """Normalize an IP literal or accept a valid bare hostname."""
    try:
        return str(ip_address(address))
    except ValueError:
        if all(HOST_LABEL.fullmatch(label) for label in address.removesuffix(".").split(".")):
            return address
        raise WorkerDiagnostic("invalid_config", "Enter a valid SRT host name or IP address.") from None


class Worker(RawAvPump, NodeWorker):
    """Own the receiver-independent SHM cursor, encoder pipeline and SRT socket."""

    async def validate_config(self, config):
        """Check the SRT address and on-wire Stream ID length before starting."""
        settings = config["settings"]
        try:
            transport_address(settings["address"])
            stream_id = settings.get("stream_id", "")
            if (stream_id and not stream_id.isprintable()) or len(stream_id.encode("utf-8")) > 512:
                raise WorkerDiagnostic("invalid_config", "Stream ID must be printable and at most 512 UTF-8 bytes.")
            if settings["video_codec"] == "jpegxs":
                validate_jpegxs(settings)
            mux_bitrate(settings)
        except WorkerDiagnostic as error:
            return [{"code": error.code, "path": "settings", "message": str(error), "severity": "error"}]
        return []

    async def start(self):
        """Initialize GStreamer and wait for the connected producer's contract."""
        self.task = self.pipeline = self.reader = self.sink = None
        self.settings = self.context.config["settings"]
        self.Gst = gst()
        self.flags = video_flag_map()
        import gi

        gi.require_version("GstBase", "1.0")
        from gi.repository import GstBase

        self.GstBase = GstBase
        self.metrics = dict.fromkeys(("video_buffers", "audio_buffers", "shm_skipped", "startup_drops",
                                      "late_drops", "timestamp_drops", "srt_backpressure_drops",
                                      "srt_video_backpressure_drops", "srt_audio_backpressure_drops",
                                      "srt_reconnects", "srt_socket_errors", "srt_peer_disconnects"), 0)
        if self.settings["mode"] == "caller":
            self.metrics["srt_bytes_sent"] = 0
        self.listener_peers = 0
        self.has_sent = False
        await self.context.set_state("waiting_source")

    async def on_contract(self, local_port_id, contract):
        """Switch to the new source generation or release media on withdrawal."""
        await self.close_media()
        for key in ("generation", "srt_audio_pairs", "srt_silent_channels", "mpegts_bitrate_kbps", "mpegts_minimum_kbps"):
            self.metrics.pop(key, None)
        await self.context.set_state("waiting_source")
        if contract is not None:
            self.reader = self.context.open_shm(contract)
            self.metrics["generation"] = contract["transport_generation"]
            self.task = asyncio.create_task(self.consume(contract))

    def make_sink(self):
        """Set Caller destination or Listener bind address and optional Stream ID filter."""
        settings = self.settings
        address, port = transport_address(settings["address"]), settings["port"]
        listener = settings["mode"] == "listener"
        jpegxs = settings["video_codec"] == "jpegxs"
        host = f"[{address}]" if ":" in address else address
        uri = f"srt://:{port}?mode=listener" if listener else f"srt://{host}:{port}?mode=caller"
        # Keep the live JPEG XS mux clock running with zero peers so reconnects never drain a backlog.
        sink = make(self.Gst, "srtsink", uri=uri, latency=settings.get("latency_ms", 125),
                    poll_timeout=1000, wait_for_connection=listener and not jpegxs, sync=False,
                    auto_reconnect=False, **{"async": False})
        stream_id = settings.get("stream_id", "")
        if listener:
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

    def accept_caller(self, sink, address, stream_id, expected):
        """Apply the Listener's exact optional filter without logging the client address."""
        return stream_id == expected

    def on_peer_changed(self, sink, _reserved, _address, loop, delta):
        """Relay a Listener peer event without taking locks on the socket thread."""
        loop.call_soon_threadsafe(self.record_peer, sink, delta)

    def record_peer(self, sink, delta):
        """Count current listeners and genuine disconnects for this pipeline only."""
        if sink != self.sink:
            return
        self.listener_peers = max(0, self.listener_peers + delta)
        if delta < 0:
            self.metrics["srt_peer_disconnects"] += 1

    def send_progress(self):
        """Read activity without invoking the Listener stats getter that can remove callers."""
        if self.settings["mode"] == "listener":
            stats = self.GstBase.BaseSink.get_stats(self.sink)
            return stats.get_uint64("rendered")[1], self.listener_peers > 0
        stats = self.sink.get_property("stats")
        return stats.get_uint64("bytes-sent-total")[1], True

    def build_pipeline(self, video, tracks):
        """Construct both media branches and the bounded network egress."""
        Gst = self.Gst
        jpegxs = self.settings["video_codec"] == "jpegxs"
        video_chain = build_video(Gst, video, self.settings)
        target, minimum = mux_bitrate(self.settings, video)
        self.metrics["video_codec"] = "JPEG XS" if jpegxs else "H.264"
        self.pipeline = Gst.Pipeline.new("srt-playout")
        self.sink = self.make_sink()
        mux = make(Gst, "mpegtsmux", alignment=7, bitrate=target * 1000)
        if target:
            self.metrics.update(mpegts_bitrate_kbps=target, mpegts_minimum_kbps=minimum)
        network_queue = make(Gst, "queue", max_size_time=250_000_000,
                             max_size_bytes=2_097_152, max_size_buffers=512)
        # Reframe the TS in 1316-byte buffers and keep PAT/PMT in-band.
        packetizer = make(Gst, "tsparse", alignment=7, set_timestamps=jpegxs)
        transport = [mux, network_queue, packetizer]
        if jpegxs:
            # PCR interpolation supplies per-packet times. Pace before the nonblocking socket,
            # which can otherwise receive a burst comprising several complete JPEG XS pictures.
            transport.append(make(Gst, "clocksync", sync_to_first=True))
        # Backpressure may drop whole raw samples before encoding, never multiplexed TS packets here.
        link_chain(self.pipeline, *transport, self.sink)
        app = self.make_source(Gst.Caps.from_string(video["caps"]), 4)
        self.link_mux_branch(mux, 256, [app, *video_chain, queue(Gst)])
        return app, add_audio(self, tracks, mux)

    async def consume(self, contract):
        """Keep Listener open and retry transient Caller socket failures with bounded backoff."""
        if contract["video"] is None:
            raise WorkerDiagnostic("unsupported_format", "SRT Output requires a video stream.")
        await self.context.set_state("waiting_signal")
        delay = 0.5
        while True:
            sent_at_start = self.metrics.get("srt_bytes_sent", 0)
            try:
                video, first_frame = await self.resolve_field_order(contract["video"])
                app, audio = self.build_pipeline(video, contract["audio"])
                play(self.Gst, self.pipeline)
                await self.feed(video["endpoint_id"], app, audio, first_frame)
            except WorkerDiagnostic as error:
                if (self.settings["mode"] != "caller" or error.code != "pipeline_error"
                        or not str(error).startswith("GStreamer srtsink: gst-resource-error-quark/")):
                    raise
                self.metrics["srt_socket_errors"] += 1
            finally:
                self.release_pipeline()
            await self.context.set_state("waiting_signal")
            if self.metrics.get("srt_bytes_sent", 0) > sent_at_start:
                delay = 0.5
            await asyncio.sleep(delay)
            delay = min(delay * 2, 5)

    async def feed(self, video_endpoint, video_app, audio, first_frame):
        """Run the shared encoder pump with the legacy sender's progress observer."""
        self.transport_progress = 0
        self.next_stats = asyncio.get_running_loop().time()
        self.last_send = None
        await super().feed(video_endpoint, video_app, audio, first_frame)

    async def drain_mux(self):
        """Observe the legacy transport's progress while the shared pump feeds the muxer."""
        stamp = asyncio.get_running_loop().time()
        if stamp >= self.next_stats:
            total, has_receiver = self.send_progress()
            self.last_send = await self.update_send_status(total - self.transport_progress, has_receiver, stamp, self.last_send)
            self.transport_progress = total
            self.next_stats = stamp + 0.25

    async def update_send_status(self, delta, has_receiver, stamp, last_send):
        """Report transport activity separately from a live producer or a full queue."""
        state = self.context.status_snapshot()["state"]
        if delta > 0 and has_receiver:
            if state != "running":
                if self.has_sent:
                    self.metrics["srt_reconnects"] += 1
                await self.context.set_state("running")
            self.has_sent = True
            if self.settings["mode"] == "caller":
                self.metrics["srt_bytes_sent"] += delta
            return stamp
        if state == "running" and (not has_receiver or last_send is not None and stamp - last_send >= 1):
            await self.context.set_state("waiting_signal")
        return last_send

    async def get_status(self):
        """Expose session counters and propagate a fatal branch error to the runtime."""
        if getattr(self, "task", None) is not None and self.task.done():
            self.task.result()
        status = await super().get_status()
        status["metrics"] = dict(getattr(self, "metrics", {}))
        return status

    def release_pipeline(self):
        """Close GStreamer resources from the current connection attempt."""
        if getattr(self, "pipeline", None) is not None:
            self.sink = None
            self.listener_peers = 0
            self.pipeline.set_state(self.Gst.State.NULL)
            self.pipeline = None

    async def close_media(self):
        """Cancel the pacing task and close resources even if it did not start."""
        if getattr(self, "task", None) is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        try:
            self.release_pipeline()
        finally:
            if getattr(self, "reader", None) is not None:
                self.reader.close()
                self.reader = None

    async def stop(self):
        """Release all resources for this instance."""
        await self.close_media()
