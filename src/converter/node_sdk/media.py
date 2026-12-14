"""SHM contract validation and generation ownership for the worker SDK."""

import copy
from contextlib import ExitStack
from pathlib import Path
import shutil
from uuid import uuid4

from converter.config.validation import ConfigError
from converter.node_sdk.gst_shm import validate_caps
from converter.node_sdk.shm import (
    MAX_BYTES, RESERVED_RING_ABI, RESERVED_RING_VERSION, RING_ABI, RING_VERSION, Ring, ring_path, ring_size,
)


class GenerationRetired(Exception):
    """A valid queued snapshot was superseded before its consumer opened the files."""


def validate_sample(layout, frame):
    """Reject partial frames, PCM samples and transport packets."""
    exact, alignment = layout
    size = len(frame.data)
    if (exact and size != alignment) or (not exact and size % alignment):
        raise ConfigError("unsupported_format", "Sample bytes do not match the published media layout.")


def media_layouts(contract):
    """Resolve either a packet-aligned TS endpoint or its existing raw A/V layouts."""
    if ts := contract.get("mpeg_ts"):
        return {ts["endpoint_id"]: (False, ts["packet_size"])}
    return validate_caps(contract["video"], contract["audio"])


def validate_contract(schemas, root, contract, *, inspect_rings=False):
    """Validate stream topology and ABI; optionally inspect owned ring headers."""
    schemas.validate("media-contract", contract)
    ts = contract.get("mpeg_ts")
    streams = ([contract["video"]] if contract["video"] else []) + contract["audio"]
    endpoints = contract["endpoints"]
    expected_ids = {ts["endpoint_id"]} if ts else {stream["endpoint_id"] for stream in streams}
    if (len({stream["stream_id"] for stream in streams}) != len(streams)
            or len(expected_ids) != len(endpoints) or len(endpoints) != (1 if ts else len(streams))
            or {item["endpoint_id"] for item in endpoints} != expected_ids):
        raise ConfigError("invalid_config", "SHM v1 requires unique stream IDs and one endpoint per stream.")
    for stream in contract["audio"]:
        labels = stream["channel_labels"]
        if labels is not None and len(labels) != stream["channels"]:
            raise ConfigError("invalid_config", "Audio label count must match channel count.")
    if contract["timing"]["clock_domain_id"] != contract["transport_generation"]:
        raise ConfigError("invalid_config", "SHM v1 uses its generation as the running-time domain ID.")
    size = 0
    for item in endpoints:
        descriptor = item["descriptor"]
        version = item["descriptor_version"]
        reserved = version == RESERVED_RING_VERSION and ts is not None
        supported_abi = RESERVED_RING_ABI if reserved else RING_ABI
        if (not reserved and version != RING_VERSION) or descriptor.keys() != {"abi", "slots", "slot_bytes"} or descriptor["abi"] != supported_abi:
            raise ConfigError("unsupported_format", "Unsupported SHM descriptor.")
        size += ring_size(descriptor["slots"], descriptor["slot_bytes"], reserved=reserved)
        if size > MAX_BYTES:
            raise ConfigError("unsupported_format", "SHM generation exceeds 128 MiB.")
        path = ring_path(root, contract["instance_id"], contract["transport_generation"], item["endpoint_id"])
        if inspect_rings:
            if path.parent.is_symlink() or path.parent.parent.is_symlink():
                raise ConfigError("transport_error", "Invalid SHM directory.")
            ring = Ring(path, descriptor["slots"], descriptor["slot_bytes"], reserved=reserved)
            ring.close()


