"""Stage verified Windows application releases without modifying the machine installation."""

from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import ssl
import stat
from threading import Lock, Thread
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

import truststore

from converter.control.update import UpdateError


LOGGER = logging.getLogger("ip-media-tool.windows-update")
REPOSITORY = "alexbootch/IP_Media_tool"
RELEASE = "windows-app-1.28.10"
ASSET_NAME = re.compile(r"IP-Media-Tool-Windows-Update-([1-9][0-9]{0,17})\.zip")
MAX_ARCHIVE = 128 * 1024 * 1024
MAX_EXTRACTED = 512 * 1024 * 1024
MAX_METADATA = 2 * 1024 * 1024
CHECK_INTERVAL = 60
CERTIFICATE_ERROR = "Windows не підтвердила сертифікат GitHub. Перевірте довірені сертифікати Windows і мережевий проксі."


@dataclass(frozen=True)
class ReleaseAsset:
    """GitHub metadata for one published application bundle."""

    build: int
    name: str
    size: int
    digest: str


class HTTPSRedirect(HTTPRedirectHandler):
    """Keep GitHub's release asset redirects within HTTPS."""

    def redirect_request(self, request, fp, code, message, headers, new_url):
        """Follow a redirect only when TLS verification can protect the destination."""
        if urlsplit(new_url).scheme != "https":
            raise HTTPError(request.full_url, code, "Expected an HTTPS redirect", headers, fp)
        return super().redirect_request(request, fp, code, message, headers, new_url)


def open_github(request, timeout):
    """Use Windows certificate-chain validation for the updater's HTTPS requests."""
    context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    opener = build_opener(HTTPSHandler(context=context), HTTPSRedirect())
    return opener.open(request, timeout=timeout)


def certificate_error(error):
    """Recognize certificate failures both directly and when wrapped by urllib."""
    return isinstance(getattr(error, "reason", error), ssl.SSLCertVerificationError)


def latest_release(build):
    """Select the highest compatible build with a published SHA-256 digest."""
    url = f"https://api.github.com/repos/{REPOSITORY}/releases/tags/{RELEASE}"
    request = Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "IP-Media-Tool"})
    try:
        with open_github(request, timeout=8) as response:
            body = response.read(MAX_METADATA + 1)
    except HTTPError as error:
        if error.code == 404:
            raise UpdateError(f"Канал оновлень Windows ще не опубліковано. На GitHub немає релізу {RELEASE}.") from None
        raise
    if len(body) > MAX_METADATA:
        raise ValueError("GitHub release metadata is too large")
    payload = json.loads(body)
    if payload.get("tag_name") != RELEASE or payload.get("draft") or not payload.get("published_at"):
        raise UpdateError(f"Канал оновлень Windows ще не опубліковано. Перевірте реліз {RELEASE} на GitHub.")
    assets = []
    for item in payload["assets"]:
        name = item["name"]
        match = ASSET_NAME.fullmatch(name)
        digest = item.get("digest") or ""
        size = item["size"]
        if (match and item["state"] == "uploaded"
                and isinstance(size, int) and 0 < size <= MAX_ARCHIVE
                and re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest)):
            assets.append(ReleaseAsset(int(match[1]), name, size, digest[7:].lower()))
    if not assets:
        raise UpdateError(f"У релізі {RELEASE} немає пакета оновлення Windows із дійсною контрольною сумою.")
    return max((asset for asset in assets if asset.build > build), key=lambda asset: asset.build, default=None)


def download(asset, destination):
    """Download only the selected GitHub asset and verify its exact length and digest."""
    url = f"https://github.com/{REPOSITORY}/releases/download/{RELEASE}/{asset.name}"
    request = Request(url, headers={"User-Agent": "IP-Media-Tool"})
    digest = hashlib.sha256()
    size = 0
    deadline = monotonic() + 180
    with open_github(request, timeout=10) as response, destination.open("xb") as target:
        while chunk := response.read(256 * 1024):
            size += len(chunk)
            if size > asset.size or monotonic() >= deadline:
                raise ValueError("Windows update exceeded its download limit")
            digest.update(chunk)
            target.write(chunk)
    if size != asset.size or digest.hexdigest() != asset.digest:
        raise ValueError("Windows update SHA-256 or size did not match GitHub")


