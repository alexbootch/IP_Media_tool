"""Local mmap rings. Each reader has its own cursor; no reader can block a write."""

from __future__ import annotations

from dataclasses import dataclass
import errno
import fcntl
import mmap
import os
from pathlib import Path
import re
import stat
import struct
from typing import TYPE_CHECKING

from converter.config.validation import ConfigError, canonical_id

if TYPE_CHECKING:
    from converter.node_sdk.gst_shm import BorrowedVideo


HEADER = struct.Struct("<8sIIQ")
SEQUENCE = struct.Struct("<Q")
SEQUENCE_OFFSET = HEADER.size - SEQUENCE.size
SLOT = struct.Struct("<QqqqII")
# Linux 64-bit struct flock, including trailing alignment.
FILE_LOCK = struct.Struct("@hhqqi0q")
RING_VERSION = 2
RING_ABI = "mmap_ring_v2"
MAGIC = b"IPMSHM02"
RESERVED_RING_VERSION = 3
RESERVED_RING_ABI = "mmap_ring_v3"
RESERVED_MAGIC = b"IPMSHM03"
RESERVE_SLOTS = 8
VIDEO_LEASES_PER_WORKER = 2
# One aligned word publishes a logical sequence and its physical slot together.
SLOT_INDEX_BITS = 8
SLOT_INDEX_MASK = (1 << SLOT_INDEX_BITS) - 1
MAX_BYTES = 128 * 1024 * 1024
# A ring must hold at least two frames, including metadata. This allows native UHD 4:4:4.
MAX_FRAME = (MAX_BYTES - HEADER.size) // 2 - SLOT.size
MAX_SLOTS = 64
IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]{0,63}")
DISCONT = 1
GAP = 2
TOP_FIELD_FIRST = 4
REPEAT_FIRST_FIELD = 8
ONE_FIELD = 16
INTERLACED = 32
KNOWN_FLAGS = DISCONT | GAP | TOP_FIELD_FIRST | REPEAT_FIRST_FIELD | ONE_FIELD | INTERLACED


@dataclass(frozen=True, slots=True)
class PackedRows:
    """Borrow packed video rows from a mapped buffer until the SHM write returns."""

    data: memoryview
    offset: int
    source_stride: int
    target_stride: int
    row_bytes: int
    height: int
    size: int

    def __post_init__(self):
        """Check source and canonical bounds before any SHM slot can be modified."""
        last = self.offset + (self.height - 1) * self.source_stride
        if (self.height <= 0 or self.row_bytes <= 0
                or min(abs(self.source_stride), self.target_stride) < self.row_bytes
                or min(self.offset, last) < 0 or max(self.offset, last) + self.row_bytes > len(self.data)
                or self.target_stride * self.height > self.size):
            raise ValueError("Invalid packed video row layout")

    def __len__(self):
        """Report the number of bytes committed in the canonical layout."""
        return self.size

    def row(self, index):
        """Borrow a view of one source row without the device padding."""
        start = self.offset + index * self.source_stride
        return self.data[start:start + self.row_bytes]

    def copy_into(self, mapping, start):
        """Copy rows into a locked slot and clear padding from earlier writes."""
        if self.source_stride == self.target_stride == self.row_bytes:
            count = self.row_bytes * self.height
            mapping[start:start + count] = self.data[self.offset:self.offset + count]
            if count < self.size:
                mapping[start + count:start + self.size] = bytes(self.size - count)
            return
        padding = bytes(self.target_stride - self.row_bytes)
        for index in range(self.height):
            end = start + self.row_bytes
            mapping[start:end] = self.row(index)
            start += self.target_stride
            if padding:
                mapping[end:start] = padding
        tail = self.size - self.target_stride * self.height
        if tail:
            mapping[start:start + tail] = bytes(tail)


