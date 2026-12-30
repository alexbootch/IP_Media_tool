"""Compose the desktop API with the Windows node registry and capability probe."""

from typing import Literal

from fastapi import Depends, HTTPException
from fastapi.responses import FileResponse

from converter.control import app as control
from converter.control.windows_gpu_probe import WindowsEncoderCapabilities
from converter.node_sdk import ConfigError
from converter.node_sdk.windows_dvs import close_dvs, open_dvs
from converter.node_sdk.windows_registry import WindowsModuleRegistry
from converter.runtime.protocol import read_frame, write_frame
from converter.runtime.windows_ipc import runtime_directory


def encoder_snapshot():
    """Expose the same scan to the web and the Windows runtime in the desktop process."""
    return control.ENCODERS.snapshot()


class DesktopModuleRegistry(WindowsModuleRegistry):
    """Bind Windows module settings validation to the live encoder inventory."""

    def __init__(self, directory, schemas):
        """Use shared discovery plus the active desktop's GPU capabilities."""
        super().__init__(directory, schemas, gpu_snapshot=encoder_snapshot)


def native_node_asset(node_type: str, asset: Literal["ui.js", "styles.css"], current=Depends(control.identity)):
    """Serve Windows-local assets and delegate common nodes to the shared API."""
    registry = control.MODULES
    if node_type not in registry.native_types:
        return control.node_module_asset(node_type, asset, current)
    directory = registry.native_directory / node_type
    location = directory / asset
    if location.resolve() != location or not location.is_file():
        raise HTTPException(404, "Ресурс модуля недоступний.")
    return FileResponse(location, media_type="text/javascript" if asset == "ui.js" else "text/css")


async def dvs_channels(current=Depends(control.identity)):
    """Return the live DVS channel inventory without exposing its private endpoint."""
    writer = None
    try:
        reader, writer, key = await open_dvs(runtime_directory())
        await write_frame(writer, {"key": key, "operation": "inventory"})
        return await read_frame(reader, timeout=5)
    except (ConfigError, EOFError, OSError, TimeoutError):
        return {"error": "Не вдалося прочитати канали Dante Virtual Soundcard."}
    finally:
        await close_dvs(writer)


def windows_application():
    """Install native Windows providers before the shared application lifespan starts."""
    if not isinstance(control.ENCODERS, WindowsEncoderCapabilities):
        control.ENCODERS = WindowsEncoderCapabilities(control.ENCODERS.cache_path)
        control.ModuleRegistry = DesktopModuleRegistry
        control.app.add_api_route("/assets/node-modules/{node_type}/{asset}", native_node_asset, methods=["GET"])
        control.app.router.routes.insert(0, control.app.router.routes.pop())
        control.app.add_api_route("/api/hardware/dvs", dvs_channels, methods=["GET"])
    return control.app
