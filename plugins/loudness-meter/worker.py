"""Measure one selected PCM group and serve its shared live monitoring snapshot."""

import asyncio
from collections import deque
from contextlib import suppress
import os
import secrets
from uuid import uuid4

from converter.node_sdk import ConfigError, GenerationRetired, NodeWorker
from converter.node_sdk.shm_wakeup import ShmWakeup
from converter.runtime.protocol import peer_credentials, read_frame, write_frame

from .analyzer import analyzer_factory, peak_db
from .pcm import BLOCK, CHANNELS, PcmInput, RATE


PROFILES = {
    "ebu-r128": (-23, -1, "LUFS"),
    "atsc-a85": (-24, -2, "LKFS"),
    "aes-streaming": (-18, -1, "LUFS"),
}
SCENES = {"general": (60, 3), "talk": (30, 2), "concert": (120, 6), "sports": (60, 4)}


class Worker(NodeWorker):
    """Own one stable measurement session for every browser view of this instance."""

    async def start(self):
        """Validate analyzer availability and open the manifest-declared detail endpoint."""
        self.server = self.path = self.source = self.task = self.analyzer = None
        self.handlers = set()
        self.factory = analyzer_factory()
        settings = self.context.config["settings"]
        self.labels = CHANNELS
        self.pair = settings.get("audio_pair", (settings.get("first_channel", 1) + 1) // 2)
        self.profile = settings.get("profile", "ebu-r128")
        self.scene = settings.get("scene", "general")
        self.target, self.limit, self.unit = PROFILES.get(self.profile, (
            settings.get("target_lufs", -23), settings.get("true_peak_limit", -1), "LUFS"))
        self.horizon, self.warning = SCENES[self.scene]
        self.serial = 0
        self.clear_readings()
        self.path = self.context.socket_path("detail")
        if os.name == "nt":
            from converter.runtime.windows_ipc import publish_worker_endpoint

            self.key = secrets.token_hex(32)
            self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0, backlog=16)
            publish_worker_endpoint(self.path, self.server, self.key)
        else:
            self.server = await asyncio.start_unix_server(self.handle, self.path, backlog=16)
            self.path.chmod(0o600)
        await self.context.set_state("waiting_source")

    def clear_readings(self):
        """Clear programme measurements and the bounded display history together."""
        self.measurement = uuid4().hex
        self.history = deque(maxlen=(self.horizon + 2) * (RATE // BLOCK))
        self.latest = {}
        self.samples = 0
        self.peaks = [0.0] * len(self.labels)

    async def on_contract(self, local_port_id, contract):
        """Reopen PCM and reset measurements when the upstream generation changes."""
        await self.release_input()
        self.clear_readings()
        if contract is None:
            await self.context.set_state("waiting_source")
            return
        try:
            self.source = PcmInput(self.context, contract, self.pair)
        except GenerationRetired:
            await self.context.set_state("waiting_signal")
            return
        except ConfigError as error:
            self.context.journal_event("loudness-meter.input_format", "Канали недоступні", str(error))
            await self.context.set_state("waiting_signal")
            return
        self.analyzer = self.factory(len(self.labels))
        await self.context.set_state("waiting_signal")
        self.task = asyncio.create_task(self.measure())

    async def measure(self):
        """Follow SHM commits and feed the analyzer without periodic busy polling."""
        ready = asyncio.Event()
        source = self.source
        wakeup = ShmWakeup(source.reader.rings.values(), ready.set)
        loop = asyncio.get_running_loop()
        last = loop.time()
        try:
            while True:
                ready.clear()
                more = source.drain()
                previous = self.serial
                for _ in range(12):
                    block = source.block(BLOCK - self.samples % BLOCK)
                    if block is None:
                        break
                    self.feed(*block)
                    if self.samples % BLOCK == 0:
                        self.read_measurement()
                    last = loop.time()
                else:
                    more = True
                self.read_measurement()
                if self.serial != previous and self.context.status_snapshot()["state"] != "running":
                    await self.context.set_state("running")
                if loop.time() - last >= 2 and self.context.status_snapshot()["state"] == "running":
                    await self.context.set_state("waiting_signal")
                if more:
                    await asyncio.sleep(0)
                else:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(ready.wait(), 1)
        finally:
            wakeup.close()

    def feed(self, pcm, frames):
        """Accumulate live channel peaks and submit exactly the measured PCM frames."""
        samples = memoryview(pcm).cast("f")
        for channel in range(len(self.labels)):
            values = samples[channel::len(self.labels)]
            self.peaks[channel] = max(self.peaks[channel], max(values), -min(values))
        self.analyzer.feed(pcm, frames)
        self.samples += frames

    def read_measurement(self):
        """Store a complete analysis interval before draining the next batch."""
        result = self.analyzer.read()
        if result is not None:
            self.record(result)

    def record(self, result):
        """Collect shared programme readings and add one timestamped radar point."""
        seconds = self.samples / RATE
        if seconds < 0.4:
            result["momentary"] = result["integrated"] = None
        if seconds < 3:
            result["short"] = result["range"] = None
        result["peaks"] = [peak_db(peak) for peak in self.peaks]
        self.peaks = [0.0] * len(self.labels)
        self.latest = {**result, "seconds": round(seconds, 2)}
        self.serial += 1
        self.history.append((self.serial, round(seconds, 2), result["short"]))

    def snapshot(self, after, history):
        """Return the newest reading and optional incremental history."""
        return {
            "measurement": self.measurement, "serial": self.serial, "values": self.latest,
            "channels": self.labels, "target": self.target, "limit": self.limit, "unit": self.unit,
            "horizon": self.horizon, "interval": BLOCK / RATE, "warning": self.warning,
            "profile": self.profile, "scene": self.scene,
            "history": [row for row in self.history if row[0] > after] if history else [],
        }

    async def handle(self, reader, writer):
        """Accept bounded authenticated reading and reset requests from the control service."""
        if len(self.handlers) >= 24:
            writer.close()
            return
        task = asyncio.current_task()
        self.handlers.add(task)
        try:
            if os.name == "nt":
                from converter.runtime.windows_ipc import authenticate_control

                await authenticate_control(reader, writer, self.key)
            elif peer_credentials(writer.get_extra_info("socket"))[1] != os.getuid():
                return
            data = await read_frame(reader, timeout=2)
            if data.get("operation") == "reset" and self.analyzer is not None:
                next_analyzer = self.factory(len(self.labels))
                self.analyzer.close()
                self.analyzer = next_analyzer
                self.clear_readings()
            after = data.get("after", 0)
            if type(after) is not int or after < 0:
                return
            await write_frame(writer, self.snapshot(after, data.get("history") is True))
        except (ConfigError, EOFError, OSError, TimeoutError):
            pass
        finally:
            self.handlers.discard(task)
            writer.close()

    async def get_status(self):
        """Propagate asynchronous measurement failures through standard worker health."""
        if self.task is not None and self.task.done():
            self.task.result()
        return self.context.status_snapshot()

    async def release_input(self):
        """Stop the measurement task before closing its native state and reader."""
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if self.analyzer is not None:
            self.analyzer.close()
            self.analyzer = None
        if self.source is not None:
            self.source.close()
            self.source = None

    async def stop(self):
        """Release workers, connections and the private rendezvous record."""
        if self.server is not None:
            self.server.close()
        handlers = tuple(self.handlers)
        for task in handlers:
            task.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)
        if self.server is not None:
            await self.server.wait_closed()
        await self.release_input()
        if self.path is not None:
            self.path.unlink(missing_ok=True)
