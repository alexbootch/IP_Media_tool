"""Shared status lifecycle and worker-owned SHM generations."""

from abc import ABC, abstractmethod
import asyncio
from collections import deque
import copy
from datetime import datetime, timezone
import logging
from types import MappingProxyType
from uuid import uuid4

from converter.config.validation import ConfigError
from converter.node_sdk.media import GenerationRetired, ShmGeneration, ShmReader, ShmReferenceGeneration
from converter.runtime.protocol import MAX_STATUS, encode_frame, envelope, worker_socket_path, write_frame


TRANSITIONS = {
    "stopped": {"starting"},
    "starting": {"waiting_source", "waiting_signal", "running", "error", "stopping"},
    "waiting_source": {"waiting_signal", "running", "error", "stopping"},
    "waiting_signal": {"waiting_source", "running", "error", "stopping"},
    "running": {"waiting_source", "waiting_signal", "error", "stopping"},
    "error": {"stopping"},
    "stopping": {"stopped", "error"},
}


def utc_now():
    """Return timezone-aware RFC3339 timestamps for status snapshots."""
    return datetime.now(timezone.utc).isoformat()


class WorkerDiagnostic(ConfigError):
    """Carry a bounded diagnostic built from fixed text and trusted library identifiers."""


class NodeLogger:
    """Log event codes and session identity without arbitrary settings or secret values."""

    def __init__(self, node_id, node_type):
        """Bind the node identity for messages in the shared runtime log."""
        self.node_id, self.node_type = node_id, node_type
        self.logger = logging.getLogger("ip-media-tool.worker")

    def event(self, event_code, level=logging.INFO):
        """Write only a bounded identifier; callers cannot log secret-bearing dicts."""
        import re

        if not isinstance(event_code, str) or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,100}", event_code):
            raise ValueError("A bounded event code is required")
        self.logger.log(level, "[%s %s] %s", self.node_type, self.node_id, event_code)


