"""Read the first PCM pair of each tile and keep one continuous stereo Opus track."""

import asyncio
from array import array
from collections import deque
from itertools import islice
from math import isfinite, log10
from sys import byteorder

from converter.node_sdk.gst_pipeline import link_chain, make, set_enum
from converter.node_sdk.shm import GAP


RATE = 48_000
NS = 1_000_000_000
BLOCK_NS = 20_000_000
BLOCK_SAMPLES = RATE * BLOCK_NS // NS
SILENCE = bytes(BLOCK_SAMPLES * 2 * 4)
PCM = {"F32LE": ("f", 1), "S16LE": ("h", 32768), "S32LE": ("i", 2147483648)}


def build_audio(Gst, pipeline):
    """Create one fixed stereo encoder and a tee shared by all viewers."""
    layout = "rate=48000,channels=2,layout=interleaved,channel-mask=(bitmask)0x3"
    caps = Gst.Caps.from_string(f"audio/x-raw,format=F32LE,{layout}")
    app = make(Gst, "appsrc", caps=caps, is_live=True, format=Gst.Format.TIME, block=False,
               max_buffers=2, max_bytes=0, max_time=0)
    set_enum(app, "leaky-type", "downstream")
    encoder = make(Gst, "opusenc", bitrate=96000, complexity=3)
    set_enum(encoder, "audio-type", "restricted-lowdelay")
    set_enum(encoder, "frame-size", "10")
    tee = make(Gst, "tee", allow_not_linked=True)
    s16 = Gst.Caps.from_string(f"audio/x-raw,format=S16LE,{layout}")
    link_chain(pipeline, app, make(Gst, "audioconvert"), make(Gst, "capsfilter", caps=s16), encoder, tee)
    return app, tee


class TileAudio:
    """Keep independent bounded PCM histories and peak meters for Audio 1 and 2."""

    def __init__(self, tracks):
        """Use the first two contract channels with their original ordering and endpoints."""
        first_pair = islice(((track, slot) for track in tracks for slot in range(track["channels"])), 2)
        self.endpoints = {}
        for lane, (track, slot) in enumerate(first_pair):
            if track["sample_rate"] == RATE and track["format"] in PCM and track["layout"] == "interleaved":
                record = self.endpoints.setdefault(track["endpoint_id"], (track, []))
                record[1].append((lane, slot))
        self.history = (deque(maxlen=48), deque(maxlen=48))
        self.peaks = [0.0, 0.0]
        self.levels = [0, 0]

    async def consume(self, reader, ready):
        """Read both channels on SHM notification, with bounded work per event-loop turn."""
        fresh = set(self.endpoints)
        while True:
            ready.clear()
            backlog = False
            for endpoint, (track, slots) in self.endpoints.items():
                for _ in range(8):
                    frame = reader.read(endpoint, newest=endpoint in fresh)
                    if frame is None:
                        break
                    fresh.discard(endpoint)
                    if not frame.flags & GAP:
                        self.ingest(track, slots, frame)
                else:
                    backlog = True
            if backlog:
                await asyncio.sleep(0)
            else:
                await ready.wait()

    def ingest(self, track, slots, frame):
        """Store mono sample blocks by source PTS and accumulate each channel's peak."""
        code, scale = PCM[track["format"]]
        samples = array(code)
        samples.frombytes(frame.data)
        if byteorder != "little":
            samples.byteswap()
        start = (frame.pts * RATE + NS // 2) // NS
        for lane, index in slots:
            values = samples[index::track["channels"]]
            if not values:
                continue
            peak = max(max(values), -min(values)) / scale
            if isfinite(peak):
                self.peaks[lane] = max(self.peaks[lane], peak)
            if scale != 1:
                values = array("f", (sample / scale for sample in values))
            history = self.history[lane]
            if history and start < history[-1][0]:
                history.clear()
            history.append((start, values))

    def take_levels(self, active):
        """Return two quantized -60 to 0 dBFS meters with a short decay."""
        for lane, peak in enumerate(self.peaks):
            if active:
                level = round((60 + 20 * log10(min(1, max(0.001, peak)))) * 0.4)
                self.levels[lane] = max(level, self.levels[lane] - 3)
            else:
                self.levels[lane] = 0
            self.peaks[lane] = 0.0
        return tuple(self.levels)

    def render(self, source_pts):
        """Fill one interleaved stereo block, leaving uncovered channel samples silent."""
        start = (source_pts * RATE + NS // 2) // NS
        end = start + BLOCK_SAMPLES
        stereo = array("f", [0.0]) * (BLOCK_SAMPLES * 2)
        for lane, history in enumerate(self.history):
            for position, samples in history:
                first, last = max(start, position), min(end, position + len(samples))
                if first < last:
                    stereo[2 * (first - start) + lane:2 * (last - start) + lane:2] = samples[first - position:last - position]
        if byteorder != "little":
            stereo.byteswap()
        return stereo.tobytes()
