"""Resolve one CUDA GPU and validate the settings of its fixed NVENC factory."""

import re

from converter.node_sdk import WorkerDiagnostic
from converter.node_sdk.gst_pipeline import make, set_enum


FACTORY = {
    "h264": re.compile(r"nvh264(?:device[0-9]+)?enc"),
    "hevc": re.compile(r"nvh265(?:device[0-9]+)?enc"),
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


def device_factory(Gst, codec, adapter_id):
    """Resolve a saved NVIDIA UUID or choose the lowest available CUDA ordinal."""
    from gi.repository import GObject
    from converter.hardware.gpu.probe import cuda_devices

    try:
        devices = cuda_devices()
    except (OSError, RuntimeError, AttributeError) as error:
        raise WorkerDiagnostic("hardware_unavailable", f"CUDA inventory failed: {error}") from None
    ordinals = {index for index, device in devices.items()
                if adapter_id is None or f"nvidia:{device['uuid']}".lower() == adapter_id.lower()}
    if not ordinals:
        raise WorkerDiagnostic("hardware_unavailable", "The selected NVIDIA GPU is unavailable to this worker.")
    factories = Gst.Registry.get().get_feature_list(Gst.ElementFactory)
    available = []
    for factory in factories:
        if factory.get_plugin_name() != "nvcodec" or not FACTORY[codec].fullmatch(factory.get_name()):
            continue
        element = factory.create(None)
        prop = element.find_property("cuda-device-id") if element is not None else None
        if prop and not prop.flags & GObject.ParamFlags.WRITABLE:
            ordinal = element.get_property("cuda-device-id")
            if ordinal in ordinals:
                available.append((ordinal, factory.get_name()))
    if available:
        return min(available)[1]
    raise WorkerDiagnostic("hardware_unavailable", f"The selected GPU exposes no device-bound NVENC {codec} encoder.")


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
    from converter.node_sdk.mpegts_video import MODES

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


def configure_nvenc(encoder, settings, fps):
    """Apply validated NVENC tuning and reject options unsupported by this device."""
    from converter.node_sdk.mpegts_video import key_interval_frames

    options = tuning_options(encoder)
    rate_control = settings["rate_control"]
    try:
        if rate_control not in options["rate_control"]:
            raise ValueError("rate_control")
        set_enum(encoder, "rc-mode", RATE_MODES[rate_control])
        for key, (prop, _) in ENUM_SETTINGS.items():
            if key in settings:
                if settings[key] not in options[key]:
                    raise ValueError(key)
                set_enum(encoder, prop, settings[key])
        for key, prop in INTEGER_SETTINGS.items():
            value = settings.get(key, 0)
            if value > options[key]:
                raise ValueError(key)
            if options[key]:
                encoder.set_property(prop, value)
        for key, prop in BOOLEAN_SETTINGS.items():
            if settings.get(key):
                if not options[key]:
                    raise ValueError(key)
                encoder.set_property(prop, True)
        if settings.get("b_frames") and settings["video_profile"] in {"baseline", "constrained-baseline"}:
            raise ValueError("b_frames")
        if settings.get("tune") == "ultra-low-latency" and (settings.get("lookahead_frames") or settings.get("b_frames")):
            raise ValueError("ultra-low-latency")
        encoder.set_property("gop-size", key_interval_frames(settings, *fps))
        encoder.set_property("repeat-sequence-header", True)
        if settings.get("zerolatency") and encoder.find_property("zerolatency") is not None:
            encoder.set_property("zerolatency", True)
        if rate_control == "cqp":
            for property_name in CQP_PROPERTIES:
                encoder.set_property(property_name, settings.get("quantizer", 23))
        else:
            # The nvcodec properties are in units of 1024 bits, while the UI uses SI kbit.
            target = settings.get("bitrate_kbps", 6000)
            encoder.set_property("bitrate", target * 1000 // 1024)
            if rate_control == "vbr":
                peak = settings.get("max_bitrate_kbps", target)
                if peak < target:
                    raise ValueError("max_bitrate_kbps")
                encoder.set_property("max-bitrate", peak * 1000 // 1024)
    except (TypeError, ValueError) as error:
        raise WorkerDiagnostic("invalid_config", f"Unsupported NVENC setting: {error}.") from None
