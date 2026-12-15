"""Receive SRT and hand its transport payload to the shared container decoder."""

import asyncio
from ipaddress import ip_address
import re

from converter.node_sdk import ConfigError, WorkerDiagnostic
from converter.node_sdk.gst_pipeline import check_bus, link_chain, make, play
from converter.node_sdk.media_input import ContainerInputWorker
from converter.node_sdk.srt_transport import socket_buffer_query


RECONNECT_DELAY = 1
TS_BUFFERS = 128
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

    def build_transport(self):
        """Open one SRT connection and expose bounded payload buffers independently of decoding."""
        Gst = self.Gst
        address = receiver_address(self.settings["address"])
        port = self.settings["port"]
        listener = self.settings["mode"] == "listener"
        host = f"[{address}]" if ":" in address else address
        uri = f"srt://:{port}?mode=listener" if listener else f"srt://{host}:{port}?mode=caller"
        latency = self.settings.get("latency_ms", 125)
        if not self.matroska:
            uri += "&" + socket_buffer_query(latency, sending=False)
        self.transport = Gst.Pipeline.new("srt-transport")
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
        self.transport_sink = make(Gst, "appsink", sync=False, **{"async": False},
                                   max_buffers=TS_BUFFERS, wait_on_eos=False, enable_last_sample=False)
        link_chain(self.transport, self.source, self.transport_sink)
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
        """Build a bounded application source for the independently received SRT socket data."""
        Gst = self.Gst
        caps = "video/x-matroska" if self.matroska else "video/mpegts,systemstream=true"
        self.app = make(Gst, "appsrc", caps=Gst.Caps.from_string(caps), is_live=True,
                        format=Gst.Format.BYTES if self.matroska else Gst.Format.TIME,
                        block=False, max_bytes=0, max_buffers=TS_BUFFERS)
        return [self.app]

    async def consume(self):
        """Retry SRT after disconnects and discard each old media generation."""
        self.transport = None
        self.metrics["srt_reconnects"] = 0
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
                    self.transport.set_state(self.Gst.State.NULL)
                    self.transport = None
            self.metrics["srt_reconnects"] += 1
            self.metrics["capture_reset_reason"] = reason
            await asyncio.sleep(RECONNECT_DELAY)

    async def forward(self):
        """Feed the demuxer, retire stale generations and detect stalled decode."""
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
            batch = Gst.BufferList.new_sized(available) if available > 0 and not self.matroska else None
            for _ in range(available):
                sample = self.transport_sink.emit("try-pull-sample", 0)
                if sample is None:
                    break
                buffer = sample.get_buffer()
                if batch is not None:
                    batch.insert(-1, buffer)
                elif self.app.emit("push-buffer", buffer) != Gst.FlowReturn.OK:
                    raise WorkerDiagnostic("pipeline_error", "The demuxer stopped accepting SRT payload buffers.")
                forwarded = True
                if first_packet is None and self.settings["mode"] == "listener":
                    self.metrics["srt_listener_stage"] = "receiving"
                first_packet = now if first_packet is None else first_packet
                last_packet = now
                if self.generation_wait_since is None:
                    self.generation_wait_since = now
            if batch is not None and forwarded and self.app.emit("push-buffer-list", batch) != Gst.FlowReturn.OK:
                raise WorkerDiagnostic("pipeline_error", "The demuxer stopped accepting SRT payload buffers.")
            if available > 0 and last_packet is not None and now - last_packet > self.signal_timeout:
                return "srt_transport_timeout"
            if reason := await self.drain_decoder(now, first_packet):
                return "srt_program_changed" if reason == "program_changed" else reason
            # Drain high-bitrate transport without imposing an idle delay after each burst.
            await asyncio.sleep(0 if forwarded else 0.002)
