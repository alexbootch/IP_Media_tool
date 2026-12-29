"""Capture the negotiated SDI picture and embedded PCM from one DeckLink port."""

import asyncio
from dataclasses import replace
import os
from threading import Lock

from converter.node_sdk import DISCONT, NodeWorker, WorkerDiagnostic
from converter.node_sdk.gst_pipeline import check_bus, decklink_id, link_chain, make, play, set_enum
from converter.node_sdk.gst_shm import describe_caps, from_gst_buffer, gst, validate_caps, video_flag_map
from converter.node_sdk.shm import HEADER, MAX_BYTES, SLOT, PackedRows, ring_size

from .av_markers import Markers


VIDEO_FORMATS = {"UYVY", "v210", "ARGB", "BGRA", "r210"}
VIDEO_SINK_BUFFERS = 4
AUDIO_SINK_BUFFERS = 16
AUDIO_CAPTURE_SLOT_BYTES = 256 * 1024
AUDIO_RATE = 48_000
PCM_SAMPLE_BYTES = 4
SIGNAL_TIMEOUT = 0.75


class Worker(NodeWorker):
    """Publish a video ring and one mono PCM ring per embedded channel."""

    async def start(self):
        """Start both capture branches on the same live GStreamer pipeline."""
        self.task = self.generation = None
        self.capture_loop = asyncio.get_running_loop()
        self.capture_ready = asyncio.Event()
        self.sample_wake_lock = Lock()
        self.sample_wake_pending = False
        self.sample_handlers = []
        self.bus_fd = self.signal_timer = None
        self.windows_bus = self.bus_error = None
        self.bus_ready = False
        self.markers = None
        self.Gst = gst()
        self.flags = video_flag_map()
        from gi.repository import GstVideo

        self.GstVideo = GstVideo
        self.caps = {}
        self.video_layout = None
        self.audio_endpoints = ()
        self.frames = {}
        self.last_sample = {}
        self.last_timing = {}
        self.discontinuous = set()
        self.metrics = {"video_frames": 0, "audio_buffers": 0, "shm_drops": 0,
                        "capture_discontinuities": 0, "signal_losses": 0}
        self.pipeline = self.Gst.Pipeline.new("sdi-capture")
        persistent_id = decklink_id(self.context, "input")
        settings = self.context.config["settings"]
        self.measure_av = settings.get("measure_av", False)
        video = make(self.Gst, "decklinkvideosrc", persistent_id=persistent_id,
                     buffer_size=5, drop_no_signal_frames=False, output_stream_time=False)
        set_enum(video, "connection", "sdi")
        set_enum(video, "mode", "auto")
        set_enum(video, "video-format", "auto")
        audio = make(self.Gst, "decklinkaudiosrc", persistent_id=persistent_id)
        set_enum(audio, "connection", "embedded")
        set_enum(audio, "channels", str(settings["audio_channels"]))
        capture_caps = make(self.Gst, "capsfilter", caps=self.Gst.Caps.from_string(
            f"audio/x-raw,format=S32LE,rate={AUDIO_RATE},layout=interleaved"))
        float_caps = make(self.Gst, "capsfilter", caps=self.Gst.Caps.from_string(
            f"audio/x-raw,format=F32LE,rate={AUDIO_RATE},channels={settings['audio_channels']},layout=interleaved"))
        self.sinks = {
            "video": make(self.Gst, "appsink", emit_signals=True, sync=False, max_buffers=VIDEO_SINK_BUFFERS,
                          drop=True, wait_on_eos=False, enable_last_sample=False),
            "audio": make(self.Gst, "appsink", emit_signals=True, sync=False, max_buffers=AUDIO_SINK_BUFFERS,
                          drop=True, wait_on_eos=False, enable_last_sample=False),
        }
        link_chain(self.pipeline, video, self.sinks["video"])
        link_chain(self.pipeline, audio, capture_caps, make(self.Gst, "audioconvert"), float_caps, self.sinks["audio"])
        for sink in self.sinks.values():
            self.sample_handlers.append((sink, sink.connect("new-sample", self.on_sample)))
        bus = self.pipeline.get_bus()
        if os.name == "nt":
            from .windows_bus import BusWakeup

            self.windows_bus = BusWakeup(bus, self.capture_loop, self.on_windows_bus_ready)
        else:
            bus_fd = bus.get_pollfd().fd
            self.capture_loop.add_reader(bus_fd, self.on_bus_ready)
            self.bus_fd = bus_fd
        play(self.Gst, self.pipeline)
        await self.context.set_state("waiting_signal")
        self.task = asyncio.create_task(self.consume())

    def on_sample(self, _sink):
        """Coalesce streaming-thread notifications without pulling or copying frames here."""
        with self.sample_wake_lock:
            if not self.sample_wake_pending:
                self.sample_wake_pending = True
                self.capture_loop.call_soon_threadsafe(self.capture_ready.set)
        return self.Gst.FlowReturn.OK

    def on_bus_ready(self):
        """Request a single wakeup until consume clears the GStreamer bus."""
        self.capture_loop.remove_reader(self.bus_fd)
        self.bus_ready = True
        self.capture_ready.set()

    def on_windows_bus_ready(self, error):
        """Wake the capture loop for a queued bus message or a Win32 wait error."""
        self.bus_error = error
        self.bus_ready = True
        self.capture_ready.set()

    def on_signal_timeout(self):
        """Wake the consumer to recheck the deadline on the same A/V event loop."""
        self.signal_timer = None
        self.capture_ready.set()

    def cancel_signal_timer(self):
        """Cancel the watchdog owned by the current SHM generation."""
        if getattr(self, "signal_timer", None) is not None:
            self.signal_timer.cancel()
            self.signal_timer = None

    async def consume(self):
        """Process sample, bus and timeout notifications on one A/V timeline."""
        loop = self.capture_loop
        while True:
            await self.capture_ready.wait()
            self.capture_ready.clear()
            with self.sample_wake_lock:
                self.sample_wake_pending = False
            if self.bus_ready:
                self.bus_ready = False
                if self.bus_error is not None:
                    raise WorkerDiagnostic("pipeline_error", f"SDI GStreamer bus wait failed (Win32 {self.bus_error}).")
                check_bus(self.Gst, self.pipeline)
                if self.windows_bus is not None:
                    self.windows_bus.rearm()
                else:
                    loop.add_reader(self.bus_fd, self.on_bus_ready)
            now = loop.time()
            # Give each stream a turn even when the other has a backlog.
            for _ in range(VIDEO_SINK_BUFFERS):
                received = False
                for endpoint, sink in self.sinks.items():
                    sample = sink.emit("try-pull-sample", 0)
                    if sample is not None:
                        await self.ingest(endpoint, sample, now)
                        received = True
                if not received:
                    break
            else:
                # Video has used its turn. Drain the rest of the PCM budget before yielding.
                audio_sink = self.sinks["audio"]
                for _ in range(AUDIO_SINK_BUFFERS - VIDEO_SINK_BUFFERS):
                    sample = audio_sink.emit("try-pull-sample", 0)
                    if sample is None:
                        break
                    await self.ingest("audio", sample, now)
                # Existing queued samples may have no further new-sample notification.
                self.capture_ready.set()
                await asyncio.sleep(0)
            if self.generation is not None and self.signal_timer is None:
                deadline = min(self.last_sample.values()) + SIGNAL_TIMEOUT
                if deadline <= loop.time():
                    self.metrics["signal_losses"] += 1
                    await self.reset()
                else:
                    self.signal_timer = loop.call_at(deadline, self.on_signal_timeout)

    async def ingest(self, endpoint, sample, now):
        """Normalize one sample and establish a generation from a coherent A/V pair."""
        buffer = sample.get_buffer()
        if buffer.has_flags(self.Gst.BufferFlags.GAP):
            return
        caps = sample.get_caps()
        previous = self.caps.get(endpoint)
        if caps is not previous:
            format_changed = previous is not None and not previous.is_equal(caps)
            if format_changed:
                await self.reset()
                # Reuse this sample to seed the new generation with the new format.
            if endpoint == "video" and (previous is None or format_changed):
                self.cache_video_layout(caps)
            self.caps[endpoint] = caps
        self.last_sample[endpoint] = now
        flags = 0
        if endpoint == "video":
            native = int(buffer.get_flags())
            flags = sum(shared for bit, shared in self.flags if native & bit)
        # Keep the Gst buffer alive while pairing A/V and map it only during publication.
        frame = from_gst_buffer(self.Gst, buffer, sample.get_segment(), video_flags=flags, payload=b"")
        timestamp_gap = False
        previous_timing = self.last_timing.get(endpoint)
        if previous_timing is not None:
            previous_pts, previous_duration = previous_timing
            if frame.pts < previous_pts:
                await self.reset()
                return
            tolerance = max(2_000_000, min(10_000_000, previous_duration // 2))
            timestamp_gap = frame.pts > previous_pts + previous_duration + tolerance
            if frame.flags & DISCONT or timestamp_gap:
                self.metrics["capture_discontinuities"] += 1
        self.last_timing[endpoint] = (frame.pts, frame.duration)
        if self.generation is not None:
            self.write(endpoint, frame, sample, timestamp_gap)
            return
        self.frames[endpoint] = (frame, sample, timestamp_gap)
        if len(self.frames) != len(self.sinks):
            return
        if max(self.last_sample.values()) - min(self.last_sample.values()) > SIGNAL_TIMEOUT:
            return
        if abs(self.frames["video"][0].pts - self.frames["audio"][0].pts) > 250_000_000:
            return
        await self.open_generation()

    def cache_video_layout(self, caps):
        """Cache the canonical packed layout for the negotiated video format."""
        info = self.GstVideo.VideoInfo.new_from_caps(caps)
        name = caps.get_structure(0).get_string("format")
        if info is None or name not in VIDEO_FORMATS:
            raise WorkerDiagnostic("unsupported_format", "Unsupported packed DeckLink capture format.")
        # v210 packs six pixels in 16 bytes and a canonical row can include padding.
        row_bytes = ((info.width + 5) // 6) * 16 if name == "v210" else info.width * (2 if name == "UYVY" else 4)
        self.video_layout = (info.stride[0], row_bytes, info.height, info.size)

    def video_payload(self, buffer, data):
        """Describe the mapped bytes or the rows to write when the layout differs."""
        target_stride, row_bytes, height, size = self.video_layout
        meta = self.GstVideo.buffer_get_video_meta(buffer)
        if meta is None:
            if len(data) != size:
                raise WorkerDiagnostic("unsupported_format", "DeckLink frame has no canonical layout or stride metadata.")
            return data
        if meta.n_planes != 1:
            raise WorkerDiagnostic("unsupported_format", "DeckLink capture requires one packed video plane.")
        stride, offset = meta.stride[0], meta.offset[0]
        if stride == target_stride and offset == 0 and len(data) == size:
            return data
        try:
            return PackedRows(data, offset, stride, target_stride, row_bytes, height, size)
        except ValueError as error:
            raise WorkerDiagnostic("unsupported_format", "Unsupported DeckLink frame stride.") from error

    async def open_generation(self):
        """Publish the first video frame and every mono channel together in one contract."""
        video = describe_caps(self.caps["video"], "video", video=True)
        captured_audio = describe_caps(self.caps["audio"], "audio", video=False)
        channels = captured_audio["channels"]
        mono_caps = self.Gst.Caps.from_string(f"audio/x-raw,format=F32LE,rate={AUDIO_RATE},channels=1,layout=interleaved")
        self.audio_endpoints = tuple(f"audio-{index:02d}" for index in range(1, channels + 1))
        audio = []
        for index, endpoint in enumerate(self.audio_endpoints, start=1):
            description = describe_caps(mono_caps, endpoint, video=False)
            description["channel_labels"] = [f"SDI {index}"]
            audio.append(description)
        size = validate_caps(video, audio)["video"][1]
        # Keep the same sample capacity per channel that the capture bank had.
        samples = AUDIO_CAPTURE_SLOT_BYTES // (channels * PCM_SAMPLE_BYTES)
        audio_dimensions = (AUDIO_SINK_BUFFERS, samples * PCM_SAMPLE_BYTES)
        audio_bytes = channels * ring_size(*audio_dimensions)
        video_slots = min(8, (MAX_BYTES - audio_bytes - HEADER.size) // (size + SLOT.size))
        if video_slots < 2:
            raise WorkerDiagnostic("unsupported_format", "The SDI signal exceeds the SHM allocation limit.")
        buffers = {"video": (video_slots, size), **dict.fromkeys(self.audio_endpoints, audio_dimensions)}
        self.generation = self.context.create_shm_generation(
            "out", video=video, audio=audio, buffers=buffers)
        if self.measure_av:
            target_stride, _, _, _ = self.video_layout
            self.markers = Markers(video, audio[0], target_stride)
        for endpoint in tuple(self.frames):
            self.write(endpoint, *self.frames.pop(endpoint))
        await self.generation.publish()
        self.metrics.update(generation=self.generation.generation, video_caps=video["caps"],
                            audio_caps=captured_audio["caps"], audio_tracks=len(audio))
        await self.context.set_state("running")

    def write(self, endpoint, frame, sample, timestamp_gap):
        """Map each captured buffer only while writing the corresponding SHM rings."""
        buffer = sample.get_buffer()
        with buffer.map(self.Gst.MapFlags.READ) as mapping:
            if endpoint == "audio":
                self.write_audio(frame, mapping.data, timestamp_gap)
                return
            data = self.video_payload(buffer, mapping.data)
            committed = self.commit_frame(endpoint, frame, data, timestamp_gap, marker_kind="video")
            self.metrics["video_frames" if committed else "shm_drops"] += 1

    def write_audio(self, frame, data, timestamp_gap):
        """Split packed F32LE samples without decoding them and retain the shared block timing."""
        channel_count = len(self.audio_endpoints)
        if not data or len(data) % (PCM_SAMPLE_BYTES * channel_count):
            raise WorkerDiagnostic("unsupported_format", "SDI captured an incomplete PCM sample frame.")
        samples = memoryview(data).cast("I")
        complete = True
        for index, endpoint in enumerate(self.audio_endpoints):
            committed = self.commit_frame(endpoint, frame, samples[index::channel_count].tobytes(), timestamp_gap,
                                          marker_kind="audio" if index == 0 else None)
            complete = complete and committed
        self.metrics["audio_buffers" if complete else "shm_drops"] += 1

    def commit_frame(self, endpoint, frame, data, timestamp_gap, *, marker_kind=None):
        """Write one endpoint and mark only that endpoint discontinuous if its ring is busy."""
        flags = frame.flags
        if timestamp_gap or endpoint in self.discontinuous:
            flags |= DISCONT
        if data is not frame.data or flags != frame.flags:
            frame = replace(frame, data=data, flags=flags)
        if self.generation.write(endpoint, frame):
            self.discontinuous.discard(endpoint)
            if self.markers is not None and marker_kind is not None:
                self.markers.observe(marker_kind, frame)
            return True
        self.discontinuous.add(endpoint)
        return False

    async def reset(self):
        """Revoke the current generation and discard cached samples from the old signal."""
        self.cancel_signal_timer()
        if self.generation is not None:
            await self.generation.close()
            self.generation = None
        self.caps.clear()
        self.video_layout = None
        self.audio_endpoints = ()
        self.frames.clear()
        self.last_sample.clear()
        self.last_timing.clear()
        self.markers = None
        self.discontinuous.clear()
        for key in ("generation", "video_caps", "audio_caps", "audio_tracks"):
            self.metrics.pop(key, None)
        if self.context.status_snapshot()["state"] != "waiting_signal":
            await self.context.set_state("waiting_signal")

    async def get_status(self):
        """Report current source caps, progression and bounded-buffer losses."""
        if getattr(self, "task", None) is not None and self.task.done():
            self.task.result()
        status = await super().get_status()
        status["metrics"] = dict(getattr(self, "metrics", {}))
        if getattr(self, "markers", None) is not None:
            status["metrics"].update(self.markers.metrics)
        return status

    async def stop(self):
        """Stop capture before retiring only this instance's resources."""
        if getattr(self, "task", None) is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        self.cancel_signal_timer()
        if getattr(self, "bus_fd", None) is not None:
            self.capture_loop.remove_reader(self.bus_fd)
            self.bus_fd = None
        if getattr(self, "windows_bus", None) is not None:
            await self.windows_bus.close()
            self.windows_bus = None
        handlers = getattr(self, "sample_handlers", [])
        for sink, handler in handlers:
            sink.disconnect(handler)
        handlers.clear()
        if hasattr(self, "frames"):
            self.frames.clear()
        if getattr(self, "pipeline", None) is not None:
            self.pipeline.set_state(self.Gst.State.NULL)
            self.pipeline = None
        if getattr(self, "generation", None) is not None:
            await self.generation.close()
            self.generation = None
