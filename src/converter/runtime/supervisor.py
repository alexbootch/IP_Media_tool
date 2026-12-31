"""Single-owner process supervision with bounded retries and per-instance leases."""

import asyncio
from collections import OrderedDict, deque
from contextlib import AsyncExitStack
import copy
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import signal
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from converter.config.modules import live_input_ports
from converter.config.validation import ConfigError, canonical_id, decode_json
from converter.hardware.resource_usage import GPU_INTERVAL, HOST_INTERVAL, process_counters, process_gpu_usage
from converter.hardware.windows import PROBE_PYTHON_FLAGS
from converter.node_sdk.worker import TRANSITIONS, utc_now
from converter.node_sdk.media import GenerationRetired, endpoint_owner, endpoint_streams, validate_contract
from converter.runtime.diagnostics import exception_details
from converter.runtime.node_logs import FORMATTER, NodeLogs, node_log_record, preview_line
from converter.runtime.protocol import MAX_STATUS, encode_frame, envelope, read_frame, worker_socket_path, write_frame

FORCE_STOP = getattr(signal, "SIGKILL", None)

RETRY_LIMIT = 3
HEARTBEAT_TIMEOUT = 15
START_TIMEOUT = 30
STOP_TIMEOUT = 8
EXIT_GRACE = 2
LOG_NODE_LIMIT = 128
LOG_EVENT_LIMIT = 24
LOGGER = logging.getLogger("ip-media-tool.runtime")


def video_signal_label(video):
    """Format negotiated dimensions and progressive frame or interlaced field cadence."""
    raster = f"{video['width']}×{video['height']}"
    rate = video["framerate"]
    scan = video["interlace_mode"]
    if rate is None or scan not in {"progressive", "interleaved", "alternate", "fields"}:
        return raster
    progressive = scan == "progressive"
    cadence = rate["fps_num"] * (1 if progressive else 2) / rate["fps_den"]
    display_rate = f"{cadence:.2f}".rstrip("0").rstrip(".")
    return f"{raster}{'p' if progressive else 'i'}{display_rate}"


def same_worker_config(applied, saved):
    """Compare the effective config while allowing newer canvas coordinates."""
    return all(applied.get(key) == saved.get(key) for key in applied.keys() | saved.keys()
               if key not in {"position", "revision"})


@dataclass
class WorkerEntry:
    """Track one logical launch and its bounded recovery attempts in memory only."""

    config: dict
    instance_id: str = ""
    status: dict | None = None
    process: object = None
    writer: object = None
    watcher: object = None
    restart_task: object = None
    desired_running: bool = True
    restart_count: int = 0
    last_worker_revision: int = 0
    last_seen: float = 0
    spawned_at: float = 0
    leases: list = field(default_factory=list)
    last_exit_code: int | None = None
    session_started_at: str | None = None
    session_started_clock: float = 0
    session_ended_at: str | None = None
    session_ended_clock: float | None = None
    spawn_count: int = 0
    session_counters: dict = field(default_factory=dict)
    worker_counters: dict = field(default_factory=dict)
    failure_reason: str | None = None
    launch_stage: str = "config"
    media_pending: dict = field(default_factory=dict)
    settings_pending: dict | None = None
    output_demand: tuple = ()
    output_demand_pending: bool = False
    route_revisions: dict = field(default_factory=dict)
    removed_inputs: set = field(default_factory=set)
    media_changed: object = None
    contract_revisions: dict = field(default_factory=dict)
    retired_reference_ports: set = field(default_factory=set)


