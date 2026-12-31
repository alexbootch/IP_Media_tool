"""Publish independent mono PCM rings from the Windows DVS capture session."""

import asyncio

from converter.node_sdk import DISCONT, MediaFrame, NodeWorker, WorkerDiagnostic
from converter.node_sdk.windows_dvs import MAX_BLOCK, NS, RATE, SAMPLE_BYTES, channels_for, close_dvs, connect_dvs, read_pcm


def mono_track():
    """Describe one canonical PCM stream with the DVS capture sample rate."""
    return {"stream_id": "audio", "endpoint_id": "audio", "format": "F32LE", "sample_rate": RATE,
            "channels": 1, "layout": "interleaved", "channel_labels": None, "channel_mask": None,
            "caps": "audio/x-raw,format=F32LE,rate=48000,channels=1,layout=interleaved"}


class Worker(NodeWorker):
    """Own the graph endpoints and capture rings for one DVS input instance."""

    async def start(self):
        """Reserve the configured physical channels and start reading the broker."""
        self.channels = channels_for(self.context.config["settings"])
        self.generations, self.next_pts, self.pts_offsets = {}, {}, {}
        self.zero_since, self.silent = {}, set()
        self.writer = self.task = None
        self.metrics = {"audio_buffers": 0, "shm_drops": 0}
        self.reader, self.writer, self.mode = await connect_dvs(self.context, "capture")
        self.metrics["dvs_mode"] = self.mode
        await self.context.set_state("waiting_signal")
        self.task = asyncio.create_task(self.capture())

    async def capture(self):
        """Publish each port after its first PCM block and maintain per-channel timing."""
        while True:
            channel, pts, data, flags = await asyncio.wait_for(read_pcm(self.reader, self.channels), 3)
            if channel not in self.generations:
                port_id = f"audio-{self.channels.index(channel) + 1:02d}"
                self.generations[channel] = self.context.create_shm_generation(
                    port_id, audio=(mono_track(),), buffers={"audio": (12, MAX_BLOCK)})
            generation = self.generations[channel]
            duration = (len(data) // SAMPLE_BYTES) * NS // RATE
            expected = self.next_pts.get(channel)
            pts += self.pts_offsets.get(channel, 0)
            if expected is None or abs(pts - expected) > 1:
                flags |= DISCONT
            if expected is not None and pts < expected:
                if expected - pts > 1:
                    self.pts_offsets[channel] = self.pts_offsets.get(channel, 0) + expected - pts
                pts = expected
            if generation.write("audio", MediaFrame(data, pts, duration, flags=flags)):
                self.next_pts[channel] = pts + duration
                self.metrics["audio_buffers"] += 1
                self.report_pcm(channel, pts, data)
                if not generation.published:
                    await generation.publish()
                if len(self.context.live_generations) == len(self.channels):
                    if self.context.status_snapshot()["state"] != "running":
                        await self.context.set_state("running")
            else:
                self.metrics["shm_drops"] += 1

    def report_pcm(self, channel, pts, data):
        """Log sustained digital silence after signal and confirm when PCM returns."""
        if data.strip(b"\x00"):
            self.zero_since[channel] = None
            if channel in self.silent:
                self.silent.remove(channel)
                self.context.journal_event("dvs-input.pcm_resumed", "Звук DVS відновився",
                                           f"Канал {channel} знову передає ненульовий PCM.")
            return
        if channel not in self.zero_since or channel in self.silent:
            return
        start = self.zero_since[channel]
        if start is None:
            self.zero_since[channel] = pts
        elif pts - start >= 3 * NS:
            self.silent.add(channel)
            self.context.journal_event("dvs-input.digital_silence", "Нульовий PCM від DVS",
                                       f"Канал {channel} понад 3 с передає в SHM лише нульові семпли.")

    async def get_status(self):
        """Surface a failed audio session and otherwise expose capture counters."""
        if self.task is not None and self.task.done():
            try:
                self.task.result()
            except (OSError, EOFError, TimeoutError) as error:
                raise WorkerDiagnostic("pipeline_error", "DVS припинив надсилати PCM.") from error
        status = self.context.status_snapshot()
        status["metrics"].update(self.metrics)
        return status

    async def stop(self):
        """Close the hardware lease and release each node-owned SHM generation."""
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        await close_dvs(self.writer)
        for generation in self.generations.values():
            await generation.close()
