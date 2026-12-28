"""Wake the UDP/RTP Output feeder from the GStreamer bus event on Windows."""

import asyncio
import ctypes
from ctypes import wintypes
from threading import Event, Thread

from converter.node_sdk import WorkerDiagnostic
from converter.node_sdk.capture_wakeup import CaptureWakeup


_kernel = ctypes.WinDLL("kernel32.dll", use_last_error=True, winmode=0x800)
_create_event = _kernel.CreateEventW
_create_event.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
_create_event.restype = wintypes.HANDLE
_set_event = _kernel.SetEvent
_set_event.argtypes = (wintypes.HANDLE,)
_set_event.restype = wintypes.BOOL
_close_handle = _kernel.CloseHandle
_close_handle.argtypes = (wintypes.HANDLE,)
_close_handle.restype = wintypes.BOOL
_wait = _kernel.WaitForMultipleObjects
_wait.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL, wintypes.DWORD)
_wait.restype = wintypes.DWORD


class BusWakeup:
    """Wait on the borrowed GStreamer event until the feed loop drains the bus."""

    def __init__(self, bus, ready):
        """Keep the bus alive and start a waiter with its own shutdown event."""
        self.bus = bus
        self.loop = asyncio.get_running_loop()
        self.ready = ready
        self.pending = False
        self.closed = False
        self.error = None
        bus_event = bus.get_pollfd().fd
        self.stop_event = _create_event(None, True, False, None)
        if not self.stop_event:
            raise ctypes.WinError(ctypes.get_last_error())
        self.resume = Event()
        self.handles = (wintypes.HANDLE * 2)(self.stop_event, bus_event)
        self.thread = Thread(target=self._run, name="udp-ts-output-gst-bus", daemon=True)
        try:
            self.thread.start()
        except BaseException:
            _close_handle(self.stop_event)
            raise

    def _run(self):
        """Block until the bus or shutdown event is signalled."""
        while True:
            result = _wait(len(self.handles), self.handles, False, 0xFFFFFFFF)
            if result == 0:
                return
            if result != 1:
                error = ctypes.get_last_error() if result == 0xFFFFFFFF else result
                self.loop.call_soon_threadsafe(self._notify, error)
                return
            self.loop.call_soon_threadsafe(self._notify, None)
            self.resume.wait()
            self.resume.clear()

    def _notify(self, error):
        """Wake the feeder on the asyncio thread and record any native wait error."""
        if self.closed:
            return
        self.error = error
        self.pending = True
        self.ready.set()

    def rearm(self):
        """Resume waiting after the feeder has checked the bus."""
        if self.error is not None:
            raise WorkerDiagnostic("pipeline_error", f"UDP/RTP Output GStreamer bus wait failed ({self.error}).")
        if self.pending:
            self.pending = False
            self.resume.set()

    def close(self):
        """Join the waiter before releasing the event handle owned by this watcher."""
        if not _set_event(self.stop_event):
            raise ctypes.WinError(ctypes.get_last_error())
        self.closed = True
        self.resume.set()
        # The waiter exits through native events and never needs the asyncio loop to join.
        self.thread.join(2)
        if self.thread.is_alive():
            raise TimeoutError("UDP/RTP Output GStreamer bus waiter did not stop.")
        _close_handle(self.stop_event)


class WindowsCaptureWakeup(CaptureWakeup):
    """Use native GStreamer bus events with the Windows worker event loop."""

    def watch_bus(self, pipeline):
        """Attach a native waiter to this pipeline's GStreamer bus."""
        try:
            self.buses[pipeline] = BusWakeup(pipeline.get_bus(), self.ready)
        except OSError as error:
            raise WorkerDiagnostic("pipeline_error", "Cannot watch the Windows UDP/RTP Output GStreamer bus.") from error

    def unwatch_bus(self, pipeline):
        """Join the native waiter before the associated GStreamer pipeline is released."""
        watch = self.buses.pop(pipeline, None)
        if watch is not None:
            watch.close()

    async def wait(self, deadline=None):
        """Rearm the drained buses, then wait for data, a bus message or a deadline."""
        for watch in self.buses.values():
            watch.rearm()
        await super().wait(deadline)
