"""Publish one SHM A/V generation as an independently configured NDI source."""

import asyncio
from contextlib import ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile

from converter.node_sdk import ConfigError, DISCONT, NodeWorker, WorkerDiagnostic
from converter.node_sdk.gst_pipeline import check_bus, link_chain, make, play, set_enum
from converter.node_sdk.gst_shm import BorrowedVideo, gst, to_gst_buffer, video_flag_map, video_slot_wrapper
from converter.node_sdk.shm_wakeup import ShmWakeup

from .ndi_config import send_config

if os.name == "nt":
    from .windows_bus import WindowsCaptureWakeup as CaptureWakeup
else:
    from converter.node_sdk.capture_wakeup import CaptureWakeup


MAX_START_SKEW_NS = 250_000_000
PUSH_AHEAD_NS = 40_000_000
MAX_LATE_NS = 150_000_000
MEDIA_TIMEOUT = 5


PCM_BYTES = {"S16LE": 2, "S32LE": 4, "F32LE": 4}


def pad_pcm(data, sample_bytes, channels, capacity, offset):
    """Copy signed or float PCM into ordered slots and fill the rest with silence."""
    input_stride = channels * sample_bytes
    output_stride = capacity * sample_bytes
    frames, remainder = divmod(len(data), input_stride)
    if remainder:
        raise WorkerDiagnostic("transport_error", "Audio buffer contains an incomplete PCM frame.")
    output = bytearray(frames * output_stride)
    for byte_index in range(input_stride):
        target = offset * sample_bytes + byte_index
        output[target::output_stride] = data[byte_index::input_stride]
    return bytes(output)


