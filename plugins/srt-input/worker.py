"""Receive SRT and decode the selected container to raw A/V."""

import asyncio
from dataclasses import replace
from ipaddress import ip_address
import os
import re

from converter.node_sdk import ConfigError, DISCONT, NodeWorker, WorkerDiagnostic
from converter.hardware.gpu.probe import NVDEC_FACTORIES, factories_for_adapter
from converter.node_sdk.gst_pipeline import check_bus, link_chain, make, play
from converter.node_sdk.gst_shm import describe_caps, from_gst_buffer, gst, validate_caps, video_flag_map
from converter.node_sdk.shm import HEADER, MAX_BYTES, SLOT, PackedRows, PlanarRows, ring_size

if os.name == "nt":
    from .windows_bus import WindowsCaptureWakeup as CaptureWakeup
else:
    from converter.node_sdk.capture_wakeup import CaptureWakeup


VIDEO_SAMPLES = 4
AUDIO_SAMPLES = 16
CAPTURE_RESET_MESSAGES = {
    "video_timeout": "Відеосигнал зник",
    "audio_timeout": "Аудіосигнал зник",
    "av_timeline_timeout": "Відео й аудіо не узгодилися. Повторно відкриваємо декодер.",
    "video_format_changed": "Змінився формат відео",
    "audio_format_changed": "Змінився формат аудіо",
    "srt_disconnected": "SRT-з’єднання закрилося",
    "srt_transport_timeout": "SRT-пакети перестали надходити",
    "srt_program_changed": "SRT Input оновлює програму MPEG-TS",
    "program_changed": "Оновлюємо програму MPEG-TS",
    "decoder_changed": "Підбираємо інший декодер",
    "jpegxs_decode_error": "Помилка декодування JPEG XS. Повторно відкриваємо декодер.",
}
LISTENER_MESSAGES = {
    "listening": "UDP-порт відкрито, очікуємо Caller",
    "listen_failed": "Не вдалося відкрити UDP-порт. Перевірте локальну адресу й доступність порту.",
    "caller_rejected": "Caller відхилено через невідповідність Stream ID",
    "caller_connected": "Caller підключився, очікуємо медіадані",
    "receiving": "Медіадані надходять",
}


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


TS_PAYLOAD_BYTES = 7 * 188
DEFAULT_FLIGHT_PACKETS = 25_600
MIN_BUFFER_BYTES = 16 * 1024 * 1024
MAX_BUFFER_BYTES = 256 * 1024 * 1024
# 500 Mbit/s with 25% headroom, in bytes per millisecond.
BUFFER_BYTES_PER_MS = 78_125
RTT_ALLOWANCE_MS = 100


