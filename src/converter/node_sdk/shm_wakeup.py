"""Wake SHM readers when a writer publishes a new sequence number on Linux."""

import asyncio
from contextlib import ExitStack, contextmanager
import ctypes
import os

from converter.node_sdk.capture_wakeup import CaptureWakeup
from converter.node_sdk.worker import WorkerDiagnostic


IN_MODIFY = 0x00000002


class ShmWakeup:
    """Watch the existing ring inodes without changing the media contract."""

    def __init__(self, rings, notify):
        """Register one inotify descriptor for the active generation's endpoints."""
        self.loop = asyncio.get_running_loop()
        self.notify = notify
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
            self.loop.add_reader(self.fd, self.on_ready)
        except BaseException:
            os.close(self.fd)
            raise

    def on_ready(self):
        """Drain notifications before waking the worker to recheck its cursors."""
        try:
            if os.read(self.fd, 16 * 1024):
                self.notify()
        except BlockingIOError:
            pass

    def close(self):
        """Remove all kernel and event-loop watches before closing the reader."""
        if self.fd is not None:
            self.loop.remove_reader(self.fd)
            os.close(self.fd)
            self.fd = None


@contextmanager
def watch_ts_output(Gst, ring, pipeline, app):
    """Wake a TS sender on SHM commits, bus messages and freed appsrc slots."""
    wakeup = CaptureWakeup(Gst)

    def on_dequeue(_pad, _info):
        """Notify the sending loop after appsrc dequeues a transport block."""
        wakeup.notify()
        return Gst.PadProbeReturn.OK

    with ExitStack() as cleanup:
        try:
            commits = ShmWakeup((ring,), wakeup.ready.set)
        except OSError as error:
            raise WorkerDiagnostic("transport_error", f"Cannot watch MPEG-TS input for commits: {error.strerror}.") from error
        cleanup.callback(commits.close)
        wakeup.watch_bus(pipeline)
        cleanup.callback(wakeup.unwatch_bus, pipeline)
        pad = app.get_static_pad("src")
        probe = pad.add_probe(Gst.PadProbeType.BUFFER, on_dequeue)
        cleanup.callback(pad.remove_probe, probe)
        yield wakeup
