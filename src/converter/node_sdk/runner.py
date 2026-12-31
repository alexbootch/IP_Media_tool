"""Disposable plugin host; only this child imports the selected worker module."""

import argparse
import asyncio
from collections import deque
from contextlib import suppress
import importlib.util
import inspect
import logging
import os
from pathlib import Path
import signal
import socket
import sys
import traceback
from types import MappingProxyType

from converter.config.modules import ModuleRegistry, configured_ports, live_input_ports, node_entry_path
from converter.config.validation import ConfigError, SchemaRegistry, canonical_id, read_json
from converter.node_sdk.media import GenerationRetired
from converter.node_sdk.worker import NodeWorker, WorkerContext, WorkerDiagnostic
from converter.runtime.protocol import peer_credentials, read_frame


async def initialize_worker(worker, context):
    """Validate plugin-specific settings and bound the asynchronous startup phase."""
    issues = await asyncio.wait_for(worker.validate_config(context.config), 5)
    if not isinstance(issues, list) or issues:
        raise ConfigError("invalid_config", "Worker-specific configuration validation failed.")
    await asyncio.wait_for(worker.start(), 20)
    if context.status_snapshot()["state"] == "starting":
        await context.set_state("waiting_source" if context.config["connections"] else "waiting_signal")


async def heartbeat(worker, context):
    """Prove event-loop responsiveness and propagate plugin-reported failures."""
    while not context.cancelled.is_set():
        await asyncio.sleep(2)
        await context.publish_status(await asyncio.wait_for(worker.get_status(), 3))
        with suppress(TimeoutError):
            async with asyncio.timeout(3):
                await context.flush_journal()


async def commands(reader, worker, context, subscriptions, changed):
    """Handle bounded, validated session commands; duplicate requests never rerun work."""
    seen = deque(maxlen=128)
    while not context.cancelled.is_set():
        message = await read_frame(reader, timeout=None)
        context.schemas.validate("ipc-message", message)
        if message["node_id"] != context.node_id or message["instance_id"] != context.instance_id:
            raise ConfigError("invalid_message", "Worker session mismatch.")
        if message["kind"] == "ack":
            context.acknowledge_media(message["request_id"], message["payload"]["accepted"])
            continue
        if message["kind"] == "settings_update":
            settings = message["payload"]["settings"]
            if not context.live_setting_keys or not settings.keys() <= context.live_setting_keys:
                raise ConfigError("invalid_config", "Settings update includes an undeclared field.")
            context._live_settings = settings
            continue
        if message["kind"] == "output_demand":
            active = frozenset(message["payload"]["active_ports"])
            if not context.output_demand_ports or not active <= context.output_demand_ports:
                raise ConfigError("invalid_message", "Output demand includes undeclared ports.")
            context._active_outputs = active
            changed.set()
            continue
        if message["kind"] == "media_subscription":
            payload = message["payload"]
            local = payload["local_port_id"]
            route = payload.get("route")
            if route is not None and local not in context.live_inputs:
                raise ConfigError("invalid_config", "Input does not allow live routing.")
            connection = route["source"] if route is not None else context.config["connections"].get(local)
            contract = payload["contract"]
            if (connection is None and (route is None or contract is not None)) or (
                    contract is not None and any(contract[key] != connection[key] for key in ("source_node_id", "source_port_id"))):
                raise ConfigError("invalid_config", "Contract does not match the input connection.")
            if "source_name" in payload:
                if payload["source_name"] is None:
                    context._input_source_names.pop(local, None)
                else:
                    context._input_source_names[local] = payload["source_name"]
            subscriptions[local] = (route["revision"] if route else 0, contract)
            changed.set()
            continue
        if message["kind"] != "command":
            raise ConfigError("invalid_config", "Unsupported runtime message.")
        request_id = message["request_id"]
        command = message["payload"]["command"]
        if message["payload"]["config_revision"] != context.config["revision"]:
            await context.send("error", {"code": "invalid_config", "message": "Applied config revision mismatch.", "retryable": False}, request_id)
            continue
        await context.send("ack", {"accepted": True}, request_id)
        if request_id in seen:
            continue
        seen.append(request_id)
        if command == "stop":
            context.cancelled.set()
            return
        if command in {"get_status", "resync"}:
            await context.publish_status(await asyncio.wait_for(worker.get_status(), 3))
        # start is idempotent: the explicit supervisor spawn/bootstrap starts once.


