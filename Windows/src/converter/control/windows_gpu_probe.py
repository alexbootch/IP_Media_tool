"""Extend the disposable Windows GPU inventory with verified AV1 output modes."""

import json
import os
from pathlib import Path
import re
import sys
import tempfile

from converter.hardware.encoder_capabilities import EncoderCapabilityManager
from converter.hardware.gpu import probe


AV1_FACTORY = re.compile(r"nvav1(?:device[0-9]+)?enc")


class WindowsEncoderCapabilities(EncoderCapabilityManager):
    """Use the platform probe while retaining the shared cache and refresh API."""

    probe_module = "converter.control.windows_gpu_probe"


def add_av1_modes(payload):
    """Verify system-memory input modes, NVENC tuning and the AV1 transport caps in NULL."""
    from gi.repository import Gst

    from converter.node_sdk.gst_pipeline import make
    from converter.node_sdk.nvenc_video import MODES, input_caps, tuning_options

    frame_caps = Gst.Caps.from_string("video/x-av1,stream-format=obu-stream,alignment=frame")
    mux = Gst.ElementFactory.find("mpegtsmux")
    parser = Gst.ElementFactory.find("av1parse")
    if not mux or not parser:
        return
    mux_element = mux.create(None)
    if mux_element is None or mux_element.find_property("enable-custom-mappings") is None:
        return
    if not any(pad.direction == Gst.PadDirection.SINK and pad.get_caps().can_intersect(frame_caps)
               for pad in mux.get_static_pad_templates()):
        return
    for adapter in payload["adapters"]:
        for codec in adapter.get("codecs", ()):
            if codec.get("codec") != "av1" or not AV1_FACTORY.fullmatch(codec.get("element", "")):
                continue
            factory = Gst.ElementFactory.find(codec["element"])
            encoder = factory.create(None) if factory else None
            if not encoder:
                continue
            options = tuning_options(encoder)
            if not options["rate_control"]:
                continue
            modes = []
            for profile in codec.get("profiles", ()):
                output = Gst.Caps.from_string(f"video/x-av1,profile={profile},stream-format=obu-stream,alignment=tu")
                tail = make(Gst, "capsfilter", caps=output)
                pipeline = Gst.Bin.new(None)
                pipeline.add(encoder)
                pipeline.add(tail)
                try:
                    if not encoder.link(tail):
                        continue
                    caps = encoder.get_static_pad("sink").query_caps(None)
                    formats = []
                    for fmt in codec.get("input_formats", ()):
                        if not fmt.startswith(("NV", "P0", "P2", "Y444", "I4", "Y42")):
                            continue
                        if caps.can_intersect(input_caps(Gst, fmt)):
                            accepted = ["source", *(name for name, mode in MODES.items()
                                                     if "p" in name and caps.can_intersect(input_caps(Gst, fmt, mode)))]
                            formats.append({"format": fmt, "modes": accepted})
                    if formats:
                        modes.append({"profile": profile, "formats": formats})
                finally:
                    encoder.unlink(tail)
                    pipeline.remove(encoder)
            codec.update(encoder_modes=modes, encoder_options=options)


def main():
    """Publish the initial Windows inventory, then the completed isolated capabilities."""
    arguments = sys.argv[1:]
    payload = probe.inventory()
    if "--windows-capabilities" in arguments:
        print(json.dumps(payload), flush=True)
    if "--inventory" not in arguments:
        with probe.gst_dll_directories(), tempfile.TemporaryDirectory(prefix="ip-media-gpu-registry-") as directory:
            os.environ["GST_REGISTRY"] = str(Path(directory) / "registry.bin")
            payload = probe.probe_encoders(payload)
            if payload.get("gstreamer_version") and any(
                    codec.get("codec") == "av1" for adapter in payload["adapters"] for codec in adapter.get("codecs", ())):
                try:
                    add_av1_modes(payload)
                except Exception as error:
                    print(f"NVENC AV1 capabilities unavailable: {error}", file=sys.stderr, flush=True)
    print(json.dumps(payload))


if __name__ == "__main__":
    main()