@dataclass(frozen=True, slots=True)
class PlanarRows:
    """Borrow mapped planes in ascending order of their canonical offsets."""

    planes: tuple[tuple[int, PackedRows], ...]
    size: int

    def __post_init__(self):
        """Reject overlapping or out-of-bounds destination planes before writing."""
        end = 0
        for offset, rows in self.planes:
            if offset < end or offset + len(rows) > self.size:
                raise ValueError("Invalid canonical video plane offsets")
            end = offset + len(rows)

    def __len__(self):
        """Report the full size of the canonical frame, including gaps."""
        return self.size

    def copy_into(self, mapping, start):
        """Write each plane and clear any gaps or trailing padding in the slot."""
        end = 0
        for offset, rows in self.planes:
            if offset > end:
                mapping[start + end:start + offset] = bytes(offset - end)
            rows.copy_into(mapping, start + offset)
            end = offset + len(rows)
        if end < self.size:
            mapping[start + end:start + self.size] = bytes(self.size - end)


@dataclass(frozen=True, slots=True)
class MediaFrame:
    """A raw sample with producer running-time timestamps (ns)."""

    data: bytes | memoryview | PackedRows | PlanarRows | BorrowedVideo
    pts: int
    duration: int
    dts: int = -1
    flags: int = 0
    sequence: int = 0
    skipped: int = 0


def ring_path(root, instance_id, generation, endpoint_id):
    """Derive a pathname from verified identities instead of trusting a producer path."""
    canonical_id(instance_id)
    canonical_id(generation)
    if not isinstance(endpoint_id, str) or not IDENTIFIER.fullmatch(endpoint_id):
        raise ConfigError("invalid_config", "Invalid SHM endpoint ID.")
    return Path(root) / instance_id / generation / (endpoint_id + ".ring")


def ring_size(slots, slot_bytes, *, reserved=False):
    """Bound storage and arithmetic before opening or allocating a mapping."""
    if type(slots) is not int or type(slot_bytes) is not int or not 2 <= slots <= MAX_SLOTS or not 1 <= slot_bytes <= MAX_FRAME:
        raise ConfigError("unsupported_format", "Invalid SHM ring dimensions.")
    size = HEADER.size + slots * (SLOT.size + slot_bytes)
    if reserved:
        size += slots * SEQUENCE.size + RESERVE_SLOTS * (SLOT.size + slot_bytes)
    if size > MAX_BYTES:
        raise ConfigError("unsupported_format", "SHM ring exceeds the allocation limit.")
    return size


