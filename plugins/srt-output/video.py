"""Convert a raw SHM video stream only as required by the selected SRT encoder."""

from converter.node_sdk import WorkerDiagnostic
from converter.node_sdk.gst_pipeline import make, set_enum


MODES = {
    "720p50": (1280, 720, 50, 1), "720p5994": (1280, 720, 60000, 1001), "720p60": (1280, 720, 60, 1),
    "1080i50": (1920, 1080, 25, 1), "1080i5994": (1920, 1080, 30000, 1001), "1080i60": (1920, 1080, 30, 1),
    "1080p2398": (1920, 1080, 24000, 1001), "1080p24": (1920, 1080, 24, 1), "1080p25": (1920, 1080, 25, 1),
    "1080p2997": (1920, 1080, 30000, 1001), "1080p30": (1920, 1080, 30, 1), "1080p50": (1920, 1080, 50, 1),
    "1080p5994": (1920, 1080, 60000, 1001), "1080p60": (1920, 1080, 60, 1), "2160p25": (3840, 2160, 25, 1),
    "2160p50": (3840, 2160, 50, 1), "2160p5994": (3840, 2160, 60000, 1001), "2160p60": (3840, 2160, 60, 1),
}

PROFILE_FORMATS = {
    "h264": {
        "constrained-baseline": ("I420", "NV12", "YV12"),
        "baseline": ("I420", "NV12", "YV12"),
        "main": ("I420", "NV12", "YV12"),
        "high": ("I420", "NV12", "YV12"),
        "high-10": ("I420_10LE",),
        "high-4:2:2": ("Y42B", "I422_10LE"),
        "high-4:4:4": ("Y444", "Y444_10LE"),
    },
    "h265": {
        "main": ("I420",),
        "main-10": ("I420_10LE",),
        "main-422-10": ("Y42B", "I422_10LE"),
        "main-444": ("Y444",),
        "main-444-10": ("Y444_10LE",),
    },
}
BASELINE = {"baseline", "constrained-baseline"}
X265_LOOKAHEAD = {
    "ultrafast": 5, "superfast": 10, "veryfast": 15, "faster": 15, "fast": 15,
    "medium": 20, "slow": 25, "slower": 40, "veryslow": 40, "placebo": 60,
}


def encoder_formats(codec, profile, pixel_format, interlaced, b_frames):
    """Constrain raw formats for an explicit profile before negotiating video."""
    if profile == "auto":
        return (pixel_format,) if pixel_format != "auto" else ()
    formats = PROFILE_FORMATS[codec].get(profile)
    if formats is None:
        raise WorkerDiagnostic("invalid_config", f"Profile {profile} is unavailable for {codec}.")
    if profile in BASELINE and (interlaced or b_frames):
        raise WorkerDiagnostic("unsupported_format", "H.264 Baseline requires progressive video without B-frames.")
    if pixel_format == "auto":
        return formats
    if pixel_format not in formats:
        raise WorkerDiagnostic("invalid_config", f"Profile {profile} cannot encode pixel format {pixel_format}.")
    return (pixel_format,)


def configure_encoder(Gst, encoder, codec, settings, interlaced):
    """Apply the live rate control, latency and GOP options supported by the software encoder."""
    preset = settings.get("speed_preset", "veryfast")
    b_frames = settings.get("b_frames", 0)
    set_enum(encoder, "speed-preset", preset)
    if settings.get("low_latency", True):
        if b_frames:
            raise WorkerDiagnostic("invalid_config", "Disable low-latency tuning to use B-frames.")
        # x264 tune is a flags property, whereas x265 tune is an enum.
        Gst.util_set_object_arg(encoder, "tune", "zerolatency")
    rate_control = settings.get("rate_control", "bitrate")
    quantizer = settings.get("quantizer", 23)
    fixed_mux = settings.get("mux_rate_mode", "variable") != "variable"
    if codec == "h264":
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
        return
    if rate_control == "crf":
        raise WorkerDiagnostic("invalid_config", "The x265 configuration supports ABR, CBR and CQP modes.")
    if rate_control == "cqp":
        encoder.set_property("qp", quantizer)
    # x265enc applies the option string after preset and tune, so only frame parallelism is overridden.
    options = [f"frame-threads={settings.get('frame_threads', 1)}"]
    if "b_frames" in settings:
        options.append(f"bframes={b_frames}")
        if b_frames >= X265_LOOKAHEAD[preset]:
            options.append(f"rc-lookahead={b_frames + 1}")
    if rate_control == "cbr" or (fixed_mux and rate_control == "bitrate"):
        bitrate = settings.get("bitrate_kbps", 6000)
        options.extend((f"vbv-maxrate={bitrate}", f"vbv-bufsize={bitrate}"))
        if rate_control == "cbr":
            options.extend(("strict-cbr=1", "hrd=1"))
    encoder.set_property("option-string", ":".join(options))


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


