"""Check the private Windows runtime without starting a media pipeline."""

import ctypes
import os
from pathlib import Path
import sys
import winreg


GSTREAMER_VERSION = "1.28.10"
PYTHON_VERSION = (3, 13, 17)


def ndi_directory():
    """Find the NDI 6 redistributable, including one just installed in this session."""
    paths = [os.environ.get("NDI_RUNTIME_DIR_V6")]
    location = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, location) as environment:
            paths.append(winreg.QueryValueEx(environment, "NDI_RUNTIME_DIR_V6")[0])
    except FileNotFoundError:
        pass
    for candidate in paths:
        if candidate:
            path = Path(os.path.expandvars(candidate))
            if (path / "Processing.NDI.Lib.x64.dll").is_file():
                return path
    return None


def configure_gstreamer(root, registry):
    """Select the installed DLLs, typelibs and Python bindings for this process only."""
    binary = root / "bin"
    library = root / "lib"
    plugins = library / "gstreamer-1.0"
    typelibs = library / "girepository-1.0"
    nvrtc = root / "nvrtc" / "bin" / "nvrtc64_120_0.dll"
    twolame_plugin = root / "twolame" / "plugins" / "gsttwolame.dll"
    twolame_dll = root / "twolame" / "bin" / "twolame.dll"
    for path in (binary / "gst-inspect-1.0.exe", typelibs / "Gst-1.0.typelib",
                 nvrtc, nvrtc.with_name("nvrtc-builtins64_126.dll"), twolame_plugin, twolame_dll):
        if not path.is_file():
            raise SystemExit(f"Missing GStreamer runtime file: {path}")
    bindings = root / "python-gi"
    for path in (bindings / "gi" / "_gi.cp313-win_amd64.pyd",
                 bindings / "gi" / "overrides" / "_gi_gst.cp313-win_amd64.pyd"):
        if not path.is_file():
            raise SystemExit(f"Missing file from the GStreamer {GSTREAMER_VERSION} CPython 3.13 wheel: {path}")

    ndi = ndi_directory()
    if ndi is None:
        raise SystemExit("NDI Runtime 6: DLL not found through NDI_RUNTIME_DIR_V6.")
    scanner = next(root.rglob("gst-plugin-scanner.exe"), None)
    if scanner is None:
        raise SystemExit(f"Missing GStreamer plugin scanner under {root}.")

    dll_directories = (binary, nvrtc.parent, twolame_dll.parent, ndi)
    library_handles = [os.add_dll_directory(str(directory)) for directory in dll_directories]
    system_root = Path(os.environ["SystemRoot"])
    path_entries = (*dll_directories, Path(sys.executable).parent, system_root / "System32", system_root)
    os.environ["GST_CUDA_NVRTC_LIBNAME"] = str(nvrtc)
    os.environ["NDI_RUNTIME_DIR_V6"] = str(ndi)
    os.environ["PATH"] = os.pathsep.join(map(str, path_entries))
    os.environ["PYGI_DLL_DIRS"] = str(binary)
    os.environ["GI_TYPELIB_PATH"] = str(typelibs)
    os.environ["GST_PLUGIN_PATH"] = ""
    os.environ["GST_PLUGIN_PATH_1_0"] = str(twolame_plugin.parent)
    os.environ["GST_PLUGIN_SYSTEM_PATH_1_0"] = str(plugins)
    os.environ["GST_REGISTRY"] = str(registry)
    os.environ.pop("GST_REGISTRY_1_0", None)
    os.environ.pop("GST_PLUGIN_SCANNER_1_0", None)
    os.environ["GST_PLUGIN_SCANNER"] = str(scanner)
    sys.path.insert(0, str(bindings))
    return library_handles, ndi, twolame_plugin


