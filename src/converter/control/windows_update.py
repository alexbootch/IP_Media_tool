"""Update the per-user Windows application from a compatible commit of main."""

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
from converter.updates.selection import select_update


LOGGER = logging.getLogger("ip-media-tool.windows-update")
REPOSITORY = "alexbootch/IP_Media_tool"
CHANNEL = "main"
GIT_ID = re.compile(r"[0-9a-f]{40}")
SOURCE_DIRECTORIES = {"src", "frontend", "plugins", "schemas"}
EXTRA_FILES = {"LICENSE", "tools/install/ensure-windows-tls.ps1", "update-manifest.json"}
PLATFORM_SOURCE_PREFIXES = ("Windows/plugins/", "Windows/src/")
SETUP_FILES = {
    "packaging/windows/desktop/Program.cs", "packaging/windows/desktop/requirements.txt",
    "tools/install/install-windows-runtime.ps1",
}
MAX_ARCHIVE = 128 * 1024 * 1024
MAX_EXTRACTED = 512 * 1024 * 1024
MAX_METADATA = 2 * 1024 * 1024
CHECK_INTERVAL = 15
CERTIFICATE_ERROR = "Windows не підтвердила сертифікат GitHub. Перевірте довірені сертифікати Windows і мережевий проксі."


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


def github_json(path):
    """Read bounded metadata from the configured public GitHub repository."""
    request = Request(
        f"https://api.github.com/repos/{REPOSITORY}/{path}",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "IP-Media-Tool", "Cache-Control": "no-cache"},
    )
    with open_github(request, timeout=8) as response:
        body = response.read(MAX_METADATA + 1)
    if len(body) > MAX_METADATA:
        raise ValueError("GitHub metadata is too large")
    return json.loads(body)


def git_id(value):
    """Require a full Git object ID before using it in a URL or an integrity check."""
    if not isinstance(value, str) or not GIT_ID.fullmatch(value):
        raise ValueError("Invalid Git object ID")
    return value


def latest_revision():
    """Resolve the current Windows branch head to an immutable commit."""
    return git_id(github_json(f"git/ref/heads/{CHANNEL}")["object"]["sha"])


def source_tree(revision, setup_files):
    """Read the commit's source manifest and check that it can use the installed base."""
    commit = github_json(f"git/commits/{revision}")
    if commit.get("sha") != revision:
        raise ValueError("GitHub returned a different commit")
    tree_id = git_id(commit["tree"]["sha"])
    tree = github_json(f"git/trees/{tree_id}?recursive=1")
    if tree.get("sha") != tree_id or tree.get("truncated") is not False:
        raise ValueError("GitHub returned an incomplete source tree")
    objects = {item["path"]: item for item in tree["tree"]}
    for path in SETUP_FILES:
        if objects.get(path, {}).get("sha") != setup_files[path]:
            raise UpdateError("Ця версія змінює лаунчер або залежності Windows. Потрібен новий Setup.exe.")

    files = {}
    for path, item in objects.items():
        if (path.partition("/")[0] not in SOURCE_DIRECTORIES and path not in EXTRA_FILES
                and not path.startswith(PLATFORM_SOURCE_PREFIXES)):
            continue
        if item["type"] == "tree":
            continue
        size = item.get("size")
        if item["type"] != "blob" or item["mode"] not in {"100644", "100755"} or not isinstance(size, int) or size < 0:
            raise ValueError("Unsupported file in Windows source tree")
        files[path] = (git_id(item["sha"]), size)
    if not files or len(files) > 16000 or sum(size for _, size in files.values()) > MAX_EXTRACTED:
        raise ValueError("Windows source tree exceeds the supported size")
    return files


def download(revision, destination):
    """Download the source archive for the exact commit, within a size and time limit."""
    url = f"https://api.github.com/repos/{REPOSITORY}/zipball/{revision}"
    request = Request(url, headers={"User-Agent": "IP-Media-Tool"})
    size = 0
    deadline = monotonic() + 180
    with open_github(request, timeout=10) as response, destination.open("xb") as target:
        while chunk := response.read(256 * 1024):
            size += len(chunk)
            if size > MAX_ARCHIVE or monotonic() >= deadline:
                raise ValueError("Windows source update exceeded its download limit")
            target.write(chunk)


