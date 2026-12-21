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


def endpoint_streams(contract):
    """Index endpoint descriptions together with their media kind."""
    streams = {item["endpoint_id"]: ("audio", item) for item in contract["audio"]}
    for kind in ("video", "mpeg_ts"):
        if item := contract.get(kind):
            streams[item["endpoint_id"]] = (kind, item)
    return streams


def endpoint_owner(contract, endpoint):
    """Return the physical ring identity, independent of its local alias."""
    if reference := endpoint.get("reference"):
        return reference["owner"]
    return {"instance_id": contract["instance_id"], "transport_generation": contract["transport_generation"],
            "endpoint_id": endpoint["endpoint_id"]}


def endpoint_path(root, contract, endpoint):
    """Derive a pathname from the physical ring identity without accepting a path from IPC."""
    owner = endpoint_owner(contract, endpoint)
    return ring_path(root, owner["instance_id"], owner["transport_generation"], owner["endpoint_id"])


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
        source_track = stream.get("source_track")
        if source_track is not None and (stream["channels"] != 1 or source_track["channel_index"] > source_track["channel_count"]):
            raise ConfigError("invalid_config", "Source-track channel metadata requires a valid mono channel.")
    referenced = sum("reference" in item for item in endpoints)
    if 0 < referenced < len(endpoints) and (not contract["video"] or not any(
            "reference" in item and item["endpoint_id"] == contract["video"]["endpoint_id"] for item in endpoints)):
        raise ConfigError("invalid_config", "Mixed SHM generations require a referenced video clock and owned audio.")
    if not referenced and contract["timing"]["clock_domain_id"] != contract["transport_generation"]:
        raise ConfigError("invalid_config", "SHM v1 uses its generation as the running-time domain ID.")
    allocated = set()
    size = 0
    for item in endpoints:
        descriptor = item["descriptor"]
        version = item["descriptor_version"]
        reserved = version == RESERVED_RING_VERSION and (
            ts is not None or contract["video"] is not None and item["endpoint_id"] == contract["video"]["endpoint_id"]
        )
        supported_abi = RESERVED_RING_ABI if reserved else RING_ABI
        if (not reserved and version != RING_VERSION) or descriptor.keys() != {"abi", "slots", "slot_bytes"} or descriptor["abi"] != supported_abi:
            raise ConfigError("unsupported_format", "Unsupported SHM descriptor.")
        path = endpoint_path(root, contract, item)
        capacity = ring_size(descriptor["slots"], descriptor["slot_bytes"], reserved=reserved)
        if path not in allocated:
            allocated.add(path)
            size += capacity
            if size > MAX_BYTES:
                raise ConfigError("unsupported_format", "SHM generation exceeds 128 MiB.")
        if inspect_rings and "reference" not in item:
            if path.parent.is_symlink() or path.parent.parent.is_symlink():
                raise ConfigError("transport_error", "Invalid SHM directory.")
            ring = Ring(path, descriptor["slots"], descriptor["slot_bytes"], reserved=reserved)
            ring.close()


class ShmGeneration:
    """Producer-owned set of rings. Publish only after actual caps and allocation exist."""

    def __init__(self, context, source_port_id, video, audio, buffers, mpeg_ts=None, *, references=(), timing=None):
        """Allocate one ring per stream using descriptors and a fresh generation UUID."""
        self.context = context
        self.port_id = source_port_id
        self.generation = str(uuid4())
        self.directory = Path(context.media_root) / context.instance_id / self.generation
        self.rings = {}
        self.closed = False
        self.published = False
        reserved = {mpeg_ts["endpoint_id"]} if mpeg_ts is not None else set()
        if video is not None and video["endpoint_id"] in buffers:
            endpoint = video["endpoint_id"]
            others = sum(ring_size(*values) for key, values in buffers.items() if key != endpoint)
            try:
                if ring_size(*buffers[endpoint], reserved=True) + others <= MAX_BYTES:
                    reserved.add(endpoint)
            except ConfigError:
                # A large raw frame can still use the original ring and copied reads.
                pass
        endpoints = list(references)
        for key, (slots, slot_bytes) in buffers.items():
            version, abi = ((RESERVED_RING_VERSION, RESERVED_RING_ABI) if key in reserved
                            else (RING_VERSION, RING_ABI))
            endpoints.append({"endpoint_id": key, "transport": "shm", "descriptor_version": version,
                              "descriptor": {"abi": abi, "slots": slots, "slot_bytes": slot_bytes}})
        self._contract = {
            "schema_version": 1, "source_node_id": context.node_id, "source_port_id": source_port_id,
            "instance_id": context.instance_id, "contract_revision": 1, "transport_generation": self.generation,
            "state": "ready", "video": copy.deepcopy(video), "audio": copy.deepcopy(audio),
            "endpoints": endpoints,
            "timing": copy.deepcopy(timing) if timing else
            {"model_version": 1, "clock_domain_id": self.generation, "timestamp_unit": "ns"},
        }
        if mpeg_ts is not None:
            self._contract["mpeg_ts"] = copy.deepcopy(mpeg_ts)
        validate_contract(context.schemas, context.media_root, self._contract)
        self.layouts = media_layouts(self._contract)
        total = sum(ring.size for item in context.generations.values() for ring in item.rings.values())
        total += sum(ring_size(*dimensions, reserved=key in reserved) for key, dimensions in buffers.items())
        if total > 2 * MAX_BYTES:
            raise ConfigError("unsupported_format", "Worker SHM allocation exceeds 256 MiB.")
        self.directory.mkdir(mode=0o700)
        try:
            for key, (slots, slot_bytes) in buffers.items():
                if slot_bytes < self.layouts[key][1]:
                    raise ConfigError("unsupported_format", "SHM slot is smaller than one canonical media frame.")
                path = ring_path(context.media_root, context.instance_id, self.generation, key)
                self.rings[key] = Ring(path, slots, slot_bytes, create=True, reserved=key in reserved)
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
        if self.directory is not None:
            shutil.rmtree(self.directory, ignore_errors=True)
        self.context.generations.pop(self.generation, None)