def unpack(archive_path, root, build):
    """Extract regular files under a new directory and require a complete application bundle."""
    with ZipFile(archive_path) as archive:
        entries = archive.infolist()
        if len(entries) > 16000 or sum(entry.file_size for entry in entries) > MAX_EXTRACTED:
            raise ValueError("Windows update archive exceeds the supported size")
        for entry in entries:
            parts = entry.filename.rstrip("/").split("/")
            if ("\\" in entry.filename or any(part in {"", ".", ".."} or os.path.isreserved(part) for part in parts)
                    or stat.S_ISLNK(entry.external_attr >> 16)):
                raise ValueError("Invalid path in Windows update archive")
            target = root.joinpath(*parts)
            if entry.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(entry) as source, target.open("xb") as destination:
                    shutil.copyfileobj(source, destination)
    required = ("src/converter/control/windows_desktop.py", "frontend/web/app.html", "tools/install/ensure-windows-tls.ps1")
    if (root.joinpath("windows-build.txt").read_text(encoding="ascii").strip() != str(build)
            or not all(root.joinpath(path).is_file() for path in required)
            or not all(root.joinpath(path).is_dir() for path in ("vendor", "plugins", "schemas"))):
        raise ValueError("Windows update bundle is incomplete or has the wrong build number")


class WindowsUpdater:
    """Check release metadata on demand and stage one update at a time."""

    def __init__(self, root, profile, handoff):
        """Track the running build and send completed staging to the desktop launcher."""
        self.build = int((root / "windows-build.txt").read_text(encoding="ascii").strip())
        self.directory = profile / "updates"
        self.handoff = handoff
        self._lock = Lock()
        self._checked_at = -CHECK_INTERVAL
        self._state = "idle"
        self._asset = None
        self._message = None
        self._failed_build = self._read_failed_build()

    def _read_failed_build(self):
        """Read a launcher rollback marker for display after the old build restarts."""
        try:
            return int((self.directory / "failed.txt").read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            return None

    def status(self):
        """Return immediately and check GitHub in the background when the cached result expires."""
        with self._lock:
            if self._state in {"idle", "current", "available", "failed"} and monotonic() - self._checked_at >= CHECK_INTERVAL:
                self._state = "checking"
                Thread(target=self._check, name="windows-update-check", daemon=True).start()
            return self._snapshot()

    def start(self, audit):
        """Audit and start a single verified download without interrupting the running app."""
        with self._lock:
            if self._state not in {"available", "failed"} or self._asset is None:
                raise UpdateError("Немає доступного оновлення або перевірка вже триває.", 409)
            audit()
            self._state = "running"
            self._message = "Завантажуємо й перевіряємо нову версію. Активні ноди ще працюють."
            Thread(target=self._stage, args=(self._asset,), name="windows-update-download", daemon=True).start()
            return self._snapshot()

    def _snapshot(self):
        """Build the existing web update response while holding the updater lock."""
        return {
            "platform": "windows", "revision": str(self.build), "state": self._state,
            "can_start": self._asset is not None and self._state in {"available", "failed"},
            "message": self._message, "target_revision": str(self._asset.build) if self._asset else None,
        }

    def _check(self):
        """Refresh compatible releases without converting network errors into an up-to-date result."""
        try:
            asset = latest_release(self.build)
            state = "available" if asset else "current"
            message = None
            if asset and asset.build == self._failed_build:
                state = "failed"
                message = "Нова збірка не запустилася. Відновлено попередню версію. Подробиці в журналі лаунчера."
        except UpdateError as error:
            asset, state, message = None, "failed", str(error)
        except (OSError, ValueError, TypeError, KeyError) as error:
            LOGGER.exception("Windows update check failed")
            asset, state = None, "failed"
            message = CERTIFICATE_ERROR if certificate_error(error) else "Не вдалося перевірити оновлення на GitHub."
        with self._lock:
            self._checked_at = monotonic()
            self._asset, self._state, self._message = asset, state, message

    def _stage(self, asset):
        """Prepare a private release directory, then hand it off for a graceful restart."""
        bundle = f"{asset.build}-{uuid4().hex}"
        archive = self.directory / f"{bundle}.zip"
        release = self.directory / "releases" / bundle
        created = False
        try:
            for directory in (self.directory, release.parent):
                directory.mkdir(exist_ok=True)
                if directory.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError("Update directory must not be a reparse point")
            release.mkdir()
            created = True
            download(asset, archive)
            unpack(archive, release, asset.build)
            with self._lock:
                self._message = "Збірку перевірено. Застосунок зупиняє активні ноди й перезапускається."
            self.handoff(bundle)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, BadZipFile) as error:
            LOGGER.exception("Windows update could not be staged")
            if created:
                shutil.rmtree(release, ignore_errors=True)
            with self._lock:
                self._state = "failed"
                self._message = (CERTIFICATE_ERROR if certificate_error(error)
                                 else "Оновлення не підготовлено. Поточна версія продовжує працювати.")
        finally:
            try:
                if created:
                    archive.unlink(missing_ok=True)
            except OSError:
                LOGGER.warning("Could not remove the Windows update download", exc_info=True)