class Supervisor:
    """Own all starts/stops/config mutations; never restore desired-running at boot."""

    def __init__(self, root, modules, nodes, media_root=None, log_dir=None):
        """Bind this daemon to one immutable release and the shared config store."""
        self.root, self.modules, self.nodes = Path(root).resolve(), modules, nodes
        self.entries = {}
        self.node_names = {}
        self.resource_owners = {}
        self.decklink_assignments = {}
        self.decklink_lock = asyncio.Lock()
        self.control_locks = {}
        self.config_writes = asyncio.Lock()
        self.launch_tasks = {}
        self.closing = False
        self.media_root = Path(media_root) if media_root is not None else None
        self.contracts = {}
        self.contract_dependencies = {}
        self.events = OrderedDict()
        self.node_logs = NodeLogs(log_dir) if log_dir is not None else None
        self.process_usage = {}
        self.gpu_usage = {}

    def live_processes(self):
        """Return the current worker PIDs and instance identities for resource sampling."""
        return {entry.process.pid: entry.instance_id for entry in self.entries.values()
                if entry.process is not None and entry.process.returncode is None}

    async def sample_process_usage(self):
        """Sample each worker's share of all host CPU time and its resident memory."""
        previous_total, previous = None, {}
        while not self.closing:
            workers = self.live_processes()
            total, counters = await asyncio.to_thread(process_counters, workers)
            current, usage = {}, {}
            host_ticks = total - previous_total if total is not None and previous_total is not None else 0
            for pid, (started, ticks, resident_bytes) in counters.items():
                identity = (workers[pid], pid)
                key = (*identity, started)
                current[key] = ticks
                old = previous.get(key)
                percent = None
                if old is not None and ticks >= old and host_ticks > 0:
                    percent = round(100 * min(ticks - old, host_ticks) / host_ticks, 1)
                usage[identity] = {"cpu_percent": percent, "rss_bytes": resident_bytes}
            self.process_usage = usage
            previous_total, previous = total, current
            await asyncio.sleep(HOST_INTERVAL)

    async def sample_gpu_usage(self):
        """Keep GPU queries off the supervisor loop and discard stale process identities."""
        while not self.closing:
            workers = self.live_processes()
            samples = await asyncio.to_thread(process_gpu_usage, workers) if workers else {}
            self.gpu_usage = {(workers[pid], pid): rows for pid, rows in samples.items()}
            await asyncio.sleep(GPU_INTERVAL)

    def snapshot(self, node_id=None, *, include_session=False):
        """Report absent workers as stopped without inventing an instance UUID."""
        if node_id is not None:
            canonical_id(node_id)
            entry = self.entries.get(node_id)
            if entry is None:
                return {"node_id": node_id, "state": "stopped", "status": None, "process_alive": False, "restart_pending": False, "restart_count": 0}
            alive = entry.process is not None and entry.process.returncode is None
            result = {"node_id": node_id, "state": entry.status["state"], "status": copy.deepcopy(entry.status), "process_alive": alive, "restart_pending": entry.desired_running and entry.restart_task is not None and not entry.restart_task.done(), "restart_count": entry.restart_count, "last_exit_code": entry.last_exit_code}
            if alive:
                identity = (entry.instance_id, entry.process.pid)
                usage, gpu = self.process_usage.get(identity), self.gpu_usage.get(identity)
                if usage is not None or gpu is not None:
                    result["resources"] = {**(usage or {}), "gpus": gpu}
            if include_session and entry.session_started_at is not None:
                end = entry.session_ended_clock if entry.session_ended_clock is not None else time.monotonic()
                result["session"] = {
                    "started_at": entry.session_started_at, "ended_at": entry.session_ended_at,
                    "elapsed_seconds": max(0, int(end - entry.session_started_clock)),
                    "restarts": max(0, entry.spawn_count - 1),
                    "counters": dict(entry.session_counters),
                }
            return result
        return {"workers": [self.snapshot(key) for key in self.entries], "application_revision": self.root.name, "autostart": False}

    @staticmethod
    def _record_session_counters(entry, counters, metrics):
        """Accumulate declared worker counters across heartbeats and process restarts."""
        for key in counters:
            value = metrics.get(key)
            if type(value) is not int or value < 0:
                continue
            previous = entry.worker_counters.get(key, 0)
            delta = value - previous if value >= previous else value
            entry.session_counters[key] = entry.session_counters.get(key, 0) + delta
            entry.worker_counters[key] = value

    @staticmethod
    def _end_session(entry):
        """Freeze elapsed time once the route stops or exhausts recovery."""
        if entry.session_started_at is not None and entry.session_ended_at is None:
            entry.session_ended_clock = time.monotonic()
            entry.session_ended_at = utc_now()

    def _lock_for(self, node_id):
        """Serialize one node without blocking stop commands for unrelated workers."""
        return self.control_locks.setdefault(node_id, asyncio.Lock())

    async def initialize_configs(self):
        """Index saved names and DeckLink assignments and provision node logs."""
        inventory = await asyncio.to_thread(self.nodes.snapshot)
        for config in inventory["nodes"]:
            self.node_names[config["id"]] = config["name"]
            self._index_decklink_settings(config)
            if self.node_logs is not None:
                self.node_logs.prepare(config)

    def _index_decklink_settings(self, config):
        """Cache configured ports independently of whether those ports are leased."""
        manifest = self.modules.modules.get(config["type"], {}).get("manifest", {})
        ports = set()
        for binding in manifest.get("resource_bindings", ()):
            port = config["settings"].get(binding["setting"])
            if binding["provider"] == "decklink" and isinstance(port, str):
                ports.add(port)
        if ports:
            self.decklink_assignments[config["id"]] = ports
        else:
            self.decklink_assignments.pop(config["id"], None)

    def decklink_port_usage(self, node_id, port_ids):
        """Overlay live leases on saved claims from other nodes for the requested ports."""
        configured = set().union(*(ports for owner, ports in self.decklink_assignments.items() if owner != node_id))
        usage = dict.fromkeys(port_ids, "free")
        for port_id in usage:
            if "decklink:" + port_id in self.resource_owners:
                usage[port_id] = "active"
            elif port_id in configured:
                usage[port_id] = "assigned"
        return usage

    def _log(self, entry, event_code, *, error=None, message=None, title=None):
        """Retain bounded lifecycle events and mirror them to the system journal."""
        node_id = entry.config["id"]
        event = {"at": utc_now(), "event_code": event_code, "restart_count": entry.restart_count,
                 "exit_code": entry.last_exit_code}
        if title:
            event["title"] = title
        if message:
            event["message"] = message
        if error is not None:
            message = error["message"].encode("utf-8")[:240].decode("utf-8", errors="ignore")
            event.update(error_code=error["code"], message=message)
            if error.get("stage"):
                event["stage"] = error["stage"]
        record = node_log_record(event)
        history = self.events.setdefault(node_id, deque(maxlen=LOG_EVENT_LIMIT))
        history.append(preview_line(FORMATTER.format(record)))
        self.events.move_to_end(node_id)
        if len(self.events) > LOG_NODE_LIMIT:
            self.events.popitem(last=False)
        LOGGER.log(record.levelno, "[%s %s] %s", entry.config["type"], node_id, record.getMessage())
        if error and error.get("details", {}).get("frames"):
            LOGGER.error("[%s] %s", node_id, " → ".join(error["details"]["frames"]))
        if self.node_logs is not None:
            self.node_logs.write(entry.config, record)

    async def dispatch(self, operation, arguments):
        """Serialize lifecycle and writes so config edits cannot race a start."""
        if operation == "apply_preset":
            return await self._apply_preset(arguments["preset_id"], arguments["actor"], arguments["token"])
        if operation == "list":
            offset = arguments.get("offset", 0)
            if type(offset) is not int or offset < 0:
                raise ConfigError("invalid_message", "Worker page offset must be nonnegative.")
            keys = list(self.entries)
            workers = []
            page_bytes = 0
            publications = {}
            for (node_id, port_id), contract in self.contracts.items():
                publications.setdefault(node_id, {})[port_id] = contract
            for key in keys[offset:offset + 16]:
                summary = self.snapshot(key)
                status = summary.pop("status")
                summary.update({name: status[name] for name in ("instance_id", "config_revision", "status_revision", "updated_at", "error")})
                summary["metrics"] = status["metrics"]
                if summary["state"] == "running":
                    outputs = publications.get(key, {})
                    if outputs:
                        summary["published_output_ports"] = list(outputs)
                        summary["audio_channels_by_port"] = {
                            port: sum(track["channels"] for track in contract["audio"])
                            for port, contract in outputs.items()
                        }
                    if (main := outputs.get("out")) is not None and main["video"] is not None:
                        summary["video_signal"] = video_signal_label(main["video"])
                if summary["error"] is not None:
                    summary["error_message_truncated"] = len(summary["error"]["message"]) > 256
                    summary["error"] = {**summary["error"], "message": summary["error"]["message"][:256]}
                # Leave room for the RPC envelope within the existing 64 KiB frame limit.
                page_bytes += len(encode_frame(summary))
                if workers and page_bytes > MAX_STATUS:
                    break
                workers.append(summary)
            next_offset = offset + len(workers)
            return {"workers": workers, "next_offset": next_offset if next_offset < len(keys) else None,
                    "application_revision": self.root.name, "autostart": False}
        if operation == "status":
            return self.snapshot(arguments["node_id"], include_session=True)
        if operation == "decklink_port_usage":
            node_id = canonical_id(arguments.get("node_id"))
            port_ids = arguments.get("port_ids")
            if not isinstance(port_ids, list) or len(port_ids) > 1024 or any(
                    not isinstance(port, str) or len(port) > 10 or not port.isascii() or not port.isdigit()
                    for port in port_ids):
                raise ConfigError("invalid_message", "Invalid DeckLink port list.")
            return {"ports": self.decklink_port_usage(node_id, port_ids)}
        if operation == "worker_socket":
            entry = self.entries.get(canonical_id(arguments["node_id"]))
            endpoint = arguments.get("endpoint")
            if not isinstance(endpoint, str) or not 1 <= len(endpoint) <= 64:
                raise ConfigError("invalid_message", "Invalid worker socket endpoint.")
            if (entry is None or not entry.desired_running or entry.status["state"] != "running"
                    or entry.process is None or entry.process.returncode is not None):
                return {"socket": None}
            filename = self.modules.get_worker_socket(entry.config["type"], endpoint)
            if filename is None:
                return {"socket": None}
            path = worker_socket_path(self.media_root, entry.instance_id, filename)
            try:
                if path.parent.is_symlink():
                    return {"socket": None}
                info = path.lstat()
            except OSError:
                return {"socket": None}
            if os.name == "nt":
                if (not stat.S_ISREG(info.st_mode) or info.st_size > 1024
                        or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        or path.parent.is_junction()):
                    return {"socket": None}
            elif not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
                return {"socket": None}
            return {"socket": str(path)}
        if operation == "preview_source":
            node_id = canonical_id(arguments["node_id"])
            entry = self.entries.get(node_id)
            if entry is None or not entry.desired_running or entry.status["state"] != "running":
                return {"contract": None}
            preview = self.modules.get_preview(entry.config["type"])
            if preview is None:
                return {"contract": None}
            contract = self.contracts.get((node_id, preview["source_port_id"]))
            if contract is None:
                return {"contract": None}
            return {"contract": contract, "media_root": str(self.media_root)}
        if operation == "logs":
            node_id = canonical_id(arguments["node_id"])
            persisted = []
            if self.node_logs is not None:
                try:
                    persisted = self.node_logs.read(node_id, LOG_EVENT_LIMIT)
                except OSError:
                    LOGGER.warning("node.log_read_failed node_id=%s", node_id)
            lines = dict.fromkeys([*persisted, *self.events.get(node_id, ())])
            return {"lines": sorted(lines, key=lambda line: line[:23])[-LOG_EVENT_LIMIT:]}
        config_argument = arguments.get("config")
        node_id = canonical_id(config_argument.get("id") if operation == "save_config" and isinstance(config_argument, dict) else arguments.get("node_id"))
        if operation == "stop":
            pending = self.launch_tasks.get(node_id)
            recovering = self.entries.get(node_id)
            recovery = recovering.restart_task if recovering is not None else None
            cancellations = {task for task in (pending, recovery) if task is not None and task is not asyncio.current_task() and not task.done()}
            for task in cancellations:
                task.cancel()
            if cancellations:
                await asyncio.gather(*cancellations, return_exceptions=True)
        async with self._lock_for(node_id):
            if self.closing:
                raise ConfigError("runtime_unavailable", "Runtime is shutting down.", 503)
            if operation == "start":
                node_id = canonical_id(arguments["node_id"])
                config = await asyncio.to_thread(self.nodes.get, node_id)
                if config["revision"] != arguments.get("expected_revision"):
                    raise ConfigError("revision_conflict", "Reload the config before starting.", 409)
                existing = self.entries.get(node_id)
                if existing is not None and (existing.desired_running or existing.process is not None):
                    if not same_worker_config(existing.config, config):
                        raise ConfigError("revision_conflict", "Stop the applied revision before starting a new one.", 409)
                    return self.snapshot(node_id)
                entry = WorkerEntry(config=config)
                self.launch_tasks[node_id] = asyncio.current_task()
                self._log(entry, "worker.start_requested")
                try:
                    await asyncio.wait_for(self._preflight(entry), 75)
                    async with self.config_writes:
                        current = await asyncio.to_thread(self.nodes.get, node_id)
                        if current["revision"] != config["revision"]:
                            raise ConfigError("revision_conflict", "Config changed while starting; reload the graph.", 409)
                        self.entries[node_id] = entry
                    await self._spawn(entry)
                except BaseException as error:
                    entry.desired_running = False
                    self._release(entry)
                    if self.entries.get(node_id) is entry:
                        if existing is None:
                            self.entries.pop(node_id)
                        else:
                            self.entries[node_id] = existing
                    if not isinstance(error, asyncio.CancelledError):
                        self._log(entry, "worker.start_failed", error=self._launch_error(error, entry.launch_stage))
                    raise
                finally:
                    self.launch_tasks.pop(node_id, None)
                return self.snapshot(node_id)
            if operation == "stop":
                node_id = canonical_id(arguments["node_id"])
                entry = self.entries.get(node_id)
                if entry is not None:
                    await self._stop(entry)
                return self.snapshot(node_id)
            if operation == "move_node":
                revision = arguments.get("expected_revision")
                current = await asyncio.to_thread(self.nodes.get, node_id)
                if type(revision) is not int or revision != current["revision"]:
                    raise ConfigError("revision_conflict", "Reload the config before moving this node.", 409)
                config = {**current, "revision": revision + 1, "position": arguments.get("position")}
                return await self._store_write(self.nodes.save, config, revision)
            if operation in {"save_config", "delete_config"}:
                config = arguments.get("config")
                node_id = config.get("id") if isinstance(config, dict) else arguments.get("node_id")
                canonical_id(node_id)
                entry = self.entries.get(node_id)
                if entry is not None and (entry.desired_running or entry.process is not None or (entry.restart_task is not None and not entry.restart_task.done())):
                    if operation == "save_config" and entry.desired_running and entry.process is not None and entry.process.returncode is None:
                        return await self._save_live_connections(entry, config, arguments["expected_revision"])
                    raise ConfigError("resource_busy", "Stop this node before editing or deleting its config.", 409)
                if operation == "save_config":
                    result = await self._store_write(self.nodes.save, config, arguments["expected_revision"])
                    event_code = "node.config_updated" if arguments["expected_revision"] else "node.config_created"
                    self._log(WorkerEntry(config=result["node"]), event_code)
                    return result
                await self._store_write(self.nodes.delete, node_id, arguments["expected_revision"],
                                        after_commit=self._apply_deleted_source)
                return {"deleted": node_id}
            raise ConfigError("invalid_message", "Unsupported runtime operation.")

    async def _save_live_connections(self, entry, config, revision):
        """Commit declared live settings and connections in the same node transaction."""
        module = self.modules.get(entry.config["type"])
        allowed = live_input_ports(module, entry.config)
        live_settings = set(module["manifest"]["worker"].get("live_settings", ()))
        if not allowed and not live_settings:
            raise ConfigError("resource_busy", "Stop this node before editing its config.", 409)
        self.modules.validate_config(config)
        current = await asyncio.to_thread(self.nodes.get, entry.config["id"])
        if type(revision) is not int or current["revision"] != revision:
            raise ConfigError("revision_conflict", "Reload the config before editing it.", 409)
        if any(current.get(key) != config.get(key) for key in current.keys() | config.keys()
               if key not in {"connections", "settings", "revision"}):
            raise ConfigError("resource_busy", "Stop this node before changing fields that require a restart.", 409)
        previous_settings, proposed_settings = current["settings"], config["settings"]
        missing = object()
        changed_settings = {key for key in previous_settings.keys() | proposed_settings.keys()
                            if previous_settings.get(key, missing) != proposed_settings.get(key, missing)}
        if not changed_settings <= live_settings:
            raise ConfigError("resource_busy", "Stop this node before changing settings that require a restart.", 409)
        if not same_worker_config(entry.config, current):
            raise ConfigError("revision_conflict", "The running node does not match its saved config.", 409)
        previous, proposed = current["connections"], config["connections"]
        changed = {key for key in previous.keys() | proposed.keys() if previous.get(key) != proposed.get(key)}
        if not changed <= allowed:
            raise ConfigError("resource_busy", "Stop this node before changing this connection.", 409)

        def apply(result):
            """Use the saved live values while retaining the worker's bootstrap revision."""
            saved = result["node"]
            entry.config = {**entry.config, "connections": saved["connections"], "settings": saved["settings"]}
            if changed_settings:
                entry.settings_pending = {key: value for key, value in saved["settings"].items() if key in live_settings}
                entry.media_changed.set()
            for local in sorted(changed):
                entry.route_revisions[local] = saved["revision"]
                source = saved["connections"].get(local)
                contract = self.contracts.get((source["source_node_id"], source["source_port_id"])) if source else None
                self._queue_media(entry, local, contract)
            if changed:
                self._refresh_output_demand()
            result["restart_required"] = False
            self._log(WorkerEntry(config=saved), "node.config_updated")

        return await self._store_write(self.nodes.save, config, revision, after_commit=apply)

    def _apply_deleted_source(self, result):
        """Remove saved links from applied routing without restarting running consumers."""
        node_id = result["deleted"]
        self.events.pop(node_id, None)
        if self.node_logs is not None:
            self.node_logs.paths.pop(node_id, None)
        for consumer_id in result["consumers"]:
            entry = self.entries.get(consumer_id)
            if entry is None:
                continue
            connections = entry.config["connections"].copy()
            for local, source in entry.config["connections"].items():
                if source["source_node_id"] == node_id:
                    del connections[local]
                    entry.removed_inputs.add(local)
                    if local in entry.media_pending:
                        entry.media_pending[local] = None
                    if self._wants_source_names(entry):
                        self._queue_media(entry, local, None)
            entry.config = {**entry.config, "connections": connections}
        self._refresh_output_demand()

    async def _apply_preset(self, preset_id, actor, token):
        """Coordinate a full graph write with worker lifecycle commands."""
        document = await asyncio.to_thread(self.nodes.get_preset, preset_id)
        inventory = await asyncio.to_thread(self.nodes.snapshot)
        node_ids = sorted({node["id"] for node in inventory["nodes"]} | {node["id"] for node in document["nodes"]})

        async def commit():
            """Complete disk and supervisor updates together even if the RPC is cancelled."""
            async with self.config_writes:
                if self.closing:
                    raise ConfigError("runtime_unavailable", "Runtime is shutting down.", 503)
                active = {node_id for node_id, entry in self.entries.items()
                          if entry.desired_running or entry.process is not None
                          or (entry.restart_task is not None and not entry.restart_task.done())}
                result = await asyncio.to_thread(self.nodes.apply_preset, document, actor, token, active)
                for node_id in result["removed"]:
                    self.decklink_assignments.pop(node_id, None)
                    self.node_names.pop(node_id, None)
                    self.entries.pop(node_id, None)
                    self._apply_deleted_source({"deleted": node_id, "consumers": ()})
                for node_id, config in result["updates"].items():
                    self._index_decklink_settings(config)
                    self._update_source_name(node_id, config["name"])
                    self._log(WorkerEntry(config=config), "node.config_updated")
                return {"updated": len(result["updates"]), "removed": len(result["removed"])}

        async with AsyncExitStack() as locks:
            for node_id in node_ids:
                await locks.enter_async_context(self._lock_for(node_id))
            transaction = asyncio.create_task(commit())
            try:
                return await asyncio.shield(transaction)
            except asyncio.CancelledError:
                await transaction
                raise

    async def _store_write(self, method, *arguments, after_commit=None):
        """Keep the node lock until a disk transaction ends, even after RPC cancellation."""
        async def commit():
            """Keep the usage cache consistent even if a caller disconnects during the write."""
            async with self.config_writes:
                result = await asyncio.to_thread(method, *arguments)
                if "deleted" in result:
                    self.decklink_assignments.pop(result["deleted"], None)
                    self.node_names.pop(result["deleted"], None)
                else:
                    config = result["node"]
                    self._index_decklink_settings(config)
                    self._update_source_name(config["id"], config["name"])
                if after_commit is not None:
                    after_commit(result)
                return result

        transaction = asyncio.create_task(commit())
        try:
            return await asyncio.shield(transaction)
        except asyncio.CancelledError:
            await transaction
            raise

    async def _preflight(self, entry):
        """Validate graph/dependencies and reserve declared DeckLink identities."""
        entry.launch_stage = "config"
        config = entry.config
        self.modules.validate_config(config)
        inventory = await asyncio.to_thread(self.nodes.snapshot)
        configs = {node["id"]: node for node in inventory["nodes"]}
        related, pending = {}, [config["id"]]
        while pending:
            node_id = pending.pop()
            if node_id in related or node_id not in configs:
                continue
            related[node_id] = configs[node_id]
            self.modules.validate_config(configs[node_id])
            pending.extend(connection["source_node_id"] for connection in configs[node_id]["connections"].values())
        relevant = self.modules.validate_graph(related)
        if relevant:
            raise ConfigError("invalid_config", "Node graph is not ready to start.", issues=relevant)
        manifest = self.modules.get(config["type"])["manifest"]
        if config["secret_refs"]:
            raise ConfigError("dependency_unavailable", "Scoped worker secret broker is not implemented.", 409)
        requirements = manifest["requirements"]
        for capability in requirements["capabilities"]:
            if capability["required"] and capability["provider"] == "decklink" and capability["name"] not in {"input", "output"}:
                raise ConfigError("dependency_unavailable", "Unknown required DeckLink capability.", 409)
        # GPU sessions are opened and checked by the device-bound worker; GPUs are shareable.
        worker_checked = {("gpu", "nvenc-h264"), ("gpu", "nvenc-hevc")}
        if any(item["required"] and item["provider"] != "decklink"
               and (item["provider"], item["name"]) not in worker_checked for item in requirements["capabilities"]):
            raise ConfigError("dependency_unavailable", "Required capabilities have no runtime readiness provider yet.", 409)
        entry.launch_stage = "gst_registry"
        with tempfile.TemporaryDirectory(prefix="ip-media-worker-preflight-") as temporary:
            environment = {**os.environ, "GST_REGISTRY": str(Path(temporary) / "registry.bin")}
            factories = requirements["gstreamer_factories"]
            gst_inspect = "gst-inspect-1.0"
            missing_inspector = "gst-inspect-1.0 is missing on the server."
            if os.name == "nt" and factories:
                gstreamer = environment.get("IP_MEDIA_TOOL_GSTREAMER")
                if not gstreamer or not Path(gstreamer).is_absolute():
                    raise ConfigError("dependency_unavailable", "The private Windows GStreamer path is not configured.", 409)
                gst_inspect = str(Path(gstreamer) / "bin" / "gst-inspect-1.0.exe")
                missing_inspector = f"GStreamer inspection tool not found: {gst_inspect}."
            for factory in factories:
                entry.launch_stage = f"gst_probe:{factory}"
                try:
                    await self._probe([gst_inspect, "--exists", factory], environment, 10, capture=False)
                except FileNotFoundError:
                    raise ConfigError("dependency_unavailable", missing_inspector, 409) from None
                except TimeoutError:
                    raise ConfigError("timeout", f"GStreamer probe timed out for {factory}.", 409) from None
                except ConfigError:
                    raise ConfigError("dependency_unavailable", f"GStreamer factory is unavailable: {factory}.", 409) from None
        bindings = manifest.get("resource_bindings", [])
        required_directions = {item["name"] for item in requirements["capabilities"] if item["required"] and item["provider"] == "decklink"}
        if not required_directions.issubset({binding["direction"] for binding in bindings}):
            raise ConfigError("invalid_config", "DeckLink capabilities need matching resource_bindings.")
        if any(item["required"] and item["provider"] == "decklink" for item in requirements["capabilities"]) and not bindings:
            raise ConfigError("invalid_config", "DeckLink plugins must declare resource_bindings.")
        if bindings:
            async with self.decklink_lock:
                await self._reserve_decklink(entry, bindings)

    async def _reserve_decklink(self, entry, bindings):
        """Apply profile changes before scanning and taking the final port leases."""
        config = entry.config
        settings = config["settings"]
        leases = []
        entry.launch_stage = "decklink_reservation"
        for binding in bindings:
            resource_id = settings.get(binding["setting"])
            if not isinstance(resource_id, str) or not resource_id or len(resource_id) > 128:
                raise ConfigError("invalid_config", "Resource setting must contain a persistent DeckLink ID.")
            key = "decklink:" + resource_id
            if any(lease["resource_id"] == resource_id for lease in leases):
                raise ConfigError("invalid_config", "One worker cannot request the same DeckLink endpoint twice.")
            if key in self.resource_owners and self.resource_owners[key] != config["id"]:
                owner = self.resource_owners[key]
                other = self.entries.get(owner)
                name = other.config["name"] if other else owner
                direction = "Вхід" if binding["direction"] == "input" else "Вихід"
                raise ConfigError("resource_busy", f"{direction} DeckLink ({resource_id}) використовує нода «{name}».", 409)
            leases.append({"provider": "decklink", "resource_id": resource_id, "direction": binding["direction"]})

        for binding, lease in zip(bindings, leases):
            profile_binding = binding.get("profile")
            if profile_binding is not None:
                profile = settings.get(profile_binding["setting"], profile_binding["default"])
                if profile != "default":
                    await self._apply_decklink_profile(entry, lease["resource_id"], profile)

        entry.launch_stage = "decklink_inventory"
        arguments = [sys.executable]
        environment = self._environment()
        if os.name == "nt":
            arguments.extend(PROBE_PYTHON_FLAGS)
            environment["PYTHONIOENCODING"] = "utf-8"
        arguments.extend(("-m", "converter.hardware.decklink.probe"))
        try:
            payload = await self._probe(arguments, environment, 60)
        except TimeoutError:
            raise ConfigError("timeout", "DeckLink inventory probe timed out.", 409) from None
        except ConfigError:
            raise ConfigError("dependency_unavailable", "DeckLink inventory probe failed. Check the DeckLink panel and service device access.", 409) from None
        entry.launch_stage = "decklink_reservation"
        for lease in leases:
            matches = [port for port in payload.get("ports", [])
                       if port["persistent_id"] == lease["resource_id"] and port["identity_status"] == "persistent"
                       and port[f"has_{lease['direction']}"]]
            if len(matches) != 1:
                raise ConfigError("hardware_unavailable", "DeckLink port is unavailable for this direction in the active profile. Refresh the DeckLink inventory and check the selected port.", 409)
        entry.leases = leases
        for lease in leases:
            self.resource_owners["decklink:" + lease["resource_id"]] = config["id"]

    async def _apply_decklink_profile(self, entry, resource_id, profile):
        """Resolve and activate a profile in an isolated child before either media branch opens."""
        entry.launch_stage = "decklink_profile"
        arguments = [sys.executable]
        environment = self._environment()
        if os.name == "nt":
            arguments.extend(PROBE_PYTHON_FLAGS)
            environment["PYTHONIOENCODING"] = "utf-8"
        reserved = [key.split(":", 1)[1] for key, owner in self.resource_owners.items()
                    if owner != entry.config["id"]]
        arguments.extend(("-m", "converter.hardware.decklink.profile", resource_id, profile, *reserved))
        try:
            response = await self._probe(arguments, environment, 10)
        except TimeoutError:
            raise ConfigError("timeout", f"DeckLink profile {profile} could not be applied within the deadline.", 409) from None
        except ConfigError:
            raise ConfigError("hardware_unavailable", f"DeckLink profile {profile} could not be verified or applied.", 409) from None
        if "code" in response:
            raise ConfigError(response["code"], response["message"], 409)
        if response["changed"]:
            self._log(entry, "decklink.profile_applied", message=profile)

    @staticmethod
    def _launch_error(error, stage=None):
        """Describe a failure at its operational stage without showing raw exception values."""
        if isinstance(error, ConfigError):
            return {"code": error.code, "message": str(error), "stage": stage}
        details = exception_details(error)
        reason = details.get("reason")
        filename = details.get("file")
        location = details["frames"][-1] if details["frames"] else ""
        message = details["exception"]
        if reason:
            message += f": {reason} (errno {details['errno']})"
        if filename:
            message += f" [{filename}]"
        if location:
            message += f" — {location}"
        return {"code": "timeout" if isinstance(error, TimeoutError) else "internal_error",
                "message": message, "stage": stage, "details": details}

    def _environment(self):
        """Pin child imports to this release rather than the mutable current symlink."""
        imports = [self.root / "src"]
        if os.name == "nt":
            imports.append(self.root / "vendor")
            if gstreamer := os.environ.get("IP_MEDIA_TOOL_GSTREAMER"):
                imports.append(Path(gstreamer) / "python-gi")
        return {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, imports)),
                "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"}

    async def _probe(self, arguments, environment, timeout, capture=True):
        """Run bounded dependency discovery without starting a media pipeline."""
        with tempfile.TemporaryFile() as output:
            options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
            process = await asyncio.create_subprocess_exec(
                *arguments, env=environment, stdin=asyncio.subprocess.DEVNULL,
                stdout=output, stderr=asyncio.subprocess.DEVNULL, **options,
            )
            try:
                await asyncio.wait_for(process.wait(), timeout)
                if process.returncode != 0:
                    raise ConfigError("dependency_unavailable", "Worker dependency probe failed.", 409)
                if not capture:
                    return None
                if output.tell() > 2_000_000:
                    raise ConfigError("dependency_unavailable", "Dependency inventory is too large.", 409)
                output.seek(0)
                return decode_json(output.read(2_000_001), max_bytes=2_000_000)
            finally:
                if process.returncode is None:
                    self._signal(process, FORCE_STOP)
                    await process.wait()

    async def _spawn(self, entry):
        """Create the platform's private worker channel and send validated bootstrap."""
        entry.launch_stage = "ipc_socket"
        parent = child = None
        if os.name != "nt":
            parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        entry.instance_id = str(uuid4())
        entry.last_worker_revision = 0
        entry.spawned_at = entry.last_seen = time.monotonic()
        entry.worker_counters.clear()
        entry.failure_reason = None
        entry.media_pending.clear()
        entry.settings_pending = None
        entry.output_demand = ()
        entry.output_demand_pending = False
        entry.route_revisions.clear()
        entry.removed_inputs.clear()
        entry.media_changed = asyncio.Event()
        entry.contract_revisions.clear()
        entry.retired_reference_ports.clear()
        entry.status = {"schema_version": 1, "node_id": entry.config["id"], "node_type": entry.config["type"], "instance_id": entry.instance_id, "config_revision": entry.config["revision"], "status_revision": 1, "state": "starting", "updated_at": utc_now(), "error": None, "metrics": {}}
        try:
            entry.launch_stage = "shm_directory"
            (self.media_root / entry.instance_id).mkdir(mode=0o700)
            entry.launch_stage = "worker_process"
            if os.name == "nt":
                from converter.runtime.windows_ipc import launch_worker

                entry.process, parent = await launch_worker(self.root, self._environment())
            else:
                entry.process = await asyncio.create_subprocess_exec(sys.executable, "-m", "converter.node_sdk.runner", "--ipc-fd", str(child.fileno()), pass_fds=(child.fileno(),), env=self._environment(), cwd=self.root, stdin=asyncio.subprocess.DEVNULL, start_new_session=True)
                child.close()
            entry.launch_stage = "worker_bootstrap"
            reader, entry.writer = await asyncio.open_connection(sock=parent)
            bootstrap = {"schema_version": 1, "config": entry.config, "instance_id": entry.instance_id, "leases": entry.leases, "media_root": str(self.media_root)}
            self.modules.schemas.validate("worker-bootstrap", bootstrap)
            await write_frame(entry.writer, bootstrap)
            await self._command(entry, "start")
            self._seed_subscriptions(entry)
            if entry.session_started_at is None:
                entry.session_started_clock = entry.spawned_at
                entry.session_started_at = entry.status["updated_at"]
            entry.spawn_count += 1
            entry.watcher = asyncio.create_task(self._watch(entry, reader))
            self._refresh_output_demand()
            self._log(entry, "worker.spawned")
        except BaseException:
            if parent is not None:
                parent.close()
            if child is not None:
                child.close()
            if entry.writer is not None:
                entry.writer.close()
            if entry.process is not None:
                self._signal(entry.process, FORCE_STOP)
                await entry.process.wait()
                entry.process = None
                self._refresh_output_demand()
            self._cleanup_media(entry)
            raise

    def _queue_media(self, entry, local, contract):
        """Coalesce updates per input and wake only the affected consumer sender."""
        entry.media_pending[local] = contract
        entry.media_changed.set()

    def _wants_source_names(self, entry):
        """Return whether this worker requested display names in subscriptions."""
        module = self.modules.modules.get(entry.config["type"], {})
        return module.get("manifest", {}).get("worker", {}).get("source_names", False)

    def _refresh_output_demand(self):
        """Notify opted-in producers when live downstream workers use different outputs."""
        active = {node_id: entry for node_id, entry in self.entries.items()
                  if entry.desired_running and entry.process is not None and entry.process.returncode is None
                  and entry.watcher is not None and not entry.watcher.done()}
        producers = {}
        for node_id, entry in active.items():
            module = self.modules.modules.get(entry.config["type"], {})
            if module.get("manifest", {}).get("worker", {}).get("output_demand"):
                producers[node_id] = (entry, module["ports"], set())
        if not producers:
            return
        for consumer in active.values():
            for route in consumer.config["connections"].values():
                producer = producers.get(route["source_node_id"])
                port = route["source_port_id"]
                if producer is not None and producer[1].get(port, {}).get("direction") == "output":
                    producer[2].add(port)
        for entry, _, ports in producers.values():
            demand = tuple(sorted(ports))
            if demand != entry.output_demand:
                entry.output_demand = demand
                entry.output_demand_pending = True
                entry.media_changed.set()

    def _update_source_name(self, node_id, name):
        """Refresh labels for opted-in consumers without replacing their SHM generation."""
        if self.node_names.get(node_id) == name:
            return
        self.node_names[node_id] = name
        for entry in self.entries.values():
            if entry.process is None or not entry.desired_running or not self._wants_source_names(entry):
                continue
            for local, source in entry.config["connections"].items():
                if source["source_node_id"] == node_id:
                    self._queue_media(entry, local, self.contracts.get((node_id, source["source_port_id"])))

    def _seed_subscriptions(self, entry):
        """Populate the current snapshot for late joins and explicit resync."""
        for local, connection in entry.config["connections"].items():
            source = (connection["source_node_id"], connection["source_port_id"])
            self._queue_media(entry, local, self.contracts.get(source))

    def _fan_out(self, source, contract):
        """Publish a snapshot to matching configured edges without waiting on consumers."""
        for entry in self.entries.values():
            if entry.process is None or not entry.desired_running:
                continue
            for local, connection in entry.config["connections"].items():
                if source == (connection["source_node_id"], connection["source_port_id"]):
                    self._queue_media(entry, local, contract)

    def _revoke_media(self, entry):
        """Invalidate every live output of this exact producer instance."""
        for key, contract in list(self.contracts.items()):
            if contract["instance_id"] == entry.instance_id:
                self._withdraw_media(key)

    def _withdraw_media(self, source, *, replacing=False):
        """Retire the source and all outputs derived from that publication."""
        pending = [source]
        while pending:
            key = pending.pop()
            contract = self.contracts.pop(key, None)
            if contract is None:
                continue
            self.contract_dependencies.pop(key, None)
            pending.extend(output for output, inputs in self.contract_dependencies.items() if key in inputs)
            if key != source:
                entry = self.entries.get(key[0])
                if entry is not None and entry.instance_id == contract["instance_id"]:
                    entry.retired_reference_ports.add(key[1])
            if key != source or not replacing:
                self._fan_out(key, None)

    def _reference_dependencies(self, entry, contract):
        """Verify that each alias matches a current endpoint on this worker's configured inputs."""
        streams = endpoint_streams(contract)
        inputs = {}
        for endpoint in contract["endpoints"]:
            reference = endpoint.get("reference")
            if reference is None:
                continue
            local = reference["input_port_id"]
            if local not in inputs:
                connection = entry.config["connections"].get(local)
                if connection is None:
                    if local in entry.removed_inputs:
                        raise GenerationRetired
                    raise ConfigError("transport_error", "SHM reference requires a connected input port.")
                source = (connection["source_node_id"], connection["source_port_id"])
                upstream = self.contracts.get(source)
                if upstream is None:
                    raise GenerationRetired
                inputs[local] = (source, upstream, {item["endpoint_id"]: item for item in upstream["endpoints"]},
                                 endpoint_streams(upstream))
            _, upstream, upstream_endpoints, upstream_streams = inputs[local]
            if upstream["transport_generation"] != reference["transport_generation"]:
                raise GenerationRetired
            original = upstream_endpoints.get(reference["endpoint_id"])
            if (original is None or reference["owner"] != endpoint_owner(upstream, original)
                    or endpoint["descriptor_version"] != original["descriptor_version"]
                    or endpoint["descriptor"] != original["descriptor"] or contract["timing"] != upstream["timing"]):
                raise ConfigError("transport_error", "SHM reference differs from the active source endpoint.")
            kind, stream = streams[endpoint["endpoint_id"]]
            original_kind, description = upstream_streams[reference["endpoint_id"]]
            expected = {**description, "endpoint_id": stream["endpoint_id"]}
            if "stream_id" in expected:
                expected["stream_id"] = stream.get("stream_id")
            if kind != original_kind or stream != expected:
                raise ConfigError("transport_error", "SHM reference cannot change the source stream format.")
        return {source for source, _, _, _ in inputs.values()}

    def _cleanup_media(self, entry):
        """Delete only the runtime-created directory of a reaped worker instance."""
        if self.media_root is not None and entry.instance_id:
            canonical_id(entry.instance_id)
            shutil.rmtree(self.media_root / entry.instance_id, ignore_errors=True)

    async def _send_subscriptions(self, entry):
        """Deliver live settings, output demand and subscriptions on the ordered IPC stream."""
        source_names = self._wants_source_names(entry)
        while True:
            await entry.media_changed.wait()
            entry.media_changed.clear()
            if entry.output_demand_pending:
                entry.output_demand_pending = False
                await write_frame(entry.writer, envelope(entry.config["id"], entry.instance_id, "output_demand",
                                                         {"active_ports": list(entry.output_demand)}))
            if entry.settings_pending is not None:
                settings, entry.settings_pending = entry.settings_pending, None
                await write_frame(entry.writer, envelope(entry.config["id"], entry.instance_id, "settings_update",
                                                         {"settings": settings}))
            while entry.media_pending:
                local = next(iter(entry.media_pending))
                contract = entry.media_pending.pop(local)
                payload = {"local_port_id": local, "contract": contract}
                source = entry.config["connections"].get(local)
                if source_names:
                    payload["source_name"] = self.node_names.get(source["source_node_id"]) if source else None
                if local in entry.route_revisions:
                    payload["route"] = {"revision": entry.route_revisions[local], "source": source}
                message = envelope(entry.config["id"], entry.instance_id, "media_subscription", payload)
                await write_frame(entry.writer, message)

    async def _media_event(self, entry, message):
        """Register or withdraw a validated generation from its owning worker only."""
        payload = message["payload"]
        node_id, port_id = payload["source_node_id"], payload["source_port_id"]
        port = self.modules.get(entry.config["type"])["ports"].get(port_id, {})
        if node_id != entry.config["id"] or payload["instance_id"] != entry.instance_id or port.get("direction") != "output":
            raise ConfigError("transport_error", "Contract publisher does not own this output.")
        if payload["contract_revision"] != entry.contract_revisions.get(port_id, 0) + 1:
            raise ConfigError("transport_error", "Out-of-order media contract revision.")
        source = (node_id, port_id)
        previous = self.contracts.get(source)
        publishing = message["kind"] == "contract"
        dependencies = set()
        if publishing:
            if port["contract_type"] != ("mpeg_ts" if "mpeg_ts" in payload else "raw_av"):
                raise ConfigError("transport_error", "Media contract type does not match the publisher port.")
            if previous is not None and previous["transport_generation"] == payload["transport_generation"]:
                raise ConfigError("transport_error", "Media replacement requires a new generation.")
            references = any("reference" in endpoint for endpoint in payload["endpoints"])
            validate_contract(self.modules.schemas, self.media_root, payload, inspect_rings=True)
            # Allow enough space for the subscriber wrapper as well as the publisher frame.
            if len(encode_frame(payload)) > 60 * 1024:
                raise ConfigError("transport_error", "Media contract exceeds its IPC budget.")
            if references:
                try:
                    dependencies = self._reference_dependencies(entry, payload)
                except GenerationRetired:
                    await write_frame(entry.writer, envelope(node_id, entry.instance_id, "ack", {"accepted": False}, message["request_id"]))
                    return
        elif previous is not None and previous["transport_generation"] != payload["transport_generation"]:
            raise ConfigError("transport_error", "Withdrawal refers to a different media generation.")
        entry.contract_revisions[port_id] = payload["contract_revision"]
        entry.retired_reference_ports.discard(port_id)
        if entry.desired_running and publishing:
            self._withdraw_media(source, replacing=True)
            self.contracts[source] = payload
            if dependencies:
                self.contract_dependencies[source] = dependencies
            self._fan_out(source, payload)
        elif not publishing:
            self._withdraw_media(source)
        await write_frame(entry.writer, envelope(node_id, entry.instance_id, "ack", {"accepted": True}, message["request_id"]))

    async def _command(self, entry, command):
        """Send a correlated lifecycle command for the applied config revision."""
        await write_frame(entry.writer, envelope(entry.config["id"], entry.instance_id, "command", {"command": command, "config_revision": entry.config["revision"]}, str(uuid4())))
        if command == "resync":
            self._seed_subscriptions(entry)

    async def _events(self, entry, reader):
        """Accept only monotonic status from the authenticated inherited worker channel."""
        module = self.modules.get(entry.config["type"])
        counters = module["manifest"].get("session_counters", ())
        while True:
            message = await read_frame(reader, HEARTBEAT_TIMEOUT)
            self.modules.schemas.validate("ipc-message", message)
            if message["node_id"] != entry.config["id"] or message["instance_id"] != entry.instance_id:
                raise ConfigError("invalid_status", "Worker session identity mismatch.")
            if message["kind"] == "ack":
                if not message["payload"]["accepted"]:
                    raise ConfigError("invalid_status", "Unexpected worker command acknowledgement.")
                continue
            if message["kind"] == "journal":
                event = message["payload"]
                if not event["event_code"].startswith(entry.config["type"] + "."):
                    raise ConfigError("invalid_status", "Worker journal event namespace mismatch.")
                self._log(entry, event["event_code"], title=event["title"], message=event["message"])
                continue
            if message["kind"] in {"contract", "contract_withdrawn"}:
                await self._media_event(entry, message)
                continue
            if message["kind"] != "status":
                raise ConfigError("invalid_status", "Unsupported worker event.")
            status = message["payload"]
            if len(encode_frame(status)) > MAX_STATUS:
                raise ConfigError("invalid_status", "Worker status exceeds 48 KiB.")
            if any(status[key] != entry.status[key] for key in ("node_id", "node_type", "instance_id", "config_revision")):
                raise ConfigError("invalid_status", "Worker status identity mismatch.")
            if status["status_revision"] <= entry.last_worker_revision:
                raise ConfigError("invalid_status", "Worker status revision did not increase.")
            previous, state = entry.status["state"], status["state"]
            transition_message = status.pop("transition_message", None)
            if state != previous and state not in TRANSITIONS.get(previous, set()):
                raise ConfigError("invalid_status", "Worker state transition is invalid.")
            if state == "running" and previous != "running" and entry.desired_running:
                # A verified alias can be retired while its worker receives the upstream withdrawal.
                if any(port["direction"] == "output" and port["required"] and port["id"] not in entry.retired_reference_ports
                       and (entry.config["id"], port["id"]) not in self.contracts
                       for port in module["ports"].values()):
                    raise ConfigError("transport_error", "Required output is not published.")
            if (previous == "running" and state in {"waiting_source", "waiting_signal"}) or state in {"error", "stopping", "stopped"}:
                self._revoke_media(entry)
            entry.status = status
            self._record_session_counters(entry, counters, status["metrics"])
            entry.last_worker_revision = status["status_revision"]
            entry.last_seen = time.monotonic()
            if state != previous:
                self._log(entry, "worker.state." + state, error=status["error"], message=transition_message)
            if state == "error":
                return

    async def _watchdog(self, entry):
        """Detect blocked startup even when a worker still emits starting heartbeats."""
        while True:
            await asyncio.sleep(1)
            if entry.status["state"] == "starting" and time.monotonic() - entry.spawned_at > START_TIMEOUT:
                raise TimeoutError("Worker startup deadline exceeded")
            if time.monotonic() - entry.last_seen > HEARTBEAT_TIMEOUT:
                raise TimeoutError("Worker heartbeat deadline exceeded")

    async def _watch(self, entry, reader):
        """Reap the process, release leases and schedule at most three recovery attempts."""
        events = asyncio.create_task(self._events(entry, reader))
        exited = asyncio.create_task(entry.process.wait())
        watchdog = asyncio.create_task(self._watchdog(entry))
        sender = asyncio.create_task(self._send_subscriptions(entry))
        try:
            done, _ = await asyncio.wait([events, exited, watchdog, sender], return_when=asyncio.FIRST_COMPLETED)
            if exited not in done:
                failures = [task.exception() for task in done]
                eof = failures[0] if done == {events} else None
                if isinstance(eof, ConfigError):
                    self._log(entry, "worker.channel_failed", error=self._launch_error(eof))
                clean_stop = (
                    not entry.desired_running
                    and entry.status["state"] == "stopped"
                    and isinstance(eof, asyncio.IncompleteReadError)
                    and eof.expected == 4
                    and not eof.partial
                )
                if clean_stop or (done == {events} and entry.status["state"] == "error" and eof is None):
                    # Let the SDK clean up before observing its real exit code.
                    try:
                        await asyncio.wait_for(asyncio.shield(exited), EXIT_GRACE)
                    except TimeoutError:
                        entry.failure_reason = "timeout"
                if not exited.done():
                    if entry.failure_reason is None and not clean_stop and any(failures):
                        entry.failure_reason = "timeout" if any(isinstance(error, TimeoutError) for error in failures) else "pipeline_error"
                    await self._terminate(entry.process)
            await exited
        finally:
            self._revoke_media(entry)
            for task in (events, exited, watchdog, sender):
                task.cancel()
            await asyncio.gather(events, exited, watchdog, sender, return_exceptions=True)
            code = entry.process.returncode
            self._signal(entry.process, FORCE_STOP)
            entry.last_exit_code = code
            self._log(entry, "worker.exited")
            entry.process = None
            self._refresh_output_demand()
            entry.writer.close()
            self._cleanup_media(entry)
            self._release(entry)
            manual_stop = not entry.desired_running
            existing_error = entry.status.get("error")
            retryable = not manual_stop and code != 78 and (existing_error is None or existing_error["retryable"])
            if manual_stop and code == 0:
                self._terminal(entry, "stopped", None)
            else:
                error = existing_error or {"code": entry.failure_reason or "pipeline_error", "message": "Worker exited unexpectedly or exceeded a lifecycle deadline.", "retryable": retryable}
                self._terminal(entry, "error", error)
            if retryable and entry.restart_count < RETRY_LIMIT and not self.closing:
                entry.restart_task = asyncio.create_task(self._recover(entry))
                self._log(entry, "worker.recovery_scheduled")
            else:
                entry.desired_running = False
                self._end_session(entry)

    def _terminal(self, entry, state, error):
        """Record a final supervisor observation after the worker channel has ended."""
        changed = state != entry.status["state"] or error != entry.status["error"]
        entry.status = {**entry.status, "state": state, "error": error, "status_revision": entry.status["status_revision"] + 1, "updated_at": utc_now()}
        if changed:
            self._log(entry, "worker.state." + state, error=error)

    async def _recover(self, entry):
        """Back off without resetting the retry budget and adopt the latest saved position."""
        await asyncio.sleep(2 ** entry.restart_count)
        async with self._lock_for(entry.config["id"]):
            if self.closing or not entry.desired_running:
                return
            entry.restart_count += 1
            try:
                current = await asyncio.to_thread(self.nodes.get, entry.config["id"])
                if not same_worker_config(entry.config, current):
                    raise ConfigError("invalid_config", "Config changed during worker recovery.")
                await asyncio.wait_for(self._preflight(entry), 75)
                async with self.config_writes:
                    latest = await asyncio.to_thread(self.nodes.get, entry.config["id"])
                    if not same_worker_config(current, latest):
                        raise ConfigError("invalid_config", "Config changed during worker recovery.")
                    entry.config = latest
                await self._spawn(entry)
            except asyncio.CancelledError:
                self._release(entry)
                entry.desired_running = False
                self._end_session(entry)
                raise
            except Exception as error:
                self._release(entry)
                entry.desired_running = False
                failure = self._launch_error(error, entry.launch_stage)
                self._log(entry, "worker.recovery_failed", error=failure)
                self._terminal(entry, "error", {"code": "dependency_unavailable", "message": failure["message"], "retryable": False})
                self._end_session(entry)

    @staticmethod
    def _signal(process, value):
        """Signal this child, including its process group on POSIX."""
        try:
            if os.name != "nt":
                os.killpg(process.pid, value)
            elif process.returncode is None:
                (process.kill if value is FORCE_STOP else process.terminate)()
        except ProcessLookupError:
            pass

    async def _terminate(self, process):
        """Bound graceful termination, then kill and reap an unresponsive process group."""
        if process.returncode is not None:
            self._signal(process, FORCE_STOP)
            return
        self._signal(process, signal.SIGTERM)
        try:
            await asyncio.wait_for(asyncio.shield(process.wait()), 2)
        except TimeoutError:
            self._signal(process, FORCE_STOP)
            await process.wait()

    def _release(self, entry):
        """Release only resource leases owned by this logical node."""
        for lease in entry.leases:
            key = "decklink:" + lease["resource_id"]
            if self.resource_owners.get(key) == entry.config["id"]:
                self.resource_owners.pop(key)
        entry.leases = []

    async def _stop(self, entry):
        """Cancel recovery before requesting an idempotent stop and waiting for reaping."""
        entry.desired_running = False
        self._refresh_output_demand()
        self._revoke_media(entry)
        self._log(entry, "worker.stop_requested")
        if entry.restart_task is not None:
            entry.restart_task.cancel()
        if entry.process is None:
            self._release(entry)
            self._end_session(entry)
            if entry.status["state"] == "error":
                self._terminal(entry, "stopped", None)
            return
        try:
            await self._command(entry, "stop")
        except Exception:
            pass
        try:
            await asyncio.wait_for(asyncio.shield(entry.watcher), STOP_TIMEOUT)
        except TimeoutError:
            entry.failure_reason = "timeout"
            if entry.process is not None:
                await self._terminate(entry.process)
            await entry.watcher

    async def close(self):
        """Cancel recovery and stop all children; no state is persisted for autostart."""
        self.closing = True
        recoveries = [entry.restart_task for entry in self.entries.values() if entry.restart_task is not None and not entry.restart_task.done()]
        for task in recoveries:
            task.cancel()
        if recoveries:
            await asyncio.gather(*recoveries, return_exceptions=True)
        await asyncio.gather(*(self._stop(entry) for entry in list(self.entries.values())), return_exceptions=True)