class ShmReferenceGeneration(ShmGeneration):
    """Publish metadata for connected input rings without allocating or owning them."""

    def __init__(self, context, source_port_id, selections, *, owned_audio=(), buffers=None, audio_order=()):
        """Select aliases in output order from (input port, contract, endpoint) tuples."""
        self.context, self.port_id = context, source_port_id
        self.generation = str(uuid4())
        self.directory = None
        self.rings = {}
        self.closed = self.published = False
        timing = video = mpeg_ts = None
        audio, endpoints = [], []
        for alias, (input_port, upstream, endpoint_id) in selections.items():
            if timing is not None and timing != upstream["timing"]:
                raise ConfigError("unsupported_format", "SHM references require one clock domain.")
            timing = upstream["timing"]
            source = next((item for item in upstream["endpoints"] if item["endpoint_id"] == endpoint_id), None)
            if source is None:
                raise ConfigError("invalid_config", "Referenced SHM endpoint does not exist.")
            kind, stream = endpoint_streams(upstream)[endpoint_id]
            stream = {**stream, "endpoint_id": alias}
            if kind != "mpeg_ts":
                stream["stream_id"] = alias
            if kind == "audio":
                audio.append(stream)
            elif kind == "video" and video is None:
                video = stream
            elif kind == "mpeg_ts" and mpeg_ts is None:
                mpeg_ts = stream
            else:
                raise ConfigError("invalid_config", "A reference generation requires a unique video or TS stream.")
            endpoints.append({**source, "endpoint_id": alias, "reference": {
                "input_port_id": input_port, "transport_generation": upstream["transport_generation"],
                "endpoint_id": endpoint_id, "owner": endpoint_owner(upstream, source),
            }})
        if buffers:
            if video is None or mpeg_ts is not None or {item["endpoint_id"] for item in owned_audio} != set(buffers):
                raise ConfigError("invalid_config", "Mixed SHM requires referenced video and matching owned audio rings.")
            tracks = {item["endpoint_id"]: item for item in [*audio, *owned_audio]}
            if len(tracks) != len(audio) + len(owned_audio) or set(audio_order) != set(tracks):
                raise ConfigError("invalid_config", "Mixed SHM requires a unique ordered set of audio tracks.")
            super().__init__(context, source_port_id, video, [tracks[key] for key in audio_order], buffers,
                             references=endpoints, timing=timing)
            return
        contract = {
            "schema_version": 1, "source_node_id": context.node_id, "source_port_id": source_port_id,
            "instance_id": context.instance_id, "contract_revision": 1, "transport_generation": self.generation,
            "state": "ready", "video": video, "audio": audio, "endpoints": endpoints, "timing": timing,
        }
        if mpeg_ts is not None:
            contract["mpeg_ts"] = mpeg_ts
        self._contract = copy.deepcopy(contract)
        validate_contract(context.schemas, context.media_root, self._contract)

    def write(self, endpoint_id, frame):
        """Write only to a ring owned by this mixed generation."""
        if endpoint_id not in self.rings:
            raise ConfigError("transport_error", "Referenced SHM rings are read-only.")
        return super().write(endpoint_id, frame)


class ShmReader:
    """Independent read-only cursors for all streams in a received contract."""

    def __init__(self, context, contract, endpoints=None):
        """Open each ring and roll back all opened descriptors on partial failure."""
        validate_contract(context.schemas, context.media_root, contract)
        self.layouts = media_layouts(contract)
        self.video_endpoint = contract["video"]["endpoint_id"] if contract["video"] else None
        self.rings = {}
        with ExitStack() as pending:
            for item in contract["endpoints"]:
                endpoint = item["endpoint_id"]
                if endpoints is not None and endpoint not in endpoints:
                    continue
                path = endpoint_path(context.media_root, contract, item)
                descriptor = item["descriptor"]
                try:
                    ring = Ring(path, descriptor["slots"], descriptor["slot_bytes"],
                                reserved=item["descriptor_version"] == RESERVED_RING_VERSION)
                except FileNotFoundError:
                    raise GenerationRetired from None
                pending.callback(ring.close)
                self.rings[endpoint] = ring
            self.files = pending.pop_all()

    def read(self, endpoint_id, *, newest=False, wrap_video=None):
        """Read one sample and optionally lend video bytes to a native buffer owner."""
        wrap = wrap_video if endpoint_id == self.video_endpoint else None
        frame = self.rings[endpoint_id].read(newest=newest, wrap=wrap)
        if frame is not None:
            validate_sample(self.layouts[endpoint_id], frame)
        return frame

    def read_timing(self, endpoint_id):
        """Read the newest frame header without touching its payload."""
        return self.rings[endpoint_id].read(newest=True, timing_only=True)

    def close(self):
        """Release the reader mappings without affecting other subscribers."""
        self.files.close()
