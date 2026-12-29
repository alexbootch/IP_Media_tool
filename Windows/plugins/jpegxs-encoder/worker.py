"""Encode raw A/V into a packet-aligned MPEG-TS SHM generation."""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
from fractions import Fraction
import os
from time import monotonic_ns

from converter.node_sdk import DISCONT, NodeWorker, WorkerDiagnostic
from converter.node_sdk.capture_wakeup import CaptureWakeup
from converter.node_sdk.gst_pipeline import check_bus, link_chain, make, play
from converter.node_sdk.gst_shm import BorrowedVideo, gst, to_gst_buffer, video_flag_map, video_slot_wrapper
from .mpegts_audio import add_audio, queue, select_pcm
from .mpegts_mux import mux_bitrate
from .mpegts_video import JPEGXS_DEFAULT_BPP, build_video, output_dimensions, validate_jpegxs
from .nvenc_settings import device_factory
from converter.node_sdk.shm import INTERLACED, TOP_FIELD_FIRST, MediaFrame
from converter.node_sdk.shm_wakeup import ShmWakeup

PUSH_AHEAD_NS = 100_000_000
MAX_LATE_NS = 300_000_000
MEDIA_TIMEOUT = 5
TS_PACKET_SIZE = 188
TS_ENDPOINT = "ts"