class Ring:
    """Single writer with independent readers and nonblocking per-slot locks."""

    def __init__(self, path, slots, slot_bytes, *, create=False, reserved=False):
        """Allocate backing pages up front; consumers verify the file and header."""
        self.path, self.slots, self.slot_bytes = Path(path), slots, slot_bytes
        self.size = ring_size(slots, slot_bytes, reserved=reserved)
        self.reserved = reserved
        self.data_offset = HEADER.size + (slots * SEQUENCE.size if reserved else 0)
        self.physical_slots = slots + (RESERVE_SLOTS if reserved else 0)
        if create and reserved:
            self.slot_map = list(range(slots))
            self.spare_slots = set(range(slots, self.physical_slots))
        magic = RESERVED_MAGIC if reserved else MAGIC
        self.writable = create
        self.cursor = 0
        self.dropped = 0
        self.mapping = None
        self.fd = os.open(path, os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_CREAT | os.O_EXCL | os.O_RDWR if create else os.O_RDONLY), 0o600)
        try:
            if create:
                os.posix_fallocate(self.fd, 0, self.size)
            info = os.fstat(self.fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size != self.size or stat.S_IMODE(info.st_mode) != 0o600:
                raise ConfigError("transport_error", "SHM backing file has invalid ownership, permissions or size.")
            self.mapping = mmap.mmap(self.fd, self.size, access=mmap.ACCESS_WRITE if create else mmap.ACCESS_READ)
            if create:
                HEADER.pack_into(self.mapping, 0, magic, slots, slot_bytes, 0)
            if HEADER.unpack_from(self.mapping)[:3] != (magic, slots, slot_bytes):
                raise ConfigError("transport_error", "SHM header does not match the contract.")
        except BaseException:
            self.close()
            if create:
                self.path.unlink(missing_ok=True)
            raise

    def _offset(self, sequence):
        """Locate a slot within the validated fixed-size layout."""
        return self._physical_offset((sequence - 1) % self.slots)

    def _physical_offset(self, physical):
        """Return the start of a physical data slot after the optional index."""
        return self.data_offset + physical * (SLOT.size + self.slot_bytes)

    def _index_offset(self, logical):
        """Locate the published index word for a logical slot."""
        return HEADER.size + logical * SEQUENCE.size

    def _reserve_write_slot(self, logical):
        """Lock the current physical slot or swap in an available spare without waiting."""
        current = self.slot_map[logical]
        offset = self._physical_offset(current)
        if self._lock_slot(offset, fcntl.F_WRLCK):
            return offset
        for spare in self.spare_slots:
            offset = self._physical_offset(spare)
            if self._lock_slot(offset, fcntl.F_WRLCK):
                self.slot_map[logical] = spare
                self.spare_slots.remove(spare)
                self.spare_slots.add(current)
                return offset
        return None

    def _published_slot(self, sequence):
        """Read an index entry, retrying later if the writer has advanced past it."""
        logical = (sequence - 1) % self.slots
        entry = os.pread(self.fd, SEQUENCE.size, self._index_offset(logical))
        if len(entry) != SEQUENCE.size:
            raise ConfigError("transport_error", "Incomplete SHM index read.")
        packed = SEQUENCE.unpack(entry)[0]
        indexed, physical = packed >> SLOT_INDEX_BITS, packed & SLOT_INDEX_MASK
        if indexed > sequence:
            return None
        if indexed != sequence or physical >= self.physical_slots:
            raise ConfigError("transport_error", "Invalid SHM slot index.")
        return self._physical_offset(physical)

    def _lock(self, fd, offset, length, kind):
        """Acquire an OFD byte-range lock without waiting for another worker."""
        request = FILE_LOCK.pack(kind, os.SEEK_SET, offset, length, 0)
        try:
            fcntl.fcntl(fd, fcntl.F_OFD_SETLK, request)
        except OSError as error:
            if kind != fcntl.F_UNLCK and error.errno in {errno.EACCES, errno.EAGAIN}:
                return False
            raise
        return True

    def _lock_slot(self, offset, kind):
        """Lock one slot on the cursor or producer's file description."""
        return self._lock(self.fd, offset, SLOT.size + self.slot_bytes, kind)

    def _borrow(self, offset, length, wrap):
        """Transfer a separate slot lock to the consumer's buffer, subject to both quotas."""
        try:
            # Reopen the validated inode, including after unlink, with an independent OFD.
            fd = os.open(f"/proc/self/fd/{self.fd}", os.O_RDWR | os.O_CLOEXEC)
        except OSError:
            return None
        try:
            acquire = fcntl.F_WRLCK
            # Locks beyond EOF consume no ring storage and vanish with the buffer's fd.
            worker_base = self.size + RESERVE_SLOTS + os.getpid() * VIDEO_LEASES_PER_WORKER
            if not any(self._lock(fd, worker_base + i, 1, acquire)
                       for i in range(VIDEO_LEASES_PER_WORKER)):
                return None
            if not any(self._lock(fd, self.size + i, 1, acquire) for i in range(RESERVE_SLOTS)):
                return None
            # The cursor already holds a shared lock, so the verified frame is still here.
            if not self._lock(fd, offset, SLOT.size + self.slot_bytes, fcntl.F_RDLCK):
                return None
            owned_fd, fd = fd, None
            return wrap(owned_fd, offset + SLOT.size, length)
        finally:
            if fd is not None:
                os.close(fd)

    def write(self, frame):
        """Commit one sample without waiting for readers of any slot."""
        if not self.writable or self.mapping is None:
            raise ValueError("SHM writer is closed or read-only")
        data = frame.data
        size = len(data)
        if not 0 < size <= self.slot_bytes or frame.pts < 0 or frame.duration <= 0 or frame.dts < -1 or frame.flags & ~KNOWN_FLAGS:
            raise ValueError("Invalid SHM frame")
        sequence = self.cursor + 1
        logical = (sequence - 1) % self.slots
        if self.reserved:
            offset = self._reserve_write_slot(logical)
        else:
            offset = self._offset(sequence)
            if not self._lock_slot(offset, fcntl.F_WRLCK):
                offset = None
        if offset is None:
            self.dropped += 1
            return False
        try:
            start = offset + SLOT.size
            flags = frame.flags | (DISCONT if self.dropped else 0)
            if isinstance(data, (PackedRows, PlanarRows)):
                data.copy_into(self.mapping, start)
            else:
                self.mapping[start:start + size] = data
            SLOT.pack_into(self.mapping, offset, sequence, frame.pts, frame.dts, frame.duration, flags, size)
            if self.reserved:
                entry = SEQUENCE.pack((sequence << SLOT_INDEX_BITS) | self.slot_map[logical])
                if os.pwrite(self.fd, entry, self._index_offset(logical)) != SEQUENCE.size:
                    raise ConfigError("transport_error", "Incomplete SHM index commit.")
        finally:
            self._lock_slot(offset, fcntl.F_UNLCK)
        # Publish after unlocking so a reader woken by the header write can take the slot.
        if os.pwrite(self.fd, SEQUENCE.pack(sequence), SEQUENCE_OFFSET) != SEQUENCE.size:
            raise ConfigError("transport_error", "Incomplete SHM sequence commit.")
        self.cursor = sequence
        self.dropped = 0
        return True

    def read(self, *, newest=False, wrap=None, timing_only=False):
        """Return the next retained sample, lending reserved slots when requested."""
        if self.writable or self.mapping is None:
            raise ValueError("SHM reader is closed or writable")
        committed = os.pread(self.fd, SEQUENCE.size, SEQUENCE_OFFSET)
        if len(committed) != SEQUENCE.size:
            raise ConfigError("transport_error", "Incomplete SHM sequence read.")
        latest = SEQUENCE.unpack(committed)[0]
        if latest <= self.cursor:
            return None
        sequence = latest if newest else max(self.cursor + 1, latest - self.slots + 1)
        offset = self._published_slot(sequence) if self.reserved else self._offset(sequence)
        if offset is None or not self._lock_slot(offset, fcntl.F_RDLCK):
            return None
        try:
            stored, pts, dts, duration, flags, length = SLOT.unpack_from(self.mapping, offset)
            if stored > sequence and (self.reserved or (stored - sequence) % self.slots == 0):
                # The writer wrapped after our header read. Refresh on the next call.
                return None
            if stored != sequence or not 0 < length <= self.slot_bytes or pts < 0 or dts < -1 or duration <= 0 or flags & ~KNOWN_FLAGS:
                raise ConfigError("transport_error", "Corrupted SHM frame header.")
            start = offset + SLOT.size
            skipped = sequence - self.cursor - 1
            payload = b"" if timing_only else (self._borrow(offset, length, wrap) if wrap is not None and self.reserved else None)
            if payload is None:
                payload = self.mapping[start:start + length]
            result = MediaFrame(payload, pts, duration, dts, flags | (DISCONT if skipped or not self.cursor else 0), sequence, skipped)
            self.cursor = sequence
            return result
        finally:
            self._lock_slot(offset, fcntl.F_UNLCK)

    def close(self):
        """Release the mapping and descriptor without waiting for another process."""
        if self.mapping is not None:
            self.mapping.close()
            self.mapping = None
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
