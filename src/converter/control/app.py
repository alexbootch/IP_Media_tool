"""Authentication, user administration and a protected workspace shell."""

from contextlib import asynccontextmanager
import asyncio
import hashlib
import hmac
import os
from pathlib import Path
import re
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from converter.security.store import AccessError
from converter.security.graph_access import can_add_node_type, manages_node
from converter.hardware.encoder_capabilities import EncoderCapabilityManager
from converter.hardware.decklink_capabilities import DeckLinkCapabilityManager
from converter.hardware.resource_usage import HostUsage, local_addresses
from converter.config.validation import ConfigError, SchemaRegistry, canonical_id, decode_json
from converter.config.modules import ModuleRegistry
from converter.config.presets import MAX_PRESET_BYTES
from converter.config.store import NodeConfigStore
from converter.ndi.discovery import discover_sources
from converter.runtime.client import RuntimeClient
from converter.runtime.protocol import read_frame, write_frame
from converter.control.paths import WINDOWS, identity_store, prepare_control_directory, state_path
from converter.control.preview import BOUNDARY, PreviewPool
from converter.control.update import UpdateError, request_update, update_status


ROOT = Path(__file__).resolve().parents[3]
WEB = ROOT / "frontend" / "web"
WEBRTC_SIGNALLING = "webrtc-signalling"
NODE_DETAIL = "detail"
COOKIE = "ip_media_tool_session"
STORE = identity_store("web.jsonl")
SECURE_COOKIE = os.environ.get("IP_MEDIA_TOOL_COOKIE_SECURE", "false").lower() == "true"
ENCODERS = EncoderCapabilityManager(state_path(
    "IP_MEDIA_TOOL_GPU_CACHE", "/var/lib/ip-media-tool/hardware/encoder-capabilities.json", "hardware/encoder-capabilities.json"
))
DECKLINK = DeckLinkCapabilityManager(state_path(
    "IP_MEDIA_TOOL_DECKLINK_CACHE", "/var/lib/ip-media-tool/hardware/decklink-capabilities.json", "hardware/decklink-capabilities.json"
))
SCHEMAS = None
MODULES = None
NODES = None
RUNTIME = RuntimeClient(state_path("IP_MEDIA_TOOL_RUNTIME_SOCKET", "/run/ip-media-tool/runtime.sock", "endpoint.json"), ROOT.name)
PREVIEWS = PreviewPool(ROOT, RUNTIME.path)
PreviewViewerId = Annotated[str, Query(pattern="^[0-9a-f]{32}$")]


class PreviewResponse(StreamingResponse):
    """Close the MJPEG iterator even when the client disconnects during a send."""

    async def stream_response(self, send):
        """Release the viewer subscription before the HTTP request finishes."""
        try:
            await super().stream_response(send)
        finally:
            await self.body_iterator.aclose()


@asynccontextmanager
async def lifespan(application):
    """Initialize shared services and keep telemetry outside request processing."""
    global SCHEMAS, MODULES, NODES
    prepare_control_directory()
    STORE.initialize()
    SCHEMAS = SchemaRegistry(ROOT / "schemas" / "v1")
    MODULES = ModuleRegistry(ROOT / "plugins", SCHEMAS)
    MODULES.scan()
    NODES = NodeConfigStore(state_path("IP_MEDIA_TOOL_NODE_DIR", "/etc/ip-media-tool/nodes", "nodes"), MODULES)
    NODES.initialize()
    usage = application.state.host_usage = HostUsage()
    ENCODERS.initialize()
    DECKLINK.initialize()
    samples = [asyncio.create_task(usage.sample_host()), asyncio.create_task(usage.sample_gpu())]
    try:
        yield
    finally:
        for task in samples:
            task.cancel()
        await asyncio.gather(*samples, return_exceptions=True)
        await PREVIEWS.close()
        ENCODERS.close()
        DECKLINK.close()


