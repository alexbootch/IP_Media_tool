"""Local mmap rings. Each reader has its own cursor; no reader can block a write."""

from dataclasses import dataclass
import errno
import fcntl
import mmap
import os
from pathlib import Path
import re
import stat
import struct

from converter.config.validation import ConfigError, canonical_id


HEADER = struct.Struct("<8sIIQ")
SEQUENCE = struct.Struct("<Q")
SEQUENCE_OFFSET = HEADER.size - SEQUENCE.size
SLOT = struct.Struct("<QqqqII")
# Linux 64-bit struct flock, including trailing alignment.
FILE_LOCK = struct.Struct("@hhqqi0q")
RING_VERSION = 2
RING_ABI = "mmap_ring_v2"
MAGIC = b"IPMSHM02"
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
class MediaFrame:
    """A raw sample with producer running-time timestamps (ns)."""

    data: bytes | memoryview | PackedRows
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


def ring_size(slots, slot_bytes):
    """Bound storage and arithmetic before opening or allocating a mapping."""
    if type(slots) is not int or type(slot_bytes) is not int or not 2 <= slots <= MAX_SLOTS or not 1 <= slot_bytes <= MAX_FRAME:
        raise ConfigError("unsupported_format", "Invalid SHM ring dimensions.")
    size = HEADER.size + slots * (SLOT.size + slot_bytes)
    if size > MAX_BYTES:
        raise ConfigError("unsupported_format", "SHM ring exceeds the allocation limit.")
    return size


class Ring:
    """Single writer with independent readers and nonblocking per-slot locks."""

    def __init__(self, path, slots, slot_bytes, *, create=False):
        """Allocate backing pages up front; consumers verify the file and header."""
        self.path, self.slots, self.slot_bytes = Path(path), slots, slot_bytes
        self.size = ring_size(slots, slot_bytes)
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
                HEADER.pack_into(self.mapping, 0, MAGIC, slots, slot_bytes, 0)
            if HEADER.unpack_from(self.mapping)[:3] != (MAGIC, slots, slot_bytes):
                raise ConfigError("transport_error", "SHM header does not match the contract.")
        except BaseException:
            self.close()
            if create:
                self.path.unlink(missing_ok=True)
            raise

    def _offset(self, sequence):
        """Locate a slot within the validated fixed-size layout."""
        return HEADER.size + ((sequence - 1) % self.slots) * (SLOT.size + self.slot_bytes)

    def _lock_slot(self, offset, kind):
        """Lock one slot via this open file description, even inside one process."""
        request = FILE_LOCK.pack(kind, os.SEEK_SET, offset, SLOT.size + self.slot_bytes, 0)
        try:
            fcntl.fcntl(self.fd, fcntl.F_OFD_SETLK, request)
        except OSError as error:
            if kind != fcntl.F_UNLCK and error.errno in {errno.EACCES, errno.EAGAIN}:
                return False
            raise
        return True

    def write(self, frame):
        """Commit one sample without waiting for readers of any slot."""
        if not self.writable or self.mapping is None:
            raise ValueError("SHM writer is closed or read-only")
        data = frame.data
        size = len(data)
        if not 0 < size <= self.slot_bytes or frame.pts < 0 or frame.duration <= 0 or frame.dts < -1 or frame.flags & ~KNOWN_FLAGS:
            raise ValueError("Invalid SHM frame")
        sequence = self.cursor + 1
        offset = self._offset(sequence)
        if not self._lock_slot(offset, fcntl.F_WRLCK):
            self.dropped += 1
            return False
        try:
            start = offset + SLOT.size
            flags = frame.flags | (DISCONT if self.dropped else 0)
            if isinstance(data, PackedRows):
                data.copy_into(self.mapping, start)
            else:
                self.mapping[start:start + size] = data
            SLOT.pack_into(self.mapping, offset, sequence, frame.pts, frame.dts, frame.duration, flags, size)
            # Readers fetch the committed sequence with pread, independently of slot copies.
            if os.pwrite(self.fd, SEQUENCE.pack(sequence), SEQUENCE_OFFSET) != SEQUENCE.size:
                raise ConfigError("transport_error", "Incomplete SHM sequence commit.")
            self.cursor = sequence
            self.dropped = 0
            return True
        finally:
            self._lock_slot(offset, fcntl.F_UNLCK)

    def read(self, *, newest=False):
        """Copy the next retained sample or start at the newest committed slot."""
        if self.writable or self.mapping is None:
            raise ValueError("SHM reader is closed or writable")
        committed = os.pread(self.fd, SEQUENCE.size, SEQUENCE_OFFSET)
        if len(committed) != SEQUENCE.size:
            raise ConfigError("transport_error", "Incomplete SHM sequence read.")
        latest = SEQUENCE.unpack(committed)[0]
        if latest <= self.cursor:
            return None
        sequence = latest if newest else max(self.cursor + 1, latest - self.slots + 1)
        offset = self._offset(sequence)
        if not self._lock_slot(offset, fcntl.F_RDLCK):
            return None
        try:
            stored, pts, dts, duration, flags, length = SLOT.unpack_from(self.mapping, offset)
            if stored > sequence and (stored - sequence) % self.slots == 0:
                # The writer wrapped after our header read. Refresh on the next call.
                return None
            if stored != sequence or not 0 < length <= self.slot_bytes or pts < 0 or dts < -1 or duration <= 0 or flags & ~KNOWN_FLAGS:
                raise ConfigError("transport_error", "Corrupted SHM frame header.")
            start = offset + SLOT.size
            skipped = sequence - self.cursor - 1
            result = MediaFrame(self.mapping[start:start + length], pts, duration, dts, flags | (DISCONT if skipped or not self.cursor else 0), sequence, skipped)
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
