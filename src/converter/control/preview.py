"""On-demand input preview sessions and a bounded MJPEG fan-out."""

import asyncio
from dataclasses import dataclass, field
from functools import partial
import json
import logging
import os
from pathlib import Path
import struct
import subprocess
import sys

from converter.config.validation import ConfigError
from converter.hardware.windows import PROBE_PYTHON_FLAGS


LOGGER = logging.getLogger("ip-media-tool.preview")
BOUNDARY = "preview-frame"
PACKET = struct.Struct("!II")
MAX_METER_CHANNELS = 256
MAX_META = 2048
MAX_JPEG = 512 * 1024
MAX_SOURCES = 4
MAX_VIEWERS = 8
VIEWER_TIMEOUT = 3


@dataclass
class Preview:
    """Keep only the newest preview frame and meter readings for one producer."""

    worker_path: Path
    viewers: int = 0
    task: asyncio.Task | None = None
    closing: bool = False
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    state: str = "waiting"
    peaks: list = field(default_factory=list)
    image: bytes = b""
    sequence: int = 0

    def update(self, state, peaks, image=b""):
        """Publish a replacement snapshot and wake connected viewers."""
        self.state, self.peaks = state, peaks
        if image or state != "running":
            self.image = image
        if image:
            self.sequence += 1
        self.changed.set()
        self.changed = asyncio.Event()


@dataclass
class PreviewViewer:
    """An HTTP viewer with a renewable lifetime independent of socket cleanup."""

    session: Preview
    timeout: asyncio.TimerHandle | None = None


