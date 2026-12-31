"""Build the multiviewer's CUDA canvas and independent SHM input branches."""

import re
from math import isqrt

from converter.hardware.gpu.probe import factories_for_adapter
from converter.node_sdk import WorkerDiagnostic
from converter.node_sdk.gst_pipeline import link_chain, make, set_enum


SIZES = {"720p": (1280, 720), "1080p": (1920, 1080)}
INTERLACED = {"interleaved", "alternate"}
PLANAR_FORMATS = {
    "v210": "I422_10LE", "P210_10LE": "I422_10LE", "NV16": "Y42B", "NV61": "Y42B",
    "P010_10LE": "I420_10LE", "P012_LE": "I420_12LE",
}


def tile_bounds(index, count, width, height):
    """Divide the canvas into square-grid cells with even boundaries for NV12."""
    side = isqrt(count - 1) + 1
    row, column = divmod(index, side)
    left, right = (2 * (width // 2 * value // side) for value in (column, column + 1))
    top, bottom = (2 * (height // 2 * value // side) for value in (row, row + 1))
    return left, top, right - left, bottom - top


def canvas_encoder(Gst, adapter_id):
    """Resolve a selected NVIDIA UUID to a device-bound H.264 encoder."""
    if adapter_id is None:
        return "nvh264enc"
    try:
        factories = factories_for_adapter(Gst, adapter_id, re.compile(r"nvh264(?:device[0-9]+)?enc"))
    except (OSError, RuntimeError, AttributeError) as error:
        raise WorkerDiagnostic("hardware_unavailable", f"CUDA inventory failed: {error}") from None
    if not factories:
        raise WorkerDiagnostic("hardware_unavailable", "The selected NVIDIA GPU exposes no device-bound H.264 encoder.")
    return factories[0]


def canvas_upload(Gst, compositor):
    """Upload video to the same CUDA device that owns the canvas."""
    return make(Gst, "cudaupload", cuda_device_id=compositor.get_property("cuda-device-id"))


def build_canvas(Gst, pipeline, width, height, fps, bitrate, adapter_id=None):
    """Link a live CUDA canvas to the raw SHM branch and low-delay H.264 encoder."""
    encoder = make(Gst, canvas_encoder(Gst, adapter_id), bitrate=bitrate, gop_size=fps // 2,
                   rc_lookahead=0, zerolatency=True)
    if encoder.find_property("bframes") is not None:
        encoder.set_property("bframes", 0)
    set_enum(encoder, "preset", "p1")
    set_enum(encoder, "tune", "ultra-low-latency")
    set_enum(encoder, "rc-mode", "cbr")
    compositor = make(Gst, "cudacompositor", ignore_inactive_pads=True,
                      cuda_device_id=encoder.get_property("cuda-device-id"))
    cuda_caps = Gst.Caps.from_string(
        f"video/x-raw(memory:CUDAMemory),format=NV12,width={width},height={height},"
        f"framerate={fps}/1,pixel-aspect-ratio=1/1,interlace-mode=progressive,colorimetry=bt709"
    )
    if not encoder.get_static_pad("sink").query_caps(None).can_intersect(cuda_caps):
        raise WorkerDiagnostic("unsupported_format", "NVENC cannot encode the selected CUDA canvas mode.")
    caps = Gst.Caps.from_string("video/x-h264,profile=constrained-baseline,stream-format=byte-stream,alignment=au")
    tee = make(Gst, "tee", allow_not_linked=True)
    canvas = make(Gst, "tee")
    link_chain(pipeline, compositor, make(Gst, "capsfilter", caps=cuda_caps), canvas)
    encoder_queue = canvas_queue(Gst)
    link_chain(pipeline, encoder_queue, encoder,
               make(Gst, "capsfilter", caps=Gst.Caps.from_string("video/x-h264,profile=constrained-baseline")),
               make(Gst, "h264parse", config_interval=-1), make(Gst, "capsfilter", caps=caps), tee)
    raw_caps = Gst.Caps.new_empty()
    raw_caps.append_structure(cuda_caps.get_structure(0).copy())
    sink = make(Gst, "appsink", emit_signals=True, sync=False, **{"async": False},
                max_buffers=2, drop=True, wait_on_eos=False, enable_last_sample=False)
    raw_queue = canvas_queue(Gst)
    valve = make(Gst, "valve", drop=True)
    set_enum(valve, "drop-mode", "forward-sticky-events")
    link_chain(pipeline, raw_queue, valve, make(Gst, "cudadownload"),
               make(Gst, "capsfilter", caps=raw_caps), sink)
    if not canvas.link(encoder_queue) or not canvas.link(raw_queue):
        raise WorkerDiagnostic("unsupported_format", "Cannot link the CUDA canvas output branches.")
    black = make(Gst, "videotestsrc", is_live=True)
    set_enum(black, "pattern", "black")
    seed = Gst.Caps.from_string(f"video/x-raw,format=NV12,width=160,height=90,framerate={fps}/1,colorimetry=bt709")
    upload = canvas_upload(Gst, compositor)
    link_chain(pipeline, black, make(Gst, "capsfilter", caps=seed), upload)
    link_tile(Gst, compositor, upload.get_static_pad("src"), (0, 0, width, height), layer=0)
    return compositor, tee, valve, sink


def canvas_queue(Gst):
    """Bound each canvas branch and discard stale frames under backpressure."""
    queue = make(Gst, "queue", max_size_buffers=2, max_size_bytes=0, max_size_time=0)
    set_enum(queue, "leaky", "downstream")
    return queue


def link_tile(Gst, compositor, source, bounds, *, layer=1):
    """Allocate one GPU scaling rectangle and release its pad if linking fails."""
    pad = compositor.request_pad_simple("sink_%u")
    if pad is None:
        raise WorkerDiagnostic("pipeline_error", "Cannot allocate a CUDA compositor input.")
    try:
        for name, value in zip(("xpos", "ypos", "width", "height"), bounds):
            pad.set_property(name, value)
        pad.set_property("zorder", layer)
        if layer == 1:
            # The pad owns letterboxing, including the input's pixel aspect ratio.
            set_enum(pad, "sizing-policy", "keep-aspect-ratio")
        if source.link(pad) != Gst.PadLinkReturn.OK:
            raise WorkerDiagnostic("unsupported_format", "Cannot link the input to the CUDA compositor.")
    except BaseException:
        compositor.release_request_pad(pad)
        raise
    return pad


def input_chain(Gst, video, compositor):
    """Preserve native raw formats where possible and prepare packed or interlaced inputs for CUDA."""
    raw = Gst.Caps.from_string(video["caps"])
    scan, pixel_format = video["interlace_mode"], video["format"]
    if raw is None or not raw.is_fixed() or not video["framerate"] or scan not in {None, "progressive", *INTERLACED}:
        raise WorkerDiagnostic("unsupported_format", "The multiviewer needs fixed-rate raw video.")
    app = make(Gst, "appsrc", caps=raw, is_live=True, format=Gst.Format.TIME, block=False,
               max_buffers=2, max_bytes=0, max_time=0)
    set_enum(app, "leaky-type", "downstream")
    chain = [app]
    if scan in INTERLACED:
        intermediate = PLANAR_FORMATS.get(pixel_format, pixel_format)
        if intermediate != pixel_format:
            planar = raw.copy()
            planar.set_value("format", intermediate)
            chain.extend((make(Gst, "videoconvert"), make(Gst, "capsfilter", caps=planar)))
        deinterlace = make(Gst, "deinterlace")
        set_enum(deinterlace, "mode", "auto-strict")
        set_enum(deinterlace, "fields", "all")
        set_enum(deinterlace, "method", "linear")
        chain.append(deinterlace)
        pixel_format = intermediate
    cuda_input = compositor.get_pad_template("sink_%u").get_caps()
    native = Gst.Caps.from_string(f"video/x-raw(memory:CUDAMemory),format={pixel_format}")
    if not cuda_input.can_intersect(native):
        supported = "I422_10LE" if pixel_format == "v210" else "NV12"
        system_caps = Gst.Caps.from_string(f"video/x-raw,format={supported}")
        chain.extend((make(Gst, "videoconvert"), make(Gst, "capsfilter", caps=system_caps)))
    chain.append(canvas_upload(Gst, compositor))
    return app, chain