class ShmGeneration:
    """Producer-owned set of rings. Publish only after actual caps and allocation exist."""

    def __init__(self, context, source_port_id, video, audio, buffers, mpeg_ts=None):
        """Allocate one ring per stream using descriptors and a fresh generation UUID."""
        self.context = context
        self.port_id = source_port_id
        self.generation = str(uuid4())
        self.directory = Path(context.media_root) / context.instance_id / self.generation
        self.rings = {}
        self.closed = False
        self.published = False
        reserved = mpeg_ts is not None
        version, abi = (RESERVED_RING_VERSION, RESERVED_RING_ABI) if reserved else (RING_VERSION, RING_ABI)
        self._contract = {
            "schema_version": 1, "source_node_id": context.node_id, "source_port_id": source_port_id,
            "instance_id": context.instance_id, "contract_revision": 1, "transport_generation": self.generation,
            "state": "ready", "video": copy.deepcopy(video), "audio": copy.deepcopy(audio),
            "endpoints": [{"endpoint_id": key, "transport": "shm", "descriptor_version": version,
                           "descriptor": {"abi": abi, "slots": values[0], "slot_bytes": values[1]}} for key, values in buffers.items()],
            "timing": {"model_version": 1, "clock_domain_id": self.generation, "timestamp_unit": "ns"},
        }
        if mpeg_ts is not None:
            self._contract["mpeg_ts"] = copy.deepcopy(mpeg_ts)
        validate_contract(context.schemas, context.media_root, self._contract)
        self.layouts = media_layouts(self._contract)
        total = sum(ring.size for item in context.generations.values() for ring in item.rings.values())
        total += sum(ring_size(*dimensions, reserved=reserved) for dimensions in buffers.values())
        if total > 2 * MAX_BYTES:
            raise ConfigError("unsupported_format", "Worker SHM allocation exceeds 256 MiB.")
        self.directory.mkdir(mode=0o700)
        try:
            for key, (slots, slot_bytes) in buffers.items():
                if slot_bytes < self.layouts[key][1]:
                    raise ConfigError("unsupported_format", "SHM slot is smaller than one canonical media frame.")
                path = ring_path(context.media_root, context.instance_id, self.generation, key)
                self.rings[key] = Ring(path, slots, slot_bytes, create=True, reserved=reserved)
        except BaseException:
            self._close()
            raise

    def write(self, endpoint_id, frame):
        """Commit one normalized frame; return false when no eligible slot is writable."""
        validate_sample(self.layouts[endpoint_id], frame)
        return self.rings[endpoint_id].write(frame)

    async def publish(self):
        """Announce this ready generation via the authenticated worker channel."""
        await self.context.publish_contract(self.port_id, self._contract)

    async def close(self):
        """Withdraw a live generation before closing its files, or discard a draft."""
        if self.context.cancelled.is_set():
            # Runtime revokes this worker's routes on stop/exit and reaps its files.
            return
        if self.context.live_generations.get(self.port_id) is self:
            await self.context.withdraw_contract(self.port_id, "generation_closed")
        else:
            self._close()

    def _close(self):
        """Unlink only this generation; already mapped readers retain their inode."""
        if self.closed:
            return
        self.closed = True
        for ring in self.rings.values():
            ring.close()
        shutil.rmtree(self.directory, ignore_errors=True)
        self.context.generations.pop(self.generation, None)


class ShmReader:
    """Independent read-only cursors for all streams in a received contract."""

    def __init__(self, context, contract):
        """Open each ring and roll back all opened descriptors on partial failure."""
        validate_contract(context.schemas, context.media_root, contract)
        self.layouts = media_layouts(contract)
        self.rings = {}
        with ExitStack() as pending:
            for item in contract["endpoints"]:
                endpoint = item["endpoint_id"]
                path = ring_path(context.media_root, contract["instance_id"], contract["transport_generation"], endpoint)
                descriptor = item["descriptor"]
                try:
                    ring = Ring(path, descriptor["slots"], descriptor["slot_bytes"],
                                reserved=item["descriptor_version"] == RESERVED_RING_VERSION)
                except FileNotFoundError:
                    raise GenerationRetired from None
                pending.callback(ring.close)
                self.rings[endpoint] = ring
            self.files = pending.pop_all()

    def read(self, endpoint_id, *, newest=False):
        """Copy one sample, optionally skipping history when joining a live feed."""
        frame = self.rings[endpoint_id].read(newest=newest)
        if frame is not None:
            validate_sample(self.layouts[endpoint_id], frame)
        return frame

    def close(self):
        """Release the reader mappings without affecting other subscribers."""
        self.files.close()
