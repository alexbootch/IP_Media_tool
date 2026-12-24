"""Windows runtime entry point with account-local IPC and media directories."""

import asyncio
import json
import os
from pathlib import Path
import secrets
import tempfile

from converter.config.modules import ModuleRegistry
from converter.config.store import NodeConfigStore
from converter.config.validation import SchemaRegistry
from converter.node_sdk.windows_shm import WRITE_LOCK, lock_range, open_lock, replace_file
from converter.runtime.supervisor import Supervisor
from converter.runtime.windows_ipc import authenticate_control, runtime_directory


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


async def serve_windows(server_type):
    """Run the per-account supervisor until shutdown, without starting any saved nodes."""
    directory = runtime_directory(create=True)
    lock = open_lock(directory / ".runtime.lock")
    try:
        if not lock_range(lock, 0, 1, WRITE_LOCK):
            raise RuntimeError("The Windows runtime is already running for this account.")
        await _serve_locked(server_type, directory)
    finally:
        os.close(lock)


async def _serve_locked(server_type, directory):
    """Own the endpoint and current media generation root for the daemon lifetime."""
    root = Path(__file__).resolve().parents[3]
    schemas = SchemaRegistry(root / "schemas" / "v1")
    modules = ModuleRegistry(root / "plugins", schemas)
    modules.scan()
    nodes = NodeConfigStore(os.environ.get("IP_MEDIA_TOOL_NODE_DIR", directory / "nodes"), modules)
    nodes.initialize()
    node_logs = Path(os.environ.get("IP_MEDIA_TOOL_LOG_DIR", directory / "logs")) / "nodes"
    node_logs.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = secrets.token_hex(32)

    async def authenticate(reader, writer):
        """Verify the connection against the secret of this runtime instance."""
        await authenticate_control(reader, writer, key)

    with tempfile.TemporaryDirectory(prefix="media-", dir=directory, ignore_cleanup_errors=True) as media:
        supervisor = Supervisor(root, modules, nodes, media, node_logs)
        endpoint = server_type(supervisor, authenticate=authenticate)
        server = None
        samples = []
        try:
            await supervisor.initialize_configs()
            server = await asyncio.start_server(endpoint.handle, host="127.0.0.1", port=0, limit=65540, backlog=32)
            _publish_endpoint(directory, server.sockets[0].getsockname()[1], key)
            samples = [asyncio.create_task(supervisor.sample_process_usage()),
                       asyncio.create_task(supervisor.sample_gpu_usage())]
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
            await supervisor.close()
