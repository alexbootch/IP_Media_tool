"""Read an input's live SHM contract and encode a disposable RAM-only preview."""

from array import array
from fractions import Fraction
import json
import logging
import math
import os
from pathlib import Path
from select import select
import sys
import time
from types import SimpleNamespace

from converter.config.validation import ConfigError, SchemaRegistry
from converter.control.preview import MAX_JPEG, MAX_METER_CHANNELS, PACKET
from converter.hardware.windows import gst_dll_directories
from converter.node_sdk.gst_pipeline import check_bus, link_chain, make, play, set_enum
from converter.node_sdk.gst_shm import gst, to_gst_buffer, video_flag_map
from converter.node_sdk.media import GenerationRetired, ShmReader
from converter.node_sdk.shm import GAP
from converter.node_sdk.shm_wakeup import ShmCommitEvents
from converter.runtime.client import RuntimeClient


PREVIEW_PERIOD = 0.2
CONTRACT_PERIOD = 0.4
PCM_SAMPLE_TYPES = {"S16LE": "h", "S32LE": "i", "F32LE": "f"}


def preview_size(video):
    """Fit the display aspect ratio in 640×360 using even square-pixel dimensions."""
    width, height = video["width"], video["height"]
    par = video["pixel_aspect_ratio"]
    aspect = Fraction(width, height) * (Fraction(par["par_num"], par["par_den"]) if par else 1)
    limit_height = min(360, height)
    out_height = min(limit_height, Fraction(640) / aspect)
    return max(2, int(out_height * aspect) // 2 * 2), max(2, int(out_height) // 2 * 2)


class CapturePreview:
    """Use independent ring cursors and a small Gst JPEG pipeline for one generation."""

    def __init__(self, Gst, schemas, snapshot):
        """Build the thumbnail pipeline and open only read-only SHM descriptors."""
        self.Gst = Gst
        self.pipeline = None
        self.audio_events = None
        self.contract = contract = snapshot["contract"]
        self.video, self.audio = contract["video"], contract["audio"]
        self.flags = video_flag_map()
        self.pending_peaks = []
        remaining = MAX_METER_CHANNELS
        for track in self.audio:
            if remaining == 0:
                break
            count = min(track["channels"], remaining)
            self.pending_peaks.append([0] * count)
            remaining -= count
        self.reader = ShmReader(SimpleNamespace(schemas=schemas, media_root=snapshot["media_root"]), contract)
        try:
            self._setup()
            rings = [self.reader.rings[track["endpoint_id"]]
                     for track in self.audio[:len(self.pending_peaks)] if track["format"] in PCM_SAMPLE_TYPES]
            if rings:
                self.audio_events = ShmCommitEvents(rings)
        except BaseException:
            self.close()
            raise

    def _setup(self):
        """Configure raw video conversion and at most one queued JPEG in appsink."""
        Gst = self.Gst
        video = self.video
        if video is None:
            raise ConfigError("unsupported_format", "Preview requires a video stream.")
        self.pipeline = Gst.Pipeline.new("input-preview")
        self.source = make(Gst, "appsrc", caps=Gst.Caps.from_string(video["caps"]), is_live=True,
                           format=Gst.Format.TIME, block=False, max_bytes=0, max_buffers=1)
        chain = [self.source]
        if video["interlace_mode"] in {"interleaved", "alternate"}:
            if video["format"] in {"v210", "r210"}:
                chain.extend([make(Gst, "videoconvert"), make(Gst, "capsfilter", caps=Gst.Caps.from_string(
                    "video/x-raw,format=I422_10LE,interlace-mode=interleaved"))])
            deinterlacer = make(Gst, "deinterlace")
            set_enum(deinterlacer, "fields", "all" if video["interlace_mode"] == "alternate" else "top")
            set_enum(deinterlacer, "method", "linear")
            chain.append(deinterlacer)
        width, height = preview_size(video)
        frame_caps = Gst.Caps.from_string(
            f"video/x-raw,format=I420,width={width},height={height},pixel-aspect-ratio=1/1")
        self.sink = make(Gst, "appsink", sync=False, max_buffers=1, drop=True, wait_on_eos=False,
                         enable_last_sample=False)
        link_chain(self.pipeline, *chain, make(Gst, "videoconvertscale"),
                   make(Gst, "capsfilter", caps=frame_caps), make(Gst, "jpegenc", quality=78), self.sink)
        play(Gst, self.pipeline)

    def drain_audio(self):
        """Accumulate each PCM channel's peak between thumbnail intervals."""
        for track, peaks in zip(self.audio, self.pending_peaks):
            sample_type = PCM_SAMPLE_TYPES.get(track["format"])
            if sample_type is None:
                continue
            for _ in range(16):
                frame = self.reader.read(track["endpoint_id"])
                if frame is None:
                    break
                if frame.flags & GAP:
                    continue
                samples = array(sample_type)
                samples.frombytes(frame.data)
                if sys.byteorder != "little":
                    samples.byteswap()
                for channel in range(len(peaks)):
                    values = samples[channel::track["channels"]]
                    if values:
                        peak = max(max(values), -min(values))
                        if math.isfinite(peak):
                            peaks[channel] = max(peaks[channel], peak)

    def meter_levels(self):
        """Return channel peaks in dBFS and reset the accumulation window."""
        result = []
        for track, peaks in zip(self.audio, self.pending_peaks):
            full_scale = {"S16LE": 2 ** 15, "S32LE": 2 ** 31, "F32LE": 1}.get(track["format"], 1)
            result.extend(round(20 * math.log10(min(1, max(0.001, peak / full_scale))), 1) for peak in peaks)
            peaks[:] = [0] * len(peaks)
        return result

    def encode(self):
        """Sample only the newest published video frame and return one in-memory JPEG."""
        Gst = self.Gst
        check_bus(Gst, self.pipeline)
        if self.source.get_property("current-level-buffers") >= 1:
            return b""
        frame = self.reader.read(self.video["endpoint_id"], newest=True)
        if frame is None or frame.flags & GAP:
            return b""
        native = sum(flag for flag, shared in self.flags if frame.flags & shared)
        buffer = to_gst_buffer(Gst, frame, video_flags=native)
        # Skipping retained frames is deliberate; repeatedly marking them discontinuous can stall deinterlacing.
        buffer.unset_flags(Gst.BufferFlags.DISCONT)
        if self.source.emit("push-buffer", buffer) != Gst.FlowReturn.OK:
            raise ConfigError("pipeline_error", "Preview appsrc rejected a frame.")
        sample = self.sink.emit("try-pull-sample", 100 * Gst.MSECOND)
        check_bus(Gst, self.pipeline)
        if sample is None:
            return b""
        buffer = sample.get_buffer()
        size = buffer.get_size()
        return buffer.extract_dup(0, size) if size <= MAX_JPEG else b""

    def close(self):
        """Release the preview pipeline and all ring mappings without touching the producer."""
        try:
            if self.audio_events is not None:
                self.audio_events.close()
            if self.pipeline is not None:
                self.pipeline.set_state(self.Gst.State.NULL)
        finally:
            self.reader.close()


def send(state, peaks=(), image=b""):
    """Write one bounded metadata/JPEG packet on the private binary pipe."""
    metadata = json.dumps({"state": state, "peaks": peaks}, separators=(",", ":")).encode("ascii")
    output = sys.stdout.buffer
    output.write(PACKET.pack(len(metadata), len(image)))
    output.write(metadata)
    output.write(image)
    output.flush()


def next_tick(now, previous):
    """Preserve the five-Hz cadence and drop missed slots instead of catching up in bursts."""
    if now - previous >= PREVIEW_PERIOD:
        return now + PREVIEW_PERIOD
    return previous + PREVIEW_PERIOD


def wait_for_audio(events, deadline):
    """Wait for an audio commit or the next thumbnail or contract deadline."""
    timeout = max(0, deadline - time.monotonic())
    if events is None:
        time.sleep(timeout)
        return False
    if os.name == "nt":
        return events.wait(timeout)
    ready, _, _ = select((events.fd,), (), (), timeout)
    return bool(ready) and events.drain()


def run(node_id, runtime_socket):
    """Follow SHM generation changes and produce up to five thumbnails per second."""
    root = Path.cwd()
    client = RuntimeClient(runtime_socket, root.name, timeout=1)
    schemas = SchemaRegistry(root / "schemas" / "v1")
    active = None
    Gst = None
    next_contract = next_frame = 0
    failed_generation = None
    state = "waiting"
    audio_ready = False
    # The pool terminates this read-only process directly. The OS releases its SHM
    # mappings and pipe even if a GStreamer operation or runtime request is in flight.
    try:
        while True:
            now = time.monotonic()
            if now >= next_contract:
                next_contract = now + CONTRACT_PERIOD
                try:
                    snapshot = client.call("preview_source", node_id=node_id)
                except ConfigError:
                    snapshot = {"contract": None}
                contract = snapshot["contract"]
                generation = contract["transport_generation"] if contract else None
                if active and active.contract["transport_generation"] != generation:
                    active.close()
                    active = None
                    send("waiting")
                if not active:
                    state = "waiting" if generation is None else "unavailable"
                    if generation and generation != failed_generation:
                        try:
                            Gst = Gst if Gst is not None else gst()
                            active = CapturePreview(Gst, schemas, snapshot)
                            audio_ready = active.audio_events is not None
                            state = "waiting"
                            failed_generation = None
                        except GenerationRetired:
                            state = "waiting"
                        except (ConfigError, OSError, ValueError) as error:
                            logging.warning("Input preview setup failed for %s: %s", node_id, error)
                            failed_generation = generation
                now = time.monotonic()
            if active:
                try:
                    if audio_ready:
                        active.drain_audio()
                    if now >= next_frame:
                        next_frame = next_tick(now, next_frame)
                        image = active.encode()
                        send("running" if image or state == "running" else "waiting", active.meter_levels(), image)
                        if image:
                            state = "running"
                    audio_ready = wait_for_audio(active.audio_events, min(next_frame, next_contract))
                    continue
                except (ConfigError, OSError, ValueError) as error:
                    logging.warning("Input preview failed for %s: %s", node_id, error)
                    failed_generation = active.contract["transport_generation"]
                    active.close()
                    active = None
                    state = "unavailable"
                    send(state)
            elif now >= next_frame:
                next_frame = next_tick(now, next_frame)
                send(state)
            wait_for_audio(None, min(next_frame, next_contract))
    finally:
        if active:
            active.close()


if __name__ == "__main__":
    with gst_dll_directories():
        run(*sys.argv[1:])
