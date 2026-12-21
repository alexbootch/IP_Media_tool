"""Select ordered SHM channels and align their samples for one WebRTC audio track."""

from array import array
from itertools import islice
from sys import byteorder

from converter.node_sdk import DISCONT, MediaFrame, WorkerDiagnostic


PCM_TYPES = {"S16LE": "h", "S32LE": "i", "F32LE": "f"}
NS = 1_000_000_000
MAX_CHANNELS = 256


class AudioPairs:
    """Keep a fixed Opus input layout while changing the SHM endpoints it reads."""

    def __init__(self, tracks):
        """Build sequential pairs in contract order, including channels of legacy packed tracks."""
        self.rate = tracks[0]["sample_rate"]
        slots = list(islice(((track, slot) for track in tracks for slot in range(track["channels"])), MAX_CHANNELS))
        self.channels = min(2, len(slots))
        self.last_channel = len(slots)
        self.options = {}
        for start in range(0, len(slots), 2):
            pair = slots[start:start + 2]
            if all(track["sample_rate"] == self.rate and track["format"] in PCM_TYPES
                   and track["layout"] == "interleaved" for track, _ in pair):
                self.options[start // 2 + 1] = pair
        if not self.options:
            raise WorkerDiagnostic("unsupported_format", "WebRTC requires compatible interleaved PCM audio channels.")
        self.pair = None
        self.pending = {}
        self.cursor = None

    def select(self, pair):
        """Switch the selected readers at the existing output position on the A/V timeline."""
        if pair == self.pair:
            return
        self.pair = pair
        self.slots = self.options[pair]
        self.endpoints = {track["endpoint_id"]: track for track, _ in self.slots}
        self.fresh = set(self.endpoints)
        self.pending.clear()

    def reset(self):
        """Rebase only after the shared A/V timeline itself has been reset."""
        self.cursor = None
        self.fresh = set(self.endpoints)
        self.pending.clear()

    def read(self, reader, *, newest=False):
        """Collect the next overlapping samples and leave unconsumed tails for the next call."""
        if newest:
            self.pending.clear()
        for _ in range(32):
            for endpoint, track in self.endpoints.items():
                if endpoint in self.pending:
                    continue
                fresh = endpoint in self.fresh
                frame = reader.read(endpoint, newest=newest or fresh)
                if frame is None:
                    return None
                self.fresh.discard(endpoint)
                samples = array(PCM_TYPES[track["format"]])
                samples.frombytes(frame.data)
                if byteorder != "little":
                    samples.byteswap()
                start = (frame.pts * self.rate + NS // 2) // NS
                self.pending[endpoint] = (start, start + len(samples) // track["channels"], samples, frame, fresh)
            newest = False
            start = max(value[0] for value in self.pending.values())
            if self.cursor is not None:
                start = max(start, self.cursor)
            end = min(value[1] for value in self.pending.values())
            if start < end:
                return self.pack(start, end)
            for endpoint, value in tuple(self.pending.items()):
                if value[1] <= start:
                    del self.pending[endpoint]
        return None

    def pack(self, start, end):
        """Interleave L/R as float PCM in sample order and retain one common PTS."""
        output = array("f", [0.0]) * ((end - start) * self.channels)
        flags = DISCONT if self.cursor is not None and start != self.cursor else 0
        skipped = 0
        for channel, (track, slot) in enumerate(self.slots):
            position, _, samples, frame, fresh = self.pending[track["endpoint_id"]]
            stride = track["channels"]
            samples = samples[(start - position) * stride + slot:(end - position) * stride:stride]
            if track["format"] != "F32LE":
                scale = 32768 if track["format"] == "S16LE" else 2147483648
                samples = array("f", (sample / scale for sample in samples))
            output[channel::self.channels] = samples
            if not fresh and start == position:
                flags |= frame.flags & DISCONT
                skipped = max(skipped, frame.skipped)
        for endpoint, value in tuple(self.pending.items()):
            if value[1] == end:
                del self.pending[endpoint]
        if byteorder != "little":
            output.byteswap()
        self.cursor = end
        pts = (start * NS + self.rate // 2) // self.rate
        duration = (end * NS + self.rate // 2) // self.rate - pts
        return MediaFrame(output.tobytes(), pts, duration, flags=flags, skipped=skipped)
