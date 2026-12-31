"""Local PCM protocol between DVS node workers and the Windows audio session."""

import asyncio
from contextlib import suppress
import json
from pathlib import Path
from struct import Struct

from converter.node_sdk import DISCONT, WorkerDiagnostic
from converter.runtime.protocol import read_frame, write_frame


RATE = 48_000
NS = 1_000_000_000
SAMPLE_BYTES = 4
MAX_CHANNEL = 128
MAX_BLOCK = 4096 * SAMPLE_BYTES
PACKET = Struct("!HQIB")
ENDPOINT = "dvs-session.json"
DVS_DIRECTIONS = {"dvs-input": "capture", "dvs-output": "playback"}


def channels_for(settings):
    """Return the ordered physical channels of a configured mono or stereo node."""
    start = settings["first_channel"]
    return tuple(range(start, start + settings["channel_count"]))


async def open_dvs(directory):
    """Connect to the broker advertised in the per-account runtime directory."""
    try:
        endpoint = json.loads((directory / ENDPOINT).read_text(encoding="utf-8"))
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", endpoint["port"]), 2)
    except (OSError, ValueError, KeyError, TimeoutError) as error:
        raise WorkerDiagnostic("dependency_unavailable", "Сесія Dante Virtual Soundcard недоступна.") from error
    return reader, writer, endpoint["key"]


async def connect_dvs(context, direction):
    """Authenticate with the private broker and reserve one or two physical channels."""
    reader, writer, key = await open_dvs(Path(context.media_root).parent)
    try:
        config = context.config
        await write_frame(writer, {"key": key, "direction": direction, "node_id": context.node_id,
                                   "channels": list(channels_for(config["settings"]))})
        response = await read_frame(reader, timeout=14)
        if "error" in response:
            raise WorkerDiagnostic(response["error"], response["message"])
        return reader, writer, response["mode"]
    except (OSError, EOFError, TimeoutError) as error:
        await close_dvs(writer)
        raise WorkerDiagnostic("pipeline_error", "DVS не підтвердила відкриття аудіоканалів.") from error
    except BaseException:
        writer.close()
        raise


def write_pcm(writer, channel, pts, data, *, flags=0):
    """Append one bounded mono block to an already authenticated local connection."""
    if not 0 < len(data) <= MAX_BLOCK or len(data) % SAMPLE_BYTES:
        raise ValueError("Invalid DVS PCM block length.")
    writer.write(PACKET.pack(channel, pts, len(data), flags) + data)


async def read_pcm(reader, channels):
    """Read one mono block and reject data outside the peer's channel lease."""
    channel, pts, size, flags = PACKET.unpack(await reader.readexactly(PACKET.size))
    if channel not in channels or not 0 < size <= MAX_BLOCK or size % SAMPLE_BYTES or flags & ~DISCONT:
        raise WorkerDiagnostic("transport_error", "Некоректний блок PCM у сесії DVS.")
    return channel, pts, await reader.readexactly(size), flags


async def close_dvs(writer):
    """Release the connection and its physical channel reservation."""
    if writer is not None:
        writer.close()
        with suppress(OSError, TimeoutError):
            await asyncio.wait_for(writer.wait_closed(), 1)