class WorkerContext:
    """Own immutable snapshot boundaries, cancellation, leases and IPC publication."""

    def __init__(self, config, instance_id, leases, writer, schemas):
        """Copy startup data; never retain a reference to the producer's config dict."""
        self._config = copy.deepcopy(config)
        self.node_id, self.instance_id = config["id"], instance_id
        self.leases = tuple(MappingProxyType(copy.deepcopy(lease)) for lease in leases)
        self.cancelled = asyncio.Event()
        self.logger = NodeLogger(self.node_id, config["type"])
        self.writer, self.schemas = writer, schemas
        self._write_lock = asyncio.Lock()
        self._journal = deque(maxlen=64)
        self.media_root = None
        self.worker_sockets = MappingProxyType({})
        self._input_source_names = {}
        self.input_source_names = MappingProxyType(self._input_source_names)
        self.live_setting_keys = frozenset()
        self._live_settings = {}
        self.output_demand_ports = frozenset()
        self._active_outputs = frozenset()
        self.generations = {}
        self.live_generations = {}
        self.contract_revisions = {}
        self._media_lock = asyncio.Lock()
        self._media_acks = {}
        self._status = {"schema_version": 1, "node_id": self.node_id, "node_type": config["type"], "instance_id": instance_id, "config_revision": config["revision"], "status_revision": 1, "state": "stopped", "updated_at": utc_now(), "error": None, "metrics": {}}

    @property
    def config(self):
        """Return a detached copy so plugins cannot change the applied revision."""
        return copy.deepcopy(self._config)

    @property
    def live_settings(self):
        """Return a detached snapshot of the operator settings declared live by this module."""
        return copy.deepcopy(self._live_settings)

    def status_snapshot(self):
        """Return a detached status without hardware access or live dict exposure."""
        return copy.deepcopy(self._status)

    def socket_path(self, endpoint):
        """Resolve a declared private socket owned by this worker instance."""
        filename = self.worker_sockets.get(endpoint)
        if filename is None or self.media_root is None:
            raise WorkerDiagnostic("invalid_config", "Worker socket endpoint is not available.")
        return worker_socket_path(self.media_root, self.instance_id, filename)

    async def publish_status(self, status, *, transition_message=None):
        """Validate identity, revision and state before publishing a new snapshot."""
        async with self._write_lock:
            status = copy.deepcopy(status)
            if status.get("status_revision", 0) < self._status["status_revision"]:
                return
            for key in ("node_id", "node_type", "instance_id", "config_revision"):
                if status.get(key) != self._status[key]:
                    raise ConfigError("invalid_status", "Worker status identity is immutable.")
            previous, state = self._status["state"], status.get("state")
            if state != previous and state not in TRANSITIONS.get(previous, set()):
                raise ConfigError("invalid_status", "Invalid worker state transition.")
            if state == "running" and previous != "running" and any(port["direction"] == "output" and port["required"] and port["id"] not in self.live_generations for port in getattr(self, "ports", [])):
                raise ConfigError("transport_error", "Required output has no published SHM generation.")
            status.update(status_revision=self._status["status_revision"] + 1, updated_at=utc_now())
            payload = status if transition_message is None else {**status, "transition_message": transition_message}
            self.schemas.validate("node-status", payload)
            if len(encode_frame(payload)) > MAX_STATUS:
                raise ConfigError("invalid_status", "Worker status exceeds 48 KiB.")
            await write_frame(self.writer, envelope(self.node_id, self.instance_id, "status", payload))
            self._status = status

    def journal_event(self, event_code, title, message):
        """Queue an operator-facing event on the worker loop without waiting for IPC."""
        self._journal.append({"event_code": event_code, "title": title, "message": message})

    async def flush_journal(self):
        """Deliver the current batch without letting new events delay the heartbeat."""
        batch = tuple(self._journal)
        self._journal.clear()
        for event in batch:
            await self.send("journal", event, None)

    async def set_state(self, state, error=None):
        """Convenience method shared by all node types; preserve current metrics."""
        status = self.status_snapshot()
        status.update(state=state, error=error)
        await self.publish_status(status)

    async def send(self, kind, payload, request_id):
        """Validate the correlated envelope and serialize it on the worker stream."""
        message = envelope(self.node_id, self.instance_id, kind, payload, request_id)
        self.schemas.validate("ipc-message", message)
        async with self._write_lock:
            await write_frame(self.writer, message)

    def _check_generation_slot(self, source_port_id):
        """Require a declared output and bound the number of draft generations."""
        if self.media_root is None or self.cancelled.is_set() or not any(port["id"] == source_port_id and port["direction"] == "output" for port in self.ports):
            raise ConfigError("invalid_config", "SHM generation requires a declared output port.")
        if sum(item.port_id == source_port_id for item in self.generations.values()) >= 2:
            raise ConfigError("transport_error", "Close unused generations before allocating new rings.")

    def create_shm_generation(self, source_port_id, *, video=None, audio=(), buffers, mpeg_ts=None):
        """Allocate rings for an output port using actual negotiated stream metadata."""
        self._check_generation_slot(source_port_id)
        if sum(item.directory is not None for item in self.generations.values()) >= 64:
            raise ConfigError("transport_error", "Close unused generations before allocating new rings.")
        generation = ShmGeneration(self, source_port_id, video, list(audio), buffers, mpeg_ts)
        self.generations[generation.generation] = generation
        return generation

    def create_shm_reference_generation(self, source_port_id, selections, *, owned_audio=(), buffers=None, audio_order=()):
        """Select read-only rings by output alias from this worker's connected input contracts."""
        self._check_generation_slot(source_port_id)
        generation = ShmReferenceGeneration(self, source_port_id, selections, owned_audio=owned_audio,
                                            buffers=buffers, audio_order=audio_order)
        self.generations[generation.generation] = generation
        return generation

    def open_shm(self, contract, *, endpoints=None):
        """Open independent read-only cursors for a received SHM contract."""
        return ShmReader(self, contract, endpoints)

    async def publish_contract(self, source_port_id, contract):
        """Commit a newly allocated generation and retire the preceding one."""
        async with self._media_lock:
            generation = self.generations.get(contract.get("transport_generation"))
            if self.cancelled.is_set() or generation is None or generation.closed or generation.published or generation.port_id != source_port_id or contract != generation._contract:
                raise ConfigError("transport_error", "Publication requires an owned, unpublished SHM generation.")
            revision = self.contract_revisions.get(source_port_id, 0) + 1
            payload = {**generation._contract, "contract_revision": revision}
            try:
                await self._send_media("contract", payload)
            except GenerationRetired:
                generation._close()
                raise
            old = self.live_generations.get(source_port_id)
            self.live_generations[source_port_id] = generation
            self.contract_revisions[source_port_id] = revision
            generation.published = True
            if old is not None:
                old._close()

    async def withdraw_contract(self, source_port_id, reason):
        """Withdraw the current generation and free this producer's mappings."""
        async with self._media_lock:
            generation = self.live_generations.get(source_port_id)
            if generation is None:
                return
            revision = self.contract_revisions[source_port_id] + 1
            fields = {key: generation._contract[key] for key in ("source_node_id", "source_port_id", "instance_id", "transport_generation")}
            payload = {**fields, "contract_revision": revision, "reason": reason}
            await self._send_media("contract_withdrawn", payload)
            self.contract_revisions[source_port_id] = revision
            self.live_generations.pop(source_port_id)
            generation._close()

    async def _send_media(self, kind, payload):
        """Keep files live until runtime acknowledges ownership and registration."""
        request_id = str(uuid4())
        reply = asyncio.get_running_loop().create_future()
        self._media_acks[request_id] = reply
        try:
            await self.send(kind, payload, request_id)
            if not await asyncio.wait_for(reply, 5):
                raise GenerationRetired
        except ConfigError as error:
            raise WorkerDiagnostic("transport_error", f"Cannot send the media IPC message ({kind}).") from error
        finally:
            self._media_acks.pop(request_id, None)

    def acknowledge_media(self, request_id, accepted=True):
        """Resolve only a pending publication on this authenticated worker channel."""
        reply = self._media_acks.get(request_id)
        if reply is not None and not reply.done():
            reply.set_result(accepted)

    def close_media(self):
        """Drop local producer allocations even when the control channel is broken."""
        for generation in list(self.generations.values()):
            generation._close()
        self.live_generations.clear()

    async def get_secret(self, secret_ref):
        """Expose no credentials until the scoped secret broker is implemented."""
        raise ConfigError("dependency_unavailable", "Worker secret broker is not implemented.")


class NodeWorker(ABC):
    """Standard plugin interface; the supervisor, not plugins, owns process restarts."""

    def __init__(self, context):
        """Bind a single worker instance to its validated startup context."""
        self.context = context

    async def validate_config(self, config):
        """Return node-specific issues without acquiring hardware; schemas ran earlier."""
        return []

    @abstractmethod
    async def start(self):
        """Install protocol handlers and publish waiting/readiness status promptly."""

    @abstractmethod
    async def stop(self):
        """Idempotently release only this instance's pipeline, handles and tasks."""

    async def get_status(self):
        """Return the SDK-owned snapshot without probing hardware."""
        return self.context.status_snapshot()

    async def on_contract(self, local_port_id, contract):
        """Provide a default no-op for producer-only plugins."""
        return None

    async def on_output_demand(self, active_ports):
        """React to a snapshot of outputs with active downstream workers when opted in."""
        return None
