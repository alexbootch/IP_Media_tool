"""Convert raw video only as required by the selected MPEG-TS encoder."""

from fractions import Fraction

from converter.node_sdk import WorkerDiagnostic
from converter.node_sdk.gst_pipeline import make, set_enum
from converter.node_sdk.nvenc_video import configure_nvenc, input_caps, output_caps, profile_sink_caps


MODES = {
    "720p50": (1280, 720, 50, 1), "720p5994": (1280, 720, 60000, 1001), "720p60": (1280, 720, 60, 1),
    "1080i50": (1920, 1080, 25, 1), "1080i5994": (1920, 1080, 30000, 1001), "1080i60": (1920, 1080, 30, 1),
    "1080p2398": (1920, 1080, 24000, 1001), "1080p24": (1920, 1080, 24, 1), "1080p25": (1920, 1080, 25, 1),
    "1080p2997": (1920, 1080, 30000, 1001), "1080p30": (1920, 1080, 30, 1), "1080p50": (1920, 1080, 50, 1),
    "1080p5994": (1920, 1080, 60000, 1001), "1080p60": (1920, 1080, 60, 1), "2160p25": (3840, 2160, 25, 1),
    "2160p50": (3840, 2160, 50, 1), "2160p5994": (3840, 2160, 60000, 1001), "2160p60": (3840, 2160, 60, 1),
}

PROFILE_FORMATS = {
    "constrained-baseline": ("I420", "NV12", "YV12"),
    "baseline": ("I420", "NV12", "YV12"),
    "main": ("I420", "NV12", "YV12"),
    "high": ("I420", "NV12", "YV12"),
    "high-10": ("I420_10LE",),
    "high-4:2:2": ("Y42B", "I422_10LE"),
    "high-4:4:4": ("Y444", "Y444_10LE"),
}
BASELINE = {"baseline", "constrained-baseline"}
JPEGXS_FORMATS = ("Y42B", "I422_10LE", "I422_12LE", "Y444", "Y444_10LE", "Y444_12LE")
JPEGXS_DEFAULT_BPP = 3
# Repack formats outside the linear deinterlacer's processing caps at their native depth.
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


def validate_jpegxs(settings):
    """Reject incompatible wavelet and slice parameters before opening a pipeline."""
    options = settings.get("jpegxs", {})
    horizontal, vertical = options.get("decomp_h", 5), options.get("decomp_v", 2)
    if horizontal < vertical:
        raise WorkerDiagnostic("invalid_config", "Горизонтальна декомпозиція JPEG XS має бути не меншою за вертикальну.")
    if options.get("slice_height", 16) % (2 ** vertical):
        raise WorkerDiagnostic("invalid_config", "Висота слайса JPEG XS має бути кратною 2 у степені вертикальної декомпозиції.")


def jpegxs_encoder(Gst, settings):
    """Build the frame-aligned CPU encoder with the tuning available in GStreamer 1.28."""
    options = settings.get("jpegxs", {})
    encoder = make(Gst, "svtjpegxsenc", bits_per_pixel=options.get("bits_per_pixel", JPEGXS_DEFAULT_BPP),
                   threads=options.get("threads", 0), slice_height=options.get("slice_height", 16),
                   decomp_h=options.get("decomp_h", 5), decomp_v=options.get("decomp_v", 2))
    set_enum(encoder, "quant-mode", options.get("quant_mode", "deadzone"))
    set_enum(encoder, "rate-control-mode", options.get("rate_control_mode", "cbr-precinct"))
    set_enum(encoder, "coding-signs", options.get("coding_signs", "disable"))
    return encoder


def jpegxs_formats(raw, pixel_format):
    """Prefer the source depth and chroma when choosing a planar format for MPEG-TS."""
    if pixel_format != "auto":
        if pixel_format not in JPEGXS_FORMATS:
            raise WorkerDiagnostic("invalid_config", "MPEG-TS JPEG XS requires 4:2:2 or 4:4:4.")
        return (pixel_format,)
    from gi.repository import GstVideo

    info = GstVideo.VideoInfo.new_from_caps(raw).finfo
    depth = max(info.depth[:info.n_components])
    index = 0 if depth <= 8 else 1 if depth <= 10 else 2
    if info.n_components >= 3 and info.w_sub[1] == 0 and info.h_sub[1] == 0:
        index += 3
    return (JPEGXS_FORMATS[index],)