app = FastAPI(title="IP Media Tool", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@app.exception_handler(AccessError)
async def access_error(request, error):
    return JSONResponse({"detail": str(error)}, status_code=error.status)


@app.exception_handler(ConfigError)
async def config_error(request, error):
    """Return safe config diagnostics without echoing instance values or secrets."""
    return JSONResponse({"detail": str(error), "code": error.code, "issues": error.issues}, status_code=error.status)


@app.middleware("http")
async def security_headers(request, call_next):
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin")
        if origin != str(request.base_url).rstrip("/"):
            return JSONResponse({"detail": "Запит має надходити з цього інтерфейсу."}, status_code=403)
        length = request.headers.get("content-length", "")
        limit = MAX_PRESET_BYTES if request.method == "POST" and request.url.path == "/api/graph-presets/import" else 16384
        if not length.isdecimal() or len(length) > len(str(limit)) or int(length) > limit or "transfer-encoding" in request.headers:
            return JSONResponse({"detail": "Неприпустимий розмір запиту."}, status_code=413)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    embedded = (response.status_code == 200 and request.query_params.get("embed") == "1"
                and re.fullmatch(r"/watch/[0-9a-f-]{36}", request.url.path))
    response.headers["X-Frame-Options"] = "SAMEORIGIN" if embedded else "DENY"
    ancestors = "'self'" if embedded else "'none'"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        f"connect-src 'self'; frame-ancestors {ancestors}; base-uri 'none'; form-action 'self'"
    )
    return response


def identity(request: Request):
    user, csrf = STORE.identity(request.cookies.get(COOKIE))
    if request.method not in {"GET", "HEAD"}:
        provided = request.headers.get("x-csrf-token", "")
        if not provided.isascii() or not hmac.compare_digest(provided, csrf):
            raise HTTPException(403, "Оновіть сторінку та повторіть дію.")
    return user, csrf


def administrator(current=Depends(identity)):
    if current[0]["role"] != "admin":
        raise HTTPException(403, "Потрібні права адміністратора.")
    return current[0]


@app.get("/api/system/update")
def system_update_status(request: Request, actor=Depends(administrator)):
    """Show the status of the manually requested update to administrators."""
    if WINDOWS:
        updater = getattr(request.app.state, "windows_updater", None)
        return updater.status() if updater else {
            "state": "unavailable", "can_start": False, "revision": ROOT.name, "platform": "windows",
            "message": "Для вебоновлення відкрийте встановлений IP Media Tool з меню «Пуск» без підвищення прав.",
        }
    return {**update_status(ROOT.name), "revision": ROOT.name}


@app.post("/api/system/update", status_code=202)
def start_system_update(request: Request, actor=Depends(administrator)):
    """Audit and queue the update for the host platform."""
    def audit():
        """Record who requested the update before the web process can be stopped."""
        STORE.record("system.update.request", actor["username"], channel="main")

    try:
        if WINDOWS:
            updater = getattr(request.app.state, "windows_updater", None)
            if updater is None:
                raise UpdateError("Запустіть встановлений IP Media Tool з меню «Пуск» як звичайний користувач.")
            return updater.start(audit)
        return {**request_update(audit, ROOT.name), "revision": ROOT.name}
    except UpdateError as error:
        raise HTTPException(error.status, str(error)) from None


