"""Receive one NDI source into independent raw video and PCM SHM rings."""

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile

from converter.config.validation import ConfigError
from converter.node_sdk import DISCONT, NodeWorker, WorkerDiagnostic
from converter.node_sdk.gst_pipeline import check_bus, link_chain, make, play, set_enum
from converter.node_sdk.gst_shm import describe_caps, from_gst_buffer, gst, validate_caps, video_flag_map
from converter.node_sdk.shm import HEADER, MAX_BYTES, SLOT, PackedRows, ring_size

from .av_markers import Markers
from .ndi_config import receive_config

if os.name == "nt":
    from .windows_bus import WindowsCaptureWakeup as CaptureWakeup
else:
    from converter.node_sdk.capture_wakeup import CaptureWakeup


VIDEO_SAMPLES = 4
AUDIO_SAMPLES = 16


async def drain_capture(wakeup, sink_items, ingest, now):
    """Drain a snapshot of (endpoint, sink) pairs within the video and PCM budgets."""
    active = sink_items
    for index in range(1, AUDIO_SAMPLES + 1):
        remaining = []
        for endpoint, sink in active:
            sample = sink.emit("try-pull-sample", 0)
            if sample is None:
                continue
            if await ingest(endpoint, sample, now) is False:
                return False
            if index == (VIDEO_SAMPLES if endpoint == "video" else AUDIO_SAMPLES):
                wakeup.ready.set()
            else:
                remaining.append((endpoint, sink))
        if not remaining:
            break
        active = remaining
    return True


SIGNAL_TIMEOUT = 1
RECONNECT_DELAY = 1
FORMAT_CONFIRM_SECONDS = 0.2
TIMESTAMP_RESET_SECONDS = 0.5
MAX_START_SKEW = 250_000_000
AUDIO_CAPTURE_SLOT_BYTES = 512 * 1024
AUDIO_RATE = 48_000
PCM_SAMPLE_BYTES = 4
DISCOVERY_FIELDS = ("discovery_server_enabled", "discovery_servers", "receive_groups")
CAPTURE_RESET_MESSAGES = {
    "video_timeout": "Відеосигнал зник",
    "audio_timeout": "Аудіосигнал зник",
    "source_eos": "Джерело завершило потік",
    "audio_joined": "З’явилася аудіодоріжка",
    "video_format_changed": "Змінився формат відео",
    "audio_format_changed": "Змінився формат аудіо",
    "video_timestamp_reset": "Часові мітки відео тривало не просуваються",
    "audio_timestamp_reset": "Часові мітки аудіо тривало не просуваються",
    "video_receive_time": "Часові мітки відео зависли, перемикаємо аудіо й відео на час прийому",
    "audio_receive_time": "Часові мітки аудіо зависли, перемикаємо аудіо й відео на час прийому",
}


def discovery_settings(settings):
    """Pass only the node's discovery fields to the shared NDI config validator."""
    return {key: settings[key] for key in DISCOVERY_FIELDS if key in settings}


