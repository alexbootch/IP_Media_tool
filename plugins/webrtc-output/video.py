"""Build the WebRTC node's own H.264 video branch."""

from fractions import Fraction

from converter.node_sdk import WorkerDiagnostic
from converter.node_sdk.gst_pipeline import make, set_enum

from .nvenc_settings import configure_nvenc, input_caps, output_caps, profile_sink_caps


VIDEO_SIZES = {"720p": (1280, 720), "1080p": (1920, 1080), "2160p": (3840, 2160)}
INTERLACED_MODES = {"interleaved", "alternate"}

DEINTERLACE_FORMAT = {
    "v210": "I422_10LE", "P210_10LE": "I422_10LE", "NV16": "Y42B", "NV61": "Y42B",
    "P010_10LE": "I420_10LE", "P012_LE": "I420_12LE",
}


def output_mode(description, mode):
    """Combine the selected size with the exact picture rate after deinterlacing."""
    rate = description["framerate"]
    pictures_per_frame = 2 if description["interlace_mode"] in INTERLACED_MODES else 1
    fps = Fraction(rate["fps_num"] * pictures_per_frame, rate["fps_den"])
    return (*VIDEO_SIZES[mode], fps.numerator, fps.denominator)


def key_interval_frames(settings, fps_num, fps_den):
    """Resolve the configured GOP duration against the exact output frame rate."""
    seconds = Fraction(str(settings["gop_seconds"]))
    return max(1, round(seconds * Fraction(fps_num, fps_den)))


def build_video(Gst, description, settings, target, *, nvenc_factory):
    """Convert only the raw video attributes required by this WebRTC stream."""
    raw = Gst.Caps.from_string(description["caps"])
    source_size = (description["width"], description["height"])
    scan = description["interlace_mode"]
    fmt = description["format"]
    target_format = settings["pixel_format"]
    profile = settings["video_profile"]
    fixed = input_caps(Gst, target_format, target)
    encoder = make(Gst, nvenc_factory)
    if not profile_sink_caps(Gst, encoder, "h264", profile).can_intersect(fixed):
        width, height, fps_num, fps_den = target
        raise WorkerDiagnostic("unsupported_format",
                               f"The selected GPU cannot encode WebRTC at {width}x{height}p ({fps_num}/{fps_den} fps).")
    configure_nvenc(encoder, settings, target[2:])
    chain = []
    if scan in INTERLACED_MODES:
        intermediate = DEINTERLACE_FORMAT.get(fmt, fmt)
        if intermediate != fmt:
            field_caps = raw.copy()
            field_caps.set_value("format", intermediate)
            chain.extend((make(Gst, "videoconvert"), make(Gst, "capsfilter", caps=field_caps)))
        deinterlace = make(Gst, "deinterlace")
        # Auto-strict maps the fixed downstream picture rate back to the input frame rate.
        set_enum(deinterlace, "mode", "auto-strict")
        set_enum(deinterlace, "fields", "all")
        set_enum(deinterlace, "method", "linear")
        chain.append(deinterlace)
        fmt = intermediate
    if source_size != target[:2]:
        chain.append(make(Gst, "videoconvertscale" if fmt != target_format else "videoscale"))
    elif fmt != target_format:
        chain.append(make(Gst, "videoconvert"))
    if chain or scan is None:
        chain.append(make(Gst, "capsfilter", caps=fixed))
    return [
        *chain, encoder, make(Gst, "capsfilter", caps=output_caps(Gst, "h264", profile)),
        make(Gst, "h264parse", config_interval=-1), make(Gst, "capsfilter", caps=output_caps(Gst, "h264")),
    ]
