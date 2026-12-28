"""Wake SHM readers when a writer publishes a new sequence number on Linux."""

import asyncio
import ctypes
import os


IN_MODIFY = 0x00000002


class ShmCommitEvents:
    """Expose Linux notifications for commits to a set of SHM rings."""

    def __init__(self, rings):
        """Register one inotify descriptor for the active generation's endpoints."""
        libc = ctypes.CDLL(None, use_errno=True)
        add_watch = libc.inotify_add_watch
        add_watch.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
        self.fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        try:
            for ring in rings:
                # Resolve the already opened inode even when its generation is being retired.
                if add_watch(self.fd, os.fsencode(f"/proc/self/fd/{ring.fd}"), IN_MODIFY) < 0:
                    error = ctypes.get_errno()
                    raise OSError(error, os.strerror(error))
        except BaseException:
            self.close()
            raise

    def drain(self):
        """Consume a batch of notifications before rechecking the ring cursors."""
        try:
            return bool(os.read(self.fd, 16 * 1024))
        except BlockingIOError:
            return False

    def close(self):
        """Release the descriptor and its kernel watches."""
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


class ShmWakeup:
    """Forward SHM commit notifications to an asyncio worker."""

    def __init__(self, rings, notify):
        """Register the commit descriptor with the current event loop."""
        self.loop = asyncio.get_running_loop()
        self.notify = notify
        self.events = ShmCommitEvents(rings)
        try:
            self.loop.add_reader(self.events.fd, self.on_ready)
        except BaseException:
            self.events.close()
            raise

    def on_ready(self):
        """Drain notifications before waking the worker to recheck its cursors."""
        if self.events.drain():
            self.notify()

    def close(self):
        """Remove the loop registration before releasing the commit descriptor."""
        if self.events.fd is not None:
            self.loop.remove_reader(self.events.fd)
            self.events.close()


if os.name == "nt":
    from converter.node_sdk.windows_shm import ShmCommitEvents as ShmCommitEvents
    from converter.node_sdk.windows_shm import ShmWakeup as ShmWakeup
