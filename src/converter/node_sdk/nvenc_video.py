"""Inspect the formats and settings reported by NVIDIA encoder factories."""

import re

from converter.node_sdk.gst_pipeline import make


FACTORY = {
    "h264": re.compile(r"nvh264(?:device[0-9]+)?enc"),
    "hevc": re.compile(r"nvh265(?:device[0-9]+)?enc"),
}
MODES = {
    "720p50": (1280, 720, 50, 1), "720p5994": (1280, 720, 60000, 1001), "720p60": (1280, 720, 60, 1),
    "1080i50": (1920, 1080, 25, 1), "1080i5994": (1920, 1080, 30000, 1001), "1080i60": (1920, 1080, 30, 1),
    "1080p2398": (1920, 1080, 24000, 1001), "1080p24": (1920, 1080, 24, 1), "1080p25": (1920, 1080, 25, 1),
    "1080p2997": (1920, 1080, 30000, 1001), "1080p30": (1920, 1080, 30, 1), "1080p50": (1920, 1080, 50, 1),
    "1080p5994": (1920, 1080, 60000, 1001), "1080p60": (1920, 1080, 60, 1), "2160p25": (3840, 2160, 25, 1),
    "2160p50": (3840, 2160, 50, 1), "2160p5994": (3840, 2160, 60000, 1001), "2160p60": (3840, 2160, 60, 1),
}
MEDIA = {"h264": "video/x-h264", "hevc": "video/x-h265"}
RATE_MODES = {"cbr": "cbr", "vbr": "vbr", "cqp": "constqp"}
ENUM_SETTINGS = {
    "preset": ("preset", ("p1", "p2", "p3", "p4", "p5", "p6", "p7")),
    "tune": ("tune", ("high-quality", "low-latency", "ultra-low-latency")),
    "multi_pass": ("multi-pass", ("disabled", "two-pass-quarter", "two-pass")),
}
INTEGER_SETTINGS = {"b_frames": "bframes", "lookahead_frames": "rc-lookahead", "vbv_kbits": "vbv-buffer-size"}
BOOLEAN_SETTINGS = {"spatial_aq": "spatial-aq", "temporal_aq": "temporal-aq"}
CQP_PROPERTIES = ("qp-const-i", "qp-const-p", "qp-const-b")


def output_caps(Gst, codec, profile=None):
    """Describe Annex B access units and optionally require a specific codec profile."""
    caps = Gst.Caps.from_string(f"{MEDIA[codec]},stream-format=byte-stream,alignment=au")
    if profile:
        caps.set_value("profile", profile)
    return caps


def profile_sink_caps(Gst, encoder, codec, profile):
    """Query the profile-dependent sink in NULL, with a real downstream caps constraint."""
    tail = make(Gst, "capsfilter", caps=output_caps(Gst, codec, profile))
    probe_bin = Gst.Bin.new(None)
    probe_bin.add(encoder)
    probe_bin.add(tail)
    try:
        if not encoder.link(tail):
            return Gst.Caps.new_empty()
        return encoder.get_static_pad("sink").query_caps(None)
    finally:
        encoder.unlink(tail)
        probe_bin.remove(encoder)


def input_caps(Gst, fmt, mode=None):
    """Describe system-memory input for a progressive mode and exact frame rate."""
    spec = f"video/x-raw,format={fmt},interlace-mode=progressive"
    if mode is not None:
        w, h, n, d = mode
        spec += f",width={w},height={h},framerate={n}/{d}"
    return Gst.Caps.from_string(spec)


def enum_values(element, name):
    """Read the enum nicks of a property on this encoder class."""
    prop = element.find_property(name)
    return {item.value_nick for item in getattr(getattr(prop, "enum_class", None), "__enum_values__", {}).values()}


def tuning_options(encoder):
    """Report the supported controls and limits queried from the device-bound element."""
    options = {key: [item for item in choices if item in enum_values(encoder, prop)]
               for key, (prop, choices) in ENUM_SETTINGS.items()}
    rate_modes = enum_values(encoder, "rc-mode")
    options["rate_control"] = [key for key, nick in RATE_MODES.items() if nick in rate_modes]
    if "cqp" in options["rate_control"] and not all(encoder.find_property(name) for name in CQP_PROPERTIES):
        options["rate_control"].remove("cqp")
    for key, name in INTEGER_SETTINGS.items():
        prop = encoder.find_property(name)
        options[key] = int(prop.maximum) if prop is not None else 0
    for key, name in BOOLEAN_SETTINGS.items():
        options[key] = encoder.find_property(name) is not None
    return options


def encoder_modes(Gst, encoder, codec, profiles, formats):
    """List profiles, native YUV inputs and standard progressive modes accepted together."""
    result = []
    for profile in profiles:
        caps = profile_sink_caps(Gst, encoder, codec, profile)
        available = []
        for fmt in formats:
            if not fmt.startswith(("NV", "P0", "P2", "Y444", "I4", "Y42", "UYVY", "YUY2")):
                continue
            if caps.can_intersect(input_caps(Gst, fmt)):
                modes = ["source", *(name for name, mode in MODES.items()
                                     if "p" in name and caps.can_intersect(input_caps(Gst, fmt, mode)))]
                available.append({"format": fmt, "modes": modes})
        if available:
            result.append({"profile": profile, "formats": available})
    return result
