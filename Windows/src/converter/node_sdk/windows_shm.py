"""Win32 file mappings, cooperative slot locks and commit notifications."""

import asyncio
import ctypes
from ctypes import wintypes
import math
import mmap
import msvcrt
import os
import stat
from threading import Thread
import time

from converter.config.validation import ConfigError


READ_LOCK, WRITE_LOCK, UNLOCK = range(3)
INVALID_HANDLE = ctypes.c_void_p(-1).value
REPARSE_POINT = 0x400
WAIT_FAILED = 0xFFFFFFFF


class Overlapped(ctypes.Structure):
    """Win32 OVERLAPPED layout for a byte range with a 64-bit offset."""

    _fields_ = (("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE))


kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


def _bind(name, result, *arguments):
    """Declare the Win32 calling convention and avoid truncating 64-bit handles."""
    function = getattr(kernel32, name)
    function.argtypes, function.restype = arguments, result
    return function


_open = _bind("CreateFileW", wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
              ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
_close = _bind("CloseHandle", wintypes.BOOL, wintypes.HANDLE)
_replace = _bind("MoveFileExW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
_lock = _bind("LockFileEx", wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
              wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(Overlapped))
_unlock = _bind("UnlockFileEx", wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD,
                wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(Overlapped))
_file_time = _bind("SetFileTime", wintypes.BOOL, wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                   ctypes.POINTER(wintypes.FILETIME))
_watch = _bind("FindFirstChangeNotificationW", wintypes.HANDLE, wintypes.LPCWSTR, wintypes.BOOL, wintypes.DWORD)
_rearm = _bind("FindNextChangeNotification", wintypes.BOOL, wintypes.HANDLE)
_unwatch = _bind("FindCloseChangeNotification", wintypes.BOOL, wintypes.HANDLE)
_event = _bind("CreateEventW", wintypes.HANDLE, ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
_signal = _bind("SetEvent", wintypes.BOOL, wintypes.HANDLE)
_wait = _bind("WaitForMultipleObjects", wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
              wintypes.BOOL, wintypes.DWORD)


def open_backing(path, *, create):
    """Open a ring within its private generation, allowing retirement while mapped."""
    for parent in (path.parent, path.parent.parent):
        if parent.lstat().st_file_attributes & REPARSE_POINT:
            raise ConfigError("transport_error", "Invalid SHM directory.")
    return _open_file(path, 1 if create else 3, 7, read_only=not create)


def open_lock(path):
    """Open a persistent lock file without following its final reparse point."""
    fd = _open_file(path, 4, 3)  # OPEN_ALWAYS; other handles may not delete the lock.
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_file_attributes & REPARSE_POINT:
            raise ConfigError("unsafe_path", "Windows lock must be a regular file.", 503)
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_read_only(path):
    """Open a regular config/schema file without granting write access."""
    return _open_file(path, 3, 7, read_only=True)


def replace_file(source, target):
    """Replace a same-volume configuration file using the Win32 write-through option."""
    if not _replace(str(source), str(target), 0x1 | 0x8):
        raise ctypes.WinError(ctypes.get_last_error())


def _open_file(path, disposition, share_mode, *, read_only=False):
    """Open a non-inherited Win32 file and transfer its handle to the CRT."""
    handle = _open(str(path), 0x80000000 if read_only else 0xC0000000, share_mode, None, disposition, 0x00200000, None)
    if handle == INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        access = os.O_RDONLY if read_only else os.O_RDWR
        return msvcrt.open_osfhandle(handle, os.O_BINARY | access | os.O_NOINHERIT)
    except BaseException:
        _close(handle)
        raise


def map_backing(fd, size, *, create):
    """Map the expected ring extent and reject reparse points and unexpected sizes."""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_file_attributes & REPARSE_POINT:
        raise ConfigError("transport_error", "Invalid Windows SHM backing file.")
    if create:
        os.ftruncate(fd, size)
    elif info.st_size != size:
        raise ConfigError("transport_error", "SHM backing file has invalid size.")
    return mmap.mmap(fd, size, access=mmap.ACCESS_WRITE if create else mmap.ACCESS_READ)


def metadata_words(mapping, length):
    """Expose naturally aligned native uint64 words in the Windows x64 mapping."""
    # The supported x64 CPython uses a native eight-byte load/store for each Q item.
    # Keep the index and sequence stores ordered, with slot contents protected by LockFileEx.
    with memoryview(mapping) as view:
        return view[:length].cast("Q")


def lock_range(fd, offset, length, kind, *, blocking=False):
    """Use LockFileEx as a cooperative lock around mapped bytes."""
    handle = msvcrt.get_osfhandle(fd)
    position = Overlapped(Offset=offset & 0xFFFFFFFF, OffsetHigh=offset >> 32)
    if kind == UNLOCK:
        ok = _unlock(handle, 0, length, 0, ctypes.byref(position))
    else:
        flags = (0 if blocking else 1) | (2 if kind == WRITE_LOCK else 0)
        ok = _lock(handle, flags, 0, length, 0, ctypes.byref(position))
    if not ok:
        error = ctypes.get_last_error()
        if not blocking and kind != UNLOCK and error == 33:  # ERROR_LOCK_VIOLATION
            return False
        raise ctypes.WinError(error)
    return True


def notify_commit(fd):
    """Signal the ring directory even though mapped writes do not raise file notifications."""
    now = time.time_ns() // 100 + 116444736000000000
    timestamp = wintypes.FILETIME(now & 0xFFFFFFFF, now >> 32)
    if not _file_time(msvcrt.get_osfhandle(fd), None, None, ctypes.byref(timestamp)):
        raise ctypes.WinError(ctypes.get_last_error())


class ShmCommitEvents:
    """Expose synchronous SHM directory notifications to a disposable preview process."""

    def __init__(self, rings):
        """Watch each generation directory once for mapped commit notifications."""
        directories = dict.fromkeys(ring.path.parent for ring in rings)
        if not 0 < len(directories) <= 64:
            raise ValueError("Invalid number of Windows SHM notification directories.")
        self.watches = []
        try:
            for directory in directories:
                watch = _watch(str(directory), False, 0x10)  # FILE_NOTIFY_CHANGE_LAST_WRITE
                if watch == INVALID_HANDLE:
                    raise ctypes.WinError(ctypes.get_last_error())
                self.watches.append(watch)
            self.handles = (wintypes.HANDLE * len(self.watches))(*self.watches)
        except BaseException:
            self.close()
            raise

    def wait(self, timeout):
        """Return when a commit is signaled, or at the caller's thumbnail deadline."""
        milliseconds = min(math.ceil(timeout * 1000), 0xFFFFFFFE)
        index = _wait(len(self.watches), self.handles, False, milliseconds)
        if index == 258:  # WAIT_TIMEOUT
            return False
        if not 0 <= index < len(self.watches) or not _rearm(self.handles[index]):
            raise ctypes.WinError(ctypes.get_last_error())
        return True

    def close(self):
        """Release only the notification handles owned by this preview."""
        for watch in self.watches:
            _unwatch(watch)
        self.watches.clear()


class ShmWakeup:
    """Forward waitable directory changes to the asyncio loop without polling."""

    def __init__(self, rings, notify):
        """Register generation directories before returning to the consumer loop."""
        self.loop = asyncio.get_running_loop()
        self.notify = notify
        self.watches, self.threads = [], []
        self.stop = _event(None, True, False, None)
        if not self.stop:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            for directory in dict.fromkeys(ring.path.parent for ring in rings):
                watch = _watch(str(directory), False, 0x10)  # FILE_NOTIFY_CHANGE_LAST_WRITE
                if watch == INVALID_HANDLE:
                    raise ctypes.WinError(ctypes.get_last_error())
                self.watches.append(watch)
            for start in range(0, len(self.watches), 63):
                thread = Thread(target=self._watch_changes, args=(self.watches[start:start + 63],), daemon=True)
                thread.start()
                self.threads.append(thread)
        except BaseException:
            self.close()
            raise

    def _watch_changes(self, watches):
        """Rearm each signaled handle before scheduling the next cursor read."""
        handles = (wintypes.HANDLE * (len(watches) + 1))(self.stop, *watches)
        while True:
            ready = _wait(len(handles), handles, False, 0xFFFFFFFF)
            if ready == 0:
                return
            if ready == WAIT_FAILED or not 1 <= ready < len(handles) or not _rearm(handles[ready]):
                error = ctypes.WinError(ctypes.get_last_error())
                self.loop.call_soon_threadsafe(self.loop.call_exception_handler,
                                               {"message": "Windows SHM notification failed", "exception": error})
                return
            self.loop.call_soon_threadsafe(self._notify)

    def _notify(self):
        """Ignore a queued callback after retiring its generation."""
        if self.stop:
            self.notify()

    def close(self):
        """Wake and join waiters before closing the Win32 handles they reference."""
        if not self.stop:
            return
        _signal(self.stop)
        for thread in self.threads:
            thread.join()
        for watch in self.watches:
            _unwatch(watch)
        _close(self.stop)
        self.stop = None
