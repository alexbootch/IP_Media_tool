"""Stage Windows application updates from the pinned Git main branch."""

import hashlib
import json
import logging
import os
from functools import lru_cache
from pathlib import Path
import shutil
import stat
from subprocess import SubprocessError
from threading import Lock, Thread
from time import monotonic
from uuid import uuid4

from converter.control.update import UpdateError
from converter.control.windows_update_git import GitSource
from converter.updates.selection import object_id


LOGGER = logging.getLogger("ip-media-tool.windows-update")
REPOSITORY = "alexbootch/IP_Media_tool"
SOURCE_DIRECTORIES = {"src", "frontend", "plugins", "schemas"}
EXTRA_FILES = {"LICENSE", "tools/install/ensure-windows-tls.ps1", "update-manifest.json"}
PLATFORM_SOURCE_PREFIXES = ("Windows/plugins/", "Windows/src/")
SETUP_FILES = {
    "packaging/windows/desktop/Program.cs", "packaging/windows/desktop/requirements.txt",
    "packaging/windows/desktop/setup.iss", "packaging/windows/desktop/mingit.json",
    "tools/install/install-windows-runtime.ps1", "tools/install/verify-windows-runtime.py",
}
MAX_EXTRACTED = 512 * 1024 * 1024
MAX_FILE = 32 * 1024 * 1024
CHECK_INTERVAL = 15
SETUP_REQUIRED = "Ця версія змінює лаунчер або базові компоненти Windows. Потрібен новий Setup.exe."


def source_path(path):
    """Recognize code and resources included in Windows releases."""
    return (path.partition("/")[0] in SOURCE_DIRECTORIES or path in EXTRA_FILES
            or path.startswith(PLATFORM_SOURCE_PREFIXES))


def windows_paths(tree, rules):
    """Apply the target manifest's exact rules and longest matching prefixes."""
    files, prefixes = rules
    return {path for path in tree if "windows" in (files[path] if path in files else
            next((scope for prefix, scope in prefixes if path.startswith(prefix)), ()))}


def update_files(previous, target, rules, setup_files):
    """Check base compatibility and build the scoped set of application files."""
    if any(target.get(path, {}).get("sha") != setup_files[path] for path in SETUP_FILES):
        raise UpdateError(SETUP_REQUIRED)
    eligible = {path for path in windows_paths(target.keys() | previous.keys(), rules) if source_path(path)}
    if not any(previous.get(path) != target.get(path) for path in eligible):
        return None
    files, spellings = {}, {}
    for path in sorted(eligible.intersection(target)):
        parts = path.split("/")
        item = target[path]
        if (any(part in {"", ".", ".."} or "\\" in part or os.path.isreserved(part) for part in parts)
                or item["type"] != "blob" or item["mode"] not in {"100644", "100755"}):
            raise ValueError(f"Invalid Windows source path: {path!r}")
        for index in range(1, len(parts) + 1):
            spelling = "/".join(parts[:index])
            if spellings.setdefault(spelling.casefold(), spelling) != spelling:
                raise ValueError(f"Conflicting Windows source path: {path!r}")
        files[path] = item["sha"]
    required = {"Windows/src/converter/control/windows_desktop.py", "frontend/web/app.html",
                "tools/install/ensure-windows-tls.ps1", "update-manifest.json"}
    if len(files) > 16000 or not required <= files.keys():
        raise ValueError("Windows source tree is incomplete or too large.")
    return files


def matches_blob(content, sha):
    """Check Git's blob identity for both local and downloaded source bytes."""
    digest = hashlib.sha1(f"blob {len(content)}\0".encode("ascii"))
    digest.update(content)
    return digest.hexdigest() == sha


def installed_file(root, relative):
    """Read one reusable source file without following a reparse point."""
    path = root
    try:
        for part in relative.split("/"):
            path /= part
            info = path.lstat()
            if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return None
        if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_FILE:
            return path.read_bytes()
    except FileNotFoundError:
        pass
    return None


def stage_sources(git, folder, current, release, previous, files):
    """Copy verified unchanged files and fetch the remaining Git blobs."""
    pending, total = {}, 0
    for relative, sha in files.items():
        if previous.get(relative, {}).get("sha") == sha:
            data = installed_file(current, relative)
            if data is not None and matches_blob(data, sha):
                target = release / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                total += len(data)
                if total > MAX_EXTRACTED:
                    raise ValueError("Windows source tree exceeds the supported size.")
                continue
        pending[relative] = sha
    git.fetch_blobs(folder, pending.values())
    for relative, sha in pending.items():
        size = int(git.run("cat-file", "-s", sha, directory=folder))
        total += size
        if size > MAX_FILE or total > MAX_EXTRACTED:
            raise ValueError("Windows source tree exceeds the supported size.")
        data = git.read_blob(folder, sha)
        if not matches_blob(data, sha):
            raise ValueError(f"Source file does not match the commit tree: {relative!r}")
        target = release / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return len(pending)


