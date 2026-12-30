"""Private worker sockets and authenticated loopback RPC for Windows."""

import asyncio
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import struct
import subprocess
import sys

from converter.config.validation import ConfigError, decode_json
from converter.runtime.protocol import encode_frame, read_frame, write_frame


SHARE_SIZE = struct.Struct("!I")
MAX_SHARE = 4096
AUTH_TIMEOUT = 5
TOKEN = re.compile(r"[0-9a-f]{64}")


async def launch_worker(root, environment):
    """Pass a WSADuplicateSocket record only to the child through its inherited stdin."""
    parent, child = socket.socketpair()
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "converter.node_sdk.windows_runner", "--ipc-share",
            cwd=root, env=environment, stdin=asyncio.subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        share = child.share(process.pid)
        process.stdin.write(SHARE_SIZE.pack(len(share)) + share)
        await asyncio.wait_for(process.stdin.drain(), 5)
        process.stdin.close()
        return process, parent
    except BaseException:
        parent.close()
        if process is not None:
            if process.stdin is not None:
                process.stdin.close()
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()
        raise
    finally:
        child.close()


def receive_worker_socket(stream):
    """Restore the socket in the intended worker process before parsing any IPC messages."""
    if os.name != "nt":
        raise ValueError("Shared Winsock IPC requires Windows.")
    header = stream.read(SHARE_SIZE.size)
    if len(header) != SHARE_SIZE.size:
        raise ValueError("Incomplete Windows worker bootstrap.")
    size, = SHARE_SIZE.unpack(header)
    if not 0 < size <= MAX_SHARE:
        raise ValueError("Invalid Windows worker socket record size.")
    share = stream.read(size)
    if len(share) != size:
        raise ValueError("Truncated Windows worker socket record.")
    return socket.fromshare(share)


def runtime_path():
    """Return the common per-account state root without accessing the filesystem."""
    return Path(os.environ["LOCALAPPDATA"]) / "IP Media Tool Runtime"


def runtime_directory(*, create=False):
    """Use a private directory in the initiating Windows account's local profile."""
    root = runtime_path()
    if create:
        # Inherit the user profile ACL when no installer-created directory exists.
        root.mkdir(exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ConfigError("unsafe_path", "Windows runtime requires a private local profile directory.", 503)
    return root


@contextmanager
def runtime_singleton(directory):
    """Keep one native mutex handle per runtime directory for the life of the supervisor."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateMutexExW
    create.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD)
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes, close.restype = (wintypes.HANDLE,), wintypes.BOOL

    identity = hashlib.sha256(os.path.normcase(str(directory.resolve())).encode("utf-8")).hexdigest()
    ctypes.set_last_error(0)
    handle = create(None, "Global\\IPMediaTool.Runtime." + identity, 0, 0x00100000)  # SYNCHRONIZE
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    try:
        if error == 183:  # ERROR_ALREADY_EXISTS
            raise RuntimeError("The Windows runtime is already running for this account.")
        yield
    finally:
        close(handle)


def _token(value):
    """Validate the fixed-size authentication fields before hashing or comparing them."""
    if not isinstance(value, str) or TOKEN.fullmatch(value) is None:
        raise ConfigError("forbidden", "Invalid Windows runtime authentication message.", 403)
    return value


def _proof(key, role, challenge, nonce):
    """Bind each authentication proof to the role and both connection nonces."""
    return hmac.digest(bytes.fromhex(key), f"{role}:{challenge}:{nonce}".encode("ascii"), "sha256").hex()


async def authenticate_control(reader, writer, key):
    """Authenticate a local client before accepting its regular RPC frame."""
    challenge = secrets.token_hex(32)
    await write_frame(writer, {"challenge": challenge})
    answer = await read_frame(reader, AUTH_TIMEOUT)
    nonce = _token(answer.get("nonce"))
    if not hmac.compare_digest(_token(answer.get("proof")), _proof(key, "client", challenge, nonce)):
        raise ConfigError("forbidden", "Windows runtime client is not authorized.", 403)
    await write_frame(writer, {"proof": _proof(key, "server", challenge, nonce)})


def publish_worker_endpoint(path, server, key):
    """Write a loopback rendezvous within the current private worker directory."""
    with path.open("x", encoding="utf-8") as stream:
        json.dump({"port": server.sockets[0].getsockname()[1], "key": key}, stream)


def _endpoint_record(endpoint):
    """Read the bounded, regular Windows endpoint record and validate its fields."""
    info = endpoint.lstat()
    if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or not stat.S_ISREG(info.st_mode) or info.st_size > 1024:
        raise ConfigError("unsafe_path", "Invalid Windows runtime endpoint file.", 503)
    with endpoint.open("rb") as stream:
        record = decode_json(stream.read(1025), max_bytes=1024)
    if not isinstance(record, dict) or type(record.get("port")) is not int or not 1 <= record["port"] <= 65535:
        raise ConfigError("invalid_message", "Invalid Windows runtime endpoint.", 503)
    return record["port"], _token(record.get("key"))


async def open_worker_endpoint(path):
    """Authenticate a worker over localhost before sending the node's request."""
    port, key = await asyncio.to_thread(_endpoint_record, Path(path))
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        challenge = _token((await read_frame(reader, AUTH_TIMEOUT)).get("challenge"))
        nonce = secrets.token_hex(32)
        await write_frame(writer, {"nonce": nonce, "proof": _proof(key, "client", challenge, nonce)})
        response = await read_frame(reader, AUTH_TIMEOUT)
        if not hmac.compare_digest(_token(response.get("proof")), _proof(key, "server", challenge, nonce)):
            raise ConfigError("runtime_unavailable", "Windows worker could not be authenticated.", 503)
        return reader, writer
    except BaseException:
        writer.close()
        raise


def _read_auth(connection):
    """Read one small authentication object without accepting unbounded input."""
    from converter.runtime.client import receive_exact

    length, = SHARE_SIZE.unpack(receive_exact(connection, SHARE_SIZE.size))
    if not 0 < length <= 1024:
        raise ConfigError("invalid_message", "Invalid Windows runtime authentication frame.", 503)
    frame = decode_json(receive_exact(connection, length))
    if not isinstance(frame, dict):
        raise ConfigError("invalid_message", "Invalid Windows runtime authentication message.", 503)
    return frame


def connect_control(timeout):
    """Verify the peer using the current user's local rendezvous before sending RPC data."""
    port, key = _endpoint_record(runtime_directory() / "endpoint.json")
    connection = socket.create_connection(("127.0.0.1", port), timeout=AUTH_TIMEOUT)
    try:
        challenge = _token(_read_auth(connection).get("challenge"))
        nonce = secrets.token_hex(32)
        connection.sendall(encode_frame({"nonce": nonce, "proof": _proof(key, "client", challenge, nonce)}))
        response = _token(_read_auth(connection).get("proof"))
        if not hmac.compare_digest(response, _proof(key, "server", challenge, nonce)):
            raise ConfigError("runtime_unavailable", "Windows runtime server could not be authenticated.", 503)
        connection.settimeout(timeout)
        return connection
    except BaseException:
        connection.close()
        raise
