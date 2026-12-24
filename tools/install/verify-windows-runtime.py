"""Check the private Windows runtime without starting a media pipeline."""

import ctypes
import os
from pathlib import Path
import sys
import winreg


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
    nvrtc = root.parent / "nvrtc-12.6.20" / "bin" / "nvrtc64_120_0.dll"
    for path in (binary / "gst-inspect-1.0.exe", typelibs / "Gst-1.0.typelib",
                 nvrtc, nvrtc.with_name("nvrtc-builtins64_126.dll")):
        if not path.is_file():
            raise SystemExit(f"Missing GStreamer runtime file: {path}")
    binding = next(
        (path for path in root.rglob("_gi.cp314-win_amd64.pyd") if path.parent.name == "gi"), None
    )
    if binding is None:
        raise SystemExit("GStreamer 1.28.9 has no bundled PyGObject binding for CPython 3.14 x64.")

    library_handles = [os.add_dll_directory(str(binary)), os.add_dll_directory(str(nvrtc.parent))]
    path_entries = [str(binary), str(nvrtc.parent), str(Path(sys.executable).parent)]
    os.environ["GST_CUDA_NVRTC_LIBNAME"] = str(nvrtc)
    ndi = ndi_directory()
    if ndi is not None:
        library_handles.append(os.add_dll_directory(str(ndi)))
        os.environ["NDI_RUNTIME_DIR_V6"] = str(ndi)
        path_entries.append(str(ndi))
    path_entries.append(os.environ.get("PATH", ""))
    os.environ["PATH"] = os.pathsep.join(path_entries)
    os.environ["GI_TYPELIB_PATH"] = str(typelibs)
    os.environ["GST_PLUGIN_PATH"] = ""
    twolame = root.parent / "twolame-1.28.9"
    twolame_plugin = None
    if twolame.is_dir():
        twolame_plugin = twolame / "plugins" / "gsttwolame.dll"
        twolame_dll = twolame / "bin" / "twolame.dll"
        for path in (twolame_plugin, twolame_dll):
            if not path.is_file():
                raise SystemExit(f"Incomplete TwoLAME install: {path}")
        library_handles.append(os.add_dll_directory(str(twolame_dll.parent)))
        os.environ["PATH"] = str(twolame_dll.parent) + os.pathsep + os.environ["PATH"]
    os.environ["GST_PLUGIN_PATH_1_0"] = str(twolame_plugin.parent) if twolame_plugin else ""
    os.environ["GST_PLUGIN_SYSTEM_PATH_1_0"] = str(plugins)
    os.environ["GST_REGISTRY"] = str(registry)
    os.environ.pop("GST_REGISTRY_1_0", None)
    os.environ.pop("GST_PLUGIN_SCANNER", None)
    os.environ.pop("GST_PLUGIN_SCANNER_1_0", None)
    scanner = next(root.rglob("gst-plugin-scanner.exe"), None)
    if scanner is not None:
        os.environ["GST_PLUGIN_SCANNER"] = str(scanner)
    sys.path.insert(0, str(binding.parent.parent))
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
    if twolame_plugin is not None:
        factory = find("twolamemp2enc")
        plugin = factory.get_plugin() if factory is not None else None
        filename = plugin.get_filename() if plugin is not None else None
        if not filename or Path(filename).resolve() != twolame_plugin.resolve():
            raise SystemExit(f"twolamemp2enc was not registered from {twolame_plugin}")
    if missing:
        raise SystemExit(f"Missing required GStreamer factories: {', '.join(missing)}")


def main():
    """Validate the expected Python/GStreamer pairing and list factory availability."""
    if sys.version_info[:3] != (3, 14, 11) or sys.maxsize <= 2**32:
        raise SystemExit(f"Expected CPython 3.14.11 x64, got {sys.version} ({sys.executable}).")
    root, registry = map(Path, sys.argv[1:])
    root = root.resolve(strict=True)
    handles, ndi, twolame_plugin = configure_gstreamer(root, registry)

    try:
        import gi

        for namespace in ("Gst", "GstVideo", "GstAudio", "GstSdp", "GstWebRTC"):
            gi.require_version(namespace, "1.0")
        from gi.repository import Gst, GstAudio, GstSdp, GstVideo, GstWebRTC
        from gi.overrides import Gst as overrides, _gi_gst

        Gst.init(None)
        if Gst.version_string() != "GStreamer 1.28.9" or not all(
            Path(module.__file__).resolve().is_relative_to(root) for module in (gi, overrides, _gi_gst)
        ):
            raise SystemExit(f"Unexpected GStreamer runtime or GI binding: {Gst.version_string()} ({gi.__file__})")
        print(f"Python GI: {Gst.version_string()} ({gi.__file__})")
        print(f"Typelibs: {', '.join(module.__name__.rsplit('.', 1)[-1] for module in (GstVideo, GstAudio, GstSdp, GstWebRTC))}")

        if ndi is not None:
            try:
                ctypes.WinDLL(str(ndi / "Processing.NDI.Lib.x64.dll"))
                print(f"NDI Runtime 6: DLL loaded from {ndi}")
            except OSError as error:
                print(f"NDI Runtime 6: DLL load failed ({error})")
        else:
            print("NDI Runtime 6: DLL not found through NDI_RUNTIME_DIR_V6")
        verify_factories(Gst, twolame_plugin)
    finally:
        for handle in handles:
            handle.close()


if __name__ == "__main__":
    main()
