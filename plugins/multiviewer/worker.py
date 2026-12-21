"""Compose live SHM video on CUDA and serve one encoded mosaic over WebRTC."""

import asyncio
from contextlib import suppress
from dataclasses import replace
import os
from uuid import uuid4

from converter.node_sdk import ConfigError, DISCONT, GenerationRetired, NodeWorker, WorkerDiagnostic
from converter.node_sdk.capture_wakeup import CaptureWakeup
from converter.node_sdk.gst_pipeline import check_bus, link_chain, play
from converter.node_sdk.gst_shm import gst, to_gst_buffer, video_flag_map, video_slot_wrapper
from converter.node_sdk.shm_wakeup import ShmWakeup
from converter.runtime.protocol import peer_credentials, read_frame, write_frame

from .peer import Peer
from .video import SIZES, build_canvas, input_chain, link_tile, tile_bounds


SIGNALLING = "webrtc-signalling"
SIGNAL_TIMEOUT = 0.75
VIEWER_LEASE = 30
MAX_VIEWERS = 16


class Worker(NodeWorker):
    """Own the mosaic, input subscriptions and independent browser transports."""

    async def start(self):
        """Start the fixed canvas and open the declared private signalling socket."""
        self.server = self.pipeline = self.monitor_task = None
        self.tasks, self.tiles, self.peers, self.handlers = {}, {}, {}, set()
        self.metrics = dict.fromkeys(("video_buffers", "shm_skipped", "timestamp_drops", "input_errors"), 0)
        self.Gst = gst()
        import gi

        try:
            gi.require_version("GstSdp", "1.0")
            gi.require_version("GstWebRTC", "1.0")
            from gi.repository import GstSdp, GstWebRTC
        except (ImportError, ValueError) as error:
            raise WorkerDiagnostic("dependency_unavailable", "GstSdp and GstWebRTC bindings are required.") from error
        self.GstSdp, self.GstWebRTC = GstSdp, GstWebRTC
        self.flags, self.wrap_video = video_flag_map(), video_slot_wrapper()
        config = self.context.config
        self.name = config["name"]
        settings = config["settings"]
        self.width, self.height = SIZES[settings.get("video_size", "1080p")]
        self.fps = settings.get("fps", 50)
        self.inputs = {port["id"]: int(port["id"].rsplit("-", 1)[1]) - 1
                       for port in self.context.ports if port["direction"] == "input"}
        self.pipeline = self.Gst.Pipeline.new("multiviewer")
        self.compositor, self.tee = build_canvas(self.Gst, self.pipeline, self.width, self.height,
                                                 self.fps, settings.get("bitrate_kbps", 4000))
        path = self.context.socket_path(SIGNALLING)
        try:
            self.server = await asyncio.start_unix_server(self.handle_signalling, path, backlog=16)
            path.chmod(0o600)
        except OSError as error:
            raise WorkerDiagnostic("transport_error", "Cannot open multiviewer signalling.") from error
        self.wakeup = CaptureWakeup(self.Gst)
        self.encoded = False
        self.tee.get_static_pad("sink").add_probe(self.Gst.PadProbeType.BUFFER, self.first_picture)
        await self.context.set_state("waiting_signal")
        self.monitor_task = asyncio.create_task(self.monitor())

    def first_picture(self, _pad, _info):
        """Notify asyncio once the encoder has delivered the first H.264 picture."""
        self.encoded = True
        self.wakeup.notify()
        return self.Gst.PadProbeReturn.REMOVE

    async def monitor(self):
        """Propagate shared pipeline errors and publish readiness after the first picture."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 8
        self.wakeup.watch_bus(self.pipeline)
        try:
            play(self.Gst, self.pipeline)
            while True:
                check_bus(self.Gst, self.pipeline, handle_error=self.isolate_error)
                if self.encoded and deadline is not None:
                    await self.context.set_state("running")
                    deadline = None
                if deadline is not None and loop.time() >= deadline:
                    raise WorkerDiagnostic("timeout", "The CUDA canvas did not produce an H.264 picture.")
                await self.wakeup.wait(deadline)
        finally:
            self.wakeup.unwatch_bus(self.pipeline)

    async def on_contract(self, local_port_id, contract):
        """Replace only the affected tile when its connection or generation changes."""
        if local_port_id not in self.inputs:
            return
        previous = self.tasks.pop(local_port_id, None)
        if previous is not None:
            previous.cancel()
            await asyncio.gather(previous, return_exceptions=True)
        if contract is not None:
            if contract["video"] is None:
                self.report_input_error(local_port_id, "Вхідний контракт не містить відео.")
            else:
                self.tasks[local_port_id] = asyncio.create_task(self.feed_tile(local_port_id, contract))

    async def feed_tile(self, port, contract):
        """Follow one video ring and leave its cell black on loss or incompatible caps."""
        endpoint = contract["video"]["endpoint_id"]
        reader = watch = None
        ready = asyncio.Event()
        try:
            reader = self.context.open_shm(contract, endpoints={endpoint})
            watch = ShmWakeup((reader.rings[endpoint],), ready.set)
            await self.read_video(port, contract["video"], reader, ready)
        except GenerationRetired:
            pass
        except (ConfigError, OSError):
            self.report_input_error(port, "Не вдалося прочитати відео або узгодити його формат.")
        finally:
            if watch is not None:
                watch.close()
            self.remove_tile(port)
            if reader is not None:
                reader.close()

    async def read_video(self, port, video, reader, ready):
        """Rebase an independent input clock and use commit events plus a signal-loss timer."""
        loop = asyncio.get_running_loop()
        endpoint = video["endpoint_id"]
        origin = anchor = last_pts = output_pts = None
        last_sample = loop.time()
        while True:
            ready.clear()
            for _ in range(4):
                tile = self.tiles.get(port)
                newest = tile is None or tile[1].get_property("current-level-buffers") >= 2
                frame = reader.read(endpoint, newest=newest, wrap_video=self.wrap_video)
                if frame is None:
                    break
                last_sample = loop.time()
                if tile is None:
                    tile = self.add_tile(port, video)
                clock = self.pipeline.get_clock()
                base = self.pipeline.get_base_time()
                if clock is None or base in (0, self.Gst.CLOCK_TIME_NONE):
                    continue
                now = max(0, clock.get_time() - base)
                self.metrics["shm_skipped"] += frame.skipped if last_pts is not None else 0
                if last_pts == frame.pts:
                    self.metrics["timestamp_drops"] += 1
                    continue
                discontinuity = bool(frame.skipped or frame.flags & DISCONT)
                if (origin is None or frame.pts < last_pts
                        or abs(anchor + frame.pts - origin - now) > 120 * self.Gst.MSECOND):
                    origin = frame.pts
                    anchor = now if output_pts is None else max(now, output_pts + 1)
                    discontinuity = True
                self.push_video(tile[1], frame, origin, anchor, discontinuity)
                last_pts = frame.pts
                output_pts = anchor + frame.pts - origin
            else:
                # Yield to other tiles even if this ring stays full.
                await asyncio.sleep(0)
                continue
            if port in self.tiles:
                try:
                    async with asyncio.timeout_at(last_sample + SIGNAL_TIMEOUT):
                        await ready.wait()
                except TimeoutError:
                    self.remove_tile(port)
                    origin = anchor = last_pts = output_pts = None
            else:
                await ready.wait()

    def add_tile(self, port, video):
        """Attach a bounded appsrc bin without restarting the compositor or its viewers."""
        Gst = self.Gst
        app, chain = input_chain(Gst, video, self.compositor)
        branch = Gst.Bin.new(None)
        link_chain(branch, *chain)
        source = Gst.GhostPad.new("src", chain[-1].get_static_pad("src"))
        if not branch.add_pad(source):
            raise WorkerDiagnostic("pipeline_error", "Cannot add the multiviewer input branch.")
        self.pipeline.add(branch)
        bounds = tile_bounds(self.inputs[port], len(self.inputs), self.width, self.height)
        try:
            pad = link_tile(Gst, self.compositor, source, bounds)
        except BaseException:
            self.pipeline.remove(branch)
            raise
        tile = self.tiles[port] = (branch, app, source, pad)
        if not branch.sync_state_with_parent():
            raise WorkerDiagnostic("pipeline_error", "Cannot start the multiviewer input branch.")
        return tile

    def remove_tile(self, port):
        """Release the compositor pad before stopping its producer thread."""
        tile = self.tiles.pop(port, None)
        if tile is not None:
            branch, _, source, pad = tile
            source.unlink(pad)
            self.compositor.release_request_pad(pad)
            branch.set_state(self.Gst.State.NULL)
            self.pipeline.remove(branch)

    def push_video(self, app, frame, origin, anchor, discontinuity):
        """Wrap a retained SHM slot, preserve field flags and submit its rebased timestamp."""
        Gst = self.Gst
        native = sum(bit for bit, shared in self.flags if frame.flags & shared)
        if discontinuity and not frame.flags & DISCONT:
            frame = replace(frame, flags=frame.flags | DISCONT)
        buffer = to_gst_buffer(Gst, frame, base=origin, video_flags=native)
        buffer.pts += anchor
        if buffer.dts != Gst.CLOCK_TIME_NONE:
            buffer.dts += anchor
        if app.emit("push-buffer", buffer) != Gst.FlowReturn.OK:
            raise WorkerDiagnostic("pipeline_error", "Multiviewer appsrc rejected the input picture.")
        self.metrics["video_buffers"] += 1

    def report_input_error(self, port, message):
        """Report a failed tile without stopping the remaining inputs."""
        self.metrics["input_errors"] += 1
        self.context.journal_event("multiviewer.input_failed", f"Джерело {self.inputs[port] + 1}", message)

    def isolate_error(self, source):
        """Keep individual RTP and input branch failures out of the shared encoder."""
        if source is None:
            return False
        for peer_id, peer in self.peers.items():
            if source == peer.bin or source.has_as_ancestor(peer.bin):
                self.remove_peer(peer_id)
                return True
        for port, (branch, _, _, _) in self.tiles.items():
            if source == branch or source.has_as_ancestor(branch):
                self.report_input_error(port, "GStreamer зупинив обробку цього входу.")
                task = self.tasks.get(port)
                if task is not None:
                    task.cancel()
                self.remove_tile(port)
                return True
        return source != self.pipeline and not source.has_as_ancestor(self.pipeline)

    async def get_status(self):
        """Return session metrics and surface failures from the shared media task."""
        for task in (self.monitor_task, *self.tasks.values()):
            if task is not None and task.done() and not task.cancelled():
                task.result()
        status = await super().get_status()
        status["metrics"] = {**self.metrics, "live_tiles": len(self.tiles), "webrtc_viewers": len(self.peers)}
        return status

    async def handle_signalling(self, reader, writer):
        """Process one bounded request from the application service UID."""
        if len(self.handlers) >= 16:
            writer.close()
            return
        handler = asyncio.current_task()
        self.handlers.add(handler)
        try:
            if peer_credentials(writer.get_extra_info("socket"))[1] != os.getuid():
                return
            try:
                result = await self.signal(await read_frame(reader))
            except WorkerDiagnostic as error:
                result = {"status": 400 if error.code == "invalid_config" else 502,
                          "detail": "Не вдалося узгодити відео WebRTC."}
            except (TimeoutError, ConnectionError):
                result = {"status": 503, "detail": "З’єднання WebRTC не встановилося вчасно."}
            await write_frame(writer, result)
        except (OSError, EOFError, ConfigError, TimeoutError):
            pass
        finally:
            self.handlers.discard(handler)
            writer.close()

    async def signal(self, request):
        """Attach a new viewer or authorize one operation on an existing viewer branch."""
        if self.context.status_snapshot()["state"] != "running":
            return {"status": 409, "detail": "Мультив’ювер запускається."}
        operation, owner = request.get("operation"), request.get("owner")
        if operation == "offer":
            if len(self.peers) >= MAX_VIEWERS:
                return {"status": 503, "detail": "Досягнуто ліміту глядачів мультив’ювера."}
            return await self.open_peer(owner)
        peer_id = request.get("peer_id")
        peer = self.peers.get(peer_id) if isinstance(peer_id, str) else None
        if peer is None or peer.owner != owner:
            return {"status": 404, "detail": "Сесію WebRTC завершено."}
        if operation == "close":
            self.remove_peer(peer_id)
            return {"status": 200}
        if operation == "answer":
            try:
                await peer.answer(request["sdp"])
            except (WorkerDiagnostic, TimeoutError, ConnectionError):
                self.remove_peer(peer_id)
                raise
        elif operation != "keepalive":
            return {"status": 400}
        if peer.closed:
            return {"status": 404, "detail": "Сесію WebRTC завершено."}
        self.renew_peer(peer_id, peer)
        return {"status": 200}

    async def open_peer(self, owner):
        """Reuse the encoded H.264 stream and allocate a private ICE transport for this viewer."""
        peer_id = uuid4().hex

        def failed():
            """Retire this viewer after its ICE or DTLS connection fails."""
            self.remove_peer(peer_id)

        peer = self.peers[peer_id] = Peer(self.Gst, self.GstSdp, self.GstWebRTC, self.pipeline, owner, failed)
        try:
            peer.attach(self.tee)
            offer = await peer.offer()
            self.renew_peer(peer_id, peer)
        except BaseException:
            self.remove_peer(peer_id)
            raise
        return {"status": 200, "peer_id": peer_id, "sdp": offer, "name": self.name}

    def renew_peer(self, peer_id, peer):
        """Expire abandoned browser sessions with a single timer per viewer."""
        if peer.expiry is not None:
            peer.expiry.cancel()
        peer.expiry = asyncio.get_running_loop().call_later(VIEWER_LEASE, self.remove_peer, peer_id)

    def remove_peer(self, peer_id):
        """Detach just this viewer from the encoder's distribution tee."""
        peer = self.peers.pop(peer_id, None)
        if peer is not None:
            peer.close()

    async def stop(self):
        """Close viewer sockets, cancel input readers and release this worker's GPU pipeline."""
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            with suppress(FileNotFoundError):
                self.context.socket_path(SIGNALLING).unlink()
        tasks = (*self.handlers, *self.tasks.values(), self.monitor_task)
        pending = [task for task in tasks if task is not None]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for peer_id in tuple(self.peers):
            self.remove_peer(peer_id)
        if self.pipeline is not None:
            self.pipeline.set_state(self.Gst.State.NULL)
            self.pipeline = None
