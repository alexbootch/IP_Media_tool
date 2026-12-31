"""Publish the multiviewer canvas and selected PCM pair through one SHM contract."""

from converter.node_sdk import ConfigError, DISCONT, MediaFrame
from converter.node_sdk.gst_shm import describe_caps, from_gst_buffer
from converter.node_sdk.shm import PackedRows, PlanarRows

from .audio import BLOCK_NS, BLOCK_SAMPLES, NS, RATE


VIDEO_SLOTS = 8
AUDIO_SLOTS = 24
AUDIO_ENDPOINTS = ("audio-01", "audio-02")
MONO_BYTES = BLOCK_SAMPLES * 4


class RawOutput:
    """Own bounded SHM rings without blocking either GStreamer streaming branch."""

    def __init__(self, Gst, context, valve, sink, fps, metrics, wakeup):
        """Attach the SHM reader to the worker's existing event loop wakeup."""
        import gi

        gi.require_version("GstVideo", "1.0")
        from gi.repository import GstVideo

        self.Gst, self.GstVideo = Gst, GstVideo
        self.context, self.sink, self.metrics, self.wakeup = context, sink, metrics, wakeup
        self.valve = valve
        self.requested = self.active = False
        self.duration = NS // fps
        self.generation = self.info = None
        self.last_video_pts = self.last_audio_pts = None
        self.have_audio = False
        sink.connect("new-sample", wakeup.on_sample)

    def set_demand(self, active):
        """Schedule a branch transition on the same loop that publishes its SHM contract."""
        self.requested = active
        self.wakeup.notify()

    def open_generation(self, caps):
        """Use negotiated CPU video caps and allocate an independent ring per mono channel."""
        video = describe_caps(caps, "video", video=True)
        info = self.GstVideo.VideoInfo.new_from_caps(caps)
        if video["format"] != "NV12" or info is None or info.finfo.n_planes != 2:
            raise ConfigError("unsupported_format", "The multiviewer download must provide linear NV12.")
        mono = self.Gst.Caps.from_string(f"audio/x-raw,format=F32LE,rate={RATE},channels=1,layout=interleaved")
        audio = [describe_caps(mono, endpoint, video=False) for endpoint in AUDIO_ENDPOINTS]
        for channel, track in enumerate(audio, start=1):
            track["channel_labels"] = [f"Audio {channel}"]
        buffers = {"video": (VIDEO_SLOTS, info.size),
                   **dict.fromkeys(AUDIO_ENDPOINTS, (AUDIO_SLOTS, MONO_BYTES))}
        self.generation = self.context.create_shm_generation("out", video=video, audio=audio, buffers=buffers)
        self.info = info

    def video_payload(self, buffer, data):
        """Reuse a canonical mapping or repack pitched NV12 planes directly into the slot."""
        info = self.info
        meta = self.GstVideo.buffer_get_video_meta(buffer)
        if meta is None:
            if len(data) != info.size:
                raise ValueError("NV12 buffer has no usable plane layout.")
            return data
        if meta.n_planes != 2:
            raise ValueError("NV12 buffer does not contain two planes.")
        if (len(data) == info.size and all(meta.offset[index] == info.offset[index]
                and meta.stride[index] == info.stride[index] for index in range(2))):
            return data
        planes = tuple(
            (info.offset[index], PackedRows(data, meta.offset[index], meta.stride[index],
                                           info.stride[index], info.width, rows, info.stride[index] * rows))
            for index, rows in enumerate((info.height, info.height // 2))
        )
        return PlanarRows(planes, info.size)

    def write_video(self, sample):
        """Write one progressive canvas frame on the common pipeline clock."""
        if self.generation is None:
            self.open_generation(sample.get_caps())
        Gst = self.Gst
        buffer = sample.get_buffer()
        try:
            with buffer.map(Gst.MapFlags.READ) as mapping:
                payload = self.video_payload(buffer, memoryview(mapping.data))
                duration = buffer.duration if buffer.duration not in {0, Gst.CLOCK_TIME_NONE} else self.duration
                frame = from_gst_buffer(Gst, buffer, sample.get_segment(), payload=payload, duration=duration)
                previous = self.last_video_pts
                if previous is not None and frame.pts <= previous:
                    self.metrics["timestamp_drops"] += 1
                    return
                if previous is None or frame.pts - previous > self.duration * 3 // 2:
                    frame = MediaFrame(frame.data, frame.pts, frame.duration, frame.dts, frame.flags | DISCONT)
                if self.generation.write("video", frame):
                    self.last_video_pts = frame.pts
                else:
                    self.metrics["shm_drops"] += 1
        except (ValueError, ConfigError):
            self.metrics["shm_drops"] += 1

    async def drain(self):
        """Drain the bounded appsink and publish only once video and both audio tracks exist."""
        if self.active != self.requested:
            self.active = self.requested
            self.valve.set_property("drop", not self.active)
            if not self.active:
                await self.close()
        for _ in range(2):
            sample = self.sink.emit("try-pull-sample", 0)
            if sample is None:
                break
            if self.active:
                self.write_video(sample)
        else:
            self.wakeup.notify()
        if self.last_video_pts is not None and self.have_audio and not self.generation.published:
            await self.generation.publish()

    def write_audio(self, payload, pts):
        """Store the same stereo block sent to WebRTC as two mono rings at one PTS."""
        if self.last_video_pts is None:
            return
        flags = 0 if self.last_audio_pts is not None and pts == self.last_audio_pts + BLOCK_NS else DISCONT
        samples = memoryview(payload).cast("I")
        written = 0
        for lane, endpoint in enumerate(AUDIO_ENDPOINTS):
            frame = MediaFrame(samples[lane::2].tobytes(), pts, BLOCK_NS, flags=flags)
            written += self.generation.write(endpoint, frame)
        self.have_audio |= written == len(AUDIO_ENDPOINTS)
        self.metrics["shm_drops"] += len(AUDIO_ENDPOINTS) - written
        self.last_audio_pts = pts

    async def close(self):
        """Withdraw and close the owned rings using the worker lifecycle."""
        generation, self.generation = self.generation, None
        self.info = None
        self.last_video_pts = self.last_audio_pts = None
        self.have_audio = False
        if generation is not None:
            await generation.close()