class Worker(NodeWorker):
    """Schedule raw SHM streams, encode A/V and publish MPEG-TS."""

    video_codec = "jpegxs"
    hardware_codec = None
    wrap_video_slot = None

    def read_video(self, endpoint, *, newest=False):
        """Borrow video when enabled, keeping the copied path for other consumers."""
        if self.wrap_video_slot is not None:
            return self.reader.read(endpoint, newest=newest, wrap_video=self.wrap_video_slot)
        return self.reader.read(endpoint, newest=newest)

    def make_source(self, caps, maximum):
        """Provide live TIME buffers while keeping the software encoder's backlog bounded."""
        Gst = self.Gst
        return make(Gst, "appsrc", caps=caps, is_live=True, format=Gst.Format.TIME,
                    do_timestamp=False, block=False, max_bytes=0, max_buffers=maximum)

    def link_mux_branch(self, mux, pid, chain):
        """Reserve a stable PID and connect one encoded or packed elementary stream."""
        link_chain(self.pipeline, *chain)
        pad = mux.request_pad_simple(f"sink_{pid}")
        if pad is None or chain[-1].get_static_pad("src").link(pad) != self.Gst.PadLinkReturn.OK:
            raise WorkerDiagnostic("unsupported_format", f"Cannot attach MPEG-TS PID {pid} to the muxer.")

    async def resolve_field_order(self, video, *, wakeup, account_history=True):
        """Use the first interlaced SHM buffer's field flags if caps omit the order."""
        if video["interlace_mode"] != "interleaved" or video["field_order"] is not None:
            return video, None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + MEDIA_TIMEOUT
        # This startup frame can be retained while the pipeline and all audio tracks initialize.
        while (frame := self.reader.read(video["endpoint_id"], newest=True)) is None:
            if loop.time() >= deadline:
                raise WorkerDiagnostic("timeout", "The encoder did not receive the first video frame from SHM.")
            await wakeup.wait(deadline)
        if frame.flags & INTERLACED:
            order = "top-field-first" if frame.flags & TOP_FIELD_FIRST else "bottom-field-first"
            caps = self.Gst.Caps.from_string(video["caps"])
            caps.set_value("field-order", order)
            video = {**video, "caps": caps.to_string(), "field_order": order}
        if account_history:
            self.metrics["shm_skipped"] += frame.skipped
        return video, frame

    async def feed(self, video_endpoint, video_app, audio, first_frame, *, wakeup, bus_watch=None):
        """Pace independent SHM streams using one timestamp offset for picture and sound."""
        Gst = self.Gst
        loop = asyncio.get_running_loop()
        submitted = dict.fromkeys((video_endpoint, *audio), loop.time())
        sources = {endpoint: ([(video_app,)] if endpoint == video_endpoint else audio[endpoint])
                   for endpoint in submitted}
        pending = {} if first_frame is None else {video_endpoint: first_frame}
        first_read = set(pending)
        last_pts = {}
        discontinuous = set(sources)
        waiting_for_queue = set()
        origin = anchor = None
        while True:
            check_bus(Gst, self.pipeline)
            if bus_watch is not None:
                bus_watch.rearm()
            clock, base = self.pipeline.get_clock(), self.pipeline.get_base_time()
            now = max(0, clock.get_time() - base) if clock is not None and base not in (0, Gst.CLOCK_TIME_NONE) else None
            wall_time = loop.time()
            next_feed_at = float("inf")
            refill = False
            for endpoint in sources:
                if endpoint in pending:
                    continue
                newest = endpoint not in last_pts and origin is None
                if endpoint == video_endpoint:
                    frame = self.read_video(endpoint, newest=newest)
                else:
                    frame = self.reader.read(endpoint, newest=newest)
                if frame is not None:
                    pending[endpoint] = frame
                    submitted[endpoint] = loop.time()
                    if endpoint in first_read:
                        self.metrics["shm_skipped"] += frame.skipped
                    first_read.add(endpoint)
                    if frame.skipped:
                        discontinuous.add(endpoint)
            if origin is None and now is not None and len(pending) == len(sources):
                earliest = min(pending, key=lambda endpoint: pending[endpoint].pts)
                first_pts = pending[earliest].pts
                if max(frame.pts for frame in pending.values()) - first_pts > MAX_LATE_NS:
                    del pending[earliest]
                    self.metrics["startup_drops"] += 1
                    refill = True
                else:
                    origin, anchor = first_pts, now + PUSH_AHEAD_NS
            if origin is not None and now is not None:
                for endpoint, frame in list(pending.items()):
                    scheduled = anchor + frame.pts - origin
                    if scheduled > now + PUSH_AHEAD_NS:
                        next_feed_at = min(next_feed_at, wall_time + (scheduled - now - PUSH_AHEAD_NS) / Gst.SECOND)
                        continue
                    is_video = endpoint == video_endpoint
                    if frame.pts < origin or frame.pts <= last_pts.get(endpoint, -1):
                        del pending[endpoint]
                        refill = True
                        waiting_for_queue.discard(endpoint)
                        self.metrics["timestamp_drops"] += 1
                        discontinuous.add(endpoint)
                        continue
                    late = scheduled < now - MAX_LATE_NS
                    full = not late and any(app.get_property("current-level-buffers") >= app.get_property("max-buffers")
                                            for app, *_ in sources[endpoint])
                    if full and scheduled > now:
                        # Retry within the existing push-ahead interval without delaying playout.
                        waiting_for_queue.add(endpoint)
                        next_feed_at = min(next_feed_at, wall_time + (scheduled - now) / Gst.SECOND)
                        continue
                    del pending[endpoint]
                    refill = True
                    if late or full:
                        if full or endpoint in waiting_for_queue:
                            self.metrics["encoder_backpressure_drops"] += 1
                            counter = "encoder_video_backpressure_drops" if is_video else "encoder_audio_backpressure_drops"
                            self.metrics[counter] += 1
                        else:
                            self.metrics["late_drops"] += 1
                        waiting_for_queue.discard(endpoint)
                        discontinuous.add(endpoint)
                        continue
                    waiting_for_queue.discard(endpoint)
                    if endpoint in discontinuous:
                        frame = replace(frame, flags=frame.flags | DISCONT)
                    self.push(sources[endpoint], frame, origin, anchor, video=is_video)
                    last_pts[endpoint] = frame.pts
                    discontinuous.discard(endpoint)
            input_deadline = min(submitted.values()) + MEDIA_TIMEOUT
            if loop.time() >= input_deadline:
                raise WorkerDiagnostic("timeout", "Timed input media from SHM stopped.")
            frame = None
            mux_backlog = await self.drain_mux()
            if refill or mux_backlog:
                wakeup.ready.set()
            await wakeup.wait(min(next_feed_at, input_deadline, self.last_output + MEDIA_TIMEOUT))

    def push(self, destinations, frame, origin, anchor, *, video):
        """Copy each selected pair while preserving the original A/V timestamp relationship."""
        Gst = self.Gst
        native = sum(bit for bit, shared in self.flags if frame.flags & shared) if video else 0
        for app, *mapping in destinations:
            data = select_pcm(frame.data, *mapping) if mapping else frame.data
            sample = frame if data is frame.data else replace(frame, data=data)
            buffer = to_gst_buffer(Gst, sample, base=origin, video_flags=native)
            buffer.pts += anchor
            if buffer.dts != Gst.CLOCK_TIME_NONE:
                buffer.dts += anchor
            result = app.emit("push-buffer", buffer)
            if result != Gst.FlowReturn.OK:
                check_bus(Gst, self.pipeline)
                raise WorkerDiagnostic("pipeline_error", f"Encoder appsrc push-buffer returned {result.value_nick}.")
            self.metrics["video_buffers" if video else "audio_buffers"] += 1
            if video and "shm_borrowed_video" in self.metrics and isinstance(sample.data, BorrowedVideo):
                self.metrics["shm_borrowed_video"] += 1

    def codec_settings(self, config):
        """Apply the module's immutable codec to the stored tuning settings."""
        return {**config["settings"], "video_codec": self.video_codec, "hardware_codec": self.hardware_codec}

    async def validate_config(self, config):
        """Validate codec tuning and enabled audio pairs against the mux budget."""
        settings = self.codec_settings(config)
        try:
            if self.video_codec == "jpegxs":
                validate_jpegxs(settings)
            mux_bitrate(settings)
        except WorkerDiagnostic as error:
            return [{"code": error.code, "path": "settings", "message": str(error), "severity": "error"}]
        return []

    async def start(self):
        """Initialize the encoder and wait for the raw input contract."""
        self.task = self.pipeline = self.reader = self.generation = None
        self.settings = self.codec_settings(self.context.config)
        self.Gst = gst()
        self.nvenc_factory = (device_factory(self.Gst, self.hardware_codec, self.settings["gpu_id"])
                              if self.hardware_codec else None)
        self.wrap_video_slot = video_slot_wrapper() if self.hardware_codec else None
        self.flags = video_flag_map()
        self.metrics = dict.fromkeys(("video_buffers", "audio_buffers", "shm_skipped", "startup_drops",
                                      "late_drops", "timestamp_drops", "encoder_backpressure_drops",
                                      "encoder_video_backpressure_drops", "encoder_audio_backpressure_drops",
                                      "ts_bytes", "shm_drops"), 0)
        self.metrics["video_codec"] = {"jpegxs": "JPEG XS", "h264": "H.264", "hevc": "H.265 / HEVC"}[self.video_codec]
        if self.nvenc_factory:
            self.metrics["video_codec"] += f" · NVENC ({self.nvenc_factory})"
            self.metrics["shm_borrowed_video"] = 0
        await self.context.set_state("waiting_source")

    async def on_contract(self, local_port_id, contract):
        """Replace the muxer and its TS generation whenever the producer changes."""
        await self.close_media()
        await self.context.set_state("waiting_source")
        if contract is not None:
            self.reader = self.context.open_shm(contract)
            self.task = asyncio.create_task(self.consume(contract))

    def mux_alignment(self, video, mux_kbps):
        """Group TS packets into roughly four milliseconds of SHM traffic per slot."""
        if self.video_codec == "jpegxs" and not mux_kbps:
            width, height, n, d = output_dimensions(video, self.settings["video_mode"])
            bpp = self.settings.get("jpegxs", {}).get("bits_per_pixel", JPEGXS_DEFAULT_BPP)
            mux_kbps = round(width * height * Fraction(n, d) * bpp / 1000)
        groups = (mux_kbps or self.settings.get("bitrate_kbps", 6000)) // (2 * TS_PACKET_SIZE * 7)
        return 7 * min(128, max(1, groups))

    async def consume(self, contract):
        """Start a mux pipeline and publish the TS after its first completed block."""
        if contract["video"] is None or contract["video"]["framerate"] is None:
            raise WorkerDiagnostic("unsupported_format", "MPEG-TS encoding needs fixed-rate raw video.")
        Gst = self.Gst
        await self.context.set_state("waiting_signal")
        cleanup = AsyncExitStack()
        try:
            wakeup = CaptureWakeup(Gst)
            try:
                shm_wakeup = ShmWakeup(self.reader.rings.values(), wakeup.ready.set)
            except OSError as error:
                raise WorkerDiagnostic("transport_error", f"Cannot watch encoder input rings for commits: {error.strerror}.") from error
            cleanup.callback(shm_wakeup.close)
            jpegxs = self.video_codec == "jpegxs"
            video, first_frame = await self.resolve_field_order(contract["video"], account_history=not jpegxs, wakeup=wakeup)
            encoded = build_video(Gst, video, self.settings, nvenc_factory=self.nvenc_factory)
            target, minimum = mux_bitrate(self.settings, video)
            self.pipeline = Gst.Pipeline.new("mpegts-encoder")
            alignment = self.mux_alignment(video, target)
            self.slot_bytes = alignment * TS_PACKET_SIZE
            self.discontinuous_ts = False
            mux = make(Gst, "mpegtsmux", alignment=alignment, bitrate=target * 1000)
            self.metrics.update(mpegts_bitrate_kbps=target, mpegts_minimum_kbps=minimum)
            self.sink = make(Gst, "appsink", sync=False, **{"async": False},
                             max_buffers=32, wait_on_eos=False, enable_last_sample=False, emit_signals=True)
            link_chain(self.pipeline, mux, self.sink)
            app = self.make_source(Gst.Caps.from_string(video["caps"]), 4)
            self.link_mux_branch(mux, 256, [app, *encoded, queue(Gst)])
            tracks = add_audio(self, contract["audio"], mux)
            bus_watch = None
            if os.name == "nt":
                from .windows_bus import BusWakeup

                try:
                    bus_watch = BusWakeup(self.pipeline.get_bus(), wakeup.ready)
                except OSError as error:
                    raise WorkerDiagnostic("pipeline_error", "Cannot watch the Windows JPEG XS GStreamer bus.") from error
                cleanup.push_async_callback(bus_watch.close)
            else:
                wakeup.watch_bus(self.pipeline)
                cleanup.callback(wakeup.unwatch_bus, self.pipeline)
            cleanup.callback(self.sink.disconnect, self.sink.connect("new-sample", wakeup.on_sample))
            audio_sources = [branch[0] for branches in tracks.values() for branch in branches]
            for source in (app, *audio_sources):
                pad = source.get_static_pad("src")
                probe = pad.add_probe(Gst.PadProbeType.BUFFER, self.on_source_buffer, wakeup)
                cleanup.callback(pad.remove_probe, probe)
            if jpegxs:
                encoder = next(element for element in encoded if element.get_factory().get_name() == "svtjpegxsenc")
                encoder_sink = encoder.get_static_pad("sink")
                cleanup.callback(encoder_sink.disconnect, encoder_sink.connect("notify::caps", wakeup.notify))
            self.last_output = asyncio.get_running_loop().time()
            play(Gst, self.pipeline)
            if jpegxs:
                await self.wait_encoder_caps(encoder_sink, wakeup, bus_watch=bus_watch)
                # A field-order sample read before initialization is older than the live start.
                first_frame = None
                self.last_output = asyncio.get_running_loop().time()
            await self.feed(video["endpoint_id"], app, tracks, first_frame, wakeup=wakeup, bus_watch=bus_watch)
        finally:
            try:
                await cleanup.aclose()
            finally:
                await self.release_pipeline()

    def on_source_buffer(self, _pad, _info, wakeup):
        """Wake the feeder when a video or audio appsrc dequeues a buffer."""
        wakeup.notify()
        return self.Gst.PadProbeReturn.OK

    async def wait_encoder_caps(self, sink, wakeup, *, bus_watch=None):
        """Let SVT finish its synchronous CAPS initialization before submitting live frames."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + MEDIA_TIMEOUT
        while sink.get_current_caps() is None:
            check_bus(self.Gst, self.pipeline)
            if bus_watch is not None:
                bus_watch.rearm()
            if loop.time() >= deadline:
                raise WorkerDiagnostic("timeout", "JPEG XS encoder did not finish initializing its input format.")
            await wakeup.wait(deadline)

    async def drain_mux(self):
        """Publish complete TS blocks and report when the drain budget was exhausted."""
        for _ in range(32):
            sample = self.sink.emit("try-pull-sample", 0)
            if sample is None:
                break
            buf = sample.get_buffer()
            size = buf.get_size()
            flags = DISCONT if self.discontinuous_ts else 0
            if self.generation is None:
                self.generation = self.context.create_shm_generation(
                    "out", mpeg_ts={"endpoint_id": TS_ENDPOINT, "packet_size": TS_PACKET_SIZE},
                    buffers={TS_ENDPOINT: (64, self.slot_bytes)})
            # TS consumers recover their network clock from PCR, not this local capture marker.
            with buf.map(self.Gst.MapFlags.READ) as mapping:
                written = self.generation.write(TS_ENDPOINT, MediaFrame(mapping.data, monotonic_ns(), 1, flags=flags))
            if not written:
                self.metrics["shm_drops"] += 1
                self.discontinuous_ts = True
                continue
            self.discontinuous_ts = False
            self.metrics["ts_bytes"] += size
            self.last_output = asyncio.get_running_loop().time()
            if not self.generation.published:
                await self.generation.publish()
                await self.context.set_state("running")
        if asyncio.get_running_loop().time() >= self.last_output + MEDIA_TIMEOUT:
            raise WorkerDiagnostic("timeout", "The MPEG-TS muxer stopped producing packets.")
        return sample is not None

    async def release_pipeline(self):
        """Withdraw TS before releasing the encoder pipeline."""
        try:
            if self.generation is not None:
                generation, self.generation = self.generation, None
                await generation.close()
        finally:
            if self.pipeline is not None:
                self.pipeline.set_state(self.Gst.State.NULL)
                self.pipeline = None

    async def close_media(self):
        """Cancel encoding before releasing the acquired input SHM mappings."""
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if self.reader is not None:
            self.reader.close()
            self.reader = None

    async def get_status(self):
        """Expose encoder and mux counters, propagating fatal pipeline errors."""
        if self.task is not None and self.task.done():
            self.task.result()
        status = await super().get_status()
        status["metrics"] = dict(self.metrics)
        return status

    async def stop(self):
        """Release encoding and SHM resources owned by this instance."""
        await self.close_media()
