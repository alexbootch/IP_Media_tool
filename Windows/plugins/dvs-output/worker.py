"""Play independent mono graph inputs through the Windows DVS session."""

import asyncio

from converter.node_sdk import GenerationRetired, NodeWorker, WorkerDiagnostic
from converter.node_sdk.shm_wakeup import ShmWakeup
from converter.node_sdk.windows_dvs import MAX_BLOCK, channels_for, close_dvs, connect_dvs, write_pcm


class Worker(NodeWorker):
    """Feed only the output channels owned by this instance."""

    async def start(self):
        """Reserve the hardware channels and wait for the configured mono inputs."""
        self.channels = channels_for(self.context.config["settings"])
        self.inputs = {f"audio-{index:02d}": channel for index, channel in enumerate(self.channels, 1)}
        self.sources = {}
        self.priming = set()
        self.wakeup = self.writer = self.task = self.disconnect = None
        self.ready = asyncio.Event()
        self.metrics = {"audio_buffers": 0, "shm_skipped": 0}
        reader, self.writer, self.mode = await connect_dvs(self.context, "playback")
        self.metrics["dvs_mode"] = self.mode
        self.disconnect = asyncio.create_task(reader.read(1))
        self.task = asyncio.create_task(self.play_audio())
        await self.context.set_state("waiting_source")

    async def on_contract(self, local_port_id, contract):
        """Replace only this port's read cursor and wake the PCM sender."""
        channel = self.inputs.get(local_port_id)
        if channel is None:
            return
        if self.wakeup is not None:
            self.wakeup.close()
            self.wakeup = None
        previous = self.sources.pop(channel, None)
        self.priming.discard(channel)
        if previous is not None:
            previous[0].close()
        if contract is not None:
            tracks = contract["audio"]
            track = tracks[0] if len(tracks) == 1 and contract["video"] is None else None
            if track and (track["format"], track["sample_rate"], track["channels"], track["layout"]) == (
                    "F32LE", 48_000, 1, "interleaved"):
                endpoint = track["endpoint_id"]
                try:
                    self.sources[channel] = self.context.open_shm(contract, endpoints={endpoint}), endpoint
                    self.priming.add(channel)
                except GenerationRetired:
                    pass
            else:
                self.context.journal_event("dvs-output.unsupported_audio", "Потрібен моноканал", "DVS приймає PCM F32LE, 48 кГц, один канал на порт.")
        if self.sources:
            self.wakeup = ShmWakeup([reader.rings[endpoint] for reader, endpoint in self.sources.values()], self.ready.set)
        else:
            await self.context.set_state("waiting_source")
        self.ready.set()

    async def play_audio(self):
        """Drain ready mono rings into the broker without tying them to each other."""
        while True:
            await self.ready.wait()
            self.ready.clear()
            sent = False
            for channel, (reader, endpoint) in self.sources.items():
                for _ in range(8):
                    frame = reader.read(endpoint, newest=channel in self.priming)
                    if frame is None:
                        break
                    self.priming.discard(channel)
                    self.metrics["shm_skipped"] += frame.skipped
                    payload = bytes(frame.data)
                    for offset in range(0, len(payload), MAX_BLOCK):
                        write_pcm(self.writer, channel, frame.pts, payload[offset:offset + MAX_BLOCK])
                    self.metrics["audio_buffers"] += 1
                    sent = True
                else:
                    self.ready.set()
            if sent:
                await asyncio.wait_for(self.writer.drain(), 2)
                if self.sources and self.context.status_snapshot()["state"] != "running":
                    await self.context.set_state("running")

    async def get_status(self):
        """Expose PCM handoff counters and fail if the broker disconnected."""
        if self.disconnect is not None and self.disconnect.done():
            await asyncio.gather(self.disconnect, return_exceptions=True)
            raise WorkerDiagnostic("pipeline_error", "Сесію DVS закрито.")
        if self.task is not None and self.task.done():
            try:
                self.task.result()
            except (OSError, EOFError, TimeoutError) as error:
                raise WorkerDiagnostic("pipeline_error", "Не вдалося передати PCM у сесію DVS.") from error
        status = self.context.status_snapshot()
        status["metrics"].update(self.metrics)
        return status

    async def stop(self):
        """Release independent SHM readers before returning the hardware lease."""
        tasks = [task for task in (self.task, self.disconnect) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.wakeup is not None:
            self.wakeup.close()
        for reader, _ in self.sources.values():
            reader.close()
        await close_dvs(self.writer)