class PreviewPool:
    """Share one temporary SHM reader and encoder per input across viewers."""

    def __init__(self, root, runtime_socket):
        """Bind subprocesses to the same immutable release and private runtime socket."""
        self.root = root
        self.runtime_socket = runtime_socket
        self.sessions = {}
        self.viewers = {}

    async def acquire(self, node_id, *, worker_path):
        """Admit a viewer without racing an encoder that is still shutting down."""
        while (session := self.sessions.get(node_id)) is not None and session.closing:
            await asyncio.wait({session.task})
            if self.sessions.get(node_id) is session:
                del self.sessions[node_id]
        if (sum(item.viewers for item in self.sessions.values()) >= MAX_VIEWERS
                or (session is None and len(self.sessions) >= MAX_SOURCES)):
            raise ConfigError("resource_busy", "Досягнуто ліміту одночасних прев’ю.", 503)
        if session is None:
            session = self.sessions[node_id] = Preview(worker_path=worker_path)
            session.task = asyncio.create_task(self._run(node_id, session))
            session.task.add_done_callback(partial(self._finished, node_id, session))
        session.viewers += 1
        return session

    def _finished(self, node_id, session, task):
        """Drop a closing slot even if the task was cancelled before it entered."""
        if session.closing and self.sessions.get(node_id) is session:
            del self.sessions[node_id]

    def release(self, node_id, session):
        """Stop the encoder as soon as the last HTTP viewer disconnects."""
        session.viewers -= 1
        if session.viewers == 0 and not session.closing:
            session.closing = True
            if session.task.done():
                self._finished(node_id, session, session.task)
            else:
                session.task.cancel()

    def renew(self, key, viewer):
        """Expire the viewer if the browser stops polling levels."""
        if viewer.timeout is not None:
            viewer.timeout.cancel()
        viewer.timeout = asyncio.get_running_loop().call_later(VIEWER_TIMEOUT, self.stop_viewer, key, viewer)

    def stop_viewer(self, key, viewer=None):
        """Stop one viewer once, whether signalled by HTTP, timeout or stream cleanup."""
        current = self.viewers.get(key)
        if current is None or (viewer is not None and current is not viewer):
            return
        del self.viewers[key]
        current.timeout.cancel()
        if current.session.viewers == 1:
            current.session.changed.set()
        self.release(key[0], current.session)

    def levels(self, key):
        """Read meters and keep the caller's already-open stream subscribed."""
        viewer = self.viewers.get(key)
        if viewer is None or viewer.session.closing:
            return {"state": "waiting", "peaks": []}
        self.renew(key, viewer)
        session = viewer.session
        return {"state": session.state, "peaks": session.peaks}

    async def _run(self, node_id, session):
        """Read bounded binary packets from the dedicated SHM preview process."""
        process = None
        try:
            worker = session.worker_path
            if worker.resolve(strict=True) != worker or not worker.is_file():
                raise ValueError("Invalid preview worker path")
            arguments = [sys.executable]
            imports = [self.root / "src"]
            options = {}
            if os.name == "nt":
                arguments.extend(PROBE_PYTHON_FLAGS)
                imports.append(self.root / "vendor")
                if runtime := os.environ.get("IP_MEDIA_TOOL_GSTREAMER"):
                    imports.append(Path(runtime) / "python-gi")
                options["creationflags"] = subprocess.CREATE_NO_WINDOW
            arguments.extend((str(worker), node_id, self.runtime_socket))
            spawn = asyncio.create_task(asyncio.create_subprocess_exec(
                *arguments, cwd=self.root,
                env={**os.environ, "PYTHONPATH": os.pathsep.join(map(str, imports)), "PYTHONDONTWRITEBYTECODE": "1"},
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, **options))
            try:
                process = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                process = await spawn
                return
            while True:
                header = await asyncio.wait_for(process.stdout.readexactly(PACKET.size), 5)
                meta_size, image_size = PACKET.unpack(header)
                if not 0 < meta_size <= MAX_META or image_size > MAX_JPEG:
                    raise ValueError("Invalid preview packet lengths")
                meta = json.loads(await asyncio.wait_for(process.stdout.readexactly(meta_size), 2))
                image = await asyncio.wait_for(process.stdout.readexactly(image_size), 2)
                session.update(meta["state"], meta["peaks"], image)
        except asyncio.CancelledError:
            pass
        except (OSError, asyncio.IncompleteReadError, TimeoutError, KeyError, TypeError, ValueError) as error:
            LOGGER.warning("Preview worker failed for %s (%s)", node_id, type(error).__name__)
            session.update("unavailable", [])
        finally:
            if process is not None and process.returncode is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
                # Drain the pipe as well as reaping the process if the browser closed mid-frame.
                try:
                    await asyncio.wait_for(process.communicate(), 1)
                except TimeoutError:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.communicate()

    async def stream(self, key, authorized, *, worker_path):
        """Serve JPEG parts and discard intermediate frames for slow HTTP clients."""
        node_id = key[0]
        try:
            session = await self.acquire(node_id, worker_path=worker_path)
        except ConfigError:
            yield f"--{BOUNDARY}--\r\n".encode("ascii")
            return
        if key in self.viewers:
            self.release(node_id, session)
            yield f"--{BOUNDARY}--\r\n".encode("ascii")
            return
        viewer = self.viewers[key] = PreviewViewer(session)
        self.renew(key, viewer)
        sequence = 0
        verify_at = 0
        loop = asyncio.get_running_loop()
        try:
            while not session.closing and self.viewers.get(key) is viewer:
                now = loop.time()
                if now >= verify_at:
                    if not await authorized():
                        break
                    if self.viewers.get(key) is not viewer:
                        break
                    verify_at = now + 5
                if session.image and session.sequence != sequence:
                    sequence = session.sequence
                    image = session.image
                    yield (f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\n"
                           f"Content-Length: {len(image)}\r\n\r\n").encode("ascii") + image + b"\r\n"
                else:
                    try:
                        await asyncio.wait_for(session.changed.wait(), 1)
                    except TimeoutError:
                        yield b"\r\n"
        finally:
            self.stop_viewer(key, viewer)

    async def close(self):
        """Stop all preview encoders when the web service shuts down."""
        for key in tuple(self.viewers):
            self.stop_viewer(key)
        tasks = []
        for session in self.sessions.values():
            if not session.closing:
                session.closing = True
                session.task.cancel()
            tasks.append(session.task)
        await asyncio.gather(*tasks, return_exceptions=True)
        self.sessions.clear()
