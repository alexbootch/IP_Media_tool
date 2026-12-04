"""Publish one SHM A/V generation as an independently configured NDI source."""

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile

from converter.ndi.discovery import send_config
from converter.node_sdk import ConfigError, DISCONT, NodeWorker, WorkerDiagnostic
from converter.node_sdk.gst_pipeline import check_bus, link_chain, make, play, set_enum
from converter.node_sdk.gst_shm import gst, to_gst_buffer, video_flag_map


MAX_START_SKEW_NS = 250_000_000
PUSH_AHEAD_NS = 75_000_000
MAX_LATE_NS = 150_000_000
MEDIA_TIMEOUT = 5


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
        self.metrics = dict.fromkeys(("video_buffers", "audio_buffers", "shm_skipped", "startup_drops",
                                      "late_drops", "timestamp_drops"), 0)
        self.previous_config_dir = os.environ.get("NDI_CONFIG_DIR")
        self.ndi_config = tempfile.TemporaryDirectory(prefix="ip-media-ndi-output-")
        path = Path(self.ndi_config.name)
        (path / "ndi-config.v1.json").write_text(json.dumps(send_config(self.settings), ensure_ascii=False),
                                                 encoding="utf-8")
        os.environ["NDI_CONFIG_DIR"] = str(path)
        self.Gst = gst()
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
        """Combine UYVY picture and one interleaved float PCM bank for the NDI sender."""
        Gst = self.Gst
        video, tracks = contract["video"], contract["audio"]
        if (video is None or video["framerate"] is None or video["width"] % 2
                or video["interlace_mode"] not in {None, "progressive", "interleaved"}):
            raise WorkerDiagnostic("unsupported_format",
                                   "NDI needs fixed-rate progressive or interleaved video with an even width.")
        if len(tracks) > 1:
            raise WorkerDiagnostic("unsupported_format", "NDI output requires one interleaved PCM stream.")

        self.pipeline = Gst.Pipeline.new("ndi-playout")
        self.sink = make(Gst, "ndisink", ndi_name=self.settings["ndi_name"].strip(), sync=True, **{"async": False})
        combiner = make(Gst, "ndisinkcombiner")
        link_chain(self.pipeline, combiner, self.sink)
        app = self.make_source(video, 4)
        chain = [app]
        if video["format"] != "UYVY":
            caps = Gst.Caps.from_string("video/x-raw,format=UYVY")
            chain += [make(Gst, "videoconvert"), make(Gst, "capsfilter", caps=caps)]
        self.link_branch(combiner.get_static_pad("video"), "video", chain)
        sources = {"video": (video["endpoint_id"], app, 4)}

        channels = 0
        if tracks:
            track = tracks[0]
            channels = track["channels"]
            app = self.make_source(track, 12)
            chain = [app]
            if track["format"] != "F32LE":
                convert = make(Gst, "audioconvert")
                set_enum(convert, "dithering", "none")
                caps = Gst.Caps.from_string(track["caps"])
                caps.set_value("format", "F32LE")
                chain += [convert, make(Gst, "capsfilter", caps=caps)]
            self.link_branch(combiner.request_pad_simple("audio"), "audio", chain)
            sources["audio"] = (track["endpoint_id"], app, 12)
        self.metrics.update(audio_input_channels=channels, audio_output_channels=channels)
        play(Gst, self.pipeline)
        return sources

    def link_branch(self, pad, kind, chain):
        """Link a complete branch to the combiner's dedicated audio or video pad."""
        link_chain(self.pipeline, *chain)
        if pad is None or chain[-1].get_static_pad("src").link(pad) != self.Gst.PadLinkReturn.OK:
            raise WorkerDiagnostic("unsupported_format", f"Cannot link the NDI {kind} branch to the sender.")

    async def consume(self, contract):
        """Pace both streams on one output clock without waiting on a busy appsrc."""
        Gst = self.Gst
        sources = self.build_pipeline(contract)
        loop = asyncio.get_running_loop()
        started = loop.time()
        submitted = dict.fromkeys(sources, started)
        pending, last_pts = {}, {}
        discontinuous = set(sources)
        origin = anchor = None
        ready = False
        while True:
            check_bus(Gst, self.pipeline)
            clock, base = self.pipeline.get_clock(), self.pipeline.get_base_time()
            now = max(0, clock.get_time() - base) if clock is not None and base not in (0, Gst.CLOCK_TIME_NONE) else None
            for kind, (endpoint, app, maximum) in sources.items():
                if kind not in pending and app.get_property("current-level-buffers") < maximum:
                    frame = self.reader.read(endpoint, newest=kind not in last_pts)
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
                else:
                    origin, anchor = earliest, now + PUSH_AHEAD_NS
            if origin is not None and now is not None:
                for kind, frame in list(pending.items()):
                    scheduled = anchor + frame.pts - origin
                    if scheduled > now + PUSH_AHEAD_NS:
                        continue
                    del pending[kind]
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
                    last_pts[kind] = frame.pts
                    discontinuous.discard(kind)
                    submitted[kind] = loop.time()
            if not ready:
                if self.sink.get_property("stats").get_value("rendered"):
                    caps = self.sink.get_static_pad("sink").get_current_caps()
                    self.metrics["video_caps"] = caps.to_string()
                    await self.context.set_state("running")
                    ready = True
                elif loop.time() - started > MEDIA_TIMEOUT:
                    raise WorkerDiagnostic("timeout", "NDI sender did not render the first A/V buffers.")
            elif loop.time() - min(submitted.values()) > MEDIA_TIMEOUT:
                raise WorkerDiagnostic("timeout", "NDI sender stopped receiving timed media from SHM.")
            await asyncio.sleep(0.002)

    def push(self, kind, app, frame, origin, anchor):
        """Translate timestamps by the shared A/V offset and preserve video field flags."""
        Gst = self.Gst
        native = sum(bit for bit, shared in self.flags if frame.flags & shared) if kind == "video" else 0
        buffer = to_gst_buffer(Gst, frame, base=origin, video_flags=native)
        buffer.pts += anchor
        if buffer.dts != Gst.CLOCK_TIME_NONE:
            buffer.dts += anchor
        result = app.emit("push-buffer", buffer)
        if result != Gst.FlowReturn.OK:
            check_bus(Gst, self.pipeline)
            raise WorkerDiagnostic("pipeline_error", f"NDI {kind} appsrc push-buffer returned {result.value_nick}.")
        self.metrics[f"{kind}_buffers"] += 1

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
