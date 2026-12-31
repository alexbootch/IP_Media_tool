"""Own the Windows Dante Virtual Soundcard session in an isolated process."""

import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import secrets
import sys
from time import monotonic_ns
from uuid import UUID

from converter.node_sdk import ConfigError, DISCONT, WorkerDiagnostic
from converter.node_sdk.windows_dvs import (
    ENDPOINT, MAX_BLOCK, MAX_CHANNEL, NS, RATE, SAMPLE_BYTES, read_pcm, write_pcm,
)
from converter.runtime.protocol import read_frame, write_frame


PAIR = re.compile(r"\b(?:DVS|Dante Virtual Soundcard)\s+(Receive|Transmit)\s+(\d+)\s*-\s*(\d+)\b", re.I)
BUFFER_BLOCKS = 6


class CaptureClock:
    """Timestamp all channels of one driver stream on the same PCM sample grid."""

    def __init__(self):
        """Start a new clock whenever PortAudio opens a capture stream."""
        self.origin = None
        self.samples = 0

    def advance(self, frames, times, overflow):
        """Anchor once to the ADC time, then advance by the actual sample count."""
        flags = DISCONT if self.origin is None or overflow else 0
        if flags:
            delay = float(times.currentTime - times.inputBufferAdcTime)
            if not 0 <= delay <= 1:
                delay = frames / RATE
            adc_pts = max(0, monotonic_ns() - round(delay * NS))
            if self.origin is not None:
                adc_pts = max(adc_pts, self.origin + self.samples * NS // RATE)
            self.origin, self.samples = adc_pts, 0
        start = self.samples
        self.samples += frames
        return start, flags


@dataclass(slots=True)
class Channel:
    """Keep one bounded PCM queue and one hardware-render cursor per occupied channel."""

    ready: asyncio.Event
    queue: deque = field(default_factory=lambda: deque(maxlen=BUFFER_BLOCKS))
    remainder: bytes = b""

    def render(self, size):
        """Consume PCM in device-sized blocks and fill missing samples with silence."""
        data = bytearray(self.remainder)
        while len(data) < size:
            try:
                data.extend(self.queue.popleft())
            except IndexError:
                break
        self.remainder = bytes(data[size:])
        if len(data) < size:
            data.extend(bytes(size - len(data)))
        return memoryview(data)[:size].cast("I")


class DeviceSession:
    """Open a single ASIO stream or the active WDM stereo endpoints."""

    def __init__(self, loop):
        """Keep driver handles exclusively on the broker's audio control thread."""
        self.loop = loop
        self.sd = None
        self.mode = None
        self.streams = {}
        self.routes = {"capture": {}, "playback": {}}
        self.broken = False

    def load(self):
        """Load the ASIO-enabled PortAudio library only when DVS is requested."""
        if self.sd is None:
            os.environ["SD_ENABLE_ASIO"] = "1"
            try:
                import sounddevice
            except (ImportError, OSError) as error:
                raise WorkerDiagnostic("dependency_unavailable", "Встанови Windows Setup із підтримкою Dante Virtual Soundcard.") from error
            except Exception as error:
                raise WorkerDiagnostic("hardware_unavailable", "Не вдалося ініціалізувати драйвери PortAudio для DVS.") from error
            self.sd = sounddevice

    def refresh_inventory(self):
        """Refresh disconnected device listings only while no hardware stream is open."""
        if self.mode is None:
            try:
                self.sd._terminate()
                self.sd._initialize()
            except self.sd.PortAudioError as error:
                raise WorkerDiagnostic("hardware_unavailable", "Не вдалося оновити список пристроїв DVS.") from error
        return self.inventory()

    def inventory(self):
        """Discover real channel counts and map WASAPI endpoint pairs to physical channels."""
        host_apis = self.sd.query_hostapis()
        asio, wdm = [], {}
        for index, device in enumerate(self.sd.query_devices()):
            api, name = host_apis[device["hostapi"]]["name"], device["name"]
            if "ASIO" in api and "dante virtual soundcard" in name.casefold():
                asio.append((index, device))
            match = PAIR.search(name) if "WASAPI" in api else None
            if match:
                kind, first, last = match.groups()
                direction = "capture" if kind.casefold() == "receive" else "playback"
                first, last = int(first), int(last)
                count = device["max_input_channels" if direction == "capture" else "max_output_channels"]
                if last == first + 1 and count >= 2:
                    key = (direction, first)
                    if key in wdm:
                        wdm[key] = None
                    else:
                        wdm[key] = (index, device["default_samplerate"])
        return asio, wdm

    def available(self):
        """Report selectable driver channels in the active mode, or discovered modes while idle."""
        self.load()
        asio, wdm = self.refresh_inventory()
        result = {}
        if self.mode in (None, "ASIO") and len(asio) == 1:
            info = asio[0][1]
            result["ASIO"] = {direction: list(range(1, min(info[key], MAX_CHANNEL) + 1))
                              for direction, key in (("capture", "max_input_channels"), ("playback", "max_output_channels"))}
        if self.mode in (None, "WDM") and wdm:
            result["WDM"] = {direction: sorted(channel for (kind, first), item in wdm.items()
                                               if kind == direction and item is not None
                                               for channel in (first, first + 1))
                             for direction in ("capture", "playback")}
        return {"mode": self.mode, "devices": result}

    def capture(self, physical, data, frames, times, overflow, clock):
        """Copy only registered mono channels and signal their asynchronous readers."""
        routes = self.routes["capture"]
        stride = len(physical)
        samples = memoryview(data).cast("I")
        start, flags = clock.advance(frames, times, overflow)
        events = set()
        limit = MAX_BLOCK // SAMPLE_BYTES
        for column, channel in enumerate(physical):
            route = routes.get(channel)
            if route is not None:
                for offset in range(0, frames, limit):
                    end = min(offset + limit, frames)
                    payload = samples[column + offset * stride:column + end * stride:stride].tobytes()
                    pts = clock.origin + (start + offset) * NS // RATE
                    route.queue.append((pts, payload, flags if offset == 0 else 0))
                events.add(route.ready)
        for event in events:
            self.loop.call_soon_threadsafe(event.set)

    def playback(self, physical, data, frames):
        """Feed each occupied output from its own queue and silence all other positions."""
        target = memoryview(data).cast("I")
        target.cast("B")[:] = bytes(len(target) * SAMPLE_BYTES)
        routes = self.routes["playback"]
        for column, channel in enumerate(physical):
            route = routes.get(channel)
            if route is not None:
                target[column::len(physical)] = route.render(frames * SAMPLE_BYTES)

    def open_stream(self, device, capture, playback, *, extras):
        """Attach direction-specific raw callbacks without NumPy or Python sample loops."""
        sd = self.sd
        clock = CaptureClock() if capture else None
        kwargs = {"device": device, "samplerate": RATE, "dtype": "float32", "latency": "low",
                  "extra_settings": extras}
        if capture and playback:
            def callback(indata, outdata, frames, times, status):
                """Exchange mono blocks in both directions of the same ASIO callback."""
                self.capture(capture, indata, frames, times, status.input_overflow, clock)
                self.playback(playback, outdata, frames)
            stream = sd.RawStream(channels=(len(capture), len(playback)), callback=callback, **kwargs)
        elif capture:
            def callback(indata, frames, times, status):
                """Distribute one hardware capture block to its occupied routes."""
                self.capture(capture, indata, frames, times, status.input_overflow, clock)
            stream = sd.RawInputStream(channels=len(capture), callback=callback, **kwargs)
        else:
            def callback(outdata, frames, _times, _status):
                """Fill one hardware playback block from its occupied routes."""
                self.playback(playback, outdata, frames)
            stream = sd.RawOutputStream(channels=len(playback), callback=callback, **kwargs)
        try:
            stream.start()
        except BaseException:
            stream.close()
            raise
        return stream

    def remove_stream(self, key):
        """Abort and close a retired stream without draining stale PCM."""
        stream = self.streams.pop(key)
        try:
            stream.abort()
        finally:
            stream.close()

    def close(self):
        """Release all driver handles and mode ownership."""
        for key in tuple(self.streams):
            self.remove_stream(key)
        self.mode = None

    def apply_asio(self, device, routes):
        """Keep exactly one ASIO stream for the registered input and output selectors."""
        index, info = device
        capture, playback = (tuple(sorted(routes[key])) for key in ("capture", "playback"))
        if ((capture and capture[-1] > info["max_input_channels"])
                or (playback and playback[-1] > info["max_output_channels"])):
            raise WorkerDiagnostic("unsupported_format", "Обраного каналу немає в поточній конфігурації ASIO DVS.")
        key = (index, capture, playback)
        if key in self.streams:
            return
        self.close()
        select_in = self.sd.AsioSettings([channel - 1 for channel in capture]) if capture else None
        select_out = self.sd.AsioSettings([channel - 1 for channel in playback]) if playback else None
        self.streams[key] = self.open_stream(index, capture, playback, extras=(
            (select_in, select_out) if capture and playback else select_in or select_out))

    def apply_wdm(self, devices, routes):
        """Open only active WASAPI stereo endpoints and reuse existing streams."""
        needed = {(direction, (channel - 1) // 2 * 2 + 1)
                  for direction, channels in routes.items() for channel in channels}
        if any(not devices.get(key) for key in needed):
            raise WorkerDiagnostic("unsupported_format", "Обраної стереопари немає серед пристроїв WDM DVS.")
        if any(devices[key][1] != RATE for key in needed):
            raise WorkerDiagnostic("unsupported_format", "Для активних пар WDM DVS задай 48 кГц у параметрах звуку Windows.")
        keys = {(direction, first, devices[direction, first][0]) for direction, first in needed}
        for key in keys - self.streams.keys():
            direction, first, index = key
            pair = (first, first + 1)
            self.streams[key] = self.open_stream(index, pair if direction == "capture" else (),
                                                  pair if direction == "playback" else (),
                                                  extras=self.sd.WasapiSettings(auto_convert=False))
        for key in self.streams.keys() - keys:
            self.remove_stream(key)

    def configure(self, routes):
        """Reconcile requested channels atomically, restoring working routes on failure."""
        previous = self.routes
        if routes == previous:
            return self.mode
        if not any(routes.values()):
            self.close()
            self.routes = routes
            return None
        self.load()
        prior_mode = self.mode
        asio, wdm = self.refresh_inventory()
        modes = (prior_mode,) if prior_mode else ("ASIO", "WDM")
        failures = []
        for mode in modes:
            try:
                if mode == "ASIO" and len(asio) == 1:
                    self.apply_asio(asio[0], routes)
                elif mode == "WDM" and wdm:
                    self.apply_wdm(wdm, routes)
                else:
                    continue
            except (self.sd.PortAudioError, ConfigError) as error:
                failures.append(error)
                continue
            self.routes, self.mode = routes, mode
            self.broken = False
            return mode
        try:
            if prior_mode == "ASIO" and len(asio) == 1:
                self.apply_asio(asio[0], previous)
            elif prior_mode == "WDM":
                self.apply_wdm(wdm, previous)
            else:
                self.close()
            self.mode = prior_mode
        except (self.sd.PortAudioError, ConfigError):
            self.broken = True
            self.close()
        if failures and isinstance(failures[-1], ConfigError):
            raise failures[-1]
        raise WorkerDiagnostic("hardware_unavailable", "Не вдалося відкрити DVS. Перевір, чи DVS запущено, чи доступний режим 48 кГц і чи драйвер вільний.")


class Broker:
    """Serialize driver changes and reserve physical channels across worker processes."""

    def __init__(self, loop, key):
        """Bind a single control thread and a private per-runtime authentication key."""
        self.loop, self.key = loop, key
        self.device = DeviceSession(loop)
        self.driver = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dvs-driver")
        self.lock = asyncio.Lock()
        self.routes = {"capture": {}, "playback": {}}
        self.clients = set()
        self.owners = {}

    async def reserve(self, direction, channels, node_id, ready):
        """Open the requested directions before acknowledging the exclusive lease."""
        async with self.lock:
            for channel in channels:
                if channel in self.routes[direction]:
                    other = self.owners[direction, channel]
                    raise WorkerDiagnostic("resource_busy", f"Канал DVS {channel} уже використовує нода {other}.")
            allocated = {channel: Channel(ready) for channel in channels}
            routes = {name: dict(values) for name, values in self.routes.items()}
            routes[direction].update(allocated)
            mode = await self.loop.run_in_executor(self.driver, self.device.configure, routes)
            self.routes = routes
            self.owners.update({(direction, channel): node_id for channel in channels})
            return allocated, mode

    async def release(self, direction, channels):
        """Discard the lease and remove only the hardware routes it owned."""
        async with self.lock:
            routes = {name: dict(values) for name, values in self.routes.items()}
            for channel in channels:
                routes[direction].pop(channel, None)
                self.owners.pop((direction, channel), None)
            self.routes = routes
            try:
                await self.loop.run_in_executor(self.driver, self.device.configure, routes)
            except (ConfigError, OSError):
                for client in tuple(self.clients):
                    client.close()

    async def send_capture(self, writer, channels, ready):
        """Drain capture queues without making an audio callback wait on a socket."""
        while True:
            await ready.wait()
            ready.clear()
            for channel, route in channels.items():
                for _ in range(BUFFER_BLOCKS):
                    try:
                        pts, payload, flags = route.queue.popleft()
                    except IndexError:
                        break
                    write_pcm(writer, channel, pts, payload, flags=flags)
            await asyncio.wait_for(writer.drain(), 2)

    async def handle(self, reader, writer):
        """Authenticate a worker, hand out its lease and reclaim it on disconnect."""
        self.clients.add(writer)
        allocated, sender = {}, None
        try:
            request = await read_frame(reader, timeout=2)
            if not secrets.compare_digest(str(request.get("key", "")), self.key):
                return
            if request.get("operation") == "inventory":
                try:
                    async with self.lock:
                        result = await self.loop.run_in_executor(self.driver, self.device.available)
                    await write_frame(writer, result)
                except (ConfigError, OSError, RuntimeError):
                    await write_frame(writer, {"error": "DVS недоступна. Перевір запуск DVS і версію Windows Setup."})
                return
            direction, channels = request.get("direction"), request.get("channels")
            node_id = str(UUID(request.get("node_id", "")))
            if (direction not in self.routes or not isinstance(channels, list) or not 1 <= len(channels) <= 2
                    or any(type(ch) is not int or not 1 <= ch <= MAX_CHANNEL for ch in channels)
                    or len(set(channels)) != len(channels)):
                return
            ready = asyncio.Event()
            try:
                allocated, mode = await self.reserve(direction, channels, node_id, ready)
            except WorkerDiagnostic as error:
                await write_frame(writer, {"error": error.code, "message": str(error)})
                if self.device.broken:
                    for client in tuple(self.clients):
                        client.close()
                return
            await write_frame(writer, {"mode": mode})
            if direction == "capture":
                sender = asyncio.create_task(self.send_capture(writer, allocated, ready))
                disconnected = asyncio.create_task(reader.read(1))
                try:
                    done, _ = await asyncio.wait((sender, disconnected), return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                finally:
                    disconnected.cancel()
                    await asyncio.gather(disconnected, return_exceptions=True)
            else:
                while True:
                    channel, _, payload, _ = await read_pcm(reader, allocated)
                    allocated[channel].queue.append(payload)
        except (ConfigError, OSError, EOFError, TimeoutError, ValueError, TypeError):
            pass
        finally:
            if sender is not None:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
            writer.close()
            self.clients.discard(writer)
            if allocated:
                await self.release(direction, allocated)


async def serve(directory):
    """Publish the private endpoint and exit when the Windows runtime closes its pipe."""
    loop = asyncio.get_running_loop()
    broker = Broker(loop, secrets.token_hex(32))
    server = await asyncio.start_server(broker.handle, "127.0.0.1", 0, limit=128 * 1024)
    endpoint = directory / ENDPOINT
    temporary = endpoint.with_suffix(".tmp")
    temporary.write_text(json.dumps({"port": server.sockets[0].getsockname()[1], "key": broker.key}), encoding="utf-8")
    temporary.replace(endpoint)
    async with server:
        await asyncio.to_thread(sys.stdin.buffer.read, 1)
    for writer in tuple(broker.clients):
        writer.close()
    with suppress(OSError):
        endpoint.unlink(missing_ok=True)


if __name__ == "__main__":
    asyncio.run(serve(Path(sys.argv[1])))
