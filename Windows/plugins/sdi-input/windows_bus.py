"""Wait for the SDI capture bus's GStreamer event on Windows."""

import asyncio
import ctypes
from ctypes import wintypes
from threading import Event, Thread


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
    """Wait on the borrowed bus handle and deliver one wakeup per drain."""

    def __init__(self, bus, loop, notify):
        """Keep the bus alive and start a waiter with a separate owned stop event."""
        self.bus = bus
        self.loop = loop
        self.notify = notify
        bus_event = bus.get_pollfd().fd
        self.stop_event = _create_event(None, True, False, None)
        if not self.stop_event:
            raise ctypes.WinError(ctypes.get_last_error())
        self.resume = Event()
        self.handles = (wintypes.HANDLE * 2)(self.stop_event, bus_event)
        self.thread = Thread(target=self._run, name="sdi-gst-bus", daemon=True)
        try:
            self.thread.start()
        except BaseException:
            _close_handle(self.stop_event)
            raise

    def _run(self):
        """Wait for the bus or shutdown and let asyncio drain the queued messages."""
        while True:
            result = _wait(len(self.handles), self.handles, False, 0xFFFFFFFF)
            if result == 0:
                return
            if result != 1:
                error = ctypes.get_last_error() if result == 0xFFFFFFFF else result
                self.loop.call_soon_threadsafe(self.notify, error)
                return
            self.loop.call_soon_threadsafe(self.notify, None)
            self.resume.wait()
            self.resume.clear()

    def rearm(self):
        """Resume waiting only after the main loop has drained the bus."""
        self.resume.set()

    async def close(self):
        """Wake and join the waiter before closing the owned stop event."""
        if not _set_event(self.stop_event):
            raise ctypes.WinError(ctypes.get_last_error())
        self.resume.set()
        await asyncio.to_thread(self.thread.join, 2)
        if self.thread.is_alive():
            raise TimeoutError("SDI GStreamer bus waiter did not stop.")
        _close_handle(self.stop_event)
