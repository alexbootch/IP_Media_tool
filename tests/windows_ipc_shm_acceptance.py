"""Manually verify the Windows worker channel and cross-process SHM on a test host."""

import argparse
import asyncio
from contextlib import closing, suppress
import multiprocessing
import os
from pathlib import Path
import struct
import tempfile
import time
from unittest.mock import patch
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
RECORD = struct.Struct("<Q")
FRAMES = 40
SLOTS = 8


def node_config(node_id, node_type, *, settings=None, connections=None):
    """Build a revision-one config for the isolated runtime."""
    return {
        "schema_version": 1, "id": node_id, "type": node_type, "revision": 1, "settings_version": 1,
        "name": "Windows IPC acceptance", "position": {"x": 0, "y": 0},
        "settings": settings or {}, "connections": connections or {}, "secret_refs": {},
    }


async def wait_state(call, node_id, expected, *, alive):
    """Observe an actual worker state change with a bounded deadline."""
    async with asyncio.timeout(20):
        while True:
            last = await call("status", node_id=node_id)
            if last["state"] == expected and last["process_alive"] == alive:
                return last
            if last["state"] == "error" and not last["restart_pending"]:
                raise AssertionError(last)
            await asyncio.sleep(0.1)


async def check_ipc():
    """Start a real passive worker through authenticated RPC and confirm exit code zero."""
    from converter.runtime.client import RuntimeClient
    from converter.runtime.service import RuntimeServer
    from converter.runtime.windows_service import serve_windows

    with tempfile.TemporaryDirectory(prefix="ipm-win-ipc-") as temporary:
        profile = Path(temporary)
        variables = {
            "LOCALAPPDATA": str(profile), "IP_MEDIA_TOOL_NODE_DIR": str(profile / "nodes"),
            "IP_MEDIA_TOOL_LOG_DIR": str(profile / "logs"),
        }
        with patch.dict(os.environ, variables):
            # Simulate an unusable lock path from an earlier file-based runtime.
            (profile / "IP Media Tool Runtime" / ".runtime.lock").mkdir(parents=True)
            server = asyncio.create_task(serve_windows(RuntimeServer))
            try:
                endpoint = profile / "IP Media Tool Runtime" / "endpoint.json"
                async with asyncio.timeout(20):
                    while not endpoint.is_file():
                        if server.done():
                            server.result()
                            raise AssertionError("Runtime exited before publishing its endpoint.")
                        await asyncio.sleep(0.1)

                client = RuntimeClient("", ROOT.name)

                async def call(operation, **arguments):
                    """Keep blocking RPC off the loop that is also serving the test."""
                    return await asyncio.to_thread(client.call, operation, **arguments)

                source, worker = str(uuid4()), str(uuid4())
                await call("save_config", expected_revision=0, config=node_config(
                    source, "ndi-input", settings={"ndi_name": "Unused Windows acceptance source"},
                ))
                await call("save_config", expected_revision=0, config=node_config(
                    worker, "audio-demux", connections={"in": {"source_node_id": source, "source_port_id": "out"}},
                ))
                await call("start", node_id=worker, expected_revision=1)
                running = await wait_state(call, worker, "waiting_source", alive=True)
                assert running["status"]["instance_id"], running
                print("IPC: worker is alive and waiting_source", flush=True)

                await call("stop", node_id=worker)
                stopped = await wait_state(call, worker, "stopped", alive=False)
                assert stopped["last_exit_code"] == 0 and not stopped["restart_pending"], stopped
                journal = profile / "logs" / "nodes" / f"Windows-IPC-acceptance--{worker}.log"
                entries = journal.read_text(encoding="utf-8")
                assert "Воркер запущено" in entries and "Воркер завершився · код виходу 0" in entries, entries
                print("PASS IPC: stopped, process_alive=false, exit_code=0", flush=True)
            finally:
                server.cancel()
                with suppress(asyncio.CancelledError):
                    await server


async def wait_frame(reader, ready):
    """Wait for an SHM notification when the next frame has not yet arrived."""
    async with asyncio.timeout(8):
        while True:
            ready.clear()
            frame = reader.read()
            if frame is not None:
                return frame
            await ready.wait()