def encoder_formats(profile, pixel_format, interlaced, b_frames):
    """Constrain raw formats for an explicit profile before negotiating video."""
    if profile == "auto":
        return (pixel_format,) if pixel_format != "auto" else ()
    formats = PROFILE_FORMATS.get(profile)
    if formats is None:
        raise WorkerDiagnostic("invalid_config", f"Profile {profile} is unavailable for H.264.")
    if profile in BASELINE and (interlaced or b_frames):
        raise WorkerDiagnostic("unsupported_format", "H.264 Baseline requires progressive video without B-frames.")
    if pixel_format == "auto":
        return formats
    if pixel_format not in formats:
        raise WorkerDiagnostic("invalid_config", f"Profile {profile} cannot encode pixel format {pixel_format}.")
    return (pixel_format,)


def configure_encoder(Gst, encoder, settings, interlaced):
    """Apply the live rate control, latency and GOP options supported by the software encoder."""
    preset = settings.get("speed_preset", "veryfast")
    b_frames = settings.get("b_frames", 0)
    set_enum(encoder, "speed-preset", preset)
    if settings.get("low_latency", True):
        if b_frames:
            raise WorkerDiagnostic("invalid_config", "Disable low-latency tuning to use B-frames.")
        Gst.util_set_object_arg(encoder, "tune", "zerolatency")
    rate_control = settings.get("rate_control", "bitrate")
    quantizer = settings.get("quantizer", 23)
    fixed_mux = settings.get("mux_rate_mode", "variable") != "variable"
    encoder.set_property("interlaced", interlaced)
    encoder.set_property("bframes", b_frames)
    set_enum(encoder, "pass", {"bitrate": "cbr", "cbr": "cbr", "cqp": "quant", "crf": "qual"}[rate_control])
    if rate_control in {"cqp", "crf"}:
        encoder.set_property("quantizer", quantizer)
    if rate_control == "cbr":
        encoder.set_property("vbv-buf-capacity", 1000)
        set_enum(encoder, "nal-hrd", "cbr")
    elif rate_control != "cqp":
        vbv = settings.get("vbv_buffer_ms")
        if fixed_mux and not vbv:
            vbv = 600
        if vbv is not None:
            encoder.set_property("vbv-buf-capacity", vbv)


def preferred_formats(fmt, constraints):
    """Retain source chroma and depth when the selected format or profile allows it."""
    candidates = [fmt]
    if fmt == "P010_10LE":
        candidates.append("I420_10LE")
    elif fmt == "P012_LE":
        candidates.extend(("I420_12LE", "I420_10LE"))
    elif fmt == "v210" or "10" in fmt or "12" in fmt or "16" in fmt:
        candidates.extend(("I422_10LE", "I420_10LE"))
    if fmt in {"v210", "UYVY", "YUY2", "Y42B", "NV16", "NV61"} or fmt.startswith("I422"):
        candidates.append("Y42B")
    candidates.append("I420")
    if constraints:
        return [candidate for candidate in candidates if candidate in constraints] + list(constraints)
    return candidates


def key_interval_frames(settings, fps_num, fps_den):
    """Resolve a time interval against the output frame rate, or honor a legacy count."""
    if "gop_frames" in settings:
        return settings["gop_frames"]
    seconds = Fraction(str(settings.get("gop_seconds", 1)))
    return max(1, round(seconds * Fraction(fps_num, fps_den)))


def linear_deinterlacer(Gst, *, strict=False):
    """Convert both fields to full progressive frames at their original cadence."""
    element = make(Gst, "deinterlace")
    set_enum(element, "mode", "auto-strict" if strict else "interlaced")
    set_enum(element, "fields", "all")
    set_enum(element, "method", "linear")
    return element


