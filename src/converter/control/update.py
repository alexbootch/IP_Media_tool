"""Submit the fixed systemd update action and report its state across web restarts."""

import os
from pathlib import Path
import subprocess
from threading import Lock, Thread
from time import monotonic, monotonic_ns

from converter.updates.selection import REPOSITORY, linux_github_json, select_update


REQUEST = Path("/run/ip-media-tool-update/request")
RESULT = REQUEST.with_name("result")
WATCHER = "ip-media-tool-update.path"
SERVICE = "ip-media-tool-update.service"
QUEUE_TIMEOUT_US = 15_000_000
SUBMIT_LOCK = Lock()
CHECK_INTERVAL = 30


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


class LinuxUpdateAvailability:
    """Cache one background platform check while keeping status requests responsive."""

    def __init__(self):
        """Initialize a detached snapshot for the current web process."""
        self.lock = Lock()
        self.checked = 0
        self.checking = False
        self.target = None
        self.failed = False

    def snapshot(self, installed):
        """Return the latest scope check and refresh it once its cache expires."""
        with self.lock:
            if not self.checking and (not self.checked or monotonic() - self.checked >= CHECK_INTERVAL):
                self.checking = True
                Thread(target=self.check, args=(installed,), name="linux-update-check", daemon=True).start()
            if self.checking:
                return {"state": "checking", "can_start": False}
            if self.failed:
                return {"state": "failed", "can_start": False,
                        "message": "Не вдалося перевірити оновлення Linux на GitHub."}
            return {"state": "available" if self.target else "current", "can_start": self.target is not None,
                    "target_revision": self.target}

    def check(self, installed):
        """Resolve main and compare its Linux files outside the status request."""
        repository = os.environ.get("IP_MEDIA_TOOL_REPOSITORY", REPOSITORY)

        def read_json(path):
            """Read GitHub metadata for the same repository as the Linux updater."""
            return linux_github_json(repository, path)

        try:
            revision = read_json("git/ref/heads/main")["object"]["sha"]
            target = select_update("linux", installed, revision, read_json)
            failed = False
        except (OSError, ValueError, TypeError, KeyError):
            target, failed = None, True
        with self.lock:
            self.target, self.failed = target, failed
            self.checked = monotonic()
            self.checking = False


LINUX_AVAILABILITY = LinuxUpdateAvailability()


def update_status(revision):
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
    if not available or state in {"queued", "running"}:
        return {"state": state if available else "unavailable", "can_start": False}
    result = LINUX_AVAILABILITY.snapshot(revision)
    if state == "failed" and result["state"] == "available":
        result["state"] = "failed"
    return result


def recorded_result():
    """Read the last boot-local result even after systemd unloads the oneshot unit."""
    try:
        with RESULT.open(encoding="ascii") as result:
            outcome, timestamp = result.read(100).split()
    except FileNotFoundError:
        return None, 0
    return outcome, int(timestamp)


def request_update(audit, revision):
    """Close the fixed trigger once per accepted request without passing arguments to root."""
    with SUBMIT_LOCK:
        state = update_status(revision)
        if state["state"] in {"queued", "running"}:
            raise UpdateError("Оновлення вже запущено.", 409)
        if not state["can_start"]:
            if state["state"] == "unavailable":
                raise UpdateError("Служба оновлення недоступна. Перевірте ip-media-tool-update.path на сервері.")
            raise UpdateError("Оновлення для Linux немає або перевірка ще триває.", 409)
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
