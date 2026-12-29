"""Encode a SHM source once and publish it to independent browser connections."""

import asyncio
from contextlib import AsyncExitStack, ExitStack, suppress
from dataclasses import replace
import os
import secrets
from uuid import uuid4

from converter.node_sdk import ConfigError, DISCONT, NodeWorker, WorkerDiagnostic
from converter.node_sdk.capture_wakeup import CaptureWakeup
from converter.node_sdk.gst_pipeline import check_bus, link_chain, make, play, set_enum
from converter.node_sdk.gst_shm import gst, to_gst_buffer, video_flag_map, video_slot_wrapper
from converter.node_sdk.shm_wakeup import ShmWakeup
from converter.runtime.protocol import peer_credentials, read_frame, write_frame

from .audio import AudioPairs
from .nvenc_settings import device_factory
from .peer import Peer
from .video import VIDEO_SIZES, build_video, output_mode


SIGNAL_TIMEOUT = 5
VIEWER_LEASE = 30
MAX_START_SKEW = 150_000_000
SIGNALLING_ENDPOINT = "webrtc-signalling"


def size_label(size):
    """Display a standard raster by height and other sizes by both dimensions."""
    width, height = size
    return str(height) if size in VIDEO_SIZES.values() else f"{width}×{height}"


class Worker(NodeWorker):
    """Own one encoder pipeline and its bounded collection of viewer transports."""

    async def start(self):
        """Prepare the GStreamer bindings and open private signalling for this worker."""
        self.server = self.task = self.reader = self.pipeline = None
        self.audio = self.feed_ready = None
        self.audio_preference = 1
        self.audio_revision = 0
        self.peers, self.handlers, self.tees = {}, set(), {}
        self.metrics = dict.fromkeys(("video_buffers", "audio_buffers", "shm_skipped", "late_drops",
                                     "timestamp_drops", "startup_drops"), 0)
        self.settings = self.context.config["settings"]
        self.name = self.context.config["name"]
        self.Gst = gst()
        self.nvenc_factory = device_factory(self.Gst, "h264", self.settings.get("gpu_id"))
        self.metrics["video_codec"] = f"H.264 · NVENC ({self.nvenc_factory})"
        import gi

        try:
            gi.require_version("GstSdp", "1.0")
            gi.require_version("GstWebRTC", "1.0")
            from gi.repository import GstSdp, GstWebRTC
        except (ImportError, ValueError) as error:
            raise WorkerDiagnostic("dependency_unavailable", "GstSdp and GstWebRTC GI bindings are required.") from error
        self.GstSdp, self.GstWebRTC = GstSdp, GstWebRTC
        self.flags, self.wrap_video = video_flag_map(), video_slot_wrapper()
        await self.open_signalling()
        await self.context.set_state("waiting_source")

    async def open_signalling(self):
        """Listen on the platform's private endpoint for this worker instance."""
        path = self.context.socket_path(SIGNALLING_ENDPOINT)
        try:
            if os.name == "nt":
                from converter.runtime.windows_ipc import publish_worker_endpoint

                self.signalling_key = secrets.token_hex(32)
                self.server = await asyncio.start_server(self.handle_signalling, "127.0.0.1", 0, backlog=16)
                publish_worker_endpoint(path, self.server, self.signalling_key)
            else:
                self.server = await asyncio.start_unix_server(self.handle_signalling, path, backlog=16)
                path.chmod(0o600)
        except OSError as error:
            raise WorkerDiagnostic("transport_error", "Cannot open the worker's private WebRTC signalling socket.") from error

    async def on_contract(self, local_port_id, contract):
        """Replace the encoder timeline and discard the peers of the retired SHM generation."""
        await self.close_media()
        await self.context.set_state("waiting_source")
        if contract is not None:
            self.reader = self.context.open_shm(contract)
            self.task = asyncio.create_task(self.consume(contract))

    def make_source(self, caps, maximum, kind):
        """Keep the live appsrc backlog short when an encoder falls behind."""
        app = make(self.Gst, "appsrc", name=f"webrtc-{kind}-source", caps=caps, is_live=True, format=self.Gst.Format.TIME,
                   block=False, max_bytes=0, max_buffers=maximum)
        set_enum(app, "leaky-type", "downstream")
        return app

    def build_pipeline(self, contract):
        """Create one hardware H.264 encoder and, when present, one low-delay Opus encoder."""
        Gst = self.Gst
        video, audio = contract["video"], contract["audio"]
        if (video is None or video["framerate"] is None or video["width"] % 2 or video["height"] % 2
                or video["interlace_mode"] not in {None, "progressive", "interleaved", "alternate"}):
            raise WorkerDiagnostic("unsupported_format", "WebRTC needs fixed-rate video with even dimensions.")
        self.pipeline = Gst.Pipeline.new("webrtc-output")
        app = self.make_source(Gst.Caps.from_string(video["caps"]), 2, "video")
        settings = self.video_settings()
        target = output_mode(video, settings["video_mode"])
        chain = build_video(Gst, video, settings, target, nvenc_factory=self.nvenc_factory)
        source_size = (video["width"], video["height"])
        if source_size != target[:2]:
            self.metrics["video_resize"] = f"{size_label(source_size)}→{size_label(target[:2])}"
        self.tees["video"] = make(Gst, "tee", allow_not_linked=True)
        link_chain(self.pipeline, app, *chain, self.tees["video"])
        sources = {"video": (video["endpoint_id"], app)}
        if audio:
            self.audio = AudioPairs(audio)
            self.select_audio_pair(self.audio_preference if self.audio_preference in self.audio.options else next(iter(self.audio.options)))
            self.metrics.update(webrtc_audio_pairs=",".join(map(str, self.audio.options)),
                                webrtc_audio_channels=self.audio.last_channel)
            sources["audio"] = (None, self.add_audio())
        return sources

    def video_settings(self):
        """Apply low-latency defaults and fix the WebRTC video profile and pixel format."""
        settings = {
            "video_mode": "1080p",
            "preset": "p1", "tune": "ultra-low-latency", "rate_control": "cbr",
            "gop_seconds": 0.5, "bitrate_kbps": 4000,
            **self.settings, "video_codec": "h264", "hardware_codec": "h264",
            "video_profile": "constrained-baseline", "pixel_format": "NV12",
        }
        settings["zerolatency"] = settings["tune"] in {"low-latency", "ultra-low-latency"}
        return settings

    def select_audio_pair(self, pair):
        """Repoint the PCM reader without changing encoder caps or viewer transports."""
        self.audio.select(pair)
        self.audio_revision += 1
        self.metrics.update(webrtc_audio_pair=pair, webrtc_audio_revision=self.audio_revision)
        if self.feed_ready is not None:
            self.feed_ready.set()

    def add_audio(self):
        """Encode the fixed mono or stereo PCM input as one 48 kHz Opus stream."""
        Gst = self.Gst
        channels, rate = self.audio.channels, self.audio.rate
        layout = f"channels={channels},layout=interleaved" + (",channel-mask=(bitmask)0x3" if channels == 2 else "")
        caps = Gst.Caps.from_string(f"audio/x-raw,format=F32LE,rate={rate},{layout}")
        app = self.make_source(caps, 8, "audio")
        chain = [app, make(Gst, "audioconvert")]
        if rate != 48_000:
            chain.append(make(Gst, "audioresample"))
        raw = Gst.Caps.from_string(f"audio/x-raw,format=S16LE,rate=48000,{layout}")
        chain.append(make(Gst, "capsfilter", caps=raw))
        encoder = make(Gst, "opusenc", bitrate=96000, complexity=3)
        set_enum(encoder, "audio-type", "restricted-lowdelay")
        set_enum(encoder, "frame-size", "10")
        self.tees["audio"] = make(Gst, "tee", allow_not_linked=True)
        link_chain(self.pipeline, *chain, encoder, self.tees["audio"])
        return app

    async def consume(self, contract):
        """Wait on SHM commits and GStreamer bus messages while the encoder is running."""
        sources = self.build_pipeline(contract)
        Gst = self.Gst
        wakeup = CaptureWakeup(Gst)
        self.feed_ready = wakeup.ready
        async with AsyncExitStack() as cleanup:
            audio_watch = cleanup.enter_context(ExitStack())
            self.watch_input(cleanup, (sources["video"][0],), wakeup)
            bus_watch = None
            if os.name == "nt":
                from .windows_bus import BusWakeup

                try:
                    bus_watch = BusWakeup(self.pipeline.get_bus(), wakeup.ready)
                except OSError as error:
                    raise WorkerDiagnostic("pipeline_error", "Cannot watch the Windows WebRTC GStreamer bus.") from error
                cleanup.push_async_callback(bus_watch.close)
            else:
                wakeup.watch_bus(self.pipeline)
                cleanup.callback(wakeup.unwatch_bus, self.pipeline)
            play(Gst, self.pipeline)
            await self.context.set_state("waiting_signal")
            await self.feed(sources, wakeup, audio_watch, bus_watch)

    def watch_input(self, cleanup, endpoints, wakeup):
        """Subscribe only to commits from the SHM rings this feeder currently reads."""
        try:
            commits = ShmWakeup((self.reader.rings[endpoint] for endpoint in endpoints), wakeup.ready.set)
        except OSError as error:
            raise WorkerDiagnostic("transport_error", "Cannot watch WebRTC input for SHM commits.") from error
        cleanup.callback(commits.close)

    async def feed(self, sources, wakeup, audio_watch, bus_watch):
        """Submit live frames with a shared A/V origin and skip stale SHM history."""
        Gst = self.Gst
        loop = asyncio.get_running_loop()
        last_progress = dict.fromkeys(sources, loop.time())
        pending, last_pts = {}, {}
        origin = anchor = None
        ready = False
        watched_pair = None
        while True:
            if self.audio is not None and self.audio_revision != watched_pair:
                audio_watch.close()
                self.watch_input(audio_watch, self.audio.endpoints, wakeup)
                watched_pair = self.audio_revision
                pending.pop("audio", None)
            check_bus(Gst, self.pipeline, handle_error=self.handle_peer_error)
            if bus_watch is not None:
                bus_watch.rearm()
            clock, base = self.pipeline.get_clock(), self.pipeline.get_base_time()
            now = max(0, clock.get_time() - base) if clock is not None and base not in (0, Gst.CLOCK_TIME_NONE) else None
            refill = False
            for kind, (endpoint, app) in sources.items():
                if kind in pending:
                    continue
                crowded = app.get_property("current-level-buffers") >= app.get_property("max-buffers")
                if kind == "video":
                    frame = self.reader.read(endpoint, newest=kind not in last_pts or crowded, wrap_video=self.wrap_video)
                else:
                    frame = self.audio.read(self.reader, newest=crowded)
                if frame is not None:
                    pending[kind] = frame
                    last_progress[kind] = loop.time()
            frame = None
            if origin is None and now is not None and len(pending) == len(sources):
                first = min(pending, key=lambda kind: pending[kind].pts)
                earliest = pending[first].pts
                if max(frame.pts for frame in pending.values()) - earliest > MAX_START_SKEW:
                    del pending[first]
                    self.metrics["startup_drops"] += 1
                    refill = True
                else:
                    origin, anchor = earliest, now
            if origin is not None and now is not None:
                for kind, frame in pending.items():
                    if frame.pts < origin or frame.pts <= last_pts.get(kind, -1):
                        self.metrics["timestamp_drops"] += 1
                        continue
                    if anchor + frame.pts - origin < now - MAX_START_SKEW:
                        self.metrics["late_drops"] += 1
                        continue
                    if kind in last_pts:
                        self.metrics["shm_skipped"] += frame.skipped
                    self.push(kind, sources[kind][1], frame, origin, anchor)
                    last_pts[kind] = frame.pts
                refill = refill or bool(pending)
                pending.clear()
                frame = None
            deadline = (last_progress["video"] if ready else min(last_progress.values())) + SIGNAL_TIMEOUT
            if loop.time() >= deadline:
                if ready:
                    self.close_peers()
                    await self.context.set_state("waiting_signal")
                    ready = False
                origin = anchor = None
                pending.clear()
                last_pts.clear()
                if self.audio is not None:
                    self.audio.reset()
                last_progress = dict.fromkeys(sources, loop.time())
                deadline = loop.time() + SIGNAL_TIMEOUT
            elif (not ready and len(last_pts) == len(sources)
                  and all(tee.get_static_pad("sink").get_current_caps() is not None for tee in self.tees.values())):
                await self.context.set_state("running")
                ready = True
            if refill:
                wakeup.ready.set()
            await wakeup.wait(deadline)

    def push(self, kind, app, frame, origin, anchor):
        """Translate one buffer to pipeline time and preserve the input field flags."""
        Gst = self.Gst
        native = sum(bit for bit, shared in self.flags if frame.flags & shared) if kind == "video" else 0
        if frame.skipped:
            frame = replace(frame, flags=frame.flags | DISCONT)
        buffer = to_gst_buffer(Gst, frame, base=origin, video_flags=native)
        buffer.pts += anchor
        if buffer.dts != Gst.CLOCK_TIME_NONE:
            buffer.dts += anchor
        if app.emit("push-buffer", buffer) != Gst.FlowReturn.OK:
            check_bus(Gst, self.pipeline, handle_error=self.handle_peer_error)
            raise WorkerDiagnostic("pipeline_error", "WebRTC encoder rejected a SHM buffer.")
        self.metrics[f"{kind}_buffers"] += 1

    async def handle_signalling(self, reader, writer):
        """Accept one authenticated request from the local application service."""
        task = asyncio.current_task()
        if len(self.handlers) >= 16:
            writer.close()
            return
        self.handlers.add(task)
        try:
            if os.name == "nt":
                from converter.runtime.windows_ipc import authenticate_control

                await authenticate_control(reader, writer, self.signalling_key)
            elif peer_credentials(writer.get_extra_info("socket"))[1] != os.getuid():
                return
            try:
                result = await self.signal(await read_frame(reader))
            except WorkerDiagnostic as error:
                self.context.logger.event("webrtc.signalling_rejected")
                status = 400 if error.code == "invalid_config" else 502
                result = {"status": status, "detail": "Не вдалося узгодити параметри WebRTC."}
            except (TimeoutError, ConnectionError):
                result = {"status": 503, "detail": "З’єднання WebRTC не встановилося вчасно."}
            await write_frame(writer, result)
        except (OSError, EOFError, ConfigError, TimeoutError):
            pass
        finally:
            writer.close()
            self.handlers.discard(task)

    async def signal(self, request):
        """Open, answer, renew or close a connection owned by this player's key."""
        if self.pipeline is None or self.context.status_snapshot()["state"] != "running":
            return {"status": 409, "detail": "Нода WebRTC очікує сигнал."}
        operation, owner = request.get("operation"), request.get("owner")
        if operation == "audio-pair":
            pair = request.get("pair")
            if self.audio is None or type(pair) is not int or pair not in self.audio.options:
                return {"status": 409, "detail": "Ця пара аудіодоріжок недоступна."}
            self.audio_preference = pair
            if pair != self.audio.pair:
                self.select_audio_pair(pair)
            return {"status": 200, "pair": pair, "revision": self.audio_revision, "instance_id": self.context.instance_id}
        if operation == "offer":
            return await self.open_peer(owner)
        peer_id = request.get("peer_id")
        peer = self.peers.get(peer_id) if isinstance(peer_id, str) else None
        if peer is None or peer.owner != owner:
            return {"status": 404, "detail": "Сесію WebRTC завершено."}
        if operation == "answer":
            try:
                await peer.answer(request["sdp"])
            except (WorkerDiagnostic, TimeoutError, ConnectionError):
                self.remove_peer(peer_id)
                raise
        elif operation == "close":
            self.remove_peer(peer_id)
            return {"status": 200}
        elif operation != "keepalive":
            return {"status": 400}
        if peer.closed:
            return {"status": 404, "detail": "Сесію WebRTC завершено."}
        self.renew_peer(peer_id, peer)
        return {"status": 200}

    async def open_peer(self, owner):
        """Attach a viewer to the existing encoders and let ICE allocate its UDP sockets."""
        peer_id = uuid4().hex

        def on_failure():
            """Remove only the peer whose ICE or DTLS connection failed."""
            self.remove_peer(peer_id)

        peer = self.peers[peer_id] = Peer(self.Gst, self.GstSdp, self.GstWebRTC, self.pipeline, owner, on_failure)
        try:
            peer.attach(self.tees)
            offer = await peer.offer()
            self.renew_peer(peer_id, peer)
        except BaseException:
            self.remove_peer(peer_id)
            raise
        return {"status": 200, "peer_id": peer_id, "sdp": offer, "name": self.name}

    def renew_peer(self, peer_id, peer):
        """Expire abandoned viewer connections without polling media."""
        if peer.expiry is not None:
            peer.expiry.cancel()
        peer.expiry = asyncio.get_running_loop().call_later(VIEWER_LEASE, self.remove_peer, peer_id)

    def remove_peer(self, peer_id):
        """Detach a single peer if the current generation still owns it."""
        peer = self.peers.pop(peer_id, None)
        if peer is not None:
            peer.close()

    def close_peers(self):
        """Release all viewer transports when their shared media generation ends."""
        for peer_id in tuple(self.peers):
            self.remove_peer(peer_id)

    def handle_peer_error(self, source):
        """Isolate errors posted by viewer bins from the shared encoder pipeline."""
        if source is None:
            return False
        for peer_id, peer in self.peers.items():
            if source == peer.bin or source.has_as_ancestor(peer.bin):
                self.context.logger.event("webrtc.peer_failed")
                self.remove_peer(peer_id)
                return True
        return source != self.pipeline and not source.has_as_ancestor(self.pipeline)

    async def get_status(self):
        """Expose session counters and propagate shared media failures to supervision."""
        if getattr(self, "task", None) is not None and self.task.done():
            self.task.result()
        status = await super().get_status()
        status["metrics"] = {**getattr(self, "metrics", {}), "webrtc_viewers": len(getattr(self, "peers", {}))}
        return status

    async def close_media(self):
        """Stop this generation's feeder, viewers, encoders and SHM reader."""
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        self.close_peers()
        self.metrics.pop("video_resize", None)
        self.audio = self.feed_ready = None
        for key in ("webrtc_audio_pair", "webrtc_audio_pairs", "webrtc_audio_channels", "webrtc_audio_revision"):
            self.metrics.pop(key, None)
        if self.pipeline is not None:
            self.pipeline.set_state(self.Gst.State.NULL)
            self.pipeline = None
        self.tees.clear()
        if self.reader is not None:
            self.reader.close()
            self.reader = None

    async def stop(self):
        """Stop accepting requests and terminate any in-flight negotiation before media cleanup."""
        if getattr(self, "server", None) is not None:
            self.server.close()
            handlers = tuple(self.handlers)
            for handler in handlers:
                handler.cancel()
            await asyncio.gather(*handlers, return_exceptions=True)
            await self.server.wait_closed()
            with suppress(FileNotFoundError):
                self.context.socket_path(SIGNALLING_ENDPOINT).unlink()
        await self.close_media()
