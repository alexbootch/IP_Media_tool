"""Bounded mono PCM alignment and drift correction for one active Mux input."""

from array import array
from collections import deque
from sys import byteorder

from converter.node_sdk import DISCONT


RATE = 48_000
NS = 1_000_000_000
SAMPLE_BYTES = 4
BLOCK = 480
SILENCE = bytes(BLOCK * SAMPLE_BYTES)
TARGET = 8 * BLOCK
CAPACITY = 25 * BLOCK
MEASURE_BLOCKS = 100
DEADBAND = BLOCK // 2
MAX_CORRECTION = 0.002


def sample_index(pts):
    """Convert nanosecond PCM timestamps to the nearest sample position."""
    return (pts * RATE + NS // 2) // NS


def audio_description(endpoint):
    """Declare the canonical mono format of a Mux-owned audio position."""
    return {"stream_id": endpoint, "endpoint_id": endpoint, "format": "F32LE", "sample_rate": RATE,
            "channels": 1, "layout": "interleaved", "channel_labels": None, "channel_mask": None,
            "caps": "audio/x-raw,format=F32LE,rate=48000,channels=1,layout=interleaved"}


def mono_track(contract):
    """Extract exactly one canonical mono track, without selecting or converting channels."""
    tracks = contract["audio"] if contract is not None else ()
    if len(tracks) == 1:
        track = tracks[0]
        if (track["format"], track["sample_rate"], track["channels"], track["layout"]) == ("F32LE", RATE, 1, "interleaved"):
            return track
    return None


class PcmSource:
    """Align one source to video with exact timestamp matching or an independent drift buffer."""

    def __init__(self, reader, endpoint, same_clock):
        """Bind an independently replaceable source reader and its timing policy."""
        self.reader = reader
        self.endpoint = endpoint
        self.same_clock = same_clock
        self.chunks = deque()
        self.expected = None
        self.pcm = bytearray()
        self.reset_drift()

    def reset_drift(self):
        """Re-prime after source loss or discontinuity without changing output timestamps."""
        self.pcm.clear()
        self.primed = False
        self.phase = 0.0
        self.correction = 0.0
        self.level_total = self.measurements = 0
        self.previous_error = None

    def drain(self):
        """Collect a bounded batch of mono blocks from the source ring."""
        for _ in range(self.reader.rings[self.endpoint].slots):
            frame = self.reader.read(self.endpoint)
            if frame is None:
                break
            start = sample_index(frame.pts)
            size = len(frame.data) // SAMPLE_BYTES
            if self.same_clock:
                # Timestamp rounding must not create duplicate or missing PCM samples.
                if self.expected is not None and not frame.flags & DISCONT and abs(start - self.expected) <= 1:
                    start = self.expected
                if frame.flags & DISCONT and self.expected is not None:
                    self.chunks.clear()
                if size > CAPACITY:
                    start += size - CAPACITY
                self.chunks.append((start, frame.data[-CAPACITY * SAMPLE_BYTES:]))
                while self.chunks and self.chunks[0][0] < start - CAPACITY:
                    self.chunks.popleft()
            else:
                if (self.expected is not None and abs(start - self.expected) > BLOCK) or frame.flags & DISCONT:
                    self.reset_drift()
                if len(self.pcm) + len(frame.data) > CAPACITY * SAMPLE_BYTES:
                    self.reset_drift()
                self.pcm.extend(frame.data[-CAPACITY * SAMPLE_BYTES:])
            self.expected = start + min(size, CAPACITY) if self.same_clock else start + size

    def aligned(self, start):
        """Copy only samples covering this video interval and leave gaps silent."""
        end = start + BLOCK
        result = bytearray(SILENCE)
        while self.chunks:
            position, data = self.chunks[0]
            limit = position + len(data) // SAMPLE_BYTES
            if position >= end:
                break
            first, last = max(start, position), min(end, limit)
            if first < last:
                result[(first - start) * SAMPLE_BYTES:(last - start) * SAMPLE_BYTES] = data[
                    (first - position) * SAMPLE_BYTES:(last - position) * SAMPLE_BYTES]
            if limit > end:
                break
            self.chunks.popleft()
        return result

    def awaiting_tail(self, end):
        """Allow a recently active, clock-aligned input a brief window to finish this interval."""
        return self.same_clock and self.expected is not None and 0 < end - self.expected <= 5 * BLOCK

    def track_drift(self, available):
        """Adjust rate only after successive windows show a sustained buffer-level error."""
        self.level_total += available
        self.measurements += 1
        if self.measurements < MEASURE_BLOCKS:
            return
        error = self.level_total / self.measurements - TARGET
        self.level_total = self.measurements = 0
        if self.previous_error is not None:
            if abs(error) <= DEADBAND and abs(self.previous_error) <= DEADBAND:
                self.correction *= 0.75
                if abs(self.correction) < 0.00001:
                    self.correction = 0.0
            elif abs(error) > DEADBAND and abs(self.previous_error) > DEADBAND and error * self.previous_error > 0:
                target = max(-MAX_CORRECTION, min(MAX_CORRECTION, error / RATE / 4))
                self.correction += (target - self.correction) * 0.25
        self.previous_error = error

    def independent(self):
        """Use direct samples at nominal rate and interpolate only while correcting drift."""
        available = len(self.pcm) // SAMPLE_BYTES
        if not self.primed:
            if available < TARGET:
                return SILENCE
            excess = (available - TARGET) * SAMPLE_BYTES
            del self.pcm[:excess]
            available = TARGET
            self.primed = True
        self.track_drift(available)
        if not self.correction:
            self.phase = 0.0
            if available < BLOCK:
                self.reset_drift()
                return SILENCE
            size = BLOCK * SAMPLE_BYTES
            result = self.pcm[:size]
            del self.pcm[:size]
            return result
        step = 1 + self.correction
        end = self.phase + BLOCK * step
        needed = int(self.phase + (BLOCK - 1) * step) + 2
        consumed = int(end)
        if available < max(needed, consumed):
            self.reset_drift()
            return SILENCE
        source = array("f")
        source.frombytes(self.pcm[:needed * SAMPLE_BYTES])
        if byteorder != "little":
            source.byteswap()
        result = array("f")
        for index in range(BLOCK):
            position = self.phase + index * step
            left = int(position)
            fraction = position - left
            result.append(source[left] * (1 - fraction) + source[left + 1] * fraction)
        if byteorder != "little":
            result.byteswap()
        self.phase = end - consumed
        del self.pcm[:consumed * SAMPLE_BYTES]
        return result.tobytes()

    def render(self, start):
        """Return one mono block on the video sample grid."""
        return self.aligned(start) if self.same_clock else self.independent()

    def close(self):
        """Release just this channel's reader."""
        self.reader.close()