def unpack(archive_path, root, files):
    """Extract only application files whose Git blob IDs match the commit tree."""
    remaining = dict(files)
    archive_root = None
    with ZipFile(archive_path) as archive:
        entries = archive.infolist()
        if len(entries) > 16000:
            raise ValueError("Windows source archive has too many entries")
        for entry in entries:
            prefix, separator, path = entry.filename.partition("/")
            if entry.is_dir() or not separator or path not in files:
                continue
            if archive_root is None:
                archive_root = prefix
            parts = path.split("/")
            if (prefix != archive_root or "\\" in path
                    or any(part in {"", ".", ".."} or os.path.isreserved(part) for part in parts)
                    or stat.S_ISLNK(entry.external_attr >> 16) or path not in remaining):
                raise ValueError("Invalid or duplicate path in Windows source archive")
            expected, size = remaining.pop(path)
            if entry.file_size != size:
                raise ValueError("Source file size does not match the commit tree")
            target = root.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha1(f"blob {size}\0".encode("ascii"))
            with archive.open(entry) as source, target.open("xb") as destination:
                while chunk := source.read(256 * 1024):
                    digest.update(chunk)
                    destination.write(chunk)
            if digest.hexdigest() != expected:
                raise ValueError("Source file does not match the commit tree")
    platform_desktop = "Windows/src/converter/control/windows_desktop.py"
    desktop = platform_desktop if platform_desktop in files else "src/converter/control/windows_desktop.py"
    required = (desktop, "frontend/web/app.html", "tools/install/ensure-windows-tls.ps1")
    if (remaining or not all(root.joinpath(path).is_file() for path in required)
            or not all(root.joinpath(path).is_dir() for path in SOURCE_DIRECTORIES)):
        raise ValueError("Windows source archive is incomplete")


class WindowsUpdater:
    """Check the Windows branch on demand and stage one commit at a time."""

    def __init__(self, root, profile, handoff):
        """Track the running commit and the numeric slot understood by the launcher."""
        self.root = root
        self.build = int((root / "windows-build.txt").read_text(encoding="ascii").strip())
        self.revision = git_id((root / "windows-revision.txt").read_text(encoding="ascii").strip())
        self.setup_files = json.loads((root / "windows-setup-files.json").read_text(encoding="utf-8-sig"))
        if not isinstance(self.setup_files, dict) or set(self.setup_files) != SETUP_FILES:
            raise ValueError("The Windows setup manifest is missing or incompatible")
        for checksum in self.setup_files.values():
            git_id(checksum)
        self.directory = profile / "updates"
        self.handoff = handoff
        self._lock = Lock()
        self._checked_at = -CHECK_INTERVAL
        self._state = "idle"
        self._target = None
        self._message = None
        self._failed_revision = self._read_failed_revision()

    def _read_failed_revision(self):
        """Read a launcher rollback marker for display after the old build restarts."""
        try:
            failed = (self.directory / "failed.txt").read_text(encoding="ascii").strip()
            build, revision = (self.directory / "pending-revision.txt").read_text(encoding="ascii").split()
            return git_id(revision) if build == failed else None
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
            if self._state not in {"available", "failed"} or self._target is None:
                raise UpdateError("Немає доступного оновлення або перевірка вже триває.", 409)
            audit()
            self._state = "running"
            self._message = "Завантажуємо й перевіряємо нову версію. Активні ноди ще працюють."
            Thread(target=self._stage, args=(self._target,), name="windows-update-download", daemon=True).start()
            return self._snapshot()

    def _snapshot(self):
        """Build the existing web update response while holding the updater lock."""
        return {
            "platform": "windows", "revision": self.revision, "state": self._state,
            "can_start": self._target is not None and self._state in {"available", "failed"},
            "message": self._message, "target_revision": self._target,
        }

    def _check(self):
        """Offer the main revision when its Windows or common files have changed."""
        try:
            revision = latest_revision()
            target = select_update("windows", self.revision, revision, github_json)
            state = "available" if target else "current"
            message = None
            if target and target == self._failed_revision:
                state = "failed"
                message = "Нова збірка не запустилася. Відновлено попередню версію. Подробиці в журналі лаунчера."
        except (OSError, ValueError, TypeError, KeyError) as error:
            LOGGER.exception("Windows update check failed")
            target, state = None, "failed"
            message = CERTIFICATE_ERROR if certificate_error(error) else "Не вдалося перевірити оновлення на GitHub."
        with self._lock:
            self._checked_at = monotonic()
            self._target, self._state, self._message = target, state, message

    def _stage(self, revision):
        """Stage verified source and reuse the already installed Python dependencies."""
        build = self.build + 1
        bundle = f"{build}-{uuid4().hex}"
        archive = self.directory / f"{bundle}.zip"
        release = self.directory / "releases" / bundle
        created = False
        try:
            files = source_tree(revision, self.setup_files)
            for directory in (self.directory, release.parent):
                directory.mkdir(exist_ok=True)
                if directory.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError("Update directory must not be a reparse point")
            release.mkdir()
            created = True
            download(revision, archive)
            unpack(archive, release, files)
            shutil.copytree(self.root / "vendor", release / "vendor")
            shutil.copy2(self.root / "windows-setup-files.json", release / "windows-setup-files.json")
            (release / "windows-build.txt").write_text(str(build), encoding="ascii")
            (release / "windows-revision.txt").write_text(revision, encoding="ascii")
            (self.directory / "failed.txt").unlink(missing_ok=True)
            (self.directory / "pending-revision.txt").write_text(f"{build} {revision}", encoding="ascii")
            with self._lock:
                self._message = "Збірку перевірено. Застосунок зупиняє активні ноди й перезапускається."
            self.handoff(bundle)
        except UpdateError as error:
            with self._lock:
                self._state = "failed"
                self._message = str(error)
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
