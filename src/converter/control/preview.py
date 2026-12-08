"""On-demand input preview sessions and a bounded MJPEG fan-out."""

import asyncio
from dataclasses import dataclass, field
from functools import partial
import json
import logging
import os
import struct
import sys

from converter.config.validation import ConfigError


LOGGER = logging.getLogger("ip-media-tool.preview")
BOUNDARY = "preview-frame"
PACKET = struct.Struct("!II")
MAX_METER_CHANNELS = 256
MAX_META = 2048
MAX_JPEG = 512 * 1024
MAX_SOURCES = 4
MAX_VIEWERS = 8


@dataclass
class Preview:
    """Keep only the newest preview frame and meter readings for one producer."""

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


class PreviewPool:
    """Share one temporary SHM reader and encoder per input across viewers."""

    def __init__(self, root, runtime_socket):
        """Bind subprocesses to the same immutable release and private runtime socket."""
        self.root = root
        self.runtime_socket = runtime_socket
        self.sessions = {}

    async def acquire(self, node_id):
        """Admit a viewer without racing an encoder that is still shutting down."""
        while (session := self.sessions.get(node_id)) is not None and session.closing:
            await asyncio.wait({session.task})
            if self.sessions.get(node_id) is session:
                del self.sessions[node_id]
        if (sum(item.viewers for item in self.sessions.values()) >= MAX_VIEWERS
                or (session is None and len(self.sessions) >= MAX_SOURCES)):
            raise ConfigError("resource_busy", "Досягнуто ліміту одночасних прев’ю.", 503)
        if session is None:
            session = self.sessions[node_id] = Preview()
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

    def levels(self, node_id):
        """Read meters without starting an encoder or retaining a subscription."""
        session = self.sessions.get(node_id)
        if session is None or session.closing:
            return {"state": "waiting", "peaks": []}
        return {"state": session.state, "peaks": session.peaks}

    async def _run(self, node_id, session):
        """Read bounded binary packets from the dedicated SHM preview process."""
        process = None
        try:
            spawn = asyncio.create_task(asyncio.create_subprocess_exec(
                sys.executable, "-m", "converter.control.preview_worker", node_id, self.runtime_socket,
                cwd=self.root, env={**os.environ, "PYTHONPATH": str(self.root / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE))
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

    async def stream(self, node_id, authorized):
        """Serve JPEG parts and discard intermediate frames for slow HTTP clients."""
        try:
            session = await self.acquire(node_id)
        except ConfigError:
            yield f"--{BOUNDARY}--\r\n".encode("ascii")
            return
        sequence = 0
        verify_at = 0
        loop = asyncio.get_running_loop()
        try:
            while not session.closing:
                now = loop.time()
                if now >= verify_at:
                    if not await authorized():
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
            self.release(node_id, session)

    async def close(self):
        """Stop all preview encoders when the web service shuts down."""
        tasks = []
        for session in self.sessions.values():
            if not session.closing:
                session.closing = True
                session.task.cancel()
            tasks.append(session.task)
        await asyncio.gather(*tasks, return_exceptions=True)
        self.sessions.clear()
