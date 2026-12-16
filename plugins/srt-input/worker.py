"""Receive SRT and decode the selected container to raw A/V."""

import asyncio
from ipaddress import ip_address
import re

from converter.node_sdk import ConfigError, WorkerDiagnostic
from converter.node_sdk.gst_pipeline import check_bus, link_chain, make, play
from converter.node_sdk.media_input import ContainerInputWorker
from converter.node_sdk.srt_transport import socket_buffer_query


RECONNECT_DELAY = 1
TS_BUFFERS = 128
MPEGTS_QUEUE_BYTES = 8 * 1024 * 1024
MPEGTS_CAPS = "video/mpegts,systemstream=true"
HOSTNAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def receiver_address(address):
    """Normalize a literal IP or validate the configured bare hostname."""
    try:
        return str(ip_address(address))
    except ValueError:
        if not all(HOSTNAME.fullmatch(label) for label in address.removesuffix(".").split(".")):
            raise ConfigError("invalid_config", "Invalid SRT host or IP address.") from None
        return address


class Worker(ContainerInputWorker):
    """Own a reconnecting SRT socket and feed its payload to the decoder."""

    transport_end_reasons = frozenset({"srt_disconnected", "srt_transport_timeout"})
    buffer_jpegxs_startup = True
    recover_incomplete_av = True

    async def validate_config(self, config):
        """Validate addresses and the byte length of the SRT Stream ID."""
        settings = config["settings"]
        try:
            receiver_address(settings["address"])
            stream_id = settings.get("stream_id", "")
            if (stream_id and not stream_id.isprintable()) or len(stream_id.encode("utf-8")) > 512:
                raise ConfigError("invalid_config", "Stream ID must be printable and at most 512 UTF-8 bytes.")
        except ConfigError as error:
            return [{"code": error.code, "path": "settings", "message": str(error), "severity": "error"}]
        return []

    def make_source(self):
        """Configure the same Caller or Listener source for either container."""
        Gst = self.Gst
        address = receiver_address(self.settings["address"])
        port = self.settings["port"]
        listener = self.settings["mode"] == "listener"
        host = f"[{address}]" if ":" in address else address
        uri = f"srt://:{port}?mode=listener" if listener else f"srt://{host}:{port}?mode=caller"
        latency = self.settings.get("latency_ms", 125)
        if not self.matroska:
            uri += "&" + socket_buffer_query(latency, sending=False)
        self.source = make(Gst, "srtsrc", uri=uri, wait_for_connection=True,
                           latency=latency, poll_timeout=200,
                           auto_reconnect=False, keep_listening=False)
        stream_id = self.settings.get("stream_id")
        if listener:
            self.source.set_property("localaddress", address)
            self.source.set_property("localport", port)
            self.source.set_property("authentication", bool(stream_id))
            if stream_id:
                self.source.connect("caller-connecting", self.accept_caller)
            self.source.connect("caller-added", self.on_caller_added)
            self.metrics["srt_listener_stage"] = "listening"
        elif stream_id:
            self.source.set_property("streamid", stream_id)
        return self.source

    def build_transport(self):
        """Receive Matroska separately because each new demuxer needs fresh container headers."""
        Gst = self.Gst
        self.transport = Gst.Pipeline.new("srt-transport")
        source = self.make_source()
        self.transport_sink = make(Gst, "appsink", emit_signals=True, sync=False, **{"async": False},
                                   max_buffers=TS_BUFFERS, wait_on_eos=False, enable_last_sample=False)
        self.transport_sink.connect("new-sample", self.wakeup.on_sample)
        link_chain(self.transport, source, self.transport_sink)
        self.wakeup.watch_bus(self.transport)
        play(Gst, self.transport)

    def accept_caller(self, source, address, stream_id):
        """Apply the optional Listener Stream ID filter on the SRT callback thread."""
        accepted = stream_id == self.settings["stream_id"]
        if not accepted and self.metrics.get("srt_listener_stage") in {"listening", "caller_rejected"}:
            self.metrics["srt_listener_stage"] = "caller_rejected"
        return accepted

    def on_caller_added(self, source, _unused, address):
        """Report an accepted SRT handshake without publishing the caller's address."""
        self.metrics["srt_listener_stage"] = "caller_connected"

    def input_elements(self):
        """Keep MPEG-TS packets and timing events on a single native GStreamer pipeline."""
        Gst = self.Gst
        if not self.matroska:
            self.packet_received = False
            source = self.make_source()
            source.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self.on_first_packet)
            queue = make(Gst, "queue", max_size_buffers=0, max_size_bytes=MPEGTS_QUEUE_BYTES, max_size_time=0)
            caps = make(Gst, "capsfilter", caps=Gst.Caps.from_string(MPEGTS_CAPS))
            return [source, caps, queue]
        self.app = make(Gst, "appsrc", caps=Gst.Caps.from_string("video/x-matroska"), is_live=True, emit_signals=True,
                        format=Gst.Format.BYTES, block=False, max_bytes=0, max_buffers=TS_BUFFERS)
        self.app.connect("need-data", self.wakeup.notify)
        return [self.app]

    def on_first_packet(self, pad, info):
        """Record initial packet arrival without a Python callback on every datagram."""
        self.packet_received = True
        if self.settings["mode"] == "listener":
            self.metrics["srt_listener_stage"] = "receiving"
        self.wakeup.notify()
        return self.Gst.PadProbeReturn.REMOVE

    async def consume(self):
        """Retry SRT after disconnects and discard each old media generation."""
        self.metrics["srt_reconnects"] = 0
        if not self.matroska:
            await self.consume_mpegts()
            return
        self.transport = None
        while True:
            try:
                try:
                    self.build_transport()
                except WorkerDiagnostic as error:
                    if error.code != "pipeline_error":
                        raise
                    if self.settings["mode"] == "listener":
                        self.metrics["srt_listener_stage"] = "listen_failed"
                    reason = "srt_connect_retry"
                else:
                    reason = await self.receive()
            finally:
                if self.transport is not None:
                    self.wakeup.unwatch_bus(self.transport)
                    self.transport.set_state(self.Gst.State.NULL)
                    self.transport = None
            self.metrics["srt_reconnects"] += 1
            self.metrics["capture_reset_reason"] = reason
            await asyncio.sleep(RECONNECT_DELAY)

    async def consume_mpegts(self):
        """Reopen the native SRT pipeline if its socket fails during startup or receiving."""
        while True:
            try:
                reason = await self.receive()
            except WorkerDiagnostic as error:
                if not str(error).startswith("GStreamer srtsrc: gst-resource-error-quark/"):
                    raise
                if self.settings["mode"] == "listener":
                    self.metrics["srt_listener_stage"] = "listen_failed"
                reason = "srt_connect_retry"
            self.metrics["srt_reconnects"] += 1
            self.metrics["capture_reset_reason"] = reason
            await asyncio.sleep(RECONNECT_DELAY)

    async def forward(self):
        """Observe native MPEG-TS decode or forward separately received Matroska."""
        if not self.matroska:
            return await self.forward_mpegts()
        Gst = self.Gst
        loop = asyncio.get_running_loop()
        last_packet = first_packet = None
        while True:
            try:
                if check_bus(Gst, self.transport, allow_eos=True):
                    return "srt_disconnected"
            except WorkerDiagnostic:
                return "srt_disconnected"
            now = loop.time()
            if reason := self.check_decoder():
                return "srt_program_changed" if reason == "program_changed" else reason
            available = TS_BUFFERS - self.app.get_property("current-level-buffers")
            forwarded = False
            for _ in range(available):
                sample = self.transport_sink.emit("try-pull-sample", 0)
                if sample is None:
                    break
                if self.app.emit("push-buffer", sample.get_buffer()) != Gst.FlowReturn.OK:
                    raise WorkerDiagnostic("pipeline_error", "The demuxer stopped accepting SRT payload buffers.")
                forwarded = True
                if first_packet is None and self.settings["mode"] == "listener":
                    self.metrics["srt_listener_stage"] = "receiving"
                first_packet = now if first_packet is None else first_packet
                last_packet = now
                if self.generation_wait_since is None:
                    self.generation_wait_since = now
            if available > 0 and last_packet is not None and now >= last_packet + self.signal_timeout:
                return "srt_transport_timeout"
            if reason := await self.drain_decoder(now, first_packet):
                return "srt_program_changed" if reason == "program_changed" else reason
            deadline = self.decoder_deadline(first_packet)
            if available > 0 and last_packet is not None:
                transport_deadline = last_packet + self.signal_timeout
                deadline = min(deadline, transport_deadline) if deadline is not None else transport_deadline
            if forwarded:
                # Recheck capacity after a burst in case appsrc consumed part of it already.
                self.wakeup.ready.set()
            await self.wakeup.wait(deadline)

    async def forward_mpegts(self):
        """Drain decoded samples while srtsrc delivers TS directly to tsdemux."""
        loop = asyncio.get_running_loop()
        first_packet = None
        while True:
            try:
                if reason := self.check_decoder(eos_reason="srt_disconnected"):
                    return reason
            except WorkerDiagnostic as error:
                if not str(error).startswith("GStreamer srtsrc: gst-resource-error-quark/"):
                    raise
                return "srt_disconnected"
            now = loop.time()
            if self.packet_received and first_packet is None:
                first_packet = self.generation_wait_since = now
            if reason := await self.drain_decoder(now, first_packet):
                return reason
            await self.wakeup.wait(self.decoder_deadline(first_packet))