def nvenc_progressive_input(Gst, raw, description, source, target, pixel_format):
    """Deinterlace at native depth before converting to the selected NVENC input format."""
    fmt = description["format"]
    intermediate = DEINTERLACE_FORMAT.get(fmt, fmt)
    chain = []
    if intermediate != fmt:
        field_caps = raw.copy()
        field_caps.set_value("format", intermediate)
        chain.extend((make(Gst, "videoconvert"), make(Gst, "capsfilter", caps=field_caps)))
    # Forced mode propagates fixed progressive caps upstream without halving the
    # field rate. Auto-strict transforms the query while the output filter
    # below requires progressive video at the negotiated rate.
    chain.append(linear_deinterlacer(Gst, strict=True))
    if intermediate != pixel_format or source[:2] != target[:2]:
        converter = "videoconvertscale" if source[:2] != target[:2] else "videoconvert"
        chain.append(make(Gst, converter))
    if target[2] * source[3] != 2 * source[2] * target[3]:
        chain.append(make(Gst, "videorate"))
    return [*chain, make(Gst, "capsfilter", caps=input_caps(Gst, pixel_format, target))]


def build_video(Gst, description, settings, *, nvenc_factory=None):
    """Return a selective raw conversion branch followed by the selected encoder."""
    jpegxs = settings["video_codec"] == "jpegxs"
    rate = description["framerate"]
    scan = description["interlace_mode"]
    supported_scan = {None, "progressive", "interleaved"}
    if nvenc_factory:
        supported_scan.add("alternate")
    if rate is None or scan not in supported_scan:
        raise WorkerDiagnostic("unsupported_format", "SRT encoding needs fixed-rate progressive or interleaved video.")
    mode = settings["video_mode"]
    source = output_dimensions(description, "source")
    width, height, n, d = output_dimensions(description, mode)
    source_fields = scan in {"interleaved", "alternate"}
    target_fields = source_fields and not nvenc_factory if mode == "source" else "i" in mode
    if nvenc_factory and mode == "source" and source_fields:
        fps = Fraction(2 * n, d)
        n, d = fps.numerator, fps.denominator
    if nvenc_factory and target_fields:
        raise WorkerDiagnostic("unsupported_format",
                               "NVENC in the primary runtime requires progressive output. Select a progressive video mode.")
    resize = (width, height) != source[:2]
    rate_change = n * source[3] != d * source[2]
    deinterlace = source_fields and (resize or rate_change or not target_fields)
    interlace = target_fields and (deinterlace or not source_fields)
    field_order = description["field_order"]
    if interlace and field_order is None:
        field_order = "top-field-first"
    raw = Gst.Caps.from_string(description["caps"])
    pixel_format = settings.get("pixel_format", "auto")
    hardware_caps = None
    if nvenc_factory:
        codec, profile = settings["hardware_codec"], settings["video_profile"]
        encoder = make(Gst, nvenc_factory)
        hardware_caps = profile_sink_caps(Gst, encoder, codec, profile)
        if not hardware_caps.can_intersect(input_caps(Gst, pixel_format, (width, height, n, d))):
            raise WorkerDiagnostic("unsupported_format",
                                   "The selected GPU cannot encode this raster, frame rate, pixel format and NVENC profile.")
        constraints = (pixel_format,)
        configure_nvenc(encoder, settings, (n, d))
        parser = {"h264": "h264parse", "hevc": "h265parse"}[codec]
        encoded = [encoder, make(Gst, "capsfilter", caps=output_caps(Gst, codec, profile)),
                   make(Gst, parser, config_interval=-1), make(Gst, "capsfilter", caps=output_caps(Gst, codec))]
        if deinterlace:
            return [*nvenc_progressive_input(Gst, raw, description, source, (width, height, n, d), pixel_format), *encoded]
    elif jpegxs:
        if (d not in {1, 1001} or (d == 1001 and n % 1000) or n > 65535 * (1000 if d == 1001 else 1)):
            raise WorkerDiagnostic("unsupported_format", "JPEG XS in MPEG-TS requires an integer frame rate or N×1000/1001.")
        if target_fields and field_order is None:
            raise WorkerDiagnostic("unsupported_format", "JPEG XS requires a known field order for interlaced video.")
        if target_fields and height % 2:
            raise WorkerDiagnostic("unsupported_format", "Interlaced JPEG XS requires an even frame height.")
        constraints = jpegxs_formats(raw, pixel_format)
        encoder = jpegxs_encoder(Gst, settings)
        encoded = [encoder, make(Gst, "capsfilter", caps=Gst.Caps.from_string("image/x-jxsc,alignment=frame"))]
        if target_fields:
            # H.222.0 writes the codestream picture height into the JPEG XS PMT descriptor.
            # SVT emits two field codestreams but advertises the full frame height to mpegtsmux.
            field_caps = Gst.Caps.from_string(f"image/x-jxsc,height=(int){height // 2}")
            encoded.append(make(Gst, "capssetter", caps=field_caps, join=True, replace=False))
    else:
        profile = settings.get("video_profile", "auto")
        constraints = encoder_formats(profile, pixel_format, target_fields, settings.get("b_frames", 0))
        encoder = make(Gst, "x264enc", bitrate=settings.get("bitrate_kbps", 6000),
                       key_int_max=key_interval_frames(settings, n, d))
        configure_encoder(Gst, encoder, settings, target_fields)
        encoded = [encoder]
        if profile != "auto":
            encoded.append(encoded_caps(Gst, profile))
        encoded.extend((make(Gst, "h264parse", config_interval=-1), encoded_caps(Gst)))

    chain = []
    if deinterlace:
        chain.append(linear_deinterlacer(Gst))
    if resize:
        chain.append(make(Gst, "videoscale"))
    if rate_change or deinterlace or interlace:
        chain.append(make(Gst, "videorate"))
    if interlace:
        element = make(Gst, "interlace", top_field_first=field_order != "bottom-field-first")
        set_enum(element, "field-pattern", "1:1")
        chain.append(element)

    fmt = description["format"]
    if not chain and (not constraints or fmt in constraints):
        sink_caps = hardware_caps if hardware_caps is not None else encoder.get_static_pad("sink").query_caps(None)
        if raw.can_intersect(sink_caps):
            return encoded

    # Fix the raw format once, with the same format throughout the conversion chain.
    caps = choose_raw_caps(Gst, preferred_formats(fmt, constraints), chain, encoder, width, height, n, d,
                           target_fields, field_order if jpegxs else None)
    target_format = caps.get_structure(0).get_string("format")
    if target_format != fmt:
        chain[:0] = [make(Gst, "videoconvert"), make(Gst, "capsfilter", caps=Gst.Caps.from_string(
            f"video/x-raw,format={target_format}"))]
    if interlace:
        # Each progressive frame contributes one field to the interlaced output.
        progressive = Gst.Caps.from_string(
            f"video/x-raw,format={target_format},width={width},height={height},framerate={2 * n}/{d},interlace-mode=progressive")
        chain.insert(-1, make(Gst, "capsfilter", caps=progressive))
    return [*chain, make(Gst, "capsfilter", caps=caps), *encoded]


