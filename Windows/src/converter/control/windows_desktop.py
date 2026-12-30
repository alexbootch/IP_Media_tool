"""Backend session owned by the Windows desktop launcher."""

import asyncio
from base64 import b64decode
from contextlib import suppress
from ipaddress import IPv4Address
import json
import logging
import os
from pathlib import Path
import sys
from threading import Thread

from converter.runtime.windows_ipc import runtime_directory
from converter.platform_layout import RELEASE_ROOT as ROOT


LOGGER = logging.getLogger("ip-media-tool.desktop")
HOST = IPv4Address("0.0.0.0")
PORT = 8080


def configure_media():
    """Use the verified private Windows runtime and pass it to worker processes."""
    gstreamer = Path(os.environ.get(
        "IP_MEDIA_TOOL_GSTREAMER", Path(os.environ["ProgramFiles"]) / "IP Media Tool" / "runtime" / "windows-1.28.10"
    ))
    binary = gstreamer / "bin"
    library = gstreamer / "lib"
    bindings = gstreamer / "python-gi"
    nvrtc = gstreamer / "nvrtc" / "bin"
    twolame = gstreamer / "twolame"
    scanner = next(gstreamer.rglob("gst-plugin-scanner.exe"), None)
    if scanner is None or not (bindings / "gi").is_dir() or not (binary / "gst-inspect-1.0.exe").is_file():
        raise RuntimeError("The private Windows GStreamer runtime is missing. Run the runtime installer first.")
    directories = [binary, nvrtc, twolame / "bin"]
    if ndi := os.environ.get("NDI_RUNTIME_DIR_V6"):
        directories.append(Path(ndi))
    paths = os.pathsep.join(map(str, directories))
    os.environ.update(
        IP_MEDIA_TOOL_GSTREAMER=str(gstreamer), IP_MEDIA_TOOL_COOKIE_SECURE="true",
        PATH=paths + os.pathsep + os.environ.get("PATH", ""), PYGI_DLL_DIRS=paths,
        GI_TYPELIB_PATH=str(library / "girepository-1.0"),
        GST_CUDA_NVRTC_LIBNAME=str(nvrtc / "nvrtc64_120_0.dll"),
        GST_PLUGIN_PATH="", GST_PLUGIN_PATH_1_0=str(twolame / "plugins"),
        GST_PLUGIN_SYSTEM_PATH_1_0=str(library / "gstreamer-1.0"),
        GST_PLUGIN_SCANNER=str(scanner), GST_REGISTRY=str(runtime_directory(create=True) / "gst-registry.bin"),
    )
    os.environ.pop("GST_REGISTRY_1_0", None)
    os.environ.pop("GST_PLUGIN_SCANNER_1_0", None)
    sys.path.insert(0, str(bindings))


async def wait_for_runtime(runtime, ready):
    """Confirm the supervisor published an authenticated endpoint before starting the web service."""
    from converter.runtime.client import RuntimeClient

    published = asyncio.create_task(ready.wait())
    try:
        async with asyncio.timeout(15):
            await asyncio.wait((runtime, published), return_when=asyncio.FIRST_COMPLETED)
            if runtime.done():
                await runtime
                raise RuntimeError("The Windows worker runtime exited before becoming ready.")
            client = RuntimeClient("", ROOT.name, timeout=2)
            await asyncio.to_thread(client.call, "list")
    finally:
        published.cancel()
        await asyncio.gather(published, return_exceptions=True)


async def run_session():
    """Keep the web service and runtime alive while the desktop window owns stdin."""
    import uvicorn

    from converter.control.windows_nodes import windows_application
    from converter.control.windows_web import ensure_certificate, serve_managed
    from converter.runtime.service import RuntimeServer
    from converter.runtime.windows_service import serve_windows

    app = windows_application()
    stopped = asyncio.Event()
    runtime_ready = asyncio.Event()
    loop = asyncio.get_running_loop()
    launcher_pipe = sys.stdin.fileno()

    def wait_for_launcher():
        """Watch the private pipe without holding Python's buffered stdin lock during exit."""
        with suppress(OSError):
            os.read(launcher_pipe, 1)
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(stopped.set)

    if os.environ.get("IP_MEDIA_TOOL_DESKTOP_UPDATES") == "1":
        from converter.control.windows_update import WindowsUpdater

        def handoff(bundle):
            """Notify the owning desktop launcher over its private stdout pipe."""
            print(f"IPMT_UPDATE_READY {bundle}", flush=True)

        try:
            app.state.windows_updater = WindowsUpdater(ROOT, runtime_directory(), handoff)
        except (OSError, ValueError):
            LOGGER.exception("Windows application update is unavailable")

    Thread(target=wait_for_launcher, name="desktop-stop-pipe", daemon=True).start()
    runtime = asyncio.create_task(serve_windows(RuntimeServer, ready=runtime_ready))
    web = None
    stop = asyncio.create_task(stopped.wait())
    try:
        await wait_for_runtime(runtime, runtime_ready)
        if stopped.is_set():
            return
        certificate = await asyncio.to_thread(ensure_certificate)
        config = uvicorn.Config(
            app, host=str(HOST), port=PORT, workers=1, proxy_headers=False,
            access_log=False, limit_concurrency=32, timeout_graceful_shutdown=5, ssl_certfile=str(certificate.path),
        )
        server = uvicorn.Server(config)
        web = asyncio.create_task(serve_managed(config, certificate, HOST, PORT, server=server))
        async with asyncio.timeout(20):
            while not server.started and not stopped.is_set():
                for task in (runtime, web):
                    if task.done():
                        await task
                        raise RuntimeError("A Windows service exited during startup.")
                await asyncio.sleep(0.1)
        if not stopped.is_set():
            print("IPMT_DESKTOP_READY", flush=True)
            done, _ = await asyncio.wait((runtime, web, stop), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task is not stop:
                    await task
                    raise RuntimeError("A Windows service exited unexpectedly.")
    finally:
        if web is not None:
            server.should_exit = True
            try:
                await asyncio.wait_for(web, 8)
            except (Exception, asyncio.CancelledError):
                LOGGER.debug("Web shutdown", exc_info=True)
        runtime.cancel()
        stop.cancel()
        await asyncio.gather(runtime, stop, return_exceptions=True)


def prepare_admin():
    """Create the first administrator through the desktop launcher's private pipes."""
    from converter.control.paths import identity_store, prepare_control_directory
    from converter.security.store import AccessError

    prepare_control_directory()
    store = identity_store("admin.jsonl")
    store.initialize()
    message = ""
    while not store.ready():
        print("IPMT_ADMIN_REQUIRED " + message, flush=True)
        line = sys.stdin.readline()
        if not line:
            return False
        username, password = json.loads(b64decode(line))
        try:
            store.bootstrap(username, username, password)
        except AccessError as error:
            message = " ".join(str(error).splitlines())
    return True


def main():
    """Launch the owned backend session and report startup failures to the desktop log."""
    if os.name != "nt":
        raise SystemExit("The desktop launcher requires Windows.")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        configure_media()
        if prepare_admin():
            asyncio.run(run_session())
    except PermissionError as error:
        raise SystemExit(
            f"Windows refused access to the IP Media Tool profile. Close any running instance "
            f"and run Setup.exe again. Details: {error}"
        ) from None


if __name__ == "__main__":
    main()