def socket_buffer_query(latency_ms, *, sending):
    """Size the libSRT buffer and packet window before connect or listen."""
    size = min(MAX_BUFFER_BYTES, max(MIN_BUFFER_BYTES, (latency_ms + RTT_ALLOWANCE_MS) * BUFFER_BYTES_PER_MS))
    flight = max(DEFAULT_FLIGHT_PACKETS, (size + TS_PAYLOAD_BYTES - 1) // TS_PAYLOAD_BYTES)
    if sending:
        return f"fc={flight}&sndbuf={size}&payloadsize={TS_PAYLOAD_BYTES}"
    return f"fc={flight}&rcvbuf={size}"


VIDEO_CODECS = {
    "video/x-h264": ("H.264", "h264parse", ("avdec_h264",), ("nvh264dec", "vah264dec")),
    "video/x-h265": ("H.265", "h265parse", ("avdec_h265",), ("nvh265dec", "vah265dec")),
    "video/mpeg": ("MPEG-2", "mpegvideoparse", ("avdec_mpeg2video",), ("nvmpeg2videodec", "vampeg2dec")),
    "video/x-av1": ("AV1", "av1parse", ("dav1ddec", "av1dec", "avdec_av1"), ("nvav1dec", "vaav1dec")),
    "image/x-jxsc": ("JPEG XS", None, ("svtjpegxsdec",), ()),
}
CHROMA_SUBSAMPLING = {"4:2:0": (1, 1), "4:2:2": (1, 0), "4:4:4": (0, 0)}
DECODER_TIMEOUT = 10
MAX_START_SKEW = 250_000_000
AUDIO_RING_SLOTS = 16
AUDIO_TRACK_SLOT_BYTES = 256 * 1024
AUDIO_RATE = 48_000
PCM_SAMPLE_BYTES = 4
MAX_AUDIO_TRACKS = 16
DECODE_QUEUE_BUFFERS = 32
DECODE_QUEUE_NS = 500_000_000

# Per plane: pixels wide and high per sample group, followed by bytes per group.
PLANAR_420 = ((1, 1, 1), (2, 2, 1), (2, 2, 1))
PLANAR_420_16 = ((1, 1, 2), (2, 2, 2), (2, 2, 2))
PLANAR_422_16 = ((1, 1, 2), (2, 1, 2), (2, 1, 2))
PLANAR_444_16 = ((1, 1, 2),) * 3
LINEAR_VIDEO_PLANES = {
    "NV12": ((1, 1, 1), (2, 2, 2)),
    "P010_10LE": ((1, 1, 2), (2, 2, 4)),
    "I420": PLANAR_420,
    "YV12": PLANAR_420,
    "I420_10LE": PLANAR_420_16,
    "I420_12LE": PLANAR_420_16,
    "Y42B": ((1, 1, 1), (2, 1, 1), (2, 1, 1)),
    "I422_10LE": PLANAR_422_16,
    "I422_12LE": PLANAR_422_16,
    "Y444": ((1, 1, 1),) * 3,
    "Y444_10LE": PLANAR_444_16,
    "Y444_12LE": PLANAR_444_16,
}


class ContainerInputWorker(NodeWorker):
    """Own dynamic container branches, decoder fallback and the raw SHM generation."""

    transport_end_reasons = frozenset()
    buffer_jpegxs_startup = False
    recover_incomplete_av = False

    async def start(self):
        """Initialize GStreamer and begin receiving without requiring an available sender."""
        self.task = self.pipeline = self.generation = None
        self.settings = self.context.config["settings"]
        self.matroska = self.settings.get("container", "mpegts") == "matroska"
        self.rejected_decoders, self.software_fallbacks, self.hardware_failures = set(), set(), {}
        self.Gst = gst()
        self.loop = asyncio.get_running_loop()
        self.wakeup = CaptureWakeup(self.Gst)
        self.flags = video_flag_map()
        from gi.repository import GstVideo

        self.GstVideo = GstVideo
        self.signal_timeout = max(3, self.settings.get("latency_ms", 125) / 1000 + 2)
        self.metrics = dict.fromkeys(("video_frames", "audio_buffers", "shm_drops", "signal_losses",
                                      "capture_discontinuities", "timestamp_drops",
                                      "decoder_fallbacks"), 0)
        await self.context.set_state("waiting_signal")
        self.task = asyncio.create_task(self.consume())

    def build_pipeline(self):
        """Build the configured container demuxer and its dynamic track branches."""
        Gst = self.Gst
        self.sinks, self.streams, self.frames, self.last_sample, self.last_end = {}, {}, {}, {}, {}
        self.audio_endpoints = {}
        self.discontinuous = set()
        self.program_ready = self.program_changed = False
        self.pad_error = self.video_info = self.generation_wait_since = self.decoder = None
        self.video_layout = ()
        self.startup_video_queue = None
        self.encoded_depth = 0
        self.encoded_chroma = None
        self.hardware = False
        self.decoder_rejected = False
        self.video_pad_seen = False
        self.pipeline = Gst.Pipeline.new("container-decode")
        demux = make(Gst, "matroskademux" if self.matroska else "tsdemux")
        av1_caps = Gst.Caps.from_string("video/x-av1")
        self.demux_av1 = self.matroska or any(
            template.get_caps().can_intersect(av1_caps) for template in demux.get_factory().get_static_pad_templates()
            if template.direction == Gst.PadDirection.SRC)
        link_chain(self.pipeline, *self.input_elements(), demux)
        demux.connect("pad-added", self.link_pad)
        demux.connect("pad-removed", self.on_pad_removed)
        demux.connect("no-more-pads", self.on_program_ready)
        self.wakeup.watch_bus(self.pipeline)
        play(Gst, self.pipeline)

    def link_pad(self, demux, pad):
        """Build a bounded branch for the video PID or each announced audio PID."""
        kind = pad.get_name().split("_", 1)[0]
        if kind not in {"video", "audio"}:
            return
        caps = pad.get_current_caps() or pad.query_caps(None)
        if caps is None or caps.is_empty() or caps.is_any():
            self.pad_error = WorkerDiagnostic("unsupported_format", "The incoming container track has no media caps.")
            self.wakeup.notify()
            return
        structure = caps.get_structure(0)
        if self.program_ready:
            self.program_changed = True
            self.wakeup.notify()
            return
        video_selected = False
        try:
            if kind == "video":
                if self.video_pad_seen:
                    raise WorkerDiagnostic("unsupported_format", "The receiver accepts one video track per incoming program.")
                endpoint = "video"
                self.video_pad_seen = True
                video_selected = True
                elements = self.video_chain(structure)
            else:
                if sum(key != "video" for key in self.sinks) >= MAX_AUDIO_TRACKS:
                    raise WorkerDiagnostic("unsupported_format", "The receiver supports up to 16 audio tracks.")
                track_id = pad.get_name().rsplit("_", 1)[-1]
                if self.matroska:
                    track_id = f"{int(track_id):04d}"
                endpoint = f"audio-{track_id}"
                elements = self.audio_chain(structure)
            self.attach_branch(pad, endpoint, elements)
        except WorkerDiagnostic as error:
            if video_selected and self.hardware:
                self.decoder_rejected = True
            else:
                self.pad_error = error
        except (AttributeError, TypeError, ValueError, RuntimeError):
            if video_selected and self.hardware:
                self.decoder_rejected = True
            else:
                self.pad_error = WorkerDiagnostic("pipeline_error", "Cannot initialize a decoded media branch.")
        finally:
            self.wakeup.notify()

    def hardware_decoders(self, candidates):
        """Resolve NVDEC on the selected adapter or retain automatic backend selection."""
        adapter = self.settings.get("gpu_id")
        if not adapter or not candidates:
            return candidates
        pattern = NVDEC_FACTORIES.get(candidates[0])
        if pattern is None:
            return ()
        try:
            return factories_for_adapter(self.Gst, adapter, pattern)
        except (OSError, RuntimeError, AttributeError):
            return ()

    def video_chain(self, structure):
        """Select the parser and an installed decoder for the announced video stream."""
        Gst = self.Gst
        media_type = structure.get_name()
        if media_type not in VIDEO_CODECS or (media_type == "video/mpeg" and structure.get_int("mpegversion")[1] != 2):
            raise WorkerDiagnostic("unsupported_format", f"Unsupported video type: {media_type}.")
        codec, parser_name, software, hardware = VIDEO_CODECS[media_type]
        self.metrics["video_codec"] = codec
        if self.settings.get("hardware_decode", False):
            self.decoder = next((name for name in self.hardware_decoders(hardware) if name not in self.rejected_decoders
                                 and Gst.ElementFactory.find(name) is not None), None)
        self.hardware = self.decoder is not None
        if not self.hardware:
            self.decoder = next((name for name in software if Gst.ElementFactory.find(name) is not None), None)
            if self.decoder is None:
                raise WorkerDiagnostic("dependency_unavailable", f"No software decoder for {codec}: install {' or '.join(software)}.")
            if hardware and self.settings.get("hardware_decode", False):
                self.metrics["decoder_fallback_reason"] = self.hardware_failures.get(codec, "hardware_unavailable")
                if codec not in self.software_fallbacks:
                    self.software_fallbacks.add(codec)
                    self.metrics["decoder_fallbacks"] += 1
        self.metrics.update(decoder=self.decoder, decoder_hardware=self.hardware)
        if self.hardware or not hardware:
            self.metrics.pop("decoder_fallback_reason", None)
        decoder = make(Gst, self.decoder)
        elements = []
        decoder_sink = decoder.get_static_pad("sink")
        if parser_name:
            parser = make(Gst, parser_name, **({"config_interval": -1} if media_type in {"video/x-h264", "video/x-h265"} else {}))
            elements.append(parser)
            caps_pad = parser.get_static_pad("src")
        else:
            # tsdemux already emits frame-aligned JPEG XS with depth and sampling.
            decoder.set_property("threads", self.settings.get("jpegxs_threads", 0))
            caps_pad = decoder_sink
        caps_pad.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, self.check_decoder_caps, decoder_sink)
        # SHM consumes system memory, while pixel format is negotiated by the decoder.
        output = make(Gst, "capsfilter", caps=Gst.Caps.from_string(
            "video/x-raw;video/x-raw(format:Interlaced),interlace-mode=alternate"))
        decoder.get_static_pad("src").add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, self.check_output_caps)
        return [*elements, decoder, output]

    def check_output_caps(self, pad, info):
        """Check that the decoder supplies a linear layout and preserves source precision."""
        Gst = self.Gst
        event = info.get_event()
        if event.type != Gst.EventType.CAPS:
            return Gst.PadProbeReturn.OK
        video = self.GstVideo.VideoInfo.new_from_caps(event.parse_caps())
        if video is None or video.size <= 0 or video.finfo.flags & self.GstVideo.VideoFormatFlags.TILED:
            message = "The decoder did not expose a linear video layout for SHM."
        else:
            fmt = video.finfo
            depth = max(fmt.depth[:fmt.n_components], default=0)
            chroma = self.encoded_chroma
            chroma_reduced = chroma is not None and (
                fmt.n_components < 3 or fmt.w_sub[1] > chroma[0] or fmt.h_sub[1] > chroma[1])
            if depth >= self.encoded_depth and not chroma_reduced:
                return Gst.PadProbeReturn.OK
            message = "The decoder reduced the source bit depth or chroma sampling."
        if self.hardware:
            self.decoder_rejected = True
        else:
            self.pad_error = WorkerDiagnostic("unsupported_format", message)
        self.wakeup.notify()
        return Gst.PadProbeReturn.DROP

    def audio_chain(self, structure):
        """Decode an announced AAC, MPEG Layer II or SMPTE 302M track to native-layout PCM."""
        Gst = self.Gst
        media_type = structure.get_name()
        version = structure.get_int("mpegversion")[1]
        if media_type == "audio/mpeg" and version in {2, 4}:
            codecs = ("aacparse", "avdec_aac")
        elif media_type == "audio/mpeg" and version == 1 and structure.get_int("layer")[1] in {0, 2}:
            # MPEG-TS may omit the layer. The parser reads it from the actual frame header.
            codecs = ("mpegaudioparse", "avdec_mp2float")
        elif media_type == "audio/x-smpte-302m":
            codecs = ("avdec_s302m",)
        else:
            raise WorkerDiagnostic("unsupported_format", f"Unsupported audio caps: {structure.to_string()}")
        caps = Gst.Caps.from_string(f"audio/x-raw,format=F32LE,rate={AUDIO_RATE},layout=interleaved")
        return [*(make(Gst, factory) for factory in codecs), make(Gst, "audioconvert"),
                make(Gst, "audioresample"), make(Gst, "capsfilter", caps=caps)]

    def attach_branch(self, pad, endpoint, elements):
        """Link and activate a dynamic branch before the streaming thread submits data."""
        Gst = self.Gst
        limit = VIDEO_SAMPLES if endpoint == "video" else AUDIO_SAMPLES
        sink = make(Gst, "appsink", emit_signals=True, sync=False, **{"async": False}, max_buffers=limit,
                    wait_on_eos=False, enable_last_sample=False)
        sink.connect("new-sample", self.wakeup.on_sample)
        jpegxs_startup = self.buffer_jpegxs_startup and endpoint == "video" and self.decoder == "svtjpegxsdec"
        queue = make(Gst, "queue", max_size_buffers=128 if jpegxs_startup else DECODE_QUEUE_BUFFERS,
                     max_size_bytes=64 * 1024 * 1024 if jpegxs_startup else 0,
                     max_size_time=2_000_000_000 if jpegxs_startup else DECODE_QUEUE_NS)
        chain = [queue, *elements, sink]
        link_chain(self.pipeline, *chain)
        if pad.link(queue.get_static_pad("sink")) != Gst.PadLinkReturn.OK:
            raise WorkerDiagnostic("unsupported_format", "Cannot link a selected MPEG-TS track.")
        for element in reversed(chain):
            if not element.sync_state_with_parent():
                raise WorkerDiagnostic("pipeline_error", "Cannot activate a decoded MPEG-TS track.")
        self.sinks[endpoint] = sink
        if jpegxs_startup:
            self.startup_video_queue = queue
        self.discontinuous.add(endpoint)

    def check_decoder_caps(self, pad, info, decoder_sink):
        """Record known source precision and reject profiles the hardware cannot accept."""
        Gst = self.Gst
        event = info.get_event()
        if event.type != Gst.EventType.CAPS:
            return Gst.PadProbeReturn.OK
        caps = event.parse_caps()
        structure = caps.get_structure(0)
        if structure.get_name() == "image/x-jxsc":
            self.encoded_depth = structure.get_int("depth")[1]
            sampling = structure.get_string("sampling") or ""
            self.encoded_chroma = CHROMA_SUBSAMPLING.get(sampling.removeprefix("YCbCr-"))
        else:
            self.encoded_depth = max((structure.get_value(key) for key in ("bit-depth-luma", "bit-depth-chroma")
                                      if structure.has_field(key)), default=0)
            self.encoded_chroma = CHROMA_SUBSAMPLING.get(structure.get_string("chroma-format"))
        if self.hardware and not decoder_sink.query_accept_caps(caps):
            self.decoder_rejected = True
            self.wakeup.notify()
            return Gst.PadProbeReturn.DROP
        return Gst.PadProbeReturn.OK

    def on_program_ready(self, demux):
        """Mark completion of the MPEG-TS program's initial pad list."""
        self.program_ready = True
        self.wakeup.notify()

    def on_pad_removed(self, demux, pad):
        """Refresh all A/V branches after a video or audio PID disappears."""
        if pad.get_name().startswith(("video_", "audio_")):
            self.program_changed = True
            self.wakeup.notify()

    async def receive(self):
        """Rebuild decoded branches, retaining the transport when it supports midstream recovery."""
        if not self.matroska:
            self.rejected_decoders.clear()
            self.software_fallbacks.clear()
            self.hardware_failures.clear()
        for key in ("video_codec", "decoder", "decoder_hardware", "decoder_fallback_reason"):
            self.metrics.pop(key, None)
        next_jpegxs_retry = 0
        while True:
            reason = None
            try:
                self.build_pipeline()
                reason = await self.forward()
            except WorkerDiagnostic as error:
                now = asyncio.get_running_loop().time()
                if self.hardware and error.code == "pipeline_error":
                    self.fallback("hardware_failed")
                    reason = "decoder_changed"
                elif (not self.matroska and self.decoder == "svtjpegxsdec" and error.code == "pipeline_error"
                      and str(error).split(" · ", 1)[0].rstrip(".") == "GStreamer svtjpegxsdec: gst-stream-error-quark/7"
                      and now >= next_jpegxs_retry):
                    # A damaged first picture can fail initialization before SVT can skip bad frames.
                    next_jpegxs_retry = now + DECODER_TIMEOUT
                    reason = "jpegxs_decode_error"
                else:
                    raise
            finally:
                self.close_pipeline()
                await self.reset(reason)
            if reason in self.transport_end_reasons:
                return reason
            if self.matroska:
                # A rebuilt Matroska demuxer needs the EBML and Tracks headers from a fresh connection.
                return reason

    def fallback(self, reason):
        """Skip the rejected hardware factory on the next decoder attempt."""
        self.rejected_decoders.add(self.decoder)
        self.hardware_failures[self.metrics["video_codec"]] = reason

    def check_decoder(self, *, eos_reason="program_changed"):
        """Return a restart reason for a changed program or a rejected hardware decoder."""
        if self.program_changed:
            return "program_changed"
        if self.pad_error:
            raise self.pad_error
        if self.decoder_rejected:
            self.fallback("hardware_unsupported")
            return "decoder_changed"
        if check_bus(self.Gst, self.pipeline, allow_eos=True):
            return eos_reason
        return None

    async def drain_decoder(self, now, first_packet):
        """Pull decoded samples and check that selected tracks keep advancing."""
        if not await drain_capture(self.wakeup, tuple(self.sinks.items()), self.ingest, now):
            return "program_changed"
        await self.open_generation(now)
        self.restore_video_queue()
        last_video = self.last_sample.get("video", first_packet)
        if last_video is not None and now >= last_video + DECODER_TIMEOUT:
            if self.hardware:
                self.fallback("hardware_timeout")
                return "decoder_changed"
            if self.last_sample.get("video") is None:
                codec = self.metrics.get("video_codec")
                if codec and self.video_pad_seen:
                    message = f"The incoming program delivered no decodable {codec} frames."
                elif not self.demux_av1:
                    message = "No supported MPEG-TS video track found. This GStreamer tsdemux cannot demultiplex AV1."
                else:
                    message = "No supported video track found in the selected container."
                raise WorkerDiagnostic("unsupported_format", message)
            return "video_timeout"
        recover_av = self.recover_incomplete_av and not self.matroska
        if self.generation is not None and now >= min(self.last_sample.values()) + self.signal_timeout:
            if now >= self.last_sample["video"] + self.signal_timeout:
                return "video_timeout"
            if not recover_av:
                return "audio_timeout"
            # Keep consuming TS while audio catches up so the receiver can resume on the same connection.
            self.frames.clear()
            self.discontinuous.update(self.sinks)
            self.generation_wait_since = now
            await self.reset("audio_timeout")
        # An announced audio track that never produces samples must not be silently omitted.
        if (self.generation is None and self.generation_wait_since is not None
                and now >= self.generation_wait_since + DECODER_TIMEOUT and "video" in self.last_sample):
            if recover_av:
                return "av_timeline_timeout"
            raise WorkerDiagnostic("unsupported_format", "The incoming program did not deliver a usable A/V timeline.")
        return None

    def decoder_deadline(self, first_packet):
        """Return the next video, A/V alignment or active signal timeout."""
        last_video = self.last_sample.get("video", first_packet)
        deadline = last_video + DECODER_TIMEOUT if last_video is not None else None
        if self.generation is not None:
            return min(deadline, min(self.last_sample.values()) + self.signal_timeout)
        if self.generation_wait_since is not None and "video" in self.last_sample:
            return min(deadline, self.generation_wait_since + DECODER_TIMEOUT)
        return deadline

    def restore_video_queue(self):
        """Restore live buffering after the decoder has caught up with the startup backlog."""
        queue = self.startup_video_queue
        if (queue is not None and self.generation is not None
                and queue.get_property("current-level-buffers") <= DECODE_QUEUE_BUFFERS // 4
                and queue.get_property("current-level-time") <= DECODE_QUEUE_NS // 4):
            queue.set_property("max-size-buffers", DECODE_QUEUE_BUFFERS)
            queue.set_property("max-size-time", DECODE_QUEUE_NS)
            queue.set_property("max-size-bytes", 0)
            self.startup_video_queue = None

    async def ingest(self, endpoint, sample, now):
        """Timestamp one decoded sample on the container's common running-time clock."""
        Gst = self.Gst
        buffer, caps = sample.get_buffer(), sample.get_caps()
        if self.matroska:
            # Matroska tracks are declared before the first cluster can produce samples.
            self.program_ready = True
        if buffer.has_flags(Gst.BufferFlags.GAP):
            return True
        previous = self.streams.get(endpoint)
        if previous is not None and previous[0] is not caps and not previous[0].is_equal(caps):
            await self.reset("video_format_changed" if endpoint == "video" else "audio_format_changed")
            self.generation_wait_since = now
            self.streams.clear()
            self.frames.clear()
            self.last_sample.clear()
            self.last_end.clear()
            self.discontinuous.update(self.sinks)
            previous = None
        is_video = endpoint == "video"
        if previous is None:
            description = describe_caps(caps, endpoint, video=is_video)
            self.streams[endpoint] = (caps, description)
            if is_video:
                self.video_info = self.GstVideo.VideoInfo.new_from_caps(caps)
                if self.video_info is None:
                    raise WorkerDiagnostic("unsupported_format", "Invalid decoded video layout.")
                self.video_layout = self.describe_video_layout()
        description = self.streams[endpoint][1]
        duration = None
        if buffer.duration in {0, Gst.CLOCK_TIME_NONE}:
            if is_video and description["framerate"] is not None:
                rate = description["framerate"]
                fields = 2 if description["interlace_mode"] == "alternate" else 1
                duration = Gst.SECOND * rate["fps_den"] // (fields * rate["fps_num"])
            elif not is_video:
                duration = Gst.SECOND * (buffer.get_size() // (PCM_SAMPLE_BYTES * description["channels"])) // description["sample_rate"]
        segment = sample.get_segment()
        if (segment.format != Gst.Format.TIME or buffer.pts == Gst.CLOCK_TIME_NONE or duration == 0
                or (duration is None and buffer.duration in {0, Gst.CLOCK_TIME_NONE})
                or segment.to_running_time(Gst.Format.TIME, buffer.pts) == Gst.CLOCK_TIME_NONE):
            self.metrics["timestamp_drops"] += 1
            self.discontinuous.add(endpoint)
            return True
        flags = sum(shared for bit, shared in self.flags if int(buffer.get_flags()) & bit) if is_video else 0
        # Pair decoded buffers by timestamp before mapping them for SHM.
        frame = from_gst_buffer(Gst, buffer, segment, video_flags=flags, payload=b"", duration=duration)
        old = self.last_end.get(endpoint)
        if old is not None:
            old_pts, old_end = old
            if frame.pts <= old_pts:
                self.metrics["timestamp_drops"] += 1
                self.discontinuous.add(endpoint)
                return old_pts - frame.pts < MAX_START_SKEW
            if frame.flags & DISCONT or frame.pts > old_end + 10_000_000:
                self.metrics["capture_discontinuities"] += 1
                self.discontinuous.add(endpoint)
        self.last_end[endpoint] = (frame.pts, frame.pts + frame.duration)
        self.last_sample[endpoint] = now
        if self.generation is None:
            self.frames[endpoint] = (frame, sample)
        else:
            self.write(endpoint, frame, sample)
        return True

    def describe_video_layout(self):
        """Cache the active row geometry of recognized linear video planes."""
        info = self.video_info
        plane_formats = LINEAR_VIDEO_PLANES.get(info.finfo.name, ())
        modes = self.GstVideo.VideoInterlaceMode
        if len(plane_formats) != info.finfo.n_planes or info.interlace_mode not in {modes.PROGRESSIVE, modes.INTERLEAVED}:
            return ()
        return tuple(sorted(
            (info.offset[plane], plane, info.stride[plane],
             ((info.width + x - 1) // x) * group_bytes, (info.height + y - 1) // y)
            for plane, (x, y, group_bytes) in enumerate(plane_formats)
        ))

    def direct_video_payload(self, meta, data):
        """Borrow linear planes for the SHM writer when their bounds are valid."""
        try:
            planes = tuple(
                (offset, PackedRows(data, meta.offset[plane], meta.stride[plane],
                                    stride, row_bytes, height, stride * height))
                for offset, plane, stride, row_bytes, height in self.video_layout
            )
            return PlanarRows(planes, self.video_info.size)
        except ValueError:
            return None

    def canonical_video_buffer(self, buffer, meta):
        """Repack decoder-specific plane offsets and strides without changing pixels."""
        Gst = self.Gst
        info = self.video_info
        size = buffer.get_size()
        if meta is None:
            if size == info.size:
                return buffer
            raise WorkerDiagnostic("unsupported_format", "Decoded video has no canonical layout or plane metadata.")

        planes = info.finfo.n_planes
        if (meta.n_planes != planes or meta.format != info.finfo.format
                or meta.width < info.width or meta.height < info.height):
            raise WorkerDiagnostic("unsupported_format", "Decoded video plane metadata differs from the negotiated format.")
        if (size == info.size and meta.offset[:planes] == info.offset[:planes]
                and meta.stride[:planes] == info.stride[:planes]):
            return buffer

        canonical = Gst.Buffer.new_allocate(None, info.size, None)
        if canonical is None:
            raise WorkerDiagnostic("pipeline_error", "Cannot allocate a canonical Decoded video frame.")
        canonical.memset(0, 0, info.size)
        ok, source = self.GstVideo.VideoFrame.map(info, buffer, Gst.MapFlags.READ)
        if not ok:
            raise WorkerDiagnostic("unsupported_format", "Cannot map decoded video planes.")
        try:
            ok, target = self.GstVideo.VideoFrame.map(info, canonical, Gst.MapFlags.WRITE)
            if not ok:
                raise WorkerDiagnostic("pipeline_error", "Cannot map canonical Decoded video planes.")
            try:
                if not target.copy(source):
                    raise WorkerDiagnostic("unsupported_format", "Cannot copy decoded video planes.")
            finally:
                target.unmap()
        finally:
            source.unmap()
        return canonical

    async def open_generation(self, now):
        """Publish only a coherent video frame and all selected audio tracks."""
        if (self.generation is not None or not self.program_ready or "video" not in self.frames
                or self.frames.keys() != self.sinks.keys()):
            return
        times = [frame.pts for frame, _ in self.frames.values()]
        if max(times) - min(times) > MAX_START_SKEW or any(now - seen > self.signal_timeout for seen in self.last_sample.values()):
            return
        video = self.streams["video"][1]
        tracks = [key for key in sorted(self.frames) if key != "video"]
        audio, audio_buffers = self.build_mono_outputs(tracks)
        size = validate_caps(video, audio)["video"][1]
        audio_bytes = sum(ring_size(*dimensions) for dimensions in audio_buffers.values())
        video_slots = min(8, (MAX_BYTES - audio_bytes - HEADER.size) // (size + SLOT.size))
        if video_slots < 2:
            raise WorkerDiagnostic("unsupported_format", "The decoded program exceeds the SHM allocation limit.")
        buffers = {"video": (video_slots, size), **audio_buffers}
        self.generation = self.context.create_shm_generation("out", video=video, audio=audio, buffers=buffers)
        for endpoint in tuple(self.frames):
            self.write(endpoint, *self.frames.pop(endpoint))
        await self.generation.publish()
        self.metrics["generation"] = self.generation.generation
        self.metrics["video_shm_format"] = video["format"]
        self.metrics["audio_tracks"] = len(tracks)
        self.metrics["audio_channels"] = len(audio)
        self.metrics.pop("capture_reset_reason", None)
        status = self.context.status_snapshot()
        status.update(state="running", metrics=dict(self.metrics))
        await self.context.publish_status(status)

    def build_mono_outputs(self, tracks):
        """Assign ordered mono endpoints and record each decoded track's channel positions."""
        mono_caps = self.Gst.Caps.from_string(
            f"audio/x-raw,format=F32LE,rate={AUDIO_RATE},channels=1,layout=interleaved")
        audio, buffers = [], {}
        self.audio_endpoints.clear()
        for track in tracks:
            channels = self.streams[track][1]["channels"]
            if channels < 1:
                raise WorkerDiagnostic("unsupported_format", "The decoded audio track has no valid channels.")
            samples = AUDIO_TRACK_SLOT_BYTES // (channels * PCM_SAMPLE_BYTES)
            dimensions = (AUDIO_RING_SLOTS, samples * PCM_SAMPLE_BYTES)
            endpoints = tuple(f"{track}-ch-{index:02d}" for index in range(1, channels + 1))
            self.audio_endpoints[track] = endpoints
            for index, endpoint in enumerate(endpoints, start=1):
                description = describe_caps(mono_caps, endpoint, video=False)
                description["source_track"] = {"track_id": track, "channel_index": index, "channel_count": channels}
                description["channel_labels"] = [f"{track} · {index}"]
                audio.append(description)
                buffers[endpoint] = dimensions
        return audio, buffers

    def write(self, endpoint, frame, sample):
        """Map the source buffer and account for complete decoded blocks."""
        buffer = sample.get_buffer()
        if endpoint == "video":
            complete = self.write_video(frame, buffer)
            counter = "video_frames"
        else:
            with buffer.map(self.Gst.MapFlags.READ) as mapping:
                complete = self.write_audio(endpoint, frame, mapping.data)
            counter = "audio_buffers"
        self.metrics[counter if complete else "shm_drops"] += 1

    def write_video(self, frame, buffer):
        """Borrow decoded video bytes or repack planes when their layout requires it."""
        info = self.video_info
        meta = self.GstVideo.buffer_get_video_meta(buffer)
        planes = info.finfo.n_planes
        if (self.video_layout and meta is not None and buffer.n_memory() == 1
                and meta.n_planes == planes and meta.format == info.finfo.format
                and meta.width == info.width and meta.height == info.height
                and all(stride > 0 for stride in meta.stride[:planes])
                and (meta.offset[:planes] != info.offset[:planes]
                     or meta.stride[:planes] != info.stride[:planes])):
            with buffer.map(self.Gst.MapFlags.READ) as mapping:
                payload = self.direct_video_payload(meta, mapping.data)
                if payload is not None:
                    return self.commit_frame("video", frame, payload)
        buffer = self.canonical_video_buffer(buffer, meta)
        with buffer.map(self.Gst.MapFlags.READ) as mapping:
            return self.commit_frame("video", frame, mapping.data)

    def write_audio(self, track, frame, data):
        """Write mono channels with the source block's timing and independent ring losses."""
        endpoints = self.audio_endpoints[track]
        channels = len(endpoints)
        if not data or len(data) % (PCM_SAMPLE_BYTES * channels):
            raise WorkerDiagnostic("unsupported_format", "The decoder returned an incomplete PCM sample frame.")
        samples = memoryview(data).cast("I")
        if track in self.discontinuous:
            self.discontinuous.discard(track)
            frame = replace(frame, flags=frame.flags | DISCONT)
        complete = True
        for index, endpoint in enumerate(endpoints):
            committed = self.commit_frame(endpoint, frame, samples[index::channels].tobytes())
            complete = complete and committed
        return complete

    def commit_frame(self, endpoint, frame, data):
        """Commit one SHM sample without blocking on other nodes' readers."""
        flags = frame.flags | DISCONT if endpoint in self.discontinuous else frame.flags
        if data is not frame.data or flags != frame.flags:
            frame = replace(frame, data=data, flags=flags)
        if self.generation.write(endpoint, frame):
            self.discontinuous.discard(endpoint)
            return True
        self.discontinuous.add(endpoint)
        return False

    async def reset(self, reason=None):
        """Withdraw the previous media contract before waiting for the next signal."""
        if self.generation is not None:
            await self.generation.close()
            self.generation = None
            self.metrics["signal_losses"] += 1
        self.audio_endpoints.clear()
        for key in ("generation", "audio_tracks", "audio_channels", "video_shm_format"):
            self.metrics.pop(key, None)
        if reason:
            self.metrics["capture_reset_reason"] = reason
        if not self.context.cancelled.is_set():
            status = self.context.status_snapshot()
            if status["state"] == "running":
                status.update(state="waiting_signal", metrics=dict(self.metrics))
                await self.context.publish_status(status, transition_message=CAPTURE_RESET_MESSAGES.get(reason))

    def close_pipeline(self):
        """Stop the decoder and release its GStreamer branch references."""
        if self.pipeline is not None:
            self.frames.clear()
            self.wakeup.unwatch_bus(self.pipeline)
            self.pipeline.set_state(self.Gst.State.NULL)
            self.pipeline = None
            self.sinks.clear()
            self.app = None
            self.startup_video_queue = None

    async def get_status(self):
        """Report decode selection and propagate terminal errors to the supervisor."""
        if getattr(self, "task", None) is not None and self.task.done():
            self.task.result()
        status = await super().get_status()
        status["metrics"] = dict(getattr(self, "metrics", {}))
        return status

    async def stop(self):
        """Cancel receiving before releasing the decoder and transport resources."""
        if getattr(self, "task", None) is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None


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
            self.set_listener_stage("listening")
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

    def set_listener_stage(self, stage):
        """Publish each changed Listener stage using messages owned by this node."""
        previous = self.metrics.get("srt_listener_stage")
        if previous == stage or (stage == "caller_rejected" and previous != "listening"):
            return
        self.metrics["srt_listener_stage"] = stage
        self.context.journal_event("srt-input.listener", "SRT Listener", LISTENER_MESSAGES[stage])

    def on_listener_stage(self, source, stage):
        """Ignore stage notifications queued by an SRT source already replaced on the event loop."""
        if source == self.source:
            self.set_listener_stage(stage)

    def accept_caller(self, source, address, stream_id):
        """Apply the optional Listener Stream ID filter on the SRT callback thread."""
        accepted = stream_id == self.settings["stream_id"]
        if not accepted and self.metrics.get("srt_listener_stage") == "listening":
            self.loop.call_soon_threadsafe(self.on_listener_stage, source, "caller_rejected")
        return accepted

    def on_caller_added(self, source, _unused, address):
        """Report an accepted SRT handshake without publishing the caller's address."""
        self.loop.call_soon_threadsafe(self.on_listener_stage, source, "caller_connected")

    def input_elements(self):
        """Keep MPEG-TS packets and timing events on a single native GStreamer pipeline."""
        Gst = self.Gst
        if not self.matroska:
            self.packet_received = False
            source = self.make_source()
            source.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self.on_first_packet, source)
            queue = make(Gst, "queue", max_size_buffers=0, max_size_bytes=MPEGTS_QUEUE_BYTES, max_size_time=0)
            caps = make(Gst, "capsfilter", caps=Gst.Caps.from_string(MPEGTS_CAPS))
            return [source, caps, queue]
        self.app = make(Gst, "appsrc", caps=Gst.Caps.from_string("video/x-matroska"), is_live=True, emit_signals=True,
                        format=Gst.Format.BYTES, block=False, max_bytes=0, max_buffers=TS_BUFFERS)
        self.app.connect("need-data", self.wakeup.notify)
        return [self.app]

    def on_first_packet(self, pad, info, source):
        """Record initial packet arrival without a Python callback on every datagram."""
        self.packet_received = True
        if self.settings["mode"] == "listener":
            self.loop.call_soon_threadsafe(self.on_listener_stage, source, "receiving")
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
                        self.set_listener_stage("listen_failed")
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
                    self.set_listener_stage("listen_failed")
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
                    self.set_listener_stage("receiving")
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