class WindowsUpdater:
    """Check the Windows branch on demand and stage one commit at a time."""

    def __init__(self, root, profile, handoff):
        """Track the running commit and the numeric slot understood by the launcher."""
        self.root = root
        self.build = int((root / "windows-build.txt").read_text(encoding="ascii").strip())
        self.revision = object_id((root / "windows-revision.txt").read_text(encoding="ascii").strip())
        self.setup_files = json.loads((root / "windows-setup-files.json").read_text(encoding="utf-8-sig"))
        if not isinstance(self.setup_files, dict) or set(self.setup_files) != SETUP_FILES:
            raise ValueError("The Windows setup manifest is missing or incompatible")
        for checksum in self.setup_files.values():
            object_id(checksum)
        executable = os.environ.get("IP_MEDIA_TOOL_UPDATE_GIT")
        self.git = GitSource(executable, REPOSITORY) if executable and Path(executable).is_file() else None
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
            return object_id(revision) if build == failed else None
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
            if self.git is None:
                raise UpdateError("Потрібен новий Setup.exe з компонентом MinGit для вебоновлень.")
            revision = self.git.head()
            target = revision if self._has_update(revision) else None
            state = "available" if target else "current"
            message = None
            if target and target == self._failed_revision:
                state = "failed"
                message = "Нова збірка не запустилася. Відновлено попередню версію. Подробиці в журналі лаунчера."
        except UpdateError as error:
            target, state, message = None, "failed", str(error)
        except (OSError, SubprocessError, ValueError, TypeError, KeyError):
            LOGGER.exception("Windows update check failed")
            target, state = None, "failed"
            message = "Не вдалося перевірити оновлення через Git HTTPS. Подробиці в журналі лаунчера."
        with self._lock:
            self._checked_at = monotonic()
            self._target, self._state, self._message = target, state, message

    @lru_cache(maxsize=8)
    def _has_update(self, revision):
        """Reuse the manifest decision while the remote head is unchanged."""
        if revision == self.revision:
            return False
        with self.git.snapshots(self.revision, revision) as (folder, previous, target):
            return update_files(previous, target, self.git.rules(folder, target), self.setup_files) is not None

    def _stage(self, revision):
        """Stage verified source and reuse the already installed Python dependencies."""
        build = self.build + 1
        bundle = f"{build}-{uuid4().hex}"
        release = self.directory / "releases" / bundle
        created = False
        try:
            with self.git.snapshots(self.revision, revision) as (folder, previous, target):
                files = update_files(previous, target, self.git.rules(folder, target), self.setup_files)
                if files is None:
                    raise UpdateError("Оновлень для Windows у цьому коміті немає.")
                for directory in (self.directory, release.parent):
                    directory.mkdir(exist_ok=True)
                    if directory.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        raise ValueError("Update directory must not be a reparse point")
                release.mkdir()
                created = True
                downloaded = stage_sources(self.git, folder, self.root, release, previous, files)
            shutil.copytree(self.root / "vendor", release / "vendor")
            shutil.copy2(self.root / "windows-setup-files.json", release / "windows-setup-files.json")
            (release / "windows-build.txt").write_text(str(build), encoding="ascii")
            (release / "windows-revision.txt").write_text(revision, encoding="ascii")
            (self.directory / "failed.txt").unlink(missing_ok=True)
            (self.directory / "pending-revision.txt").write_text(f"{build} {revision}", encoding="ascii")
            with self._lock:
                self._message = "Збірку перевірено. Застосунок зупиняє активні ноди й перезапускається."
            LOGGER.info("Windows code staged at %s: %s files downloaded, %s reused; installed runtime kept.",
                        revision, downloaded, len(files) - downloaded)
            self.handoff(bundle)
        except UpdateError as error:
            with self._lock:
                self._state = "failed"
                self._message = str(error)
        except (OSError, SubprocessError, ValueError, RuntimeError, TypeError, KeyError):
            LOGGER.exception("Windows update could not be staged")
            if created:
                shutil.rmtree(release, ignore_errors=True)
            with self._lock:
                self._state = "failed"
                self._message = "Оновлення не підготовлено. Поточна версія продовжує працювати."