def read_ring(role, path, report, release):
    """Read one common mapping from a separately spawned Windows process."""
    from converter.node_sdk.shm import DISCONT, Ring
    from converter.node_sdk.shm_wakeup import ShmWakeup

    async def read():
        """Keep the slow reader's first cursor while the producer wraps the ring."""
        with closing(Ring(path, SLOTS, RECORD.size, reserved=True)) as reader:
            ready = asyncio.Event()
            with closing(ShmWakeup((reader,), ready.set)):
                report.send("ready")
                last = FRAMES if role == "fast" else 1
                for sequence in range(1, last + 1):
                    frame = await wait_frame(reader, ready)
                    assert (frame.sequence, frame.skipped, frame.data) == (sequence, 0, RECORD.pack(sequence))
                    report.send(sequence)
                if role == "slow":
                    assert await asyncio.to_thread(release.wait, 60), "Slow reader was never released."
                    retained = FRAMES - SLOTS + 1
                    frame = reader.read()
                    assert frame is not None and frame.sequence == retained, frame
                    assert frame.data == RECORD.pack(retained) and frame.flags & DISCONT, frame
                    assert frame.skipped == retained - 2, frame
                    for sequence in range(retained + 1, FRAMES + 1):
                        frame = reader.read()
                        assert frame is not None and frame.sequence == sequence and frame.data == RECORD.pack(sequence)
                        assert frame.skipped == 0
                    report.send((retained, retained - 2, FRAMES))

    with report:
        asyncio.run(read())


def receive(report):
    """Wait for a reader result with a deadline, preserving EOF as a failure."""
    if not report.poll(12):
        raise TimeoutError("Timed out waiting for an SHM reader or commit notification.")
    return report.recv()


def check_metadata_contention():
    """Verify that the old metadata lock cannot cause a frame drop in either ring layout."""
    from converter.node_sdk.shm import READ_LOCK, SEQUENCE, SEQUENCE_OFFSET, UNLOCK, MediaFrame, Ring

    with tempfile.TemporaryDirectory(prefix="ipm-win-shm-lock-") as temporary:
        directory = Path(temporary) / str(uuid4()) / str(uuid4())
        directory.mkdir(parents=True)
        for reserved in (False, True):
            path = directory / f"video-{reserved}.ring"
            with (
                closing(Ring(path, SLOTS, RECORD.size, create=True, reserved=reserved)) as writer,
                closing(Ring(path, SLOTS, RECORD.size, reserved=reserved)) as reader,
            ):
                assert reader._lock(reader.fd, SEQUENCE_OFFSET, SEQUENCE.size, READ_LOCK)
                try:
                    assert writer.write(MediaFrame(RECORD.pack(1), 0, 20_000_000))
                finally:
                    reader._lock(reader.fd, SEQUENCE_OFFSET, SEQUENCE.size, UNLOCK)
                frame = reader.read()
                assert frame is not None and (frame.sequence, frame.data) == (1, RECORD.pack(1))


def check_shm():
    """Verify an ordered fast cursor and a skipped range in a deliberately delayed reader."""
    from converter.node_sdk.shm import MediaFrame, Ring, ring_path

    context = multiprocessing.get_context("spawn")
    with tempfile.TemporaryDirectory(prefix="ipm-win-shm-") as temporary:
        path = ring_path(temporary, str(uuid4()), str(uuid4()), "video")
        path.parent.mkdir(parents=True)
        release = context.Event()
        readers = []
        with closing(Ring(path, SLOTS, RECORD.size, create=True, reserved=True)) as writer:
            try:
                for role in ("fast", "slow"):
                    report, sender = context.Pipe(duplex=False)
                    process = context.Process(target=read_ring, args=(role, path, sender, release))
                    with sender:
                        process.start()
                    readers.append((process, report))
                fast, slow = (report for _, report in readers)
                assert receive(fast) == receive(slow) == "ready"
                retries = 0
                for sequence in range(1, FRAMES + 1):
                    frame = MediaFrame(RECORD.pack(sequence), (sequence - 1) * 20_000_000, 20_000_000)
                    deadline = time.monotonic() + 2
                    while not writer.write(frame):
                        retries += 1
                        assert time.monotonic() < deadline, "Writer could not acquire the SHM slot."
                        time.sleep(0.001)
                    assert receive(fast) == sequence
                    if sequence == 1:
                        assert receive(slow) == 1
                release.set()
                assert receive(slow) == (33, 31, FRAMES)
                for process, _ in readers:
                    process.join(10)
                    assert process.exitcode == 0, process.exitcode
                print(f"PASS SHM: fast={FRAMES}, fast_skips=0, slow_first_retained=33, slow_skips=31, write_retries={retries}")
            finally:
                release.set()
                for process, report in readers:
                    if process.is_alive():
                        process.terminate()
                    process.join(5)
                    report.close()


def main():
    """Select one acceptance scenario and run it only on a Windows test host."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=("ipc", "shm"))
    arguments = parser.parse_args()
    if os.name != "nt":
        parser.error("This manual acceptance script requires Windows.")
    if arguments.scenario == "ipc":
        asyncio.run(check_ipc())
    else:
        check_metadata_contention()
        check_shm()


if __name__ == "__main__":
    main()