async def deliver_contracts(startup, worker, subscriptions, changed):
    """Apply the newest routing snapshots only after plugin initialization completes."""
    await asyncio.shield(startup)
    applied = {}
    active_outputs = frozenset()
    while True:
        await changed.wait()
        changed.clear()
        if worker.context._active_outputs != active_outputs:
            active_outputs = worker.context._active_outputs
            await asyncio.wait_for(worker.on_output_demand(active_outputs), 5)
        while subscriptions:
            local = next(iter(subscriptions))
            revision, contract = subscriptions.pop(local)
            old_revision, previous = applied.get(local, (None, None))
            if revision == old_revision:
                if contract is None and previous is None:
                    continue
                if (contract is not None and previous is not None and contract["instance_id"] == previous["instance_id"]
                        and contract["contract_revision"] <= previous["contract_revision"]):
                    continue
            try:
                await asyncio.wait_for(worker.on_contract(local, contract), 5)
                applied[local] = (revision, contract)
            except GenerationRetired:
                if contract is None:
                    raise
                # An intermediate generation can retire before the reader opens it.
                await asyncio.wait_for(worker.on_contract(local, None), 5)
                applied[local] = (revision, None)


def load_worker(root, node_type, *, entry=None):
    """Load the selected worker with its platform and common node-local helpers."""
    plugins = root.resolve() / "plugins"
    directory = plugins / node_type
    if directory.parent != plugins or directory.resolve(strict=True) != directory:
        raise ConfigError("invalid_config", "Plugin path escapes the release.")
    if entry is None:
        declaration = read_json(directory / "manifest.json")["worker"]
        entry = node_entry_path(directory, declaration["path"], declaration.get("platform_scoped", False))
    package_paths = list(dict.fromkeys(map(str, (entry.parent, directory))))
    name = "ip_media_plugin_" + node_type.replace("-", "_")
    specification = importlib.util.spec_from_file_location(name, entry, submodule_search_locations=package_paths)
    if specification is None or specification.loader is None:
        raise ConfigError("dependency_unavailable", "Plugin entry cannot be loaded.")
    import sys

    module = importlib.util.module_from_spec(specification)
    sys.modules[name] = module
    try:
        specification.loader.exec_module(module)
    except (ImportError, SyntaxError) as error:
        raise ConfigError("dependency_unavailable", "Plugin import/dependency validation failed.") from error
    worker_class = getattr(module, "Worker", None)
    if not inspect.isclass(worker_class) or not issubclass(worker_class, NodeWorker) or inspect.isabstract(worker_class):
        raise ConfigError("incompatible_version", "Plugin Worker must inherit NodeWorker.")
    for method in ("validate_config", "start", "stop", "get_status", "on_contract"):
        if not inspect.iscoroutinefunction(getattr(worker_class, method, None)):
            raise ConfigError("incompatible_version", "Worker lifecycle methods must be async.")
    return worker_class


def failure_location(error):
    """Describe the final source location without exception values, paths or source text."""
    cause = error.__cause__ or error
    if isinstance(cause, SyntaxError) and cause.filename:
        return f"SyntaxError at {Path(cause.filename).name}:{cause.lineno}."
    frames = traceback.extract_tb(cause.__traceback__)
    if not frames:
        return type(cause).__name__
    last = frames[-1]
    return f"{type(cause).__name__} at {Path(last.filename).name}:{last.lineno} ({last.name})."


