"""Prepare progressive NVENC AV1 video and frame-align it for MPEG-TS."""

from fractions import Fraction

from converter.node_sdk import WorkerDiagnostic
from converter.node_sdk.gst_pipeline import make, set_enum

from .nvenc_settings import configure_nvenc, input_caps, output_caps, profile_sink_caps


MODES = {
    "720p50": (1280, 720, 50, 1), "720p5994": (1280, 720, 60000, 1001), "720p60": (1280, 720, 60, 1),
    "1080p2398": (1920, 1080, 24000, 1001), "1080p24": (1920, 1080, 24, 1), "1080p25": (1920, 1080, 25, 1),
    "1080p2997": (1920, 1080, 30000, 1001), "1080p30": (1920, 1080, 30, 1), "1080p50": (1920, 1080, 50, 1),
    "1080p5994": (1920, 1080, 60000, 1001), "1080p60": (1920, 1080, 60, 1),
    "2160p25": (3840, 2160, 25, 1), "2160p50": (3840, 2160, 50, 1),
    "2160p5994": (3840, 2160, 60000, 1001), "2160p60": (3840, 2160, 60, 1),
}
DEINTERLACE_FORMAT = {
    "v210": "I422_10LE", "P210_10LE": "I422_10LE", "NV16": "Y42B", "NV61": "Y42B",
    "P010_10LE": "I420_10LE", "P012_LE": "I420_12LE",
}


def key_interval_frames(settings, fps_num, fps_den):
    """Convert the GOP in seconds using the exact progressive output cadence."""
    return max(1, round(Fraction(str(settings.get("gop_seconds", 1))) * Fraction(fps_num, fps_den)))


def progressive_chain(Gst, description, source, target, pixel_format, interlaced):
    """Preserve the source format whenever conversion and scaling are unnecessary."""
    chain = []
    fmt = description["format"]
    cadence = Fraction(*source[2:])
    if interlaced:
        intermediate = DEINTERLACE_FORMAT.get(fmt, fmt)
        if intermediate != fmt:
            caps = Gst.Caps.from_string(description["caps"])
            caps.set_value("format", intermediate)
            chain.extend((make(Gst, "videoconvert"), make(Gst, "capsfilter", caps=caps)))
        deinterlace = make(Gst, "deinterlace")
        set_enum(deinterlace, "mode", "auto-strict")
        set_enum(deinterlace, "fields", "all")
        set_enum(deinterlace, "method", "linear")
        chain.append(deinterlace)
        cadence *= 2
        fmt = intermediate
    if source[:2] != target[:2]:
        chain.append(make(Gst, "videoconvertscale"))
    elif fmt != pixel_format:
        chain.append(make(Gst, "videoconvert"))
    if cadence != Fraction(*target[2:]):
        chain.append(make(Gst, "videorate"))
    return chain


def build_video(Gst, description, settings, *, nvenc_factory):
    """Validate raw caps on the selected GPU and produce AV1 frame-aligned OBUs."""
    scan, rate = description["interlace_mode"], description["framerate"]
    if rate is None or scan not in {None, "progressive", "interleaved", "alternate"}:
        raise WorkerDiagnostic("unsupported_format", "NVENC AV1 needs fixed-rate raw video.")
    fields = scan in {"interleaved", "alternate"}
    source = (description["width"], description["height"], rate["fps_num"], rate["fps_den"])
    if settings["video_mode"] == "source":
        fps = Fraction(*source[2:]) * (2 if fields else 1)
        target = (*source[:2], fps.numerator, fps.denominator)
    else:
        target = MODES[settings["video_mode"]]
    profile, fmt = settings["video_profile"], settings["pixel_format"]
    encoder = make(Gst, nvenc_factory)
    raw_caps = input_caps(Gst, fmt, target)
    if not profile_sink_caps(Gst, encoder, profile).can_intersect(raw_caps):
        raise WorkerDiagnostic("unsupported_format", "The selected GPU cannot encode this AV1 profile, raw format and video mode.")
    configure_nvenc(encoder, settings, target[2:])
    chain = progressive_chain(Gst, description, source, target, fmt, fields)
    mux_caps = Gst.Caps.from_string("video/x-av1,stream-format=obu-stream,alignment=frame")
    return [*chain, make(Gst, "capsfilter", caps=raw_caps), encoder,
            make(Gst, "capsfilter", caps=output_caps(Gst, profile)), make(Gst, "av1parse"),
            make(Gst, "capsfilter", caps=mux_caps)]
