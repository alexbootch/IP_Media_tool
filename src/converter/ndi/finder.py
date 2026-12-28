"""Short-lived GStreamer NDI device provider."""

import json
import os
from pathlib import Path
import sys
import time

from converter.hardware.windows import gst_dll_directories
from converter.ndi.discovery import MAX_SOURCES, SEARCH_SECONDS


def configure_windows_ndi():
    """Recover the NDI 6 runtime path after a fresh installation if needed."""
    import winreg

    variable = "NDI_RUNTIME_DIR_V6"
    current = os.environ.get(variable)
    if current and (Path(current) / "Processing.NDI.Lib.x64.dll").is_file():
        return
    location = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, location) as environment:
            installed, _ = winreg.QueryValueEx(environment, variable)
    except OSError:
        return
    if isinstance(installed, str):
        directory = Path(os.path.expandvars(installed))
        if directory.is_absolute() and (directory / "Processing.NDI.Lib.x64.dll").is_file():
            os.environ[variable] = str(directory)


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
    if os.name == "nt":
        configure_windows_ndi()
    with gst_dll_directories():
        print(json.dumps(find_sources(), ensure_ascii=True))


if __name__ == "__main__":
    try:
        main()
    except (ImportError, RuntimeError, ValueError) as error:
        print(f"NDI discovery failed: {error}", file=sys.stderr)
        raise SystemExit(1) from None
