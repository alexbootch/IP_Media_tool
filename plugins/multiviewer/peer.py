"""Manage one WebRTC transport downstream of the shared encoded streams."""

import asyncio

from converter.node_sdk import WorkerDiagnostic
from converter.node_sdk.gst_pipeline import link_chain, make, set_enum


class Peer:
    """Own one viewer's RTP packetizers, ICE and DTLS transport."""

    def __init__(self, Gst, GstSdp, GstWebRTC, pipeline, owner, on_failure):
        """Prepare an independent send-only bin and track its requested pads."""
        self.Gst, self.GstSdp, self.GstWebRTC = Gst, GstSdp, GstWebRTC
        self.pipeline, self.owner, self.on_failure = pipeline, owner, on_failure
        self.loop = asyncio.get_running_loop()
        self.changed = asyncio.Event()
        self.bin = Gst.Bin.new(None)
        self.transport = make(Gst, "webrtcbin")
        set_enum(self.transport, "bundle-policy", "max-bundle")
        self.bin.add(self.transport)
        self.outputs, self.inputs, self.handlers = [], [], []
        self.closed = self.answering = self.answered = False
        self.expiry = None
        self.watch(self.transport, "notify::ice-gathering-state", self.notify)
        self.watch(self.transport, "notify::connection-state", self.connection_changed)

    def watch(self, obj, signal, callback):
        """Remember a native signal handler for deterministic removal."""
        self.handlers.append((obj, obj.connect(signal, callback)))

    def notify(self, *_args):
        """Wake the asyncio negotiator after RTP caps or ICE state changes."""
        self.loop.call_soon_threadsafe(self.changed.set)

    def connection_changed(self, *_args):
        """Retire a failed peer without touching the other viewers."""
        self.loop.call_soon_threadsafe(self.check_connection)

    def check_connection(self):
        """Inspect the current transport state on the owning event loop."""
        if not self.closed and self.transport.get_property("connection-state").value_nick in {"failed", "closed"}:
            self.on_failure()

    def attach(self, video_tee, audio_tee):
        """Link the fixed H.264 and stereo Opus tracks before negotiating the viewer."""
        self.pipeline.add(self.bin)
        video_pay = make(self.Gst, "rtph264pay", pt=96, config_interval=-1, mtu=1200)
        set_enum(video_pay, "aggregate-mode", "zero-latency")
        self.add_track("video", video_tee, video_pay)
        self.add_track("audio", audio_tee, make(self.Gst, "rtpopuspay", pt=97, mtu=1200))
        if not self.bin.sync_state_with_parent():
            raise WorkerDiagnostic("pipeline_error", "Cannot start the WebRTC transport.")
        for _, source, ghost in self.outputs:
            if source.link(ghost) != self.Gst.PadLinkReturn.OK:
                raise WorkerDiagnostic("pipeline_error", "Cannot link the WebRTC distribution pad.")

    def add_track(self, kind, tee, pay):
        """Queue each track independently so a blocked viewer cannot stall an encoder."""
        Gst = self.Gst
        queue = make(Gst, "queue", max_size_buffers=12, max_size_bytes=0, max_size_time=100 * Gst.MSECOND)
        set_enum(queue, "leaky", "downstream")
        link_chain(self.bin, queue, pay)
        sink = self.transport.request_pad_simple("sink_%u")
        if sink is None:
            raise WorkerDiagnostic("dependency_unavailable", "WebRTC transport could not allocate an RTP input.")
        self.inputs.append(sink)
        sink.get_property("transceiver").set_property(
            "direction", self.GstWebRTC.WebRTCRTPTransceiverDirection.SENDONLY)
        self.watch(sink, "notify::caps", self.notify)
        ghost = Gst.GhostPad.new(kind, queue.get_static_pad("sink"))
        if pay.get_static_pad("src").link(sink) != Gst.PadLinkReturn.OK or not self.bin.add_pad(ghost):
            raise WorkerDiagnostic("pipeline_error", "Cannot attach the WebRTC RTP branch.")
        source = tee.request_pad_simple("src_%u")
        if source is None:
            raise WorkerDiagnostic("pipeline_error", "Cannot allocate the WebRTC distribution pad.")
        self.outputs.append((tee, source, ghost))

    async def action(self, signal, argument):
        """Wait for one GStreamer SDP action without blocking the worker event loop."""
        Gst = self.Gst
        completion = self.loop.create_future()

        def finish(reply, value):
            """Hand the completed promise to its asyncio waiter if still active."""
            if not completion.done():
                completion.set_result((reply, value))

        def on_complete(promise, *_args):
            """Collect the native promise result on the GStreamer callback thread."""
            result = promise.wait()
            value = promise.get_reply() if result == Gst.PromiseResult.REPLIED else None
            self.loop.call_soon_threadsafe(finish, result, value.copy() if value is not None else None)

        promise = Gst.Promise.new_with_change_func(on_complete, None, None)
        self.transport.emit(signal, argument, promise)
        try:
            result, value = await completion
        except asyncio.CancelledError:
            promise.interrupt()
            raise
        if self.closed or result != Gst.PromiseResult.REPLIED or (value is not None and value.has_field("error")):
            raise WorkerDiagnostic("pipeline_error", "WebRTC SDP negotiation failed.")
        return value

    async def offer(self):
        """Return the send-only offer after RTP caps and local ICE candidates are available."""
        async with asyncio.timeout(7):
            while not self.closed:
                self.changed.clear()
                if all(pad.get_current_caps() is not None for pad in self.inputs):
                    break
                await self.changed.wait()
            if self.closed:
                raise ConnectionError("WebRTC viewer closed")
            reply = await self.action("create-offer", None)
            description = reply.get_value("offer") if reply is not None else None
            if description is None:
                raise WorkerDiagnostic("pipeline_error", "WebRTC transport did not produce an SDP offer.")
            await self.action("set-local-description", description)
            while not self.closed:
                self.changed.clear()
                if self.transport.get_property("ice-gathering-state").value_nick == "complete":
                    return self.transport.get_property("local-description").sdp.as_text()
                await self.changed.wait()
        raise ConnectionError("WebRTC viewer closed")

    async def answer(self, sdp):
        """Apply a browser's receive-only answer including the gathered ICE candidates."""
        if self.answered or self.answering:
            raise WorkerDiagnostic("invalid_config", "WebRTC answer was already received.")
        result, message = self.GstSdp.SDPMessage.new_from_text(sdp)
        if result != self.GstSdp.SDPResult.OK or message.medias_len() != len(self.inputs):
            raise WorkerDiagnostic("invalid_config", "Invalid WebRTC SDP answer.")
        for index, kind in enumerate(("video", "audio")):
            media = message.get_media(index)
            attributes = {media.get_attribute(position).key for position in range(media.attributes_len())}
            # A browser can reject the audio m-line and still subscribe to the mosaic.
            if media.get_media() != kind or (media.get_port() == 0 and index == 0 and "bundle-only" not in attributes):
                raise WorkerDiagnostic("invalid_config", "WebRTC answer must receive the offered video track.")
            if (media.get_port() != 0 or "bundle-only" in attributes) and "recvonly" not in attributes:
                raise WorkerDiagnostic("invalid_config", "WebRTC answer must receive the offered media.")
        self.answering = True
        try:
            description = self.GstWebRTC.WebRTCSessionDescription.new(self.GstWebRTC.WebRTCSDPType.ANSWER, message)
            async with asyncio.timeout(4):
                await self.action("set-remote-description", description)
            self.answered = True
        finally:
            self.answering = False

    def close(self):
        """Detach and drain only this viewer's branch and release its socket resources."""
        if self.closed:
            return
        self.closed = True
        self.changed.set()
        if self.expiry is not None:
            self.expiry.cancel()
        for obj, handler in self.handlers:
            obj.disconnect(handler)
        # Close the peer branch once the tee can no longer push new data to its queues.
        for tee, source, ghost in self.outputs:
            if source.is_linked():
                source.unlink(ghost)
            tee.release_request_pad(source)
        self.bin.set_state(self.Gst.State.NULL)
        for sink in self.inputs:
            self.transport.release_request_pad(sink)
        if self.bin.get_parent() is not None:
            self.pipeline.remove(self.bin)