def choose_raw_caps(Gst, candidates, chain, encoder, width, height, n, d, fields, field_order):
    """Choose the earliest format that every stage can carry to the encoder."""
    scan = "interleaved" if fields else "progressive"
    for fmt in dict.fromkeys(candidates):
        media = Gst.Caps.from_string(f"video/x-raw,format={fmt}")
        if any(not media.can_intersect(element.get_static_pad("sink").query_caps(None))
               for element in chain):
            continue
        caps = Gst.Caps.from_string(
            f"video/x-raw,format={fmt},width={width},height={height},framerate={n}/{d},interlace-mode={scan}")
        if fields and field_order:
            caps.set_value("field-order", field_order)
        if caps.can_intersect(encoder.get_static_pad("sink").query_caps(None)):
            return caps
    formats = ", ".join(dict.fromkeys(candidates))
    raise WorkerDiagnostic("unsupported_format",
                           f"The SRT conversion and encoder cannot carry the requested video format ({formats}).")


def encoded_caps(Gst, profile=None):
    """Constrain the encoder profile when requested and carry Annex B access units."""
    caps = Gst.Caps.from_string("video/x-h264,stream-format=byte-stream,alignment=au")
    if profile is not None:
        caps.set_value("profile", profile)
    return make(Gst, "capsfilter", caps=caps)