class Worker(NodeWorker):
    """Own the sender, one independent reader and the current A/V clock mapping."""

    async def validate_config(self, config):
        """Validate the publication name, groups and Discovery Server before opening NDI."""
        settings = config["settings"]
        try:
            name = settings["ndi_name"]
            if not name.strip() or not name.isprintable():
                raise ConfigError("invalid_config", "Specify a printable NDI stream name.")
            send_config(settings)
        except ConfigError as error:
            return [{"code": error.code, "path": "settings", "message": str(error), "severity": "error"}]
        return []

    async def start(self):
        """Install private SDK settings before initializing this process's GStreamer."""
        self.task = self.pipeline = self.reader = self.ndi_config = None
        self.settings = self.context.config["settings"]
        self.metrics = dict.fromkeys(("video_buffers", "audio_buffers", "shm_borrowed_video", "shm_skipped", "startup_drops",
                                      "late_drops", "timestamp_drops"), 0)
        self.previous_config_dir = os.environ.get("NDI_CONFIG_DIR")
        self.ndi_config = tempfile.TemporaryDirectory(prefix="ip-media-ndi-output-")
        path = Path(self.ndi_config.name)
        (path / "ndi-config.v1.json").write_text(json.dumps(send_config(self.settings), ensure_ascii=False),
                                                 encoding="utf-8")
        os.environ["NDI_CONFIG_DIR"] = str(path)
        self.Gst = gst()
        self.wrap_video_slot = video_slot_wrapper()
        self.flags = video_flag_map()
        await self.context.set_state("waiting_source")

    async def on_contract(self, local_port_id, contract):
        """Replace the sender and its timeline on generation changes or source loss."""
        await self.close_media()
        for key in ("generation", "video_caps", "audio_input_channels", "audio_output_channels"):
            self.metrics.pop(key, None)
        if self.context.status_snapshot()["state"] != "waiting_source":
            await self.context.set_state("waiting_source")
        if contract is not None:
            self.reader = self.context.open_shm(contract)
            self.metrics["generation"] = contract["transport_generation"]
            self.task = asyncio.create_task(self.consume(contract))

    def make_source(self, description, maximum):
        """Expose the contract's fixed raw caps through a bounded live appsrc."""
        Gst = self.Gst
        return make(Gst, "appsrc", caps=Gst.Caps.from_string(description["caps"]),
                    is_live=True, format=Gst.Format.TIME, do_timestamp=False, block=False,
                    max_bytes=0, max_buffers=maximum)

    def build_pipeline(self, contract):
        """Combine compatible raw video and an interleaved float PCM bank for the NDI sender."""
        Gst = self.Gst
        video, tracks = contract["video"], contract["audio"]
        if (video is None or video["framerate"] is None or video["width"] % 2
                or video["interlace_mode"] not in {None, "progressive", "interleaved"}):
            raise WorkerDiagnostic("unsupported_format",
                                   "NDI needs fixed-rate progressive or interleaved video with an even width.")
        self.pipeline = Gst.Pipeline.new("ndi-playout")
        self.sink = make(Gst, "ndisink", ndi_name=self.settings["ndi_name"].strip(), sync=True, **{"async": False})
        combiner = make(Gst, "ndisinkcombiner")
        link_chain(self.pipeline, combiner, self.sink)
        app = self.make_source(video, 4)
        video_pad = combiner.get_static_pad("video")
        sink_pad = self.sink.get_static_pad("sink")
        chain = [app]
        if video["format"] != "UYVY" and not self.accepts_native_video(video, video_pad, sink_pad):
            caps = Gst.Caps.from_string("video/x-raw,format=UYVY")
            chain += [make(Gst, "videoconvert"), make(Gst, "capsfilter", caps=caps)]
        self.link_branch(video_pad, "video", chain)
        sources = {"video": (video["endpoint_id"], app, 4)}

        channels = sum(track["channels"] for track in tracks)
        sources.update(self.add_audio(tracks, combiner, channels))
        self.metrics.update(audio_input_channels=channels, audio_output_channels=channels)
        play(Gst, self.pipeline)
        return sources

    def accepts_native_video(self, video, video_pad, sink_pad):
        """Require a progressive 4:2:0 layout the loaded NDI sender accepts without repacking."""
        if (video["format"] not in {"NV12", "I420", "YV12"} or video["height"] % 2
                or video["interlace_mode"] != "progressive" or video_pad is None or sink_pad is None):
            return False
        caps = self.Gst.Caps.from_string(video["caps"])
        if any(not caps.can_intersect(pad.get_pad_template_caps()) for pad in (video_pad, sink_pad)):
            return False

        from gi.repository import GstVideo

        # SHM carries the canonical GstVideoInfo layout. NDI takes one base pointer and luma stride.
        info = GstVideo.VideoInfo.new_from_caps(caps)
        if info is None:
            return False
        y_stride = info.stride[0]
        if info.offset[0] != 0 or info.offset[1] != y_stride * info.height:
            return False
        if video["format"] == "NV12":
            return info.stride[1] == y_stride
        return (info.stride[1] * 2 == y_stride and info.stride[2] == info.stride[1]
                and info.offset[2] == info.offset[1] + info.stride[1] * (info.height // 2))

    def add_audio(self, tracks, combiner, channels):
        """Align distinct channel ranges by PTS before submitting one PCM bank to NDI."""
        Gst = self.Gst
        self.audio_padding = {}
        if not tracks:
            return {}

        sources = {}
        multiple = len(tracks) > 1
        bank_rate = tracks[0]["sample_rate"]
        if multiple:
            if any(track["format"] not in PCM_BYTES for track in tracks):
                raise WorkerDiagnostic("unsupported_format", "NDI multitrack audio requires S16LE, S32LE or F32LE PCM.")
            if any(track["sample_rate"] != bank_rate for track in tracks):
                bank_rate = 48000
            mixer = make(Gst, "audiomixer", ignore_inactive_pads=True)
            set_enum(mixer, "start-time-selection", "first")
            bank_caps = self.pcm_caps("F32LE", bank_rate, channels)
            self.link_branch(combiner.request_pad_simple("audio"), "audio", [mixer, make(Gst, "capsfilter", caps=bank_caps)])

        offset = 0
        for index, track in enumerate(tracks):
            kind = f"audio:{index}" if multiple else "audio"
            description = track
            fmt, rate, count = track["format"], track["sample_rate"], track["channels"]
            if multiple:
                description = {"caps": self.pcm_caps(fmt, rate, channels).to_string()}
                self.audio_padding[kind] = (PCM_BYTES[fmt], count, channels, offset)
            app = self.make_source(description, 12)
            chain = [app]
            if fmt != "F32LE":
                convert = make(Gst, "audioconvert")
                set_enum(convert, "dithering", "none")
                caps = Gst.Caps.from_string(description["caps"])
                caps.set_value("format", "F32LE")
                chain.extend([convert, make(Gst, "capsfilter", caps=caps)])
            if multiple:
                if rate != bank_rate:
                    chain.extend([make(Gst, "audioresample"), make(Gst, "capsfilter", caps=bank_caps)])
                pad = mixer.request_pad_simple("sink_%u")
            else:
                pad = combiner.request_pad_simple("audio")
            self.link_branch(pad, "audio", chain)
            sources[kind] = (track["endpoint_id"], app, 12)
            offset += count
        return sources

    def pcm_caps(self, fmt, rate, channels):
        """Describe ordered NDI slots with no inferred speaker positions."""
        return self.Gst.Caps.from_string(
            f"audio/x-raw,format={fmt},rate={rate},channels={channels},layout=interleaved,channel-mask=(bitmask)0")

    def link_branch(self, pad, kind, chain):
        """Link a complete branch to the combiner's dedicated audio or video pad."""
        link_chain(self.pipeline, *chain)
        if pad is None or chain[-1].get_static_pad("src").link(pad) != self.Gst.PadLinkReturn.OK:
            raise WorkerDiagnostic("unsupported_format", f"Cannot link the NDI {kind} branch to the sender.")

    def on_source_buffer(self, _pad, _info, wakeup):
        """Wake playout when appsrc dequeues a buffer and frees space."""
        wakeup.notify()
        return self.Gst.PadProbeReturn.OK

    async def consume(self, contract):
        """Watch SHM commits, bus messages and appsrc capacity for this generation."""
        sources = self.build_pipeline(contract)
        rate = contract["video"]["framerate"]
        picture_period = rate["fps_den"] / rate["fps_num"]
        wakeup = CaptureWakeup(self.Gst)
        with ExitStack() as cleanup:
            try:
                shm_wakeup = ShmWakeup(self.reader.rings.values(), wakeup.ready.set)
            except OSError as error:
                raise WorkerDiagnostic("transport_error", f"Cannot watch NDI input rings for commits: {error.strerror}.") from error
            cleanup.callback(shm_wakeup.close)
            wakeup.watch_bus(self.pipeline)
            cleanup.callback(wakeup.unwatch_bus, self.pipeline)
            for _, app, _ in sources.values():
                pad = app.get_static_pad("src")
                probe = pad.add_probe(self.Gst.PadProbeType.BUFFER, self.on_source_buffer, wakeup)
                cleanup.callback(pad.remove_probe, probe)
            await self.playout(sources, wakeup, picture_period)

    async def playout(self, sources, wakeup, picture_period):
        """Pace both streams on one output clock and wait until another frame can be fed."""
        Gst = self.Gst
        loop = asyncio.get_running_loop()
        started = loop.time()
        submitted = dict.fromkeys(sources, started)
        pending, last_pts = {}, {}
        discontinuous = set(sources)
        origin = anchor = None
        ready = False
        render_check_at = None
        while True:
            check_bus(Gst, self.pipeline)
            clock, base = self.pipeline.get_clock(), self.pipeline.get_base_time()
            now = max(0, clock.get_time() - base) if clock is not None and base not in (0, Gst.CLOCK_TIME_NONE) else None
            wall_time = loop.time()
            next_frame = None
            refill = False
            for kind, (endpoint, app, maximum) in sources.items():
                if kind not in pending and app.get_property("current-level-buffers") < maximum:
                    frame = self.reader.read(endpoint, newest=kind not in last_pts, wrap_video=self.wrap_video_slot)
                    if frame is not None:
                        pending[kind] = frame
                        self.metrics["shm_skipped"] += frame.skipped
                        if frame.skipped:
                            discontinuous.add(kind)
            if origin is None and now is not None and len(pending) == len(sources):
                first = min(pending, key=lambda kind: pending[kind].pts)
                earliest = pending[first].pts
                if max(frame.pts for frame in pending.values()) - earliest > MAX_START_SKEW_NS:
                    pending.pop(first)
                    self.metrics["startup_drops"] += 1
                    refill = True
                else:
                    origin, anchor = earliest, now + PUSH_AHEAD_NS
            if origin is not None and now is not None:
                for kind, frame in list(pending.items()):
                    scheduled = anchor + frame.pts - origin
                    due_in = scheduled - now - PUSH_AHEAD_NS
                    if due_in > 0:
                        due = wall_time + due_in / Gst.SECOND
                        next_frame = due if next_frame is None else min(next_frame, due)
                        continue
                    del pending[kind]
                    refill = True
                    if frame.pts < origin or frame.pts <= last_pts.get(kind, -1):
                        self.metrics["timestamp_drops"] += 1
                        discontinuous.add(kind)
                        continue
                    if scheduled < now - MAX_LATE_NS:
                        self.metrics["late_drops"] += 1
                        discontinuous.add(kind)
                        continue
                    if kind in discontinuous:
                        frame = replace(frame, flags=frame.flags | DISCONT)
                    self.push(kind, sources[kind][1], frame, origin, anchor)
                    if kind == "video" and not ready and render_check_at is None:
                        render_check_at = wall_time + max(0, scheduled - now) / Gst.SECOND
                    last_pts[kind] = frame.pts
                    discontinuous.discard(kind)
                    submitted[kind] = loop.time()
            if not ready:
                if self.sink.get_property("stats").get_value("rendered"):
                    caps = self.sink.get_static_pad("sink").get_current_caps()
                    self.metrics["video_caps"] = caps.to_string()
                    await self.context.set_state("running")
                    ready = True
            if ready:
                watchdog = min(submitted.values()) + MEDIA_TIMEOUT
                if loop.time() >= watchdog:
                    raise WorkerDiagnostic("timeout", "NDI sender stopped receiving timed media from SHM.")
            else:
                watchdog = started + MEDIA_TIMEOUT
                if loop.time() >= watchdog:
                    raise WorkerDiagnostic("timeout", "NDI sender did not render the first A/V buffers.")
            deadlines = [watchdog]
            if next_frame is not None:
                deadlines.append(next_frame)
            if not ready and render_check_at is not None:
                # The sender only reports its first render after the scheduled frame reaches the sink.
                if render_check_at <= wall_time:
                    render_check_at = wall_time + picture_period
                deadlines.append(render_check_at)
            if refill:
                wakeup.ready.set()
            frame = None  # Only pending frames and GStreamer should retain borrowed slots across waits.
            await wakeup.wait(min(deadlines))

    def push(self, kind, app, frame, origin, anchor):
        """Translate timestamps by the shared A/V offset and preserve video field flags."""
        Gst = self.Gst
        if padding := self.audio_padding.get(kind):
            frame = replace(frame, data=pad_pcm(frame.data, *padding))
        native = sum(bit for bit, shared in self.flags if frame.flags & shared) if kind == "video" else 0
        buffer = to_gst_buffer(Gst, frame, base=origin, video_flags=native)
        buffer.pts += anchor
        if buffer.dts != Gst.CLOCK_TIME_NONE:
            buffer.dts += anchor
        result = app.emit("push-buffer", buffer)
        if result != Gst.FlowReturn.OK:
            check_bus(Gst, self.pipeline)
            raise WorkerDiagnostic("pipeline_error", f"NDI {kind} appsrc push-buffer returned {result.value_nick}.")
        self.metrics["video_buffers" if kind == "video" else "audio_buffers"] += 1
        if kind == "video" and isinstance(frame.data, BorrowedVideo):
            self.metrics["shm_borrowed_video"] += 1

    async def get_status(self):
        """Report sending counters and forward a fatal media task error to the runtime."""
        if getattr(self, "task", None) is not None and self.task.done():
            self.task.result()
        status = await super().get_status()
        status["metrics"] = dict(getattr(self, "metrics", {}))
        return status

    async def close_media(self):
        """Stop pacing and release the sender and this reader's SHM mappings."""
        if getattr(self, "task", None) is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        try:
            if getattr(self, "pipeline", None) is not None:
                self.pipeline.set_state(self.Gst.State.NULL)
                self.pipeline = None
                self.sink = None
        finally:
            if getattr(self, "reader", None) is not None:
                self.reader.close()
                self.reader = None

    async def stop(self):
        """Release this node's media and discard its private NDI configuration."""
        try:
            await self.close_media()
        finally:
            if getattr(self, "ndi_config", None) is not None:
                self.ndi_config.cleanup()
                self.ndi_config = None
                if self.previous_config_dir is None:
                    os.environ.pop("NDI_CONFIG_DIR", None)
                else:
                    os.environ["NDI_CONFIG_DIR"] = self.previous_config_dir
