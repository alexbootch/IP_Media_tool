"""Receive a UDP or RTP/UDP MPEG-TS program and publish decoded A/V."""

import asyncio
from ipaddress import ip_address

from converter.node_sdk.gst_pipeline import make
from converter.node_sdk.media_input import ContainerInputWorker


RECEIVE_BUFFER_BYTES = 4 * 1024 * 1024
RTP_CAPS = "application/x-rtp,media=video,clock-rate=90000,encoding-name=MP2T,payload=33"
TS_CAPS = "video/mpegts,systemstream=true,packetsize=188"


class Worker(ContainerInputWorker):
    """Own the UDP socket and feed native TS directly into the shared decoder."""

    buffer_jpegxs_startup = True

    async def validate_config(self, config):
        """Require a literal local bind address or multicast group."""
        try:
            ip_address(config["settings"]["address"])
        except ValueError:
            return [{"code": "invalid_config", "path": "settings/address", "severity": "error",
                     "message": "Enter a local IPv4 or IPv6 address or a multicast group."}]
        return []

    def input_elements(self):
        """Bind the socket and optionally reorder and depayload standard RTP MP2T."""
        Gst = self.Gst
        settings = self.settings
        address = ip_address(settings["address"])
        rtp = settings["mode"] == "rtp"
        source = make(Gst, "udpsrc", address=str(address), port=settings["port"],
                      auto_multicast=address.is_multicast, reuse=address.is_multicast,
                      buffer_size=RECEIVE_BUFFER_BYTES,
                      caps=Gst.Caps.from_string(RTP_CAPS if rtp else TS_CAPS))
        interface = settings.get("multicast_interface")
        if address.is_multicast and interface:
            source.set_property("multicast-iface", interface)
        if rtp:
            jitter = make(Gst, "rtpjitterbuffer", latency=settings.get("rtp_latency_ms", 100),
                          drop_on_latency=True, do_lost=True)
            return [source, jitter, make(Gst, "rtpmp2tdepay")]
        return [source]

    async def consume(self):
        """Receive continuously and rebuild the pipeline after a program or timeline reset."""
        await self.receive()

    async def forward(self):
        """Process decoder notifications while the native pipeline reads datagrams."""
        loop = asyncio.get_running_loop()
        first_program = None
        while True:
            if reason := self.check_decoder():
                return reason
            now = loop.time()
            if first_program is None and (self.program_ready or self.sinks):
                first_program = self.generation_wait_since = now
            if reason := await self.drain_decoder(now, first_program):
                return reason
            await self.wakeup.wait(self.decoder_deadline(first_program))