class Worker(NodeWorker):
    """Run a fixed-source receiver and publish a fresh generation for each A/V format."""

    async def validate_config(self, config):
        """Check discovery addresses and groups before initializing the media runtime."""
        try:
            receive_config(discovery_settings(config["settings"]))
        except ConfigError as error:
            return [{"code": error.code, "path": "settings", "message": str(error), "severity": "error"}]
        return []

    async def start(self):
        """Apply private NDI settings and start the bounded receiver loop."""
        self.task = self.pipeline = self.generation = self.ndi_config = self.markers = None
        self.settings = self.context.config["settings"]
        self.previous_config_dir = os.environ.get("NDI_CONFIG_DIR")
        self.caps, self.frames, self.last_sample, self.last_timing = {}, {}, {}, {}
        self.pending_caps, self.rewind_since = {}, {}
        self.discontinuous = {"video", "audio"}
        self.first_video = None
        self.audio_active = False
        self.audio_endpoints = ()
        self.timestamp_mode = "auto"
        self.metrics = {"video_frames": 0, "audio_buffers": 0, "shm_drops": 0,
                        "capture_discontinuities": 0, "signal_losses": 0,
                        "timestamp_drops": 0, "format_drops": 0}
        self.ndi_config = tempfile.TemporaryDirectory(prefix="ip-media-ndi-input-")
        path = Path(self.ndi_config.name)
        config = receive_config(discovery_settings(self.settings))
        (path / "ndi-config.v1.json").write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        os.environ["NDI_CONFIG_DIR"] = str(path)
        self.Gst = gst()
        self.wakeup = CaptureWakeup(self.Gst)
        self.flags = video_flag_map()
        from gi.repository import GstVideo

        self.GstVideo = GstVideo
        self.video_layout = None
        await self.context.set_state("waiting_signal")
        self.task = asyncio.create_task(self.consume())

    def build_pipeline(self):
        """Link the NDI demuxer to bounded sinks and normalize the PCM sample rate."""
        Gst = self.Gst
        self.pipeline = Gst.Pipeline.new("ndi-capture")
        source = make(Gst, "ndisrc", ndi_name=self.settings["ndi_name"], max_queue_length=10)
        if self.settings.get("url_address"):
            source.set_property("url-address", self.settings["url_address"])
        set_enum(source, "color-format", "uyvy-bgra")
        set_enum(source, "timestamp-mode", self.timestamp_mode)
        self.metrics["timestamp_mode"] = self.timestamp_mode
        demux = make(Gst, "ndisrcdemux")
        self.sinks = {
            kind: make(Gst, "appsink", emit_signals=True, sync=False, **{"async": False}, max_buffers=limit,
                       drop=True, wait_on_eos=False, enable_last_sample=False)
            for kind, limit in (("video", VIDEO_SAMPLES), ("audio", AUDIO_SAMPLES))
        }
        for sink in self.sinks.values():
            sink.connect("new-sample", self.wakeup.on_sample)
        audio = make(Gst, "audioconvert")
        pcm = make(Gst, "capsfilter", caps=Gst.Caps.from_string(
            f"audio/x-raw,format=F32LE,rate={AUDIO_RATE},layout=interleaved"))
        self.pad_targets = {"video": self.sinks["video"], "audio": audio}
        self.pad_error = None
        self.source_ended = False
        self.reconnect_reason = None
        self.pipeline.add(self.sinks["video"])
        link_chain(self.pipeline, audio, make(Gst, "audioresample"), pcm, self.sinks["audio"])
        link_chain(self.pipeline, source, demux)
        demux.connect("pad-added", self.link_pad)
        source.get_static_pad("src").add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, self.on_source_event)
        self.wakeup.watch_bus(self.pipeline)
        play(Gst, self.pipeline)

    def link_pad(self, demux, pad):
        """Link a demuxer pad on the streaming thread and defer any error to the worker."""
        target = self.pad_targets.get(pad.get_name())
        if target is not None and pad.link(target.get_static_pad("sink")) != self.Gst.PadLinkReturn.OK:
            self.pad_error = pad.get_name()
            self.wakeup.notify()

    def on_source_event(self, pad, info):
        """Observe EOS even if an absent audio pad prevents a pipeline EOS message."""
        if info.get_event().type == self.Gst.EventType.EOS:
            self.source_ended = True
            self.wakeup.notify()
        return self.Gst.PadProbeReturn.OK

    async def consume(self):
        """Reopen both branches together after EOS or a change of timestamp mode."""
        loop = asyncio.get_running_loop()
        while True:
            self.build_pipeline()
            while not check_bus(self.Gst, self.pipeline, allow_eos=True) and not self.source_ended:
                if self.pad_error:
                    raise WorkerDiagnostic("unsupported_format", f"Cannot link the NDI {self.pad_error} pad.")
                now = loop.time()
                if self.generation and (now >= self.last_sample["video"] + SIGNAL_TIMEOUT
                        or (self.audio_active and now >= self.last_sample["audio"] + SIGNAL_TIMEOUT)):
                    self.metrics["signal_losses"] += 1
                    reason = "video_timeout" if now >= self.last_sample["video"] + SIGNAL_TIMEOUT else "audio_timeout"
                    await self.reset(reason)
                if not await drain_capture(self.wakeup, tuple(self.sinks.items()), self.ingest, now):
                    break
                await self.open_generation(now)
                await self.wakeup.wait(self.capture_deadline(now))
            reconnect_reason = self.reconnect_reason
            if self.generation is not None and reconnect_reason is None:
                self.metrics["signal_losses"] += 1
            await self.reset(reconnect_reason or "source_eos")
            self.close_pipeline()
            if reconnect_reason is None:
                await asyncio.sleep(RECONNECT_DELAY)

    def capture_deadline(self, now):
        """Schedule signal loss or the earliest time a video-only contract may open."""
        if self.generation is not None:
            last = self.last_sample["video"]
            if self.audio_active:
                last = min(last, self.last_sample["audio"])
            return last + SIGNAL_TIMEOUT
        if self.first_video is not None and now < self.last_sample.get("video", now) + SIGNAL_TIMEOUT:
            deadline = self.first_video + SIGNAL_TIMEOUT
            if "audio" in self.frames:
                deadline = max(deadline, self.last_sample["audio"] + SIGNAL_TIMEOUT)
            if deadline > now:
                return deadline
        return None

    async def ingest(self, endpoint, sample, now):
        """Normalize a sample and keep both streams on their shared GStreamer timeline."""
        buffer = sample.get_buffer()
        if buffer.has_flags(self.Gst.BufferFlags.GAP):
            return
        caps = sample.get_caps()
        if not await self.accept_caps(endpoint, caps, now):
            return
        if endpoint not in self.caps:
            if endpoint == "video":
                self.cache_video_layout(caps)
            self.caps[endpoint] = caps
        flags = 0
        if endpoint == "video":
            if self.first_video is None:
                self.first_video = now
            native = int(buffer.get_flags())
            flags = sum(shared for bit, shared in self.flags if native & bit)
        frame = from_gst_buffer(self.Gst, buffer, sample.get_segment(), video_flags=flags, payload=b"")
        timestamp_gap = False
        previous_timing = self.last_timing.get(endpoint)
        if previous_timing is not None:
            previous_pts, previous_duration = previous_timing
            if frame.pts <= previous_pts:
                self.metrics["timestamp_drops"] += 1
                self.discontinuous.add(endpoint)
                if now - self.rewind_since.setdefault(endpoint, now) >= TIMESTAMP_RESET_SECONDS:
                    if self.timestamp_mode == "auto":
                        # Switch both streams to the receiver clock before publishing again.
                        self.timestamp_mode = "receive-time"
                        self.reconnect_reason = f"{endpoint}_receive_time"
                        return False
                    else:
                        await self.reset(f"{endpoint}_timestamp_reset")
                return
            timestamp_gap = frame.pts > previous_pts + previous_duration + 10_000_000
            if frame.flags & DISCONT or timestamp_gap:
                self.metrics["capture_discontinuities"] += 1
        self.rewind_since.pop(endpoint, None)
        self.last_sample[endpoint] = now
        self.last_timing[endpoint] = (frame.pts, frame.duration)
        if self.generation is None:
            self.frames[endpoint] = (frame, sample, timestamp_gap)
        else:
            self.write(endpoint, frame, sample, timestamp_gap)

    async def accept_caps(self, endpoint, caps, now):
        """Keep the current contract while a consistent new format is being confirmed."""
        previous = self.caps.get(endpoint)
        audio_joining = endpoint == "audio" and self.generation is not None and not self.audio_active
        if not audio_joining and (previous is None or previous is caps or previous.is_equal(caps)):
            self.pending_caps.pop(endpoint, None)
            return True
        candidate = self.pending_caps.get(endpoint)
        if candidate is None or (candidate[0] is not caps and not candidate[0].is_equal(caps)):
            self.pending_caps[endpoint] = (caps, now)
        elif now - candidate[1] >= FORMAT_CONFIRM_SECONDS:
            await self.reset("audio_joined" if audio_joining else f"{endpoint}_format_changed")
            return True
        self.metrics["format_drops"] += 1
        self.discontinuous.add(endpoint)
        return False

    def cache_video_layout(self, caps):
        """Cache packed row dimensions, including the height of one alternate field."""
        info = self.GstVideo.VideoInfo.new_from_caps(caps)
        if info is None or info.finfo.name not in {"UYVY", "BGRA"}:
            raise WorkerDiagnostic("unsupported_format", "Unsupported packed NDI video format.")
        row_bytes = info.width * 4 if info.finfo.name == "BGRA" else ((info.width + 1) // 2) * 4
        rows = (info.height + 1) // 2 if info.interlace_mode == self.GstVideo.VideoInterlaceMode.ALTERNATE else info.height
        self.video_layout = (info.stride[0], row_bytes, rows, info.size)

    def video_payload(self, buffer, data):
        """Borrow the mapped payload or describe rows for a direct SHM copy."""
        target_stride, row_bytes, rows, size = self.video_layout
        meta = self.GstVideo.buffer_get_video_meta(buffer)
        if meta is None:
            if len(data) != size:
                raise WorkerDiagnostic("unsupported_format", "NDI video lacks canonical stride metadata.")
            return data
        if meta.n_planes != 1:
            raise WorkerDiagnostic("unsupported_format", "Unsupported NDI video stride.")
        stride, offset = meta.stride[0], meta.offset[0]
        if stride == target_stride and offset == 0 and len(data) == size:
            return data
        if stride < row_bytes:
            raise WorkerDiagnostic("unsupported_format", "Unsupported NDI video stride.")
        try:
            return PackedRows(data, offset, stride, target_stride, row_bytes, rows, size)
        except ValueError as error:
            raise WorkerDiagnostic("unsupported_format", "Unsupported NDI video stride.") from error

    async def open_generation(self, now):
        """Publish video with current audio, or video alone when no audio arrives."""
        if self.generation is not None or "video" not in self.frames or now - self.last_sample["video"] > SIGNAL_TIMEOUT:
            return
        self.audio_active = "audio" in self.frames and now < self.last_sample["audio"] + SIGNAL_TIMEOUT
        if self.audio_active:
            if abs(self.frames["video"][0].pts - self.frames["audio"][0].pts) > MAX_START_SKEW:
                return
        elif now < self.first_video + SIGNAL_TIMEOUT:
            return
        video = describe_caps(self.caps["video"], "video", video=True)
        audio, audio_buffers = [], {}
        if self.audio_active:
            captured_audio = describe_caps(self.caps["audio"], "audio", video=False)
            channels = captured_audio["channels"]
            if channels < 1:
                raise WorkerDiagnostic("unsupported_format", "NDI audio did not report a valid channel count.")
            mono_caps = self.Gst.Caps.from_string(
                f"audio/x-raw,format=F32LE,rate={AUDIO_RATE},channels=1,layout=interleaved")
            self.audio_endpoints = tuple(f"audio-{index:02d}" for index in range(1, channels + 1))
            for index, endpoint in enumerate(self.audio_endpoints, start=1):
                description = describe_caps(mono_caps, endpoint, video=False)
                description["channel_labels"] = [f"NDI {index}"]
                audio.append(description)
            # Divide the previous bank slot budget across the mono rings.
            samples = AUDIO_CAPTURE_SLOT_BYTES // (channels * PCM_SAMPLE_BYTES)
            audio_buffers = dict.fromkeys(self.audio_endpoints, (AUDIO_SAMPLES, samples * PCM_SAMPLE_BYTES))
        size = validate_caps(video, audio)["video"][1]
        audio_bytes = sum(ring_size(*dimensions) for dimensions in audio_buffers.values())
        video_slots = min(8, (MAX_BYTES - audio_bytes - HEADER.size) // (size + SLOT.size))
        if video_slots < 2:
            raise WorkerDiagnostic("unsupported_format", "The NDI signal exceeds the SHM allocation limit.")
        buffers = {"video": (video_slots, size), **audio_buffers}
        self.generation = self.context.create_shm_generation("out", video=video, audio=audio, buffers=buffers)
        if audio and self.settings.get("measure_av", False):
            stride, _, rows, _ = self.video_layout
            self.markers = Markers({**video, "height": rows}, audio[0], stride)
        self.write("video", *self.frames["video"])
        if self.audio_active:
            self.write("audio", *self.frames["audio"])
        self.frames.clear()
        await self.generation.publish()
        self.metrics.update(generation=self.generation.generation, video_caps=video["caps"], audio_tracks=len(audio))
        if self.audio_active:
            self.metrics["audio_caps"] = captured_audio["caps"]
        await self.context.set_state("running")

    def write(self, endpoint, frame, sample, timestamp_gap):
        """Keep the sample mapped only while writing the corresponding rings."""
        buffer = sample.get_buffer()
        with buffer.map(self.Gst.MapFlags.READ) as mapping:
            if endpoint == "audio":
                self.write_audio(frame, mapping.data, timestamp_gap)
                return
            data = self.video_payload(buffer, mapping.data)
            committed = self.commit_frame(endpoint, frame, data, timestamp_gap, marker_kind="video")
            self.metrics["video_frames" if committed else "shm_drops"] += 1

    def write_audio(self, frame, data, timestamp_gap):
        """Write ordered mono blocks with shared timestamps and independent ring losses."""
        channel_count = len(self.audio_endpoints)
        if not data or len(data) % (PCM_SAMPLE_BYTES * channel_count):
            raise WorkerDiagnostic("unsupported_format", "NDI captured an incomplete PCM sample frame.")
        samples = memoryview(data).cast("I")
        timestamp_gap = timestamp_gap or "audio" in self.discontinuous
        self.discontinuous.discard("audio")
        complete = True
        for index, endpoint in enumerate(self.audio_endpoints):
            committed = self.commit_frame(endpoint, frame, samples[index::channel_count].tobytes(), timestamp_gap,
                                          marker_kind="audio" if index == 0 else None)
            complete = complete and committed
        self.metrics["audio_buffers" if complete else "shm_drops"] += 1

    def commit_frame(self, endpoint, frame, data, timestamp_gap, *, marker_kind=None):
        """Publish one endpoint and carry a busy ring's discontinuity on that endpoint."""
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

    async def reset(self, reason):
        """Withdraw stale media and prepare to negotiate the next generation."""
        if self.generation is not None:
            await self.generation.close()
            self.generation = None
        self.caps.clear()
        self.video_layout = None
        self.frames.clear()
        self.last_sample.clear()
        self.last_timing.clear()
        self.pending_caps.clear()
        self.rewind_since.clear()
        self.discontinuous = {"video", "audio"}
        self.first_video = None
        self.audio_active = False
        self.audio_endpoints = ()
        self.markers = None
        for key in ("generation", "video_caps", "audio_caps", "audio_tracks"):
            self.metrics.pop(key, None)
        if self.context.status_snapshot()["state"] != "waiting_signal":
            status = self.context.status_snapshot()
            status.update(state="waiting_signal", metrics={**self.metrics, "capture_reset_reason": reason})
            await self.context.publish_status(status, transition_message=CAPTURE_RESET_MESSAGES.get(reason))

    def close_pipeline(self):
        """Release the native receiver and both sinks."""
        if self.pipeline is not None:
            self.wakeup.unwatch_bus(self.pipeline)
            self.pipeline.set_state(self.Gst.State.NULL)
            self.pipeline = None

    async def get_status(self):
        """Report capture metrics and surface any receiver task failure."""
        if getattr(self, "task", None) is not None and self.task.done():
            self.task.result()
        status = await super().get_status()
        status["metrics"] = dict(getattr(self, "metrics", {}))
        if getattr(self, "markers", None) is not None:
            status["metrics"].update(self.markers.metrics)
        return status

    async def stop(self):
        """Cancel receiving and release only the resources owned by this node."""
        if getattr(self, "task", None) is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        try:
            if getattr(self, "pipeline", None) is not None:
                self.close_pipeline()
        finally:
            try:
                if getattr(self, "generation", None) is not None:
                    await self.generation.close()
                    self.generation = None
            finally:
                if getattr(self, "ndi_config", None) is not None:
                    self.ndi_config.cleanup()
                    self.ndi_config = None
                    if self.previous_config_dir is None:
                        os.environ.pop("NDI_CONFIG_DIR", None)
                    else:
                        os.environ["NDI_CONFIG_DIR"] = self.previous_config_dir