def verify_factories(gst, twolame_plugin):
    """Require software transport and codecs, and report hardware-dependent features."""
    required = (
        "appsrc", "appsink", "queue", "capsfilter", "clocksync",
        "videoconvert", "videoscale", "videorate", "deinterlace", "interlace", "jpegenc",
        "audioconvert", "audioresample", "audiomixer", "aacparse", "avenc_aac", "avdec_aac",
        "mpegtsmux", "tsdemux", "tsparse", "srtsrc", "srtsink", "udpsrc", "udpsink",
        "rtpjitterbuffer", "rtpmp2tpay", "rtpmp2tdepay", "h264parse", "h265parse",
        "mpegvideoparse", "av1parse", "avdec_h264", "avdec_h265", "avdec_mpeg2video",
        "x264enc", "svtjpegxsenc", "svtjpegxsdec",
        "webrtcbin", "nicesrc", "nicesink", "opusenc", "rtph264pay", "rtpopuspay",
        "ndisrc", "ndisrcdemux", "ndisinkcombiner", "ndisink", "twolamemp2enc",
    )
    cuda_composition = ("cudaupload", "cudaconvert", "cudacompositor")
    groups = {
        "DeckLink": ("decklinkvideosrc", "decklinkaudiosrc", "decklinkvideosink", "decklinkaudiosink"),
        "NVIDIA": ("nvh264enc", "nvh265enc", "nvh264dec", "nvh265dec", *cuda_composition),
        "NDI": ("ndisrc", "ndisrcdemux", "ndisinkcombiner", "ndisink"),
        "Additional MPEG-TS audio": ("twolamemp2enc", "avenc_mp2", "mpegaudioparse", "avenc_s302m", "avdec_s302m"),
    }
    find = gst.ElementFactory.find
    missing = [name for name in required if find(name) is None]
    print(f"Required factories: {len(required) - len(missing)}/{len(required)}")
    if not any(find(name) is not None for name in ("dav1ddec", "av1dec", "avdec_av1")):
        missing.append("software AV1 decoder (dav1ddec / av1dec / avdec_av1)")
    if find("nvh264enc") is not None:
        missing.extend(name for name in cuda_composition if find(name) is None)
    for label, names in groups.items():
        status = ", ".join(f"{name}={'OK' if find(name) is not None else 'missing'}" for name in names)
        print(f"{label}: {status}")
    factory = find("twolamemp2enc")
    plugin = factory.get_plugin() if factory is not None else None
    filename = plugin.get_filename() if plugin is not None else None
    if not filename or Path(filename).resolve() != twolame_plugin.resolve():
        raise SystemExit(f"twolamemp2enc was not registered from {twolame_plugin}")
    if missing:
        raise SystemExit(f"Missing required GStreamer factories: {', '.join(missing)}")


def main():
    """Validate the expected Python/GStreamer pairing and list factory availability."""
    if sys.version_info[:3] != PYTHON_VERSION or sys.maxsize <= 2**32:
        expected = ".".join(map(str, PYTHON_VERSION))
        raise SystemExit(f"Expected CPython {expected} x64, got {sys.version} ({sys.executable}).")
    root, registry = map(Path, sys.argv[1:])
    root = root.resolve(strict=True)
    handles, ndi, twolame_plugin = configure_gstreamer(root, registry)

    try:
        try:
            ctypes.WinDLL(str(ndi / "Processing.NDI.Lib.x64.dll"))
        except OSError as error:
            raise SystemExit(f"NDI Runtime 6: DLL load failed ({error})") from error
        print(f"NDI Runtime 6: DLL loaded from {ndi}")

        import gi

        for namespace in ("Gst", "GstVideo", "GstAudio", "GstSdp", "GstWebRTC"):
            gi.require_version(namespace, "1.0")
        from gi.repository import Gst, GstAudio, GstSdp, GstVideo, GstWebRTC
        from gi.overrides import Gst as overrides, _gi_gst

        Gst.init(None)
        if Gst.version_string() != f"GStreamer {GSTREAMER_VERSION}" or not all(
            Path(module.__file__).resolve().is_relative_to(root / "python-gi") for module in (gi, overrides, _gi_gst)
        ):
            raise SystemExit(f"Unexpected GStreamer runtime or GI binding: {Gst.version_string()} ({gi.__file__})")
        print(f"Python GI: {Gst.version_string()} ({gi.__file__})")
        print(f"Typelibs: {', '.join(module.__name__.rsplit('.', 1)[-1] for module in (GstVideo, GstAudio, GstSdp, GstWebRTC))}")

        verify_factories(Gst, twolame_plugin)
    finally:
        for handle in handles:
            handle.close()


if __name__ == "__main__":
    main()
