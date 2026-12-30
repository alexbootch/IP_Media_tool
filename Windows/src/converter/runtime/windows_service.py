"""Windows runtime entry point with account-local IPC and media directories."""

import asyncio
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from contextlib import suppress

from converter.config.store import NodeConfigStore
from converter.config.validation import ConfigError, SchemaRegistry
from converter.node_sdk.windows_dvs import ENDPOINT as DVS_ENDPOINT
from converter.node_sdk.windows_shm import replace_file
from converter.node_sdk.windows_registry import WindowsModuleRegistry
from converter.platform_layout import RELEASE_ROOT
from converter.runtime.client import RuntimeClient
from converter.runtime.supervisor import Supervisor
from converter.runtime.windows_ipc import authenticate_control, runtime_directory, runtime_singleton


def _publish_endpoint(directory, port, key):
    """Atomically publish the local port and session key inside the private directory."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({"port": port, "key": key}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        replace_file(temporary, directory / "endpoint.json")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _legacy_runtime_active(directory):
    """Recognize an older active runtime by authenticated RPC rather than its lock file."""
    if not (directory / "endpoint.json").is_file():
        return False
    try:
        RuntimeClient("", "", timeout=2).call("list")
    except ConfigError:
        return False
    return True


async def serve_windows(server_type, *, ready=None):
    """Run the per-account supervisor until shutdown, without starting any saved nodes."""
    directory = runtime_directory(create=True)
    with runtime_singleton(directory):
        if await asyncio.to_thread(_legacy_runtime_active, directory):
            raise RuntimeError("The Windows runtime is already running for this account.")
        await _serve_locked(server_type, directory, ready)


async def _serve_locked(server_type, directory, ready):
    """Own the endpoint and current media generation root for the daemon lifetime."""
    root = RELEASE_ROOT
    schemas = SchemaRegistry(root / "schemas" / "v1")
    from converter.control.windows_nodes import encoder_snapshot

    modules = WindowsModuleRegistry(root / "plugins", schemas, gpu_snapshot=encoder_snapshot)
    modules.scan()
    nodes = NodeConfigStore(os.environ.get("IP_MEDIA_TOOL_NODE_DIR", directory / "nodes"), modules)
    nodes.initialize()
    node_logs = Path(os.environ.get("IP_MEDIA_TOOL_LOG_DIR", directory / "logs")) / "nodes"
    node_logs.mkdir(parents=True, exist_ok=True)
    key = secrets.token_hex(32)

    async def authenticate(reader, writer):
        """Verify the connection against the secret of this runtime instance."""
        await authenticate_control(reader, writer, key)

    with tempfile.TemporaryDirectory(prefix="media-", dir=directory, ignore_cleanup_errors=True) as media:
        supervisor = Supervisor(root, modules, nodes, media, node_logs)
        endpoint = server_type(supervisor, authenticate=authenticate)
        server = None
        dvs = None
        samples = []
        try:
            await supervisor.initialize_configs()
            (directory / DVS_ENDPOINT).unlink(missing_ok=True)
            with suppress(OSError):
                dvs = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "converter.runtime.windows_dvs", str(directory),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
                )
            server = await asyncio.start_server(endpoint.handle, host="127.0.0.1", port=0, limit=65540, backlog=32)
            _publish_endpoint(directory, server.sockets[0].getsockname()[1], key)
            samples = [asyncio.create_task(supervisor.sample_process_usage()), asyncio.create_task(supervisor.sample_gpu_usage())]
            if ready is not None:
                ready.set()
            await asyncio.Future()
        finally:
            supervisor.closing = True
            if server is not None:
                server.close()
            (directory / "endpoint.json").unlink(missing_ok=True)
            pending = [*samples, *endpoint.handlers]
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if server is not None:
                await server.wait_closed()
            try:
                await supervisor.close()
            finally:
                if dvs is not None:
                    dvs.stdin.close()
                    try:
                        await asyncio.wait_for(dvs.wait(), 3)
                    except TimeoutError:
                        with suppress(ProcessLookupError):
                            dvs.kill()
                        await dvs.wait()
                (directory / DVS_ENDPOINT).unlink(missing_ok=True)
