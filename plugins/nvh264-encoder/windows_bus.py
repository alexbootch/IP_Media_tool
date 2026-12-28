"""Wake the NVENC H.264 feeder from the GStreamer bus event on Windows."""

import asyncio
import ctypes
from ctypes import wintypes
from threading import Event, Thread

from converter.node_sdk import WorkerDiagnostic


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
        self.error = None
        bus_event = bus.get_pollfd().fd
        self.stop_event = _create_event(None, True, False, None)
        if not self.stop_event:
            raise ctypes.WinError(ctypes.get_last_error())
        self.resume = Event()
        self.handles = (wintypes.HANDLE * 2)(self.stop_event, bus_event)
        self.thread = Thread(target=self._run, name="nvh264-encoder-gst-bus", daemon=True)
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
        self.error = error
        self.pending = True
        self.ready.set()

    def rearm(self):
        """Resume waiting after the feeder has checked the bus."""
        if self.error is not None:
            raise WorkerDiagnostic("pipeline_error", f"NVENC H.264 GStreamer bus wait failed ({self.error}).")
        if self.pending:
            self.pending = False
            self.resume.set()

    async def close(self):
        """Join the waiter before releasing the event handle owned by this watcher."""
        if not _set_event(self.stop_event):
            raise ctypes.WinError(ctypes.get_last_error())
        self.resume.set()
        await asyncio.to_thread(self.thread.join, 2)
        if self.thread.is_alive():
            raise TimeoutError("NVENC H.264 GStreamer bus waiter did not stop.")
        _close_handle(self.stop_event)