class Login(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


NodeTypeGrant = Annotated[str, Field(max_length=64, pattern=r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")]


class CreateUser(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    display_name: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=12, max_length=128)
    role: Literal["admin", "operator", "viewer"]
    allowed_node_types: list[NodeTypeGrant] = Field(default_factory=list, max_length=200)


class UpdateUser(BaseModel):
    revision: int = Field(ge=1)
    display_name: str = Field(min_length=1, max_length=80)
    role: Literal["admin", "operator", "viewer"]
    enabled: bool
    allowed_node_types: list[NodeTypeGrant] | None = Field(default=None, max_length=200)


class Password(BaseModel):
    password: str = Field(min_length=12, max_length=128)


class OwnPassword(Password):
    current_password: str = Field(min_length=1, max_length=128)


@app.get("/healthz")
def health():
    return {"status": "ok", "application": "IP_Media_tool"}


@app.get("/api/setup")
def setup():
    return {"admin_ready": STORE.ready()}


@app.post("/api/auth/login")
def login(body: Login, request: Request):
    if not STORE.ready():
        command = "python -m converter.control.admin bootstrap" if WINDOWS else "ip-media-tool-admin bootstrap"
        raise HTTPException(503, f"Спочатку створіть адміністратора командою {command} на сервері.")
    token, csrf, user = STORE.login(body.username, body.password, request.client.host if request.client else "unknown")
    response = JSONResponse({"user": user, "csrf": csrf})
    response.set_cookie(COOKIE, token, max_age=STORE.session_seconds, httponly=True, secure=SECURE_COOKIE, samesite="strict", path="/")
    return response


@app.get("/api/session")
def session(current=Depends(identity)):
    return {"user": current[0], "csrf": current[1]}


def node_editor(current=Depends(identity)):
    """Require an administrator or engineer for workspace management."""
    if current[0]["role"] not in {"admin", "operator"}:
        raise HTTPException(403, "Потрібні права адміністратора або інженера.")
    return current[0]


def require_node_manager(actor, config):
    """Allow administrators and engineers who own an instance of an approved type."""
    if not manages_node(actor, config):
        raise HTTPException(403, "Немає дозволу керувати налаштуваннями цієї ноди.")


class GraphPresetName(BaseModel):
    """Name supplied when capturing the current graph."""

    name: str = Field(min_length=1, max_length=100)


class GraphPresetConfirmation(BaseModel):
    """Bind an apply request to its reviewed graph state."""

    token: str = Field(pattern=r"^[0-9a-f]{64}$")


@app.get("/api/graph-presets")
def graph_presets(current=Depends(identity)):
    """List the shared preset library and indicate which entries the caller can remove."""
    actor = current[0]
    presets = NODES.list_presets()
    for entry in presets:
        owner = entry.pop("created_by")
        entry["can_delete"] = actor["role"] == "admin" or actor["id"] == owner
    return {"presets": presets}


@app.post("/api/graph-presets", status_code=201)
def save_graph_preset(body: GraphPresetName, current=Depends(identity)):
    """Capture the persisted graph without changing any of its nodes."""
    actor = current[0]
    result = NODES.save_preset(actor["id"], name=body.name.strip())
    STORE.record("graph.preset_saved", actor["username"], preset_id=result["id"])
    return result


@app.post("/api/graph-presets/import", status_code=201)
async def import_graph_preset(request: Request, current=Depends(identity)):
    """Validate a JSON file and add it to the library for later preview."""
    actor = current[0]
    document = decode_json(await request.body(), max_bytes=MAX_PRESET_BYTES)
    result = await run_in_threadpool(NODES.save_preset, actor["id"], document=document)
    STORE.record("graph.preset_imported", actor["username"], preset_id=result["id"])
    return result


@app.get("/api/graph-presets/{preset_id}/export")
def export_graph_preset(preset_id: str, current=Depends(identity)):
    """Return only the portable document."""
    return NODES.get_preset(preset_id)


@app.get("/api/graph-presets/{preset_id}/preview")
def preview_graph_preset(preset_id: str, current=Depends(identity)):
    """Show the changes the account is allowed to apply to the current graph."""
    return NODES.preview_preset(NODES.get_preset(preset_id), current[0])


@app.post("/api/graph-presets/{preset_id}/apply")
def apply_graph_preset(preset_id: str, body: GraphPresetConfirmation, current=Depends(identity)):
    """Apply a reviewed preset through the runtime's serialized writer."""
    canonical_id(preset_id)
    actor = current[0]
    permissions = {key: actor[key] for key in ("id", "role", "allowed_node_types")}
    result = RUNTIME.call("apply_preset", preset_id=preset_id, actor=permissions, token=body.token)
    STORE.record("graph.preset_applied", actor["username"], preset_id=preset_id, **result)
    return result


@app.delete("/api/graph-presets/{preset_id}")
def delete_graph_preset(preset_id: str, current=Depends(identity)):
    """Remove a library entry with the author's or administrator's permission."""
    actor = current[0]
    NODES.delete_preset(preset_id, actor)
    STORE.record("graph.preset_deleted", actor["username"], preset_id=preset_id)
    return {"deleted": preset_id}


@app.get("/api/node-modules")
def node_modules(current=Depends(identity)):
    """Provide module metadata for existing nodes and permissions for the add menu."""
    catalog = MODULES.snapshot()
    for module in catalog["modules"]:
        module["can_create"] = not module.get("deprecated") and can_add_node_type(current[0], module["type"])
    return catalog


@app.get("/assets/node-modules/{node_type}/{asset}")
def node_module_asset(node_type: str, asset: Literal["ui.js", "styles.css"], current=Depends(identity)):
    """Serve only the two browser entry points of a registered release module."""
    module = MODULES.get(node_type)
    directory = MODULES.directory / module["manifest"]["type"]
    path = (directory / asset).resolve()
    if directory.is_symlink() or path != directory / asset or not path.is_file():
        raise HTTPException(404, "Ресурс модуля недоступний.")
    return FileResponse(path, media_type="text/javascript" if asset == "ui.js" else "text/css")


@app.get("/api/nodes")
def node_configs(current=Depends(identity)):
    """Return stored node configs and unresolved/invalid configuration diagnostics."""
    return NODES.snapshot()


@app.get("/api/nodes/{node_id}")
def node_config(node_id: str, current=Depends(identity)):
    """Read a single versioned configuration by canonical UUID."""
    return NODES.get(node_id)


@app.post("/api/nodes", status_code=201)
async def create_node_config(request: Request, actor=Depends(node_editor)):
    """Strictly decode and create revision one without launching any worker."""
    config = decode_json(await request.body())
    if not isinstance(config, dict) or not isinstance(config.get("type"), str):
        raise ConfigError("invalid_config", "Node type is required.")
    if not can_add_node_type(actor, config["type"]):
        raise HTTPException(403, "Немає дозволу додавати ноди цього типу.")
    config["created_by"] = actor["id"]
    result = await run_in_threadpool(RUNTIME.call, "save_config", config=config, expected_revision=0)
    STORE.record("node.create", actor["username"], node_id=result["node"]["id"], revision=result["node"]["revision"])
    return result


@app.put("/api/nodes/{node_id}")
async def update_node_config(node_id: str, request: Request, expected_revision: int, actor=Depends(node_editor)):
    """Compare revisions under lock before atomically replacing one config."""
    config = decode_json(await request.body())
    if not isinstance(config, dict) or config.get("id") != node_id:
        raise ConfigError("invalid_config", "Config ID must match the URL node ID.")
    if expected_revision < 1:
        raise ConfigError("revision_conflict", "Update requires a current revision; use POST to create.", 409)
    current = await run_in_threadpool(NODES.get, node_id)
    require_node_manager(actor, current)
    config.pop("created_by", None)
    if "created_by" in current:
        config["created_by"] = current["created_by"]
    result = await run_in_threadpool(RUNTIME.call, "save_config", config=config, expected_revision=expected_revision)
    STORE.record("node.update", actor["username"], node_id=node_id, revision=result["node"]["revision"])
    return result


@app.patch("/api/nodes/{node_id}/connections")
async def update_node_connections(node_id: str, request: Request, expected_revision: int, current=Depends(identity)):
    """Replace only the consumer's edges at the expected config revision."""
    connections = decode_json(await request.body())
    config = await run_in_threadpool(NODES.get, node_id)
    if config["revision"] != expected_revision:
        raise ConfigError("revision_conflict", "Reload the config before changing connections.", 409)
    config.update(connections=connections, revision=expected_revision + 1)
    result = await run_in_threadpool(RUNTIME.call, "save_config", config=config, expected_revision=expected_revision)
    STORE.record("node.connections", current[0]["username"], node_id=node_id, revision=result["node"]["revision"])
    return result


@app.delete("/api/nodes/{node_id}")
def delete_node_config(node_id: str, expected_revision: int, actor=Depends(node_editor)):
    """Delete one revision and remove its graph connections."""
    require_node_manager(actor, NODES.get(node_id))
    RUNTIME.call("delete_config", node_id=node_id, expected_revision=expected_revision)
    STORE.record("node.delete", actor["username"], node_id=node_id, revision=expected_revision)
    return {"deleted": node_id}


@app.patch("/api/nodes/{node_id}/position")
async def move_node(node_id: str, request: Request, expected_revision: int, current=Depends(identity)):
    """Save graph coordinates independently of the running worker configuration."""
    position = decode_json(await request.body())
    result = await run_in_threadpool(RUNTIME.call, "move_node", node_id=node_id,
                                     position=position, expected_revision=expected_revision)
    STORE.record("node.move", current[0]["username"], node_id=node_id, revision=result["node"]["revision"])
    return result


@app.get("/api/workers")
def worker_statuses(offset: int = 0, current=Depends(identity)):
    """Read one page of runtime snapshots; never start a worker by reading status."""
    return RUNTIME.call("list", offset=offset)


@app.get("/api/nodes/{node_id}/status")
def worker_status(node_id: str, current=Depends(identity)):
    """Read live runtime state separately from the saved configuration."""
    NODES.get(node_id)
    return RUNTIME.call("status", node_id=node_id)


@app.get("/api/nodes/{node_id}/logs")
def worker_logs(node_id: str, actor=Depends(node_editor)):
    """Return recent diagnostics for one existing node via the private runtime."""
    NODES.get(node_id)
    return RUNTIME.call("logs", node_id=node_id)


class WebRtcRequest(BaseModel):
    """Describe one bounded operation on a public player's private connection."""

    operation: Literal["offer", "answer", "keepalive", "close"]
    viewer_key: str = Field(min_length=32, max_length=32)
    peer_id: str | None = Field(default=None, pattern="^[0-9a-f]{32}$")
    sdp: str | None = Field(default=None, min_length=1, max_length=12000)


class WebRtcAudioPair(BaseModel):
    """Select one of the worker's ordered audio pairs."""

    pair: int = Field(strict=True, ge=1, le=128)


@app.post("/api/nodes/{node_id}/webrtc/audio-pair")
async def webrtc_audio_pair(node_id: str, body: WebRtcAudioPair, actor=Depends(node_editor)):
    """Allow node managers to change the audio shared by all viewers."""
    require_node_manager(actor, await run_in_threadpool(NODES.get, node_id))
    return await exchange_webrtc_request(node_id, {"operation": "audio-pair", "pair": body.pair})


@app.post("/api/nodes/{node_id}/webrtc")
async def webrtc_signalling(node_id: str, body: WebRtcRequest):
    """Exchange SDP without login and scope each operation to its own viewer."""
    if (re.fullmatch("[0-9a-f]{32}", body.viewer_key) is None
            or (body.operation != "offer" and body.peer_id is None)
            or (body.operation == "answer") != (body.sdp is not None)):
        raise HTTPException(400, "Некоректний запит WebRTC.")
    return await exchange_webrtc_request(node_id, {
        "operation": body.operation, "peer_id": body.peer_id, "sdp": body.sdp,
        "owner": hashlib.sha256(body.viewer_key.encode()).hexdigest(),
    })


async def exchange_webrtc_request(node_id, payload):
    """Deliver a validated player or operator request to the private WebRTC socket."""
    canonical_id(node_id)
    route = await run_in_threadpool(RUNTIME.call, "worker_socket", node_id=node_id, endpoint=WEBRTC_SIGNALLING)
    if route["socket"] is None:
        raise HTTPException(409, "Нода WebRTC очікує сигнал або зупинена.")
    try:
        async with asyncio.timeout(12):
            if WINDOWS:
                from converter.runtime.windows_ipc import open_worker_endpoint

                reader, writer = await open_worker_endpoint(route["socket"])
            else:
                reader, writer = await asyncio.open_unix_connection(route["socket"])
            try:
                await write_frame(writer, payload)
                result = await read_frame(reader, timeout=10)
            finally:
                writer.close()
    except (OSError, EOFError, TimeoutError, ConfigError):
        raise HTTPException(503, "Сигналізація WebRTC тимчасово недоступна.") from None
    status = result.get("status", 500)
    if status != 200:
        raise HTTPException(status, result.get("detail", "Не вдалося встановити WebRTC-з’єднання."))
    return result


def require_detail_view(config):
    """Require an opt-in detail view and private worker endpoint for this module."""
    manifest = MODULES.get(config["type"])["manifest"]
    if not manifest["ui"].get("detail_view") or not MODULES.get_worker_socket(config["type"], NODE_DETAIL):
        raise HTTPException(404, "Ця нода не має окремого вікна.")


async def exchange_detail_request(node_id, payload):
    """Send a constrained monitoring request to the active worker's private endpoint."""
    route = await run_in_threadpool(RUNTIME.call, "worker_socket", node_id=node_id, endpoint=NODE_DETAIL)
    if route["socket"] is None:
        raise HTTPException(409, "Нода зупинена або очікує сигнал.")
    try:
        async with asyncio.timeout(3):
            if WINDOWS:
                from converter.runtime.windows_ipc import open_worker_endpoint

                reader, writer = await open_worker_endpoint(route["socket"])
            else:
                reader, writer = await asyncio.open_unix_connection(route["socket"])
            try:
                await write_frame(writer, payload)
                return await read_frame(reader, timeout=2)
            finally:
                writer.close()
    except (OSError, EOFError, TimeoutError, ConfigError):
        raise HTTPException(503, "Дані вимірювання тимчасово недоступні.") from None


@app.get("/api/nodes/{node_id}/detail")
async def node_detail_snapshot(node_id: str, after: Annotated[int, Query(ge=0, le=2**53 - 1)] = 0,
                               history: bool = False, current=Depends(identity)):
    """Read the current measurements and optionally bounded history from an opted-in node."""
    require_detail_view(await run_in_threadpool(NODES.get, node_id))
    return await exchange_detail_request(node_id, {"operation": "read", "after": after, "history": history})


@app.post("/api/nodes/{node_id}/detail/reset")
async def reset_node_detail(node_id: str, actor=Depends(node_editor)):
    """Reset shared measurements only for an account that can manage this instance."""
    config = await run_in_threadpool(NODES.get, node_id)
    require_detail_view(config)
    require_node_manager(actor, config)
    return await exchange_detail_request(node_id, {"operation": "reset"})


@app.get("/api/nodes/{node_id}/preview.mjpg")
async def node_preview(node_id: str, request: Request, viewer: PreviewViewerId, current=Depends(identity)):
    """Stream an authenticated input preview as multipart in-memory JPEG frames."""
    config = await run_in_threadpool(NODES.get, node_id)
    preview = MODULES.get_preview(config["type"])
    if preview is None:
        raise HTTPException(404, "Ця нода не підтримує прев’ю.")

    async def authorized():
        """Recheck a long-running stream against session expiry and revocation."""
        try:
            await run_in_threadpool(identity, request)
        except AccessError:
            return False
        return True

    return PreviewResponse(PREVIEWS.stream((node_id, current[0]["username"], viewer), authorized,
                                           worker_path=preview["worker_path"]),
                           media_type=f"multipart/x-mixed-replace; boundary={BOUNDARY}",
                           headers={"X-Accel-Buffering": "no"})


@app.get("/api/nodes/{node_id}/preview-levels")
async def node_preview_levels(node_id: str, viewer: PreviewViewerId, current=Depends(identity)):
    """Return live peak values and renew the caller's existing viewer."""
    return PREVIEWS.levels((canonical_id(node_id), current[0]["username"], viewer))


@app.post("/api/nodes/{node_id}/preview-stop", status_code=204)
async def stop_node_preview(node_id: str, viewer: PreviewViewerId, current=Depends(identity)):
    """Release the caller's preview independently of the browser's image socket."""
    PREVIEWS.stop_viewer((canonical_id(node_id), current[0]["username"], viewer))


@app.post("/api/nodes/{node_id}/start", status_code=202)
def start_worker(node_id: str, expected_revision: int, current=Depends(identity)):
    """Explicitly start the requested config revision; acceptance is not readiness."""
    result = RUNTIME.call("start", node_id=node_id, expected_revision=expected_revision)
    STORE.record("node.start", current[0]["username"], node_id=node_id, revision=expected_revision)
    return result


@app.post("/api/nodes/{node_id}/stop", status_code=202)
def stop_worker(node_id: str, current=Depends(identity)):
    """Cancel recovery and request a bounded stop of this node alone."""
    result = RUNTIME.call("stop", node_id=node_id)
    STORE.record("node.stop", current[0]["username"], node_id=node_id)
    return result


@app.post("/api/ndi/discover")
async def discover_ndi(request: Request, actor=Depends(node_editor)):
    """Discover sources only when an editor explicitly requests a scan."""
    settings = decode_json(await request.body())
    return await run_in_threadpool(discover_sources, settings)


@app.get("/api/hardware/encoder-capabilities")
def encoder_capabilities(current=Depends(identity)):
    """Expose the current encoder inventory and scan status."""
    return ENCODERS.snapshot()


@app.get("/api/hardware/resource-usage")
async def resource_usage(request: Request, current=Depends(identity)):
    """Return the last host sample to an authenticated workspace."""
    return dict(request.app.state.host_usage.snapshot)


@app.get("/api/hardware/local-addresses")
def hardware_local_addresses(current=Depends(identity)):
    """List the server's local addresses for authenticated node settings."""
    return {"addresses": None if WINDOWS else local_addresses()}


@app.post("/api/hardware/encoder-capabilities/refresh", status_code=202)
def refresh_encoder_capabilities(current=Depends(identity)):
    if current[0]["role"] not in {"admin", "operator"}:
        raise HTTPException(403, "Повторна перевірка доступна адміністратору та оператору.")
    started = ENCODERS.start_query(force=True)
    if started:
        STORE.record("hardware.encoder_refresh", current[0]["username"])
    return {"started": started, **ENCODERS.snapshot()}


@app.get("/api/hardware/decklink-capabilities")
def decklink_capabilities(current=Depends(identity)):
    """Expose the current DeckLink inventory and scan status."""
    return DECKLINK.snapshot()


@app.get("/api/hardware/decklink-port-usage")
def decklink_port_usage(node_id: str, port_ids: Annotated[str, Query(max_length=11264)], current=Depends(identity)):
    """Read the runtime's saved assignments and live leases without probing the card."""
    return RUNTIME.call("decklink_port_usage", node_id=canonical_id(node_id), port_ids=port_ids.split(",") if port_ids else [])


@app.post("/api/hardware/decklink-capabilities/refresh", status_code=202)
def refresh_decklink_capabilities(current=Depends(identity)):
    if current[0]["role"] not in {"admin", "operator"}:
        raise HTTPException(403, "Повторна перевірка доступна адміністратору та оператору.")
    started = DECKLINK.start_query(force=True)
    if started:
        STORE.record("hardware.decklink_refresh", current[0]["username"])
    return {"started": started, **DECKLINK.snapshot()}


@app.post("/api/auth/logout")
def logout(request: Request, current=Depends(identity)):
    STORE.logout(request.cookies[COOKIE], current[0]["username"])
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE, path="/", secure=SECURE_COOKIE, httponly=True, samesite="strict")
    return response


@app.post("/api/auth/password")
def own_password(body: OwnPassword, current=Depends(identity)):
    STORE.change_password(current[0]["id"], body.password, old_password=body.current_password)
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE, path="/")
    return response


@app.get("/api/users")
def users(actor=Depends(administrator)):
    return {"users": STORE.list_users(actor["id"])}


@app.post("/api/users", status_code=201)
def create_user(body: CreateUser, actor=Depends(administrator)):
    return STORE.create_user(actor["id"], **body.dict())


@app.patch("/api/users/{user_id}")
def update_user(user_id: str, body: UpdateUser, actor=Depends(administrator)):
    return STORE.modify_user(actor["id"], user_id, **body.dict())


@app.delete("/api/users/{user_id}")
def delete_user(user_id: str, revision: int, actor=Depends(administrator)):
    STORE.modify_user(actor["id"], user_id, revision, "", "viewer", False, delete=True)
    return {"ok": True}


@app.post("/api/users/{user_id}/password")
def reset_password(user_id: str, body: Password, actor=Depends(administrator)):
    STORE.change_password(user_id, body.password, actor_id=actor["id"])
    return {"ok": True}


@app.get("/")
def root(request: Request):
    try:
        STORE.identity(request.cookies.get(COOKIE))
        destination = "/app"
    except AccessError:
        destination = "/login"
    return RedirectResponse(destination, status_code=303)


@app.get("/login")
def login_page():
    return FileResponse(WEB / "login.html")


@app.get("/app")
def workspace(request: Request):
    try:
        STORE.identity(request.cookies.get(COOKIE))
    except AccessError:
        return RedirectResponse("/login", status_code=303)
    return FileResponse(WEB / "app.html")


@app.get("/node-view/{node_id}")
def node_detail_view(node_id: str, current=Depends(identity)):
    """Serve the shared shell for a module-owned monitoring view."""
    require_detail_view(NODES.get(node_id))
    return FileResponse(WEB / "node-view.html")


@app.get("/watch/{node_id}")
def webrtc_player(node_id: str, embed: Literal["0", "1"] = "0"):
    """Serve the stable player link for a node that declares WebRTC signalling."""
    canonical_id(node_id)
    if MODULES.get_worker_socket(NODES.get(node_id)["type"], WEBRTC_SIGNALLING) is None:
        raise HTTPException(404, "Ноду WebRTC не знайдено.")
    return FileResponse(WEB / ("watch-embedded.html" if embed == "1" else "watch.html"))


@app.get("/watch/{node_id}/{asset}")
def webrtc_player_asset(node_id: str, asset: Literal["player.js", "player.css"]):
    """Serve only the public player assets explicitly enabled by the watched module."""
    canonical_id(node_id)
    node_type = NODES.get(node_id)["type"]
    if MODULES.get_worker_socket(node_type, WEBRTC_SIGNALLING) is None:
        raise HTTPException(404, "Ноду WebRTC не знайдено.")
    manifest = MODULES.get(node_type)["manifest"]
    if not manifest["ui"].get("player_overlay"):
        raise HTTPException(404, "Накладка плеєра недоступна.")
    directory = MODULES.directory / node_type
    path = directory / asset
    if directory.is_symlink() or path.resolve() != path or not path.is_file():
        raise HTTPException(404, "Ресурс модуля недоступний.")
    return FileResponse(path, media_type="text/javascript" if asset == "player.js" else "text/css")


app.mount("/assets", StaticFiles(directory=WEB / "assets"), name="assets")
