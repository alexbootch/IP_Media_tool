"""Short-lived GStreamer NDI device provider."""

import json
import sys
import time

from converter.ndi.discovery import MAX_SOURCES, SEARCH_SECONDS


def find_sources():
    """Start only the NDI provider, collect its current devices and stop it."""
    import gi

    gi.require_version("Gst", "1.0")
    from gi.repository import Gst

    Gst.init(None)
    factory = Gst.DeviceProviderFactory.find("ndideviceprovider")
    provider = factory.get() if factory is not None else None
    if provider is None or not provider.start():
        raise RuntimeError("Cannot start the GStreamer NDI device provider.")
    try:
        time.sleep(SEARCH_SECONDS)
        sources = set()
        for device in provider.get_devices():
            properties = device.get_properties()
            name = properties.get_string("ndi-name") if properties is not None else None
            address = properties.get_string("url-address") if properties is not None else None
            if name:
                sources.add((name, address or ""))
        ordered = sorted(sources, key=lambda source: (source[0].casefold(), source[0], source[1]))
        return {
            "sources": [{"ndi_name": name, "url_address": address or None} for name, address in ordered[:MAX_SOURCES]],
            "truncated": len(ordered) > MAX_SOURCES,
        }
    finally:
        provider.stop()


def main():
    """Write the snapshot for the API helper process."""
    print(json.dumps(find_sources(), ensure_ascii=True))


if __name__ == "__main__":
    try:
        main()
    except (ImportError, RuntimeError, ValueError) as error:
        print(f"NDI discovery failed: {error}", file=sys.stderr)
        raise SystemExit(1) from None
