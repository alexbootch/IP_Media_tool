"""Receive MPEG-TS over SRT and publish decoded A/V through SHM."""

import asyncio
from dataclasses import replace
from ipaddress import ip_address
import re

from converter.node_sdk import ConfigError, DISCONT, NodeWorker, WorkerDiagnostic
from converter.node_sdk.gst_pipeline import check_bus, link_chain, make, play
from converter.node_sdk.gst_shm import describe_caps, from_gst_buffer, gst, validate_caps, video_flag_map
from converter.node_sdk.shm import HEADER, MAX_BYTES, SLOT, ring_size


SOFTWARE_DECODER = "avdec_h264"
HARDWARE_DECODER = "nvh264dec"
RECONNECT_DELAY = 1
DECODER_TIMEOUT = 10
MAX_START_SKEW = 250_000_000
TS_BUFFERS = 64
AUDIO_RING = (16, 256 * 1024)
MAX_AUDIO_TRACKS = 16
HOSTNAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def receiver_address(address):
    """Normalize a literal IP or validate the configured bare hostname."""
    try:
        return str(ip_address(address))
    except ValueError:
        if not all(HOSTNAME.fullmatch(label) for label in address.removesuffix(".").split(".")):
            raise ConfigError("invalid_config", "Invalid SRT host or IP address.") from None
        return address


