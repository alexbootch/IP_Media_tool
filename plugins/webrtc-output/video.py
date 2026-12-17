"""Build the WebRTC node's own H.264 video branch."""

from fractions import Fraction

from converter.node_sdk import WorkerDiagnostic
from converter.node_sdk.gst_pipeline import make, set_enum

from .nvenc_settings import configure_nvenc, input_caps, output_caps, profile_sink_caps


MODES = {
    "720p50": (1280, 720, 50, 1), "720p5994": (1280, 720, 60000, 1001), "720p60": (1280, 720, 60, 1),
    "1080i50": (1920, 1080, 25, 1), "1080i5994": (1920, 1080, 30000, 1001), "1080i60": (1920, 1080, 30, 1),
    "1080p2398": (1920, 1080, 24000, 1001), "1080p24": (1920, 1080, 24, 1), "1080p25": (1920, 1080, 25, 1),
    "1080p2997": (1920, 1080, 30000, 1001), "1080p30": (1920, 1080, 30, 1), "1080p50": (1920, 1080, 50, 1),
    "1080p5994": (1920, 1080, 60000, 1001), "1080p60": (1920, 1080, 60, 1), "2160p25": (3840, 2160, 25, 1),
    "2160p50": (3840, 2160, 50, 1), "2160p5994": (3840, 2160, 60000, 1001), "2160p60": (3840, 2160, 60, 1),
}

DEINTERLACE_FORMAT = {
    "v210": "I422_10LE", "P210_10LE": "I422_10LE", "NV16": "Y42B", "NV61": "Y42B",
    "P010_10LE": "I420_10LE", "P012_LE": "I420_12LE",
}


def output_dimensions(description, mode):
    """Resolve the requested raster and exact frame rate against the SHM description."""
    if mode != "source":
        return MODES[mode]
    rate = description["framerate"]
    return description["width"], description["height"], rate["fps_num"], rate["fps_den"]


def key_interval_frames(settings, fps_num, fps_den):
    """Resolve a time interval against the output frame rate, or honor a legacy count."""
    if "gop_frames" in settings:
        return settings["gop_frames"]
    seconds = Fraction(str(settings.get("gop_seconds", 1)))
    return max(1, round(seconds * Fraction(fps_num, fps_den)))


def build_video(Gst, description, settings, *, nvenc_factory):
    """Convert only the raw video attributes required by this WebRTC stream."""
    raw = Gst.Caps.from_string(description["caps"])
    source = output_dimensions(description, "source")
    scan = description["interlace_mode"]
    fields = scan in {"interleaved", "alternate"}
    fmt = description["format"]
    target_format = settings["pixel_format"]
    mode = settings["video_mode"]
    target = output_dimensions(description, mode)
    native_rate = Fraction(source[2] * (2 if fields else 1), source[3])
    if mode == "source":
        target = (*source[:2], native_rate.numerator, native_rate.denominator)
    profile = settings["video_profile"]
    fixed = input_caps(Gst, target_format, target)
    encoder = make(Gst, nvenc_factory)
    if not profile_sink_caps(Gst, encoder, "h264", profile).can_intersect(fixed):
        raise WorkerDiagnostic("unsupported_format", "The selected GPU cannot encode this WebRTC video mode.")
    configure_nvenc(encoder, settings, target[2:])
    chain = []
    if fields:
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
    if source[:2] != target[:2]:
        chain.append(make(Gst, "videoconvertscale" if fmt != target_format else "videoscale"))
    elif fmt != target_format:
        chain.append(make(Gst, "videoconvert"))
    if native_rate != Fraction(*target[2:]):
        chain.append(make(Gst, "videorate"))
    if chain or scan is None:
        chain.append(make(Gst, "capsfilter", caps=fixed))
    return [
        *chain, encoder, make(Gst, "capsfilter", caps=output_caps(Gst, "h264", profile)),
        make(Gst, "h264parse", config_interval=-1), make(Gst, "capsfilter", caps=output_caps(Gst, "h264")),
    ]