async def run(descriptor=None, *, shared_socket=None):
    """Authenticate the bootstrap channel and stop cleanly on EOF, failure or signal."""
    if shared_socket is None:
        connection = socket.socket(fileno=descriptor)
        pid, uid, _ = peer_credentials(connection)
        if pid != os.getppid() or uid != os.getuid():
            connection.close()
            return 78
    else:
        connection = shared_socket
    reader, writer = await asyncio.open_connection(sock=connection)
    context, worker, beat = None, None, None
    tasks = []
    exit_code = 0
    try:
        root = Path(__file__).resolve().parents[3]
        schemas = SchemaRegistry(root / "schemas" / "v1")
        bootstrap = await read_frame(reader, 20)
        schemas.validate("worker-bootstrap", bootstrap)
        canonical_id(bootstrap["instance_id"])
        modules = ModuleRegistry(root / "plugins", schemas)
        modules.scan()
        modules.validate_config(bootstrap["config"])
        context = WorkerContext(bootstrap["config"], bootstrap["instance_id"], bootstrap["leases"], writer, schemas)
        context.media_root = Path(bootstrap["media_root"])
        module = modules.get(context.config["type"])
        context.ports = tuple(configured_ports(module, context.config).values())
        context.live_inputs = live_input_ports(module, context.config)
        if module["manifest"]["worker"].get("output_demand"):
            context.output_demand_ports = frozenset(port["id"] for port in context.ports if port["direction"] == "output")
        context.worker_sockets = MappingProxyType(module["manifest"]["worker"].get("sockets", {}))
        context.live_setting_keys = frozenset(module["manifest"]["worker"].get("live_settings", ()))
        context._live_settings = {key: value for key, value in bootstrap["config"]["settings"].items()
                                  if key in context.live_setting_keys}
        loop = asyncio.get_running_loop()
        if os.name != "nt":
            loop.add_signal_handler(signal.SIGTERM, context.cancelled.set)
            loop.add_signal_handler(signal.SIGINT, context.cancelled.set)
        await context.set_state("starting")
        worker = load_worker(root, context.config["type"], entry=module["worker_path"])(context)
        startup = asyncio.create_task(initialize_worker(worker, context))
        beat = asyncio.create_task(heartbeat(worker, context))
        subscriptions, changed = {}, asyncio.Event()
        command_task = asyncio.create_task(commands(reader, worker, context, subscriptions, changed))
        delivery = asyncio.create_task(deliver_contracts(startup, worker, subscriptions, changed))
        stopped = asyncio.create_task(context.cancelled.wait())
        tasks = [startup, beat, command_task, delivery, stopped]
        while True:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if context.cancelled.is_set():
                break
            for task in done:
                task.result()
                if task is startup:
                    tasks.remove(startup)
                else:
                    raise ConnectionError("Worker control task ended")
            if context.status_snapshot()["state"] == "error":
                exit_code = 1 if context.status_snapshot()["error"]["retryable"] else 78
                break
    except Exception as error:
        code = error.code if isinstance(error, ConfigError) else "timeout" if isinstance(error, TimeoutError) else "internal_error"
        diagnostic = {
            "unsupported_format": "The node or transport cannot use the negotiated media format.",
            "hardware_unavailable": "The configured hardware is unavailable to the worker.",
            "transport_error": "The worker could not access or publish its media transport.",
            "pipeline_error": "The media pipeline failed. Check signal, mode and device access.",
            "timeout": "The worker timed out waiting for playable media.",
        }
        exit_code = 78 if isinstance(error, ConfigError) and code not in {"pipeline_error", "timeout"} else 1
        if context is not None:
            if beat is not None:
                beat.cancel()
                await asyncio.gather(beat, return_exceptions=True)
            with suppress(Exception):
                await asyncio.wait_for(context.flush_journal(), 1)
            try:
                if code not in diagnostic and code not in {"invalid_config", "incompatible_version", "dependency_unavailable"}:
                    code = "pipeline_error"
                message = diagnostic.get(code, "Worker initialization or control failed; inspect node dependencies and configuration.")
                if isinstance(error, WorkerDiagnostic):
                    message = str(error)
                else:
                    message = f"{message} {failure_location(error)}"
                await context.set_state("error", {"code": code, "message": message, "retryable": exit_code != 78})
                context.logger.event("worker.failed", logging.ERROR)
            except Exception:
                pass
    finally:
        if context is not None:
            context.cancelled.set()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if worker is not None:
            try:
                if exit_code == 0:
                    await context.set_state("stopping")
                await asyncio.wait_for(worker.stop(), 5)
                if exit_code == 0:
                    await context.set_state("stopped")
            except Exception:
                exit_code = 1
        if context is not None:
            with suppress(Exception):
                await asyncio.wait_for(context.flush_journal(), 1)
            context.close_media()
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), 1)
        except Exception:
            pass
    return exit_code


def main():
    """Accept the platform's private channel without passing settings in argv."""
    parser = argparse.ArgumentParser()
    if os.name == "nt":
        parser.add_argument("--ipc-share", required=True, action="store_true")
    else:
        parser.add_argument("--ipc-fd", required=True, type=int)
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s")
    if os.name == "nt":
        from converter.runtime.windows_ipc import receive_worker_socket

        with receive_worker_socket(sys.stdin.buffer) as connection:
            return asyncio.run(run(shared_socket=connection))
    return asyncio.run(run(arguments.ipc_fd))


if __name__ == "__main__":
    raise SystemExit(main())
