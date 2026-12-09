"""Submit the fixed systemd update action and report its state across web restarts."""

import os
from pathlib import Path
import subprocess
from threading import Lock
from time import monotonic_ns


REQUEST = Path("/run/ip-media-tool-update/request")
RESULT = REQUEST.with_name("result")
WATCHER = "ip-media-tool-update.path"
SERVICE = "ip-media-tool-update.service"
QUEUE_TIMEOUT_US = 15_000_000
SUBMIT_LOCK = Lock()


class UpdateError(Exception):
    """Carry a public update error and its HTTP status."""

    def __init__(self, message, status=503):
        """Keep system command output and filesystem paths out of the response."""
        super().__init__(message)
        self.status = status


def unit_properties(unit, *keys):
    """Read fixed systemd properties through an unprivileged, bounded query."""
    result = subprocess.run(
        ["/usr/bin/systemctl", "--no-pager", "show", *(f"--property={key}" for key in keys), unit],
        capture_output=True, text=True, check=True, timeout=3,
    )
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


def update_status():
    """Report the persisted request and systemd result using the host's monotonic clock."""
    try:
        watcher = unit_properties(WATCHER, "ActiveState")
        service = unit_properties(SERVICE, "LoadState", "ActiveState", "ExecMainStartTimestampMonotonic")
        with REQUEST.open("rb") as request:
            marker = request.read(21)
        requested_at = int(marker) if marker.isdigit() and len(marker) == 20 else 0
        started_at = int(service.get("ExecMainStartTimestampMonotonic", "0"))
        outcome, finished_at = recorded_result()
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"state": "unavailable", "can_start": False}

    available = watcher.get("ActiveState") == "active" and service.get("LoadState") == "loaded"
    if service.get("ActiveState") in {"activating", "active", "deactivating", "reloading"}:
        state = "running"
    elif outcome and finished_at >= max(requested_at, started_at):
        state = "succeeded" if outcome == "success" else "failed"
    elif requested_at > started_at:
        age = monotonic_ns() // 1000 - requested_at
        state = "queued" if 0 <= age < QUEUE_TIMEOUT_US and available else "failed"
    elif service.get("ActiveState") == "failed" or started_at:
        state = "failed"
    else:
        state = "idle" if available else "unavailable"
    return {"state": state, "can_start": available and state not in {"queued", "running"}}


def recorded_result():
    """Read the last boot-local result even after systemd unloads the oneshot unit."""
    try:
        with RESULT.open(encoding="ascii") as result:
            outcome, timestamp = result.read(100).split()
    except FileNotFoundError:
        return None, 0
    return outcome, int(timestamp)


def request_update(audit):
    """Close the fixed trigger once per accepted request without passing arguments to root."""
    with SUBMIT_LOCK:
        state = update_status()
        if state["state"] in {"queued", "running"}:
            raise UpdateError("Оновлення вже запущено.", 409)
        if not state["can_start"]:
            raise UpdateError("Служба оновлення недоступна. Перевірте ip-media-tool-update.path на сервері.")
        try:
            audit()
            descriptor = os.open(REQUEST, os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                marker = f"{monotonic_ns() // 1000:020d}".encode("ascii")
                if os.write(descriptor, marker) != len(marker):
                    raise OSError("Incomplete update trigger write")
            finally:
                os.close(descriptor)
        except OSError:
            raise UpdateError("Не вдалося передати запит службі оновлення.") from None
        return {"state": "queued", "can_start": False}