class Worker(NodeWorker):
    """Own a reconnecting SRT socket and a separately replaceable decoding pipeline."""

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

    async def start(self):
        """Initialize GStreamer and begin receiving without requiring an available sender."""
        self.task = self.transport = self.pipeline = self.generation = None
        self.settings = self.context.config["settings"]
        self.Gst = gst()
        self.flags = video_flag_map()
        from gi.repository import GstVideo

        self.GstVideo = GstVideo
        self.signal_timeout = max(3, self.settings.get("latency_ms", 125) / 1000 + 2)
        self.metrics = dict.fromkeys(("video_frames", "audio_buffers", "shm_drops", "signal_losses",
                                      "capture_discontinuities", "timestamp_drops", "srt_reconnects",
                                      "decoder_fallbacks"), 0)
        await self.context.set_state("waiting_signal")
        self.task = asyncio.create_task(self.consume())

    def build_transport(self):
        """Open one SRT connection and expose bounded TS buffers independently of decoding."""
        Gst = self.Gst
        address = receiver_address(self.settings["address"])
        port = self.settings["port"]
        listener = self.settings["mode"] == "listener"
        host = f"[{address}]" if ":" in address else address
        uri = f"srt://:{port}?mode=listener" if listener else f"srt://{host}:{port}?mode=caller"
        self.transport = Gst.Pipeline.new("srt-transport")
        self.source = make(Gst, "srtsrc", uri=uri, wait_for_connection=True,
                           latency=self.settings.get("latency_ms", 125), poll_timeout=200,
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

    def build_pipeline(self):
        """Build a fresh TS demuxer without reopening the transport connection."""
        Gst = self.Gst
        self.sinks, self.streams, self.frames, self.last_sample, self.last_end = {}, {}, {}, {}, {}
        self.discontinuous = set()
        self.program_ready = self.program_changed = False
        self.pad_error = self.video_info = self.generation_wait_since = None
        self.decoder_rejected = False
        self.video_pad_seen = False
        self.pipeline = Gst.Pipeline.new("srt-decode")
        self.app = make(Gst, "appsrc", caps=Gst.Caps.from_string("video/mpegts,systemstream=true"),
                        is_live=True, format=Gst.Format.TIME, block=False, max_bytes=0, max_buffers=TS_BUFFERS)
        demux = make(Gst, "tsdemux")
        link_chain(self.pipeline, self.app, demux)
        demux.connect("pad-added", self.link_pad)
        demux.connect("pad-removed", self.on_pad_removed)
        demux.connect("no-more-pads", self.on_program_ready)
        play(Gst, self.pipeline)

    def link_pad(self, demux, pad):
        """Build a bounded branch for the H.264 video PID or each AAC audio PID."""
        kind = pad.get_name().split("_", 1)[0]
        if kind not in {"video", "audio"}:
            return
        caps = pad.get_current_caps() or pad.query_caps(None)
        if caps is None or caps.is_empty() or caps.is_any():
            self.pad_error = "MPEG-TS pad has no media caps."
            return
        structure = caps.get_structure(0)
        if self.program_ready:
            self.program_changed = True
            return
        hardware_branch = False
        try:
            if kind == "video":
                if structure.get_name() != "video/x-h264" or self.video_pad_seen:
                    raise WorkerDiagnostic("unsupported_format", "SRT Input requires one H.264 video track.")
                endpoint = "video"
                self.video_pad_seen = True
                hardware_branch = self.decoder == HARDWARE_DECODER
                elements = self.video_chain()
            else:
                if structure.get_name() != "audio/mpeg" or structure.get_int("mpegversion")[1] not in {2, 4}:
                    raise WorkerDiagnostic("unsupported_format", "SRT Input requires AAC audio tracks.")
                if sum(key != "video" for key in self.sinks) >= MAX_AUDIO_TRACKS:
                    raise WorkerDiagnostic("unsupported_format", "SRT Input supports up to 16 AAC tracks.")
                endpoint = "audio-" + pad.get_name().rsplit("_", 1)[-1]
                elements = self.audio_chain()
            self.attach_branch(pad, endpoint, elements)
        except WorkerDiagnostic as error:
            if hardware_branch:
                self.decoder_rejected = True
            else:
                self.pad_error = str(error)
        except (AttributeError, TypeError, ValueError, RuntimeError):
            if hardware_branch:
                self.decoder_rejected = True
            else:
                self.pad_error = "Cannot initialize a decoded SRT branch."

    def video_chain(self):
        """Decode H.264 and negotiate packed system-memory video for SHM."""
        Gst = self.Gst
        parser = make(Gst, "h264parse", config_interval=-1)
        decoder = make(Gst, self.decoder)
        if self.decoder != SOFTWARE_DECODER:
            parser.get_static_pad("src").add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM,
                                                   self.check_decoder_caps, decoder.get_static_pad("sink"))
        caps = Gst.Caps.from_string("video/x-raw,format=UYVY;video/x-raw(format:Interlaced),format=UYVY,interlace-mode=alternate")
        return [parser, decoder, make(Gst, "videoconvert"), make(Gst, "capsfilter", caps=caps)]

    def audio_chain(self):
        """Decode each AAC track to interleaved float PCM at its native rate and layout."""
        Gst = self.Gst
        caps = Gst.Caps.from_string("audio/x-raw,format=F32LE,layout=interleaved")
        return [make(Gst, "aacparse"), make(Gst, "avdec_aac"), make(Gst, "audioconvert"),
                make(Gst, "capsfilter", caps=caps)]

    def attach_branch(self, pad, endpoint, elements):
        """Link and activate a dynamic branch before the streaming thread submits data."""
        Gst = self.Gst
        limit = 4 if endpoint == "video" else 16
        sink = make(Gst, "appsink", sync=False, **{"async": False}, max_buffers=limit,
                    wait_on_eos=False, enable_last_sample=False)
        queue = make(Gst, "queue", max_size_buffers=32, max_size_bytes=0, max_size_time=500_000_000)
        chain = [queue, *elements, sink]
        link_chain(self.pipeline, *chain)
        if pad.link(queue.get_static_pad("sink")) != Gst.PadLinkReturn.OK:
            raise WorkerDiagnostic("unsupported_format", "Cannot link a selected MPEG-TS track.")
        for element in reversed(chain):
            if not element.sync_state_with_parent():
                raise WorkerDiagnostic("pipeline_error", "Cannot activate a decoded MPEG-TS track.")
        self.sinks[endpoint] = sink
        self.discontinuous.add(endpoint)

    def check_decoder_caps(self, pad, info, decoder_sink):
        """Reject unsupported parsed H.264 caps before they reach the GPU decoder."""
        Gst = self.Gst
        event = info.get_event()
        if event.type == Gst.EventType.CAPS and not decoder_sink.query_accept_caps(event.parse_caps()):
            self.decoder_rejected = True
            return Gst.PadProbeReturn.DROP
        return Gst.PadProbeReturn.OK

    def on_program_ready(self, demux):
        """Mark completion of the MPEG-TS program's initial pad list."""
        self.program_ready = True

    def on_pad_removed(self, demux, pad):
        """Refresh all A/V branches after a video or audio PID disappears."""
        if pad.get_name().startswith(("video_", "audio_")):
            self.program_changed = True

    async def consume(self):
        """Retry SRT after disconnects and discard each old media generation."""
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

    async def receive(self):
        """Keep the SRT socket alive when replacing a rejected hardware decoder."""
        Gst = self.Gst
        self.decoder = SOFTWARE_DECODER
        if self.settings.get("hardware_decode", False):
            if Gst.ElementFactory.find(HARDWARE_DECODER) is not None:
                self.decoder = HARDWARE_DECODER
                self.metrics.pop("decoder_fallback_reason", None)
            else:
                self.fallback("hardware_unavailable")
        while True:
            self.metrics["decoder"] = self.decoder
            reason = None
            try:
                self.build_pipeline()
                reason = await self.forward()
            except WorkerDiagnostic as error:
                if (self.decoder == SOFTWARE_DECODER or not self.video_pad_seen
                        or error.code != "pipeline_error"):
                    raise
                self.fallback("hardware_failed")
                reason = "decoder_changed"
            finally:
                self.close_pipeline()
                await self.reset(reason)
            if reason in {"srt_disconnected", "srt_transport_timeout"}:
                return reason

    def fallback(self, reason):
        """Select software decoding and expose a stable reason without leaking endpoints."""
        self.decoder = SOFTWARE_DECODER
        self.metrics["decoder"] = SOFTWARE_DECODER
        self.metrics["decoder_fallback_reason"] = reason
        self.metrics["decoder_fallbacks"] += 1

    async def forward(self):
        """Feed TS into the decoder, retire stale generations and detect stalled decode."""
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
            if self.program_changed:
                return "srt_program_changed"
            if self.pad_error:
                raise WorkerDiagnostic("unsupported_format", self.pad_error)
            if self.decoder_rejected:
                self.fallback("hardware_unsupported")
                return "decoder_changed"
            if check_bus(Gst, self.pipeline, allow_eos=True):
                return "srt_program_changed"
            available = TS_BUFFERS - self.app.get_property("current-level-buffers")
            for _ in range(min(32, available)):
                sample = self.transport_sink.emit("try-pull-sample", 0)
                if sample is None:
                    break
                if self.app.emit("push-buffer", sample.get_buffer()) != Gst.FlowReturn.OK:
                    raise WorkerDiagnostic("pipeline_error", "The SRT demuxer stopped accepting TS buffers.")
                if first_packet is None and self.settings["mode"] == "listener":
                    self.metrics["srt_listener_stage"] = "receiving"
                first_packet = now if first_packet is None else first_packet
                last_packet = now
                if self.generation_wait_since is None:
                    self.generation_wait_since = now
            if available > 0 and last_packet is not None and now - last_packet > self.signal_timeout:
                return "srt_transport_timeout"
            sinks = tuple(self.sinks.items())
            for endpoint, sink in sinks:
                for _ in range(4):
                    sample = sink.emit("try-pull-sample", 0)
                    if sample is None:
                        break
                    if not await self.ingest(endpoint, sample, now):
                        return "srt_program_changed"
            await self.open_generation(now)
            last_video = self.last_sample.get("video", first_packet)
            if last_video is not None and now - last_video > DECODER_TIMEOUT:
                if self.decoder != SOFTWARE_DECODER and self.video_pad_seen:
                    self.fallback("hardware_timeout")
                    return "decoder_changed"
                if self.last_sample.get("video") is None:
                    raise WorkerDiagnostic("unsupported_format", "The MPEG-TS program delivered no decodable H.264 video.")
                return "video_timeout"
            if self.generation is not None and any(now - stamp > self.signal_timeout for stamp in self.last_sample.values()):
                return "audio_timeout" if now - self.last_sample["video"] <= self.signal_timeout else "video_timeout"
            # An announced audio track that never produces samples must not be silently omitted.
            if (self.generation is None and self.generation_wait_since is not None
                    and now - self.generation_wait_since > DECODER_TIMEOUT and "video" in self.last_sample):
                raise WorkerDiagnostic("unsupported_format", "The MPEG-TS program did not deliver a usable A/V timeline.")
            await asyncio.sleep(0.002)

    async def ingest(self, endpoint, sample, now):
        """Copy one decoded sample on the common MPEG-TS running-time clock."""
        Gst = self.Gst
        buffer, caps = sample.get_buffer(), sample.get_caps()
        if buffer.has_flags(Gst.BufferFlags.GAP):
            return True
        previous = self.streams.get(endpoint)
        if previous is not None and not previous[0].is_equal(caps):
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
        description = self.streams[endpoint][1]
        duration = None
        if buffer.duration in {0, Gst.CLOCK_TIME_NONE}:
            if is_video and description["framerate"] is not None:
                rate = description["framerate"]
                fields = 2 if description["interlace_mode"] == "alternate" else 1
                duration = Gst.SECOND * rate["fps_den"] // (fields * rate["fps_num"])
            elif not is_video:
                duration = Gst.SECOND * (buffer.get_size() // (4 * description["channels"])) // description["sample_rate"]
        segment = sample.get_segment()
        if (segment.format != Gst.Format.TIME or buffer.pts == Gst.CLOCK_TIME_NONE or duration == 0
                or (duration is None and buffer.duration in {0, Gst.CLOCK_TIME_NONE})
                or segment.to_running_time(Gst.Format.TIME, buffer.pts) == Gst.CLOCK_TIME_NONE):
            self.metrics["timestamp_drops"] += 1
            self.discontinuous.add(endpoint)
            return True
        flags = sum(shared for bit, shared in self.flags if int(buffer.get_flags()) & bit) if is_video else 0
        payload = self.video_payload(buffer) if is_video else None
        frame = from_gst_buffer(Gst, buffer, segment, video_flags=flags, payload=payload, duration=duration)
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
            self.frames[endpoint] = frame
        else:
            self.write(endpoint, frame)
        return True

    def video_payload(self, buffer):
        """Normalize padded UYVY rows to the SDK's canonical system-memory layout."""
        info = self.video_info
        meta = self.GstVideo.buffer_get_video_meta(buffer)
        if meta is None or (meta.offset[0] == 0 and meta.stride[0] == info.stride[0]):
            if buffer.get_size() == info.size:
                return None
            if meta is None:
                raise WorkerDiagnostic("unsupported_format", "SRT video has no canonical stride metadata.")
        rows = (info.height + 1) // 2 if info.interlace_mode == self.GstVideo.VideoInterlaceMode.ALTERNATE else info.height
        offset, stride, target = meta.offset[0], meta.stride[0], info.stride[0]
        row_bytes = ((info.width + 1) // 2) * 4
        if (meta.n_planes != 1 or min(stride, target) < row_bytes or offset < 0
                or offset + stride * (rows - 1) + row_bytes > buffer.get_size() or target * rows > info.size):
            raise WorkerDiagnostic("unsupported_format", "Invalid decoded SRT video stride.")
        payload = bytearray(info.size)
        with buffer.map(self.Gst.MapFlags.READ) as mapped:
            for row in range(rows):
                start, end = offset + row * stride, row * target
                payload[end:end + row_bytes] = mapped.data[start:start + row_bytes]
        return bytes(payload)

    async def open_generation(self, now):
        """Publish only a coherent video frame and all selected AAC tracks."""
        if (self.generation is not None or not self.program_ready or "video" not in self.frames
                or self.frames.keys() != self.sinks.keys()):
            return
        times = [frame.pts for frame in self.frames.values()]
        if max(times) - min(times) > MAX_START_SKEW or any(now - seen > self.signal_timeout for seen in self.last_sample.values()):
            return
        video = self.streams["video"][1]
        audio = [self.streams[key][1] for key in sorted(self.frames) if key != "video"]
        size = validate_caps(video, audio)["video"][1]
        audio_bytes = len(audio) * ring_size(*AUDIO_RING)
        video_slots = min(8, (MAX_BYTES - audio_bytes - HEADER.size) // (size + SLOT.size))
        if video_slots < 2:
            raise WorkerDiagnostic("unsupported_format", "The decoded SRT program exceeds the SHM allocation limit.")
        buffers = {"video": (video_slots, size), **{item["endpoint_id"]: AUDIO_RING for item in audio}}
        self.generation = self.context.create_shm_generation("out", video=video, audio=audio, buffers=buffers)
        for endpoint, frame in self.frames.items():
            self.write(endpoint, frame)
        self.frames.clear()
        await self.generation.publish()
        self.metrics["generation"] = self.generation.generation
        self.metrics["audio_tracks"] = len(audio)
        self.metrics.pop("capture_reset_reason", None)
        status = self.context.status_snapshot()
        status.update(state="running", metrics=dict(self.metrics))
        await self.context.publish_status(status)

    def write(self, endpoint, frame):
        """Commit one SHM sample without blocking on other nodes' readers."""
        if endpoint in self.discontinuous:
            frame = replace(frame, flags=frame.flags | DISCONT)
        if self.generation.write(endpoint, frame):
            self.discontinuous.discard(endpoint)
            self.metrics["video_frames" if endpoint == "video" else "audio_buffers"] += 1
        else:
            self.discontinuous.add(endpoint)
            self.metrics["shm_drops"] += 1

    async def reset(self, reason=None):
        """Withdraw the previous media contract before waiting for the next signal."""
        if self.generation is not None:
            await self.generation.close()
            self.generation = None
            self.metrics["signal_losses"] += 1
        for key in ("generation", "audio_tracks"):
            self.metrics.pop(key, None)
        if reason:
            self.metrics["capture_reset_reason"] = reason
        if not self.context.cancelled.is_set():
            status = self.context.status_snapshot()
            if status["state"] == "running":
                status.update(state="waiting_signal", metrics=dict(self.metrics))
                await self.context.publish_status(status)

    def close_pipeline(self):
        """Stop the decoder and release its GStreamer branch references."""
        if self.pipeline is not None:
            self.pipeline.set_state(self.Gst.State.NULL)
            self.pipeline = None
            self.sinks.clear()
            self.app = None

    async def get_status(self):
        """Report decode selection and propagate terminal errors to the supervisor."""
        if getattr(self, "task", None) is not None and self.task.done():
            self.task.result()
        status = await super().get_status()
        status["metrics"] = dict(getattr(self, "metrics", {}))
        return status

    async def stop(self):
        """Cancel receiving before releasing the decoder, socket and SHM."""
        if getattr(self, "task", None) is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
