"""Play one raw A/V contract as SDI picture and embedded PCM on DeckLink."""

import asyncio
from contextlib import ExitStack
from dataclasses import replace
from fractions import Fraction
import os
import re

from converter.node_sdk import DISCONT, NodeWorker, WorkerDiagnostic
from converter.node_sdk.gst_pipeline import check_bus, decklink_id, link_chain, make, play, set_enum
from converter.node_sdk.gst_shm import BorrowedVideo, describe_caps, gst, to_gst_buffer, video_flag_map, video_slot_wrapper
from converter.node_sdk.shm_wakeup import ShmWakeup

if os.name == "nt":
    from .windows_bus import WindowsCaptureWakeup as CaptureWakeup
else:
    from converter.node_sdk.capture_wakeup import CaptureWakeup


PIXEL_FORMATS = {"UYVY": "8bit-yuv", "v210": "10bit-yuv"}
FRACTIONAL_RATES = {"2398": Fraction(24000, 1001), "2997": Fraction(30000, 1001),
                    "4795": Fraction(48000, 1001), "5994": Fraction(60000, 1001),
                    "9590": Fraction(96000, 1001), "11988": Fraction(120000, 1001)}
SD_RATES = {"ntsc": Fraction(30000, 1001), "ntsc2398": Fraction(24000, 1001),
            "ntsc-p": Fraction(30000, 1001), "pal": Fraction(25), "pal-p": Fraction(25)}
MAX_START_SKEW = 250_000_000
DECKLINK_CHANNELS = (2, 8, 16)


def audio_channel_counts(tracks):
    """Select the smallest DeckLink bank that can carry all source channels."""
    channels = 0
    for track in tracks:
        if (track["sample_rate"] != 48000 or track["format"] not in PCM_BYTES
                or track["layout"] != "interleaved" or track["channels"] < 1):
            raise WorkerDiagnostic("unsupported_format", "SDI output requires 48 kHz interleaved PCM.")
        channels += track["channels"]
    for capacity in DECKLINK_CHANNELS:
        if channels <= capacity:
            return channels, capacity
    raise WorkerDiagnostic("unsupported_format", f"DeckLink supports at most 16 audio channels; the contract has {channels}.")