def build_video(Gst, description, settings):
    """Return a selective raw conversion branch followed by encoder and parser."""
    rate = description["framerate"]
    scan = description["interlace_mode"]
    if rate is None or scan not in {None, "progressive", "interleaved"}:
        raise WorkerDiagnostic("unsupported_format", "SRT encoding needs fixed-rate progressive or interleaved video.")
    codec = settings["video_codec"]
    mode = settings["video_mode"]
    source = (description["width"], description["height"], rate["fps_num"], rate["fps_den"])
    width, height, n, d = MODES.get(mode, source)
    source_fields = scan == "interleaved"
    target_fields = source_fields if mode == "source" else "i" in mode
    if target_fields and codec == "h265":
        raise WorkerDiagnostic("unsupported_format", "Select a progressive output mode for software H.265.")

    profile = settings.get("video_profile", "auto")
    pixel_format = settings.get("pixel_format", "auto")
    constraints = encoder_formats(codec, profile, pixel_format, target_fields, settings.get("b_frames", 0))
    resize = (width, height) != source[:2]
    rate_change = n * source[3] != d * source[2]
    deinterlace = source_fields and (resize or rate_change or not target_fields)
    interlace = target_fields and (deinterlace or not source_fields)
    encoder = make(Gst, "x264enc" if codec == "h264" else "x265enc",
                   bitrate=settings.get("bitrate_kbps", 6000), key_int_max=settings.get("gop_frames", 50))
    configure_encoder(Gst, encoder, codec, settings, target_fields)
    parser = make(Gst, f"{codec}parse", config_interval=-1)
    encoded = [encoder]
    if profile != "auto":
        encoded.append(encoded_caps(Gst, codec, profile))
    encoded.extend((parser, encoded_caps(Gst, codec)))

    chain = []
    if deinterlace:
        element = make(Gst, "deinterlace")
        set_enum(element, "mode", "interlaced")
        set_enum(element, "fields", "all")
        set_enum(element, "method", "linear")
        chain.append(element)
    if resize:
        chain.append(make(Gst, "videoscale"))
    if rate_change or deinterlace or interlace:
        chain.append(make(Gst, "videorate"))
    if interlace:
        element = make(Gst, "interlace", top_field_first=description["field_order"] != "bottom-field-first")
        set_enum(element, "field-pattern", "1:1")
        chain.append(element)

    raw = Gst.Caps.from_string(description["caps"])
    fmt = description["format"]
    if not chain and (not constraints or fmt in constraints):
        if raw.can_intersect(encoder.get_static_pad("sink").query_caps(None)):
            return encoded

    # Fix the raw format once, with the same format throughout the conversion chain.
    caps = choose_raw_caps(Gst, preferred_formats(fmt, constraints), chain, encoder, width, height, n, d, target_fields)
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


def choose_raw_caps(Gst, candidates, chain, encoder, width, height, n, d, fields):
    """Choose the earliest format that every stage can carry to the encoder."""
    scan = "interleaved" if fields else "progressive"
    for fmt in dict.fromkeys(candidates):
        media = Gst.Caps.from_string(f"video/x-raw,format={fmt}")
        if any(not media.can_intersect(element.get_static_pad("sink").query_caps(None))
               for element in chain):
            continue
        caps = Gst.Caps.from_string(
            f"video/x-raw,format={fmt},width={width},height={height},framerate={n}/{d},interlace-mode={scan}")
        if caps.can_intersect(encoder.get_static_pad("sink").query_caps(None)):
            return caps
    formats = ", ".join(dict.fromkeys(candidates))
    raise WorkerDiagnostic("unsupported_format",
                           f"The SRT conversion and encoder cannot carry the requested video format ({formats}).")


def encoded_caps(Gst, codec, profile=None):
    """Constrain the encoder profile when requested and carry Annex B access units."""
    caps = Gst.Caps.from_string(f"video/x-{codec},stream-format=byte-stream,alignment=au")
    if profile is not None:
        caps.set_value("profile", profile)
    return make(Gst, "capsfilter", caps=caps)
