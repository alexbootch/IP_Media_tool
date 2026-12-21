"""Build a fixed A/V layout from borrowed video and independently routed mono inputs."""

import asyncio

from converter.node_sdk import ConfigError, GenerationRetired, MediaFrame, NodeWorker
from converter.node_sdk.shm_wakeup import ShmWakeup

from .audio import BLOCK, NS, RATE, SAMPLE_BYTES, SILENCE, PcmSource, audio_description, mono_track, sample_index


VIDEO_TIMEOUT = 2.0
AUDIO_ARRIVAL_GRACE = 0.004
MAX_BLOCKS = 16
OUTPUT_SLOTS = 32


class Worker(NodeWorker):
    """Keep the original video ring and process only the audio positions that need it."""

    async def start(self):
        """Prepare fixed slots and start the video-clock task without opening media."""
        self.audio_ports = {port["id"]: port for port in self.context.ports
                            if port["direction"] == "input" and port["id"].startswith("audio-")}
        self.active = set(self.context.live_inputs)
        self.contracts = {}
        self.sources = {}
        self.output = self.video_reader = self.wakeup = None
        self.video_endpoint = None
        self.clock_window = None
        self.next_sample = None
        self.ready = asyncio.Event()
        self.playout = asyncio.create_task(self.play_audio())
        await self.context.set_state("waiting_source")

    async def on_contract(self, local_port_id, contract):
        """Update one active reader or rebuild the published layout for a changed passive reference."""
        if local_port_id != "video" and local_port_id not in self.audio_ports:
            return
        if contract is None:
            self.contracts.pop(local_port_id, None)
        else:
            self.contracts[local_port_id] = contract
        video = self.contracts.get("video")
        if local_port_id == "video":
            await self.close_output()
            self.close_video_clock()
            for endpoint in self.active:
                self.replace_source(endpoint, video)
        elif local_port_id in self.active:
            self.replace_source(local_port_id, video)
            return
        if video is None:
            await self.context.set_state("waiting_source")
            return
        if video["video"] is None:
            await self.wait_for_video("На вході «Відео» очікується відеосигнал.")
            return
        await self.publish_output(video)

    def replace_source(self, endpoint, video):
        """Discard the old input immediately and prime only the replacement for this slot."""
        previous = self.sources.pop(endpoint, None)
        if previous is not None:
            previous.close()
        contract = self.contracts.get(endpoint)
        track = mono_track(contract)
        if track is None:
            if contract is not None:
                self.report_silence(endpoint, "очікується один моноканал F32LE, 48 кГц")
            return
        if video is None or video["video"] is None:
            return
        source_id = track["endpoint_id"]
        try:
            reader = self.context.open_shm(contract, endpoints={source_id})
        except GenerationRetired:
            return
        self.sources[endpoint] = PcmSource(reader, source_id, contract["timing"] == video["timing"])

    def report_silence(self, endpoint, reason):
        """Identify a configured input that is producing silence instead of usable audio."""
        name = self.audio_ports[endpoint]["name"]
        self.context.journal_event("audio-mux.input_silence", "Канал видає тишу", f"{name}: {reason}.")

    async def publish_output(self, video):
        """Build one ordered generation, allocating audio rings only for active or empty positions."""
        selections = {"video": ("video", video, video["video"]["endpoint_id"])}
        owned = []
        for endpoint in self.audio_ports:
            if endpoint not in self.active:
                contract = self.contracts.get(endpoint)
                track = mono_track(contract)
                if track is not None and contract["timing"] == video["timing"]:
                    selections[endpoint] = (endpoint, contract, track["endpoint_id"])
                    continue
                if contract is not None:
                    reason = "для іншого часового домену увімкніть активний канал" if track else "очікується моноканал F32LE, 48 кГц"
                    self.report_silence(endpoint, reason)
            owned.append(audio_description(endpoint))

        buffers = {item["endpoint_id"]: (OUTPUT_SLOTS, BLOCK * SAMPLE_BYTES) for item in owned}
        generation = None
        try:
            if buffers:
                self.open_video_clock(video)
                generation = self.context.create_shm_reference_generation(
                    "out", selections, owned_audio=owned, buffers=buffers, audio_order=tuple(self.audio_ports))
            else:
                self.close_video_clock()
                generation = self.context.create_shm_reference_generation("out", selections)
            await generation.publish()
        except GenerationRetired:
            if generation is not None:
                await generation.close()
            await self.close_output()
            await self.context.set_state("waiting_source")
            return
        except ConfigError as error:
            if generation is not None:
                await generation.close()
            if error.code != "unsupported_format":
                raise
            await self.wait_for_video("Вибрані SHM-кільця перевищують підтримувані межі контракту.")
            return
        self.output = generation
        await self.context.set_state("running")
        self.ready.set()

    def open_video_clock(self, contract):
        """Watch only video commits and read frame headers without borrowing or copying pixels."""
        if self.video_reader is not None:
            return
        endpoint = contract["video"]["endpoint_id"]
        reader = self.context.open_shm(contract, endpoints={endpoint})
        try:
            self.wakeup = ShmWakeup(reader.rings.values(), self.ready.set)
        except BaseException:
            reader.close()
            raise
        self.video_reader, self.video_endpoint = reader, endpoint

    def close_video_clock(self):
        """Release the commit watch and reader for the previous video clock."""
        if self.video_reader is not None:
            self.wakeup.close()
            self.video_reader.close()
            self.wakeup = self.video_reader = None
        self.next_sample = None
        self.clock_window = None

    async def play_audio(self):
        """Use video commits and audio deadlines without running past the last video frame."""
        loop = asyncio.get_running_loop()
        while True:
            delay = VIDEO_TIMEOUT if self.video_reader is not None else None
            self.ready.clear()
            if self.video_reader is not None and self.output is not None:
                delay = await self.advance_audio(loop)
            try:
                await asyncio.wait_for(self.ready.wait(), delay)
            except TimeoutError:
                pass

    async def advance_audio(self, loop):
        """Update the clock window, then render PCM through the next available deadline."""
        reader = self.video_reader
        frame = reader.read_timing(self.video_endpoint)
        now = loop.time()
        if frame is not None:
            first = sample_index(frame.pts)
            end = sample_index(frame.pts + frame.duration)
            if self.clock_window is None or first > self.clock_window[0]:
                self.clock_window = (first, end, now)
        if self.clock_window is None:
            return VIDEO_TIMEOUT
        first, end, observed = self.clock_window
        if self.next_sample is None or first - self.next_sample > MAX_BLOCKS * BLOCK:
            self.next_sample = first
        horizon = min(end, first + int((now - observed) * RATE) + BLOCK)
        if self.next_sample + BLOCK <= horizon:
            self.drain_sources()
            if any(source.awaiting_tail(horizon) for source in self.sources.values()):
                await asyncio.sleep(AUDIO_ARRIVAL_GRACE)
                if self.video_reader is not reader or self.output is None:
                    return VIDEO_TIMEOUT
                self.drain_sources()
            self.write_audio(horizon)
        if self.next_sample + BLOCK > end:
            return VIDEO_TIMEOUT
        due = observed + (self.next_sample - first) / RATE
        return max(0.0001, due - loop.time())

    def drain_sources(self):
        """Poll each active audio cursor at the video deadline and isolate late or broken inputs."""
        for endpoint, source in tuple(self.sources.items()):
            try:
                source.drain()
            except (ConfigError, OSError):
                source.close()
                self.sources.pop(endpoint)
                self.report_silence(endpoint, "втратив доступ до вхідного SHM")

    def write_audio(self, horizon):
        """Emit bounded PCM blocks through the requested position on the video sample grid."""
        if horizon - self.next_sample > MAX_BLOCKS * BLOCK:
            self.next_sample = horizon - MAX_BLOCKS * BLOCK
        while self.next_sample + BLOCK <= horizon:
            pts = self.next_sample * NS // RATE
            next_sample = self.next_sample + BLOCK
            duration = next_sample * NS // RATE - pts
            for endpoint in self.output.rings:
                source = self.sources.get(endpoint)
                payload = source.render(self.next_sample) if source is not None else SILENCE
                self.output.write(endpoint, MediaFrame(bytes(payload), pts, duration))
            self.next_sample = next_sample

    async def wait_for_video(self, message):
        """Withdraw the output and explain which video or transport condition blocks it."""
        await self.close_output()
        self.close_video_clock()
        status = self.context.status_snapshot()
        status.update(state="waiting_signal")
        await self.context.publish_status(status, transition_message=message)

    async def close_output(self):
        """Withdraw this generation before closing any rings owned by Mux."""
        if self.output is not None:
            output, self.output = self.output, None
            await output.close()

    async def get_status(self):
        """Forward clock-task failures through the SDK heartbeat."""
        if self.playout.done():
            self.playout.result()
        return await super().get_status()

    async def stop(self):
        """Stop audio writes and dispose of only the local sources and output."""
        if not hasattr(self, "playout"):
            return
        self.playout.cancel()
        await asyncio.gather(self.playout, return_exceptions=True)
        self.close_video_clock()
        for source in self.sources.values():
            source.close()
        self.sources.clear()
        await self.close_output()
        self.contracts.clear()
