"""Align the selected PCM channels of one SHM contract on its sample grid."""

from collections import deque

from converter.node_sdk import WorkerDiagnostic
from converter.node_sdk.shm import GAP


RATE = 48_000
NS = 1_000_000_000
CHANNELS = ("L", "R")
BLOCK = RATE // 10


class PcmInput:
    """Read only the selected audio rings and align independent packet boundaries."""

    def __init__(self, context, contract, pair):
        """Resolve one adjacent stereo pair from the input contract's track order."""
        available = [(track, channel) for track in contract["audio"] for channel in range(track["channels"])]
        first = 2 * (pair - 1)
        selected = available[first:first + len(CHANNELS)]
        if len(selected) != len(CHANNELS):
            raise WorkerDiagnostic("unsupported_format",
                                   f"Потрібна пара {first + 1}–{first + 2} в одному контракті. "
                                   f"Джерело передає каналів: {len(available)}.")
        self.endpoints = {}
        for lane, (track, channel) in enumerate(selected):
            if (track["format"], track["sample_rate"], track["layout"]) != ("F32LE", RATE, "interleaved"):
                raise WorkerDiagnostic("unsupported_format", "Вимірювач очікує PCM F32LE, 48 кГц.")
            endpoint = track["endpoint_id"]
            _, positions = self.endpoints.setdefault(endpoint, (track["channels"], []))
            positions.append((lane, channel))
        self.reader = context.open_shm(contract, endpoints=set(self.endpoints))
        self.lanes = [deque(maxlen=16) for _ in selected]
        self.fresh = set(self.endpoints)
        self.cursor = 0

    def drain(self):
        """Stage a bounded number of recent blocks per endpoint."""
        more = False
        for endpoint, (stride, positions) in self.endpoints.items():
            for _ in range(8):
                frame = self.reader.read(endpoint, newest=endpoint in self.fresh)
                if frame is None:
                    break
                self.fresh.discard(endpoint)
                if frame.flags & GAP:
                    continue
                samples = memoryview(frame.data).cast("f")
                start = (frame.pts * RATE + NS // 2) // NS
                for lane, channel in positions:
                    self.lanes[lane].append((start, samples[channel::stride]))
            else:
                more = True
        return more

    def block(self, maximum):
        """Pack only the overlap shared by all lanes, without inventing samples for gaps."""
        while all(self.lanes):
            start = max(self.cursor, *(lane[0][0] for lane in self.lanes))
            end = min(start + maximum, *(lane[0][0] + len(lane[0][1]) for lane in self.lanes))
            if end <= start:
                for lane in self.lanes:
                    origin, samples = lane[0]
                    if origin + len(samples) <= start:
                        lane.popleft()
                continue
            packed = bytearray((end - start) * len(self.lanes) * 4)
            target = memoryview(packed).cast("f")
            for index, lane in enumerate(self.lanes):
                origin, samples = lane[0]
                target[index::len(self.lanes)] = samples[start - origin:end - origin]
                if end == origin + len(samples):
                    lane.popleft()
            self.cursor = end
            return packed, end - start
        return None

    def close(self):
        """Release the node's cursor on each selected ring."""
        self.reader.close()