def mode_rate(mode):
    """Translate the DeckLink mode nickname into its exact picture cadence."""
    base = mode.removesuffix("-widescreen")
    if base in SD_RATES:
        return SD_RATES[base]
    match = re.fullmatch(r"[0-9]+(?:x[0-9]+|k)?(?:dci)?([pi])([0-9]+)", base)
    if not match:
        raise WorkerDiagnostic("unsupported_format", "The DeckLink mode has no known picture cadence.")
    cadence = FRACTIONAL_RATES.get(match[2], Fraction(int(match[2])))
    return cadence / 2 if match[1] == "i" else cadence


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
    """Use one pipeline clock and one SHM-to-playout timestamp transform for both streams."""

    async def start(self):
        """Hold the reserved device identity and wait for the configured input contract."""
        self.pipeline = self.reader = self.task = None
        self.Gst = gst()
        self.wrap_video_slot = video_slot_wrapper()
        self.flags = video_flag_map()
        self.persistent_id = decklink_id(self.context, "output")
        self.settings = self.context.config["settings"]
        playout_delay_ms = self.settings.get("playout_delay_ms", 0)
        self.preroll = playout_delay_ms * self.Gst.MSECOND
        self.metrics = {"video_buffers": 0, "audio_buffers": 0, "shm_borrowed_video": 0, "late_drops": 0,
                        "timestamp_drops": 0, "shm_skipped": 0, "startup_drops": 0, "playout_delay_ms": playout_delay_ms}
        await self.context.set_state("waiting_source")

    async def on_contract(self, local_port_id, contract):
        """Tear down both branches at a generation boundary before binding a new reader."""
        await self.stop()
        for key in ("generation", "video_caps", "audio_caps", "audio_input_channels", "audio_output_channels"):
            self.metrics.pop(key, None)
        if self.context.status_snapshot()["state"] != "waiting_source":
            await self.context.set_state("waiting_source")
        if contract is not None:
            self.reader = self.context.open_shm(contract)
            self.metrics["generation"] = contract["transport_generation"]
            self.task = asyncio.create_task(self.consume(contract))

    def target_caps(self, sink, source_colorimetry):
        """Select fixed DeckLink caps for the requested mode and source colorimetry."""
        from gi.repository import GstVideo

        Gst = self.Gst
        mode = self.settings["mode"]
        set_enum(sink, "mode", mode)
        set_enum(sink, "video-format", PIXEL_FORMATS[self.settings.get("video_format", "UYVY")])
        rate = mode_rate(mode)
        cadence = Gst.Caps.from_string(f"video/x-raw,framerate={rate.numerator}/{rate.denominator}")
        target = sink.get_static_pad("sink").query_caps(cadence)
        if target.is_empty() or target.is_any():
            raise WorkerDiagnostic("unsupported_format", f"DeckLink did not expose output caps for {mode}.")

        # A structure without colorimetry may intersect any filter, but it does not advertise HDR support.
        advertised = Gst.Caps.new_empty()
        for index in range(target.get_size()):
            if target.get_structure(index).has_field("colorimetry"):
                advertised.append(target.copy_nth(index))
        color_filter = Gst.Caps.new_empty_simple("video/x-raw")

        if source_colorimetry:
            color = GstVideo.VideoColorimetry()
            if color.from_string(source_colorimetry):
                source_colorimetry = color.to_string() or source_colorimetry
            color_filter.set_value("colorimetry", source_colorimetry)
            matching = advertised.intersect(color_filter)
            if matching.is_fixed():
                return matching
            if not matching.is_empty():
                raise WorkerDiagnostic("unsupported_format",
                                       f"DeckLink output caps for {mode} and {source_colorimetry} are ambiguous.")
            if color.transfer in (GstVideo.VideoTransferFunction.SMPTE2084,
                                  GstVideo.VideoTransferFunction.ARIB_STD_B67):
                raise WorkerDiagnostic("unsupported_format",
                                       f"DeckLink does not support source HDR colorimetry {source_colorimetry} in {mode}.")
        if not target.is_fixed():
            standard_sdr = "bt601" if mode.removesuffix("-widescreen") in SD_RATES else "bt709"
            color_filter.set_value("colorimetry", standard_sdr)
            target = advertised.intersect(color_filter)
        if not target.is_fixed():
            raise WorkerDiagnostic("unsupported_format", f"DeckLink output caps for {mode} could not be fixed.")
        return target

    def video_chain(self, source, target_caps):
        """Convert only video, preserving same-mode interlaced frames and field flags."""
        Gst = self.Gst
        target = describe_caps(target_caps, "video", video=True)
        source_scan, target_scan = source["interlace_mode"], target["interlace_mode"]
        if source_scan not in {None, "progressive", "interleaved", "alternate"}:
            raise WorkerDiagnostic("unsupported_format", "SDI output requires progressive frames or supported interlaced fields.")
        same_raster = all(source[key] == target[key] for key in (
            "width", "height", "framerate", "pixel_aspect_ratio", "interlace_mode"))
        # The DeckLink mode's field order is implicit in sink caps.
        top_first = not self.settings["mode"].startswith("ntsc")
        order = "top-field-first" if top_first else "bottom-field-first"
        same_order = source["field_order"] in {None, order}
        final = make(Gst, "capsfilter", caps=target_caps)
        if same_raster and same_order:
            raw_caps = Gst.Caps.from_string(source["caps"])
            if raw_caps.is_subset(target_caps):
                return [final]
            return [make(Gst, "videoconvert"), final]
        elements = []
        if source_scan in {"interleaved", "alternate"}:
            deinterlace = make(Gst, "deinterlace")
            set_enum(deinterlace, "method", self.settings.get("deinterlace_method", "linear"))
            set_enum(deinterlace, "fields", "all")
            # The deinterlacer processes planar 10-bit data but cannot unpack v210.
            if source["format"] == "v210":
                elements.extend([make(Gst, "videoconvert"), make(
                    Gst, "capsfilter", caps=Gst.Caps.from_string("video/x-raw,format=I422_10LE"))])
            elements.append(deinterlace)
        elements.extend([make(Gst, "videoconvert"), make(Gst, "videoscale", add_borders=True), make(Gst, "videorate")])
        if target_scan == "interleaved":
            rate = target["framerate"]
            par = target["pixel_aspect_ratio"]
            fields = Fraction(2 * rate["fps_num"], rate["fps_den"])
            progressive = Gst.Caps.from_string(
                f"video/x-raw,width={target['width']},height={target['height']},"
                f"framerate={fields.numerator}/{fields.denominator},interlace-mode=progressive,"
                f"pixel-aspect-ratio={par['par_num']}/{par['par_den']},format={target['format']}")
            if target["colorimetry"]:
                progressive.set_value("colorimetry", target["colorimetry"])
            interlace = make(Gst, "interlace", top_field_first=top_first)
            set_enum(interlace, "field-pattern", "1:1")
            elements.extend([make(Gst, "capsfilter", caps=progressive), interlace])
        elements.append(final)
        return elements

    def pcm_caps(self, channels, fmt):
        """Describe embedded PCM slots as ordered channels without speaker remapping."""
        return self.Gst.Caps.from_string(
            f"audio/x-raw,format={fmt},rate=48000,channels={channels},layout=interleaved,channel-mask=(bitmask)0")

    def add_audio(self, tracks, sink, capacity):
        """Create an ordered, padded DeckLink audio bank for this contract."""
        Gst = self.Gst
        self.audio_padding = {}
        if not tracks:
            silence = make(Gst, "audiotestsrc", is_live=True)
            set_enum(silence, "wave", "silence")
            link_chain(self.pipeline, silence, make(Gst, "capsfilter", caps=self.pcm_caps(capacity, "S32LE")), sink)
            return {}

        multiple = len(tracks) > 1
        mixer = None
        if multiple:
            # The banks occupy disjoint channels and share the same timestamp origin.
            mixer = make(Gst, "audiomixer", ignore_inactive_pads=True)
            set_enum(mixer, "start-time-selection", "first")
            link_chain(self.pipeline, mixer, make(Gst, "capsfilter", caps=self.pcm_caps(capacity, "S32LE")), sink)
        sources = {}
        offset = 0
        for index, track in enumerate(tracks):
            channels, fmt = track["channels"], track["format"]
            kind = f"audio:{index}"
            maximum = 16
            caps = Gst.Caps.from_string(track["caps"])
            if channels != capacity:
                caps = self.pcm_caps(capacity, fmt)
                self.audio_padding[kind] = (PCM_BYTES[fmt], channels, capacity, offset)
            app = self.make_source(caps, maximum, f"sdi-audio-source-{index}")
            chain = []
            if fmt == "F32LE" or (multiple and fmt != "S32LE"):
                convert = make(Gst, "audioconvert")
                set_enum(convert, "dithering", "none")
                output_caps = caps.copy()
                output_caps.set_value("format", "S32LE")
                chain = [convert, make(Gst, "capsfilter", caps=output_caps)]
            if mixer is None:
                link_chain(self.pipeline, app, *chain, sink)
            else:
                link_chain(self.pipeline, app, *chain)
                if not (chain[-1] if chain else app).link(mixer):
                    raise WorkerDiagnostic("unsupported_format", "Cannot link a mapped PCM bank to the SDI audio aggregator.")
            sources[kind] = (track["endpoint_id"], app, maximum)
            offset += channels
        return sources

    def make_source(self, caps, maximum, name):
        """Make a bounded live source for one named branch and its submitted caps."""
        Gst = self.Gst
        return make(Gst, "appsrc", caps=caps, name=name,
                    is_live=True, format=Gst.Format.TIME, do_timestamp=False, block=False,
                    max_bytes=0, max_buffers=maximum)

    def build_pipeline(self, contract):
        """Build one video output and the chosen embedded PCM bank."""
        Gst = self.Gst
        video, tracks = contract["video"], contract["audio"]
        if video is None:
            raise WorkerDiagnostic("unsupported_format", "SDI output requires a video stream.")
        input_channels, capacity = audio_channel_counts(tracks)
        self.pipeline = Gst.Pipeline.new("sdi-playout")
        video_sink = make(Gst, "decklinkvideosink", persistent_id=self.persistent_id, **{"async": False})
        audio_sink = make(Gst, "decklinkaudiosink", persistent_id=self.persistent_id, **{"async": False})
        target = self.target_caps(video_sink, video["colorimetry"])
        video_source = self.make_source(Gst.Caps.from_string(video["caps"]), 8, "sdi-video-source")
        link_chain(self.pipeline, video_source, *self.video_chain(video, target), video_sink)
        sources = {"video": (video["endpoint_id"], video_source, 8)}
        sources.update(self.add_audio(tracks, audio_sink, capacity))
        self.metrics.update(audio_input_channels=input_channels, audio_output_channels=capacity)
        self.sink_pads = tuple(sink.get_static_pad("sink") for sink in (video_sink, audio_sink))
        self.sink_caps_dirty = True
        # The sink opens this port in READY and provides the clock shared by its video and audio outputs.
        if self.pipeline.set_state(Gst.State.READY) == Gst.StateChangeReturn.FAILURE:
            check_bus(Gst, self.pipeline)
            raise WorkerDiagnostic("pipeline_error", "GStreamer could not open the DeckLink output port.")
        clock = video_sink.provide_clock()
        if clock is None:
            raise WorkerDiagnostic("pipeline_error", "The DeckLink output did not provide its playback clock.")
        self.pipeline.use_clock(clock)
        play(Gst, self.pipeline)
        return sources

    def on_sink_caps(self, _pad, _property, wakeup):
        """Tell the playout loop to refresh cached caps after the pad changes."""
        self.sink_caps_dirty = True
        wakeup.notify()

    def on_source_buffer(self, _pad, _info, wakeup):
        """Wake playout when appsrc dequeues a buffer and frees space."""
        wakeup.notify()
        return self.Gst.PadProbeReturn.OK

    def running_time(self):
        """Read running time, including the zero base time of a stopped DeckLink clock."""
        clock = self.pipeline.get_clock()
        base = self.pipeline.get_base_time()
        if clock is None or base == self.Gst.CLOCK_TIME_NONE:
            return None
        now = clock.get_time()
        if now == self.Gst.CLOCK_TIME_NONE:
            return None
        return max(0, now - base)

    async def consume(self, contract):
        """Manage the wakeup sources for one SDI output generation."""
        sources = self.build_pipeline(contract)
        # DeckLink UYVY passthrough uses a copied frame because scheduling failed with FD-backed SHM memory.
        copy_video = contract["video"]["format"] == self.settings.get("video_format", "UYVY") == "UYVY"
        wakeup = CaptureWakeup(self.Gst)
        with ExitStack() as cleanup:
            try:
                shm_wakeup = ShmWakeup(self.reader.rings.values(), wakeup.ready.set)
            except OSError as error:
                raise WorkerDiagnostic("transport_error", f"Cannot watch SDI input rings for commits: {error.strerror}.") from error
            cleanup.callback(shm_wakeup.close)
            wakeup.watch_bus(self.pipeline)
            cleanup.callback(wakeup.unwatch_bus, self.pipeline)
            for pad in self.sink_pads:
                cleanup.callback(pad.disconnect, pad.connect("notify::caps", self.on_sink_caps, wakeup))
            for _, app, _ in sources.values():
                pad = app.get_static_pad("src")
                probe = pad.add_probe(self.Gst.PadProbeType.BUFFER, self.on_source_buffer, wakeup)
                cleanup.callback(pad.remove_probe, probe)
            await self.playout(sources, wakeup, copy_video=copy_video)

    async def playout(self, sources, wakeup, *, copy_video=False):
        """Read all endpoints fairly using one epoch, with wakeups at the next useful deadlines."""
        Gst = self.Gst
        wrap_video = None if copy_video else self.wrap_video_slot
        pending, last_pts, submitted = {}, {}, {}
        discontinuous = set(sources)
        origin = anchor = None
        clock_started = False
        loop = asyncio.get_running_loop()
        anchored_at = loop.time()
        deadline = anchored_at + 5
        clock_check_at = None
        picture_period = float(1 / mode_rate(self.settings["mode"]))
        feed_ahead = self.preroll + 75 * Gst.MSECOND
        video_caps = audio_caps = None
        announced = False
        while True:
            check_bus(Gst, self.pipeline)
            now = self.running_time()
            wall_time = loop.time()
            next_frame = None
            refill = False
            for kind, (endpoint, app, maximum) in sources.items():
                if kind not in pending and app.get_property("current-level-buffers") < maximum:
                    frame = self.reader.read(endpoint, newest=kind not in submitted, wrap_video=wrap_video)
                    if frame is not None:
                        counter = "shm_skipped" if kind in submitted else "startup_drops"
                        self.metrics[counter] += frame.skipped
                        pending[kind] = frame
            if origin is None and len(pending) == len(sources) and now is not None:
                first = min(pending, key=lambda kind: pending[kind].pts)
                minimum = pending[first].pts
                if max(frame.pts for frame in pending.values()) - minimum > MAX_START_SKEW:
                    pending.pop(first)
                    self.metrics["startup_drops"] += 1
                    refill = True
                else:
                    origin, anchor = minimum, now + self.preroll
                    anchored_at = wall_time
            if origin is not None and now is not None:
                clock_started = clock_started or now > anchor - self.preroll
                # Before the device clock moves, use elapsed time only to pace the initial input.
                # Output PTS and the late-frame check still use DeckLink running time.
                feed_time = now if clock_started else now + int((wall_time - anchored_at) * Gst.SECOND)
                for kind, frame in list(pending.items()):
                    # Pull history at line rate once caught up, without queuing far-future frames.
                    scheduled = anchor + frame.pts - origin
                    due_in = scheduled - feed_time - feed_ahead
                    if due_in > 0:
                        due = wall_time + due_in / Gst.SECOND
                        next_frame = due if next_frame is None else min(next_frame, due)
                        continue
                    pending.pop(kind)
                    refill = True
                    if frame.pts < origin or frame.pts <= last_pts.get(kind, -1):
                        self.metrics["timestamp_drops"] += 1
                        discontinuous.add(kind)
                        continue
                    if scheduled < now - 10 * Gst.MSECOND:
                        self.metrics["late_drops"] += 1
                        discontinuous.add(kind)
                        continue
                    if kind in discontinuous:
                        frame = replace(frame, flags=frame.flags | DISCONT)
                    app = sources[kind][1]
                    self.push(kind, app, frame, origin, anchor)
                    last_pts[kind] = frame.pts
                    discontinuous.discard(kind)
                    submitted[kind] = loop.time()
            # appsrc accepts buffers before the asynchronous sink caps negotiation finishes.
            caps_changed = self.sink_caps_dirty
            if caps_changed:
                self.sink_caps_dirty = False
                video_caps, audio_caps = (pad.get_current_caps() for pad in self.sink_pads)
            ready = clock_started and len(submitted) == len(sources) and video_caps is not None and audio_caps is not None
            if ready:
                if caps_changed or not announced:
                    self.metrics.update(video_caps=video_caps.to_string(), audio_caps=audio_caps.to_string())
                    if not announced:
                        await self.context.set_state("running")
                        announced = True
                watchdog = min(submitted.values()) + 2
                if loop.time() >= watchdog:
                    raise WorkerDiagnostic("timeout", "SDI playback could not maintain its shared A/V timeline.")
            else:
                watchdog = deadline
                if loop.time() >= watchdog:
                    raise WorkerDiagnostic("timeout", "SDI playback did not start its clock and negotiate audio and video.")
            deadlines = [watchdog]
            if next_frame is not None:
                deadlines.append(next_frame)
            if submitted and not clock_started:
                # The hardware clock can start after appsrc has already signalled its dequeue.
                if clock_check_at is None or clock_check_at <= wall_time:
                    clock_check_at = wall_time + picture_period
                deadlines.append(clock_check_at)
            if refill:
                wakeup.ready.set()
            frame = None  # Only pending frames and GStreamer should retain borrowed slots across waits.
            await wakeup.wait(min(deadlines))

    def push(self, kind, app, frame, origin, anchor):
        """Pad PCM when needed and submit the sample on the shared A/V timeline."""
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
            raise WorkerDiagnostic("pipeline_error", f"GStreamer {app.get_name()} push-buffer returned {result.value_nick}.")
        self.metrics["video_buffers" if kind == "video" else "audio_buffers"] += 1
        if kind == "video" and isinstance(frame.data, BorrowedVideo):
            self.metrics["shm_borrowed_video"] += 1

    async def get_status(self):
        """Report negotiated playback settings and loss counters through the SDK heartbeat."""
        if getattr(self, "task", None) is not None and self.task.done():
            self.task.result()
        status = await super().get_status()
        status["metrics"] = dict(getattr(self, "metrics", {}))
        return status

    async def stop(self):
        """Cancel the reader task before releasing its pipeline and independent cursors."""
        if getattr(self, "task", None) is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        try:
            if getattr(self, "pipeline", None) is not None:
                self.pipeline.set_state(self.Gst.State.NULL)
                self.pipeline = None
        finally:
            if getattr(self, "reader", None) is not None:
                self.reader.close()
                self.reader = None
