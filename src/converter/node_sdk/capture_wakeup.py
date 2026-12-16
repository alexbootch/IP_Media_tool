"""Wake a capture worker from GStreamer streaming threads and bus file descriptors."""

import asyncio
from threading import Lock


VIDEO_SAMPLES = 4
AUDIO_SAMPLES = 16


class CaptureWakeup:
    """Coalesce notifications and keep queue draining on one asyncio loop."""

    def __init__(self, Gst):
        """Bind notifications to the media worker's event loop."""
        self.Gst = Gst
        self.loop = asyncio.get_running_loop()
        self.ready = asyncio.Event()
        self.lock = Lock()
        self.sample_wake_pending = False
        self.buses = {}
        self.paused_buses = set()

    def notify(self, *_args):
        """Schedule at most one thread-safe notification until the loop handles it."""
        with self.lock:
            if not self.sample_wake_pending:
                self.sample_wake_pending = True
                self.loop.call_soon_threadsafe(self.deliver_notification)

    def deliver_notification(self):
        """Set the asyncio event on its owning thread."""
        with self.lock:
            self.sample_wake_pending = False
        self.ready.set()

    def on_sample(self, _sink):
        """Wake the consumer when a sample is queued without pulling from this thread."""
        self.notify()
        return self.Gst.FlowReturn.OK

    def watch_bus(self, pipeline):
        """Watch the bus descriptor without reading or writing it directly."""
        fd = pipeline.get_bus().get_pollfd().fd
        self.loop.add_reader(fd, self.on_bus_ready, fd)
        self.buses[pipeline] = fd

    def on_bus_ready(self, fd):
        """Disarm the readable descriptor until the consumer can process its messages."""
        self.loop.remove_reader(fd)
        self.paused_buses.add(fd)
        self.ready.set()

    def unwatch_bus(self, pipeline):
        """Release the asyncio watcher before the native pipeline is stopped."""
        fd = self.buses.pop(pipeline, None)
        if fd is not None:
            self.loop.remove_reader(fd)
            self.paused_buses.discard(fd)

    async def wait(self, deadline=None):
        """Wait for media or a bus message with an independent absolute watchdog deadline."""
        for fd in self.paused_buses:
            self.loop.add_reader(fd, self.on_bus_ready, fd)
        self.paused_buses.clear()
        if self.ready.is_set():
            await asyncio.sleep(0)
        else:
            try:
                async with asyncio.timeout_at(deadline):
                    await self.ready.wait()
            except TimeoutError:
                pass
        self.ready.clear()

    async def drain(self, sinks, ingest, now):
        """Drain video and PCM fairly, yielding when their respective budgets are reached."""
        active = list(sinks.items())
        for index in range(1, AUDIO_SAMPLES + 1):
            remaining = []
            for endpoint, sink in active:
                sample = sink.emit("try-pull-sample", 0)
                if sample is None:
                    continue
                if await ingest(endpoint, sample, now) is False:
                    return False
                if index == (VIDEO_SAMPLES if endpoint == "video" else AUDIO_SAMPLES):
                    self.ready.set()
                else:
                    remaining.append((endpoint, sink))
            if not remaining:
                break
            active = remaining
        return True
