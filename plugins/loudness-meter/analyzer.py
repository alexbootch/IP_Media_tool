"""Use the installed native BS.1770 analyzer on each platform."""

import ctypes as C
import math
import os
import re

from converter.node_sdk import WorkerDiagnostic
from converter.node_sdk.gst_pipeline import link_chain, make, play, set_enum
from converter.node_sdk.gst_shm import gst

from .pcm import BLOCK, NS, RATE


METRICS = {
    "momentary": ("momentary", "momentary-loudness"),
    "short": ("shortterm", "shortterm-loudness"),
    "integrated": ("global", "global-loudness"),
    "range": ("range", "loudness-range"),
}
ALL_MODES_WITH_HISTOGRAM = 0x7F


def finite(value):
    """Keep only finite readings representable in the private JSON protocol."""
    return round(value, 1) if value is not None and math.isfinite(value) else None


def peak_db(value):
    """Convert a positive linear amplitude to a peak reading."""
    return finite(20 * math.log10(value)) if value is not None and value > 0 else None


class NativeAnalyzer:
    """Measure PCM in Linux with libebur128 and bounded histogram state."""

    def __init__(self, library, channels):
        """Resolve the C ABI and create the library's canonical mono, stereo or 5.1 state."""
        self.library, self.channels = library, channels
        pointer = C.c_void_p
        self.init = self.bind("init", pointer, C.c_uint, C.c_ulong, C.c_int)
        self.destroy = self.bind("destroy", None, C.POINTER(pointer))
        self.add = self.bind("add_frames_float", C.c_int, pointer, C.POINTER(C.c_float), C.c_size_t)
        self.metrics = {key: self.bind("loudness_" + suffix, C.c_int, pointer, C.POINTER(C.c_double))
                        for key, (suffix, _) in METRICS.items()}
        self.true_peak = self.bind("true_peak", C.c_int, pointer, C.c_uint, C.POINTER(C.c_double))
        self.state = pointer(self.init(channels, RATE, ALL_MODES_WITH_HISTOGRAM))
        if not self.state:
            raise WorkerDiagnostic("pipeline_error", "Не вдалося створити вимірювач libebur128.")
        self.pending = 0

    def bind(self, name, result, *arguments):
        """Declare the exact libebur128 argument and return types."""
        function = getattr(self.library, "ebur128_" + name)
        function.restype, function.argtypes = result, arguments
        return function

    def feed(self, pcm, frames):
        """Measure writable native float PCM without making another copy."""
        data = (C.c_float * (frames * self.channels)).from_buffer(pcm)
        if self.add(self.state, data, frames):
            raise WorkerDiagnostic("pipeline_error", "libebur128 не прийняв блок PCM.")
        self.pending += frames

    def read(self):
        """Return one reading after a complete reporting interval."""
        if self.pending < BLOCK:
            return None
        self.pending %= BLOCK
        number = C.c_double()
        values = {key: finite(number.value) if not query(self.state, C.byref(number)) else None
                  for key, query in self.metrics.items()}
        values["true_peaks"] = [peak_db(number.value) if not self.true_peak(self.state, channel, C.byref(number)) else None
                                for channel in range(self.channels)]
        return values

    def close(self):
        """Destroy the owned native state exactly once."""
        if self.state:
            self.destroy(C.byref(self.state))


class GstAnalyzer:
    """Measure PCM with the GStreamer Rust audio effects plugin."""

    def __init__(self, Gst, channels):
        """Create a private audio-only analyzer with canonical channel positions."""
        self.Gst, self.channels, self.samples = Gst, channels, 0
        self.pipeline = Gst.Pipeline.new("loudness-meter")
        layout = {1: "", 2: ",channel-mask=(bitmask)0x3", 6: ",channel-mask=(bitmask)0x3f"}[channels]
        caps = Gst.Caps.from_string(f"audio/x-raw,format=F32LE,layout=interleaved,rate={RATE},channels={channels}{layout}")
        self.source = make(Gst, "appsrc", caps=caps, is_live=True, format=Gst.Format.TIME,
                           max_buffers=64, max_bytes=0, max_time=0, block=False)
        set_enum(self.source, "leaky-type", "downstream")
        meter = make(Gst, "ebur128level", interval=BLOCK * NS // RATE)
        sink = make(Gst, "fakesink", sync=False, **{"async": False}, enable_last_sample=False)
        link_chain(self.pipeline, self.source, meter, sink)
        self.bus = self.pipeline.get_bus()
        try:
            play(Gst, self.pipeline)
        except BaseException:
            self.close()
            raise

    def feed(self, pcm, frames):
        """Provide consecutive measured samples on the analyzer's local timeline."""
        buffer = self.Gst.Buffer.new_wrapped(bytes(pcm))
        buffer.pts = self.samples * NS // RATE
        self.samples += frames
        buffer.duration = self.samples * NS // RATE - buffer.pts
        if self.source.emit("push-buffer", buffer) != self.Gst.FlowReturn.OK:
            raise WorkerDiagnostic("pipeline_error", "GStreamer не прийняв блок PCM для вимірювання.")

    def read(self):
        """Read the latest finite ebur128 result and surface asynchronous analyzer errors."""
        result = None
        while (message := self.bus.pop()) is not None:
            if message.type == self.Gst.MessageType.ERROR:
                raise WorkerDiagnostic("pipeline_error", "GStreamer ebur128level не зміг обробити PCM.")
            if message.type != self.Gst.MessageType.ELEMENT:
                continue
            structure = message.get_structure()
            if structure is None or not structure.has_name("ebur128-level"):
                continue
            result = {key: finite(structure.get_value(field)) if structure.has_field(field) else None
                      for key, (_, field) in METRICS.items()}
            result["true_peaks"] = self.true_peaks(structure)
        return result

    def true_peaks(self, structure):
        """Read the GstValueArray, including runtimes that expose it only as serialized caps syntax."""
        try:
            peaks = [float(value) for value in structure.get_value("true-peak")]
        except (TypeError, ValueError):
            match = re.search(r"true-peak=\(double\)[<{]\s*([^>}]*)[>}]", structure.to_string())
            peaks = [float(value) for value in match[1].split(",")] if match else []
        return [peak_db(peaks[index]) if index < len(peaks) else None for index in range(self.channels)]

    def close(self):
        """Release the private GStreamer pipeline."""
        self.pipeline.set_state(self.Gst.State.NULL)


def analyzer_factory():
    """Select a verified backend without changing the installed media runtime."""
    if os.name != "nt":
        try:
            library = C.CDLL("libebur128.so.1")
        except OSError:
            pass
        else:
            def native(channels):
                """Construct the native Linux measurement state for one configured layout."""
                return NativeAnalyzer(library, channels)
            return native
    Gst = gst()
    if Gst.ElementFactory.find("ebur128level") is None:
        raise WorkerDiagnostic("dependency_unavailable", "Потрібен плагін GStreamer ebur128level або libebur128 у Linux.")

    def gstreamer(channels):
        """Construct the GStreamer measurement state for one configured layout."""
        return GstAnalyzer(Gst, channels)
    return gstreamer
