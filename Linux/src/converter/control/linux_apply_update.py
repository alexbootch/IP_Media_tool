"""Stage an incremental Linux release and switch the active services."""

import argparse
import base64
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import signal
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.request import ProxyHandler, build_opener


ROOT = Path("/opt/ip-media-tool")
CURRENT = ROOT / "current"
RELEASES = ROOT / "releases"
STATE = Path("/var/lib/ip-media-tool/installed-revision")
LOCK = Path("/run/lock/ip-media-tool-install.lock")
UNITS = ("ip-media-tool-runtime.service", "ip-media-tool.service")
DEPENDENCY_FILES = {
    "tools/install/install-components.sh", "tools/install/ip-media-tool-gstreamer.sh",
}
MANAGED = {
    **{f"packaging/systemd/{unit}": (f"/etc/systemd/system/{unit}", 0o644)
       for unit in (*UNITS, "ip-media-tool-update.path", "ip-media-tool-update.service")},
    "packaging/systemd/ip-media-tool-update.tmpfiles.conf": ("/etc/tmpfiles.d/ip-media-tool-update.conf", 0o644),
    "packaging/logrotate/ip-media-tool": ("/etc/logrotate.d/ip-media-tool", 0o644),
    **{f"tools/install/{command}.sh": (f"/usr/local/sbin/{command}", 0o755)
       for command in ("ip-media-tool-admin", "ip-media-tool-update", "ip-media-tool-gstreamer")},
}


def command(*args, check=True, capture=False):
    """Run a local service-management command with bounded execution."""
    return subprocess.run(args, check=check, capture_output=capture, timeout=60)


def dependency_changes(paths, profile):
    """Check only dependency inputs relevant to this Ubuntu release."""
    return sorted(path for path in paths if path in DEPENDENCY_FILES
                  or path == f"packaging/ubuntu-{profile}.packages"
                  or path.startswith("packaging/gstreamer/linux-amd64/"))


def linux_paths(tree, rules):
    """Resolve the manifest's exact overrides and longest-prefix scopes."""
    files, prefixes = rules
    return {path for path in tree if "linux" in (files[path] if path in files else
            next((scope for prefix, scope in prefixes if path.startswith(prefix)), ()))}


def release_delta(before, after, before_rules, after_rules):
    """Return changed target entries and formerly managed paths to remove."""
    old_paths, new_paths = linux_paths(before, before_rules), linux_paths(after, after_rules)
    changed = {path: after[path] for path in sorted(new_paths)
               if path not in old_paths or before[path] != after[path]}
    return changed, sorted(old_paths - new_paths)


def safe_path(root, name):
    """Reject unsafe Git paths and symlink parents before writing stage files."""
    path = PurePosixPath(name)
    if path.is_absolute() or not path.parts or str(path) != name or ".." in path.parts:
        raise ValueError(f"Invalid Git path: {name!r}")
    result = root.joinpath(*path.parts)
    if any(parent.is_symlink() for parent in result.parents if parent != root):
        raise ValueError(f"Unsafe parent for Git path: {name!r}")
    return result


def remove_staged(path):
    """Remove a tracked staged entry without descending through directories."""
    if path.is_dir() and not path.is_symlink():
        path.rmdir()
    else:
        path.unlink(missing_ok=True)


def git_delta(repository, current, revision, stage, baseline):
    """Fetch the two snapshots and materialize only changed Linux blobs."""
    from converter.control.linux_updates import git, repository_url, tree_entries
    from converter.updates.selection import object_id, update_rules

    object_id(current)
    object_id(revision)
    with TemporaryDirectory(prefix="git-", dir=stage.parent) as directory:
        git("init", "--bare", "--quiet", "--template=", directory=directory)
        git("remote", "add", "origin", repository_url(repository), directory=directory)
        git("config", "remote.origin.promisor", "true", directory=directory)
        git("config", "remote.origin.partialclonefilter", "blob:none", directory=directory)
        git("fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-auto-gc",
            "--depth=1", "--filter=blob:none", "origin", current, revision, directory=directory)
        before = tree_entries(git("ls-tree", "-rz", "--full-tree", current, directory=directory))
        after = tree_entries(git("ls-tree", "-rz", "--full-tree", revision, directory=directory))

        def read_manifest(path):
            """Pass a pinned manifest blob to the existing manifest validator."""
            sha = object_id(path.removeprefix("git/blobs/"))
            if int(git("cat-file", "-s", sha, directory=directory)) > 65536:
                raise ValueError("Update manifest exceeds 64 KiB.")
            content = git("cat-file", "blob", sha, directory=directory)
            return {"sha": sha, "encoding": "base64", "content": base64.b64encode(content).decode("ascii")}

        changed, removed = release_delta(before, after, update_rules(read_manifest, before), update_rules(read_manifest, after))
        if not changed and not removed:
            return set()
        for name, entry in changed.items():
            if entry["type"] != "blob" or entry["mode"] not in {"100644", "100755"}:
                raise ValueError(f"Unsupported Linux release entry: {name!r}")
        blobs = sorted({entry["sha"] for entry in changed.values()})
        for offset in range(0, len(blobs), 256):
            git("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
                "--no-auto-gc", "--filter=blob:none", "origin", *blobs[offset:offset + 256], directory=directory)
        shutil.copytree(baseline, stage, symlinks=True, copy_function=os.link,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for name in sorted(removed, key=lambda path: (-path.count("/"), path)):
            remove_staged(safe_path(stage, name))
        for name, entry in changed.items():
            path = safe_path(stage, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            remove_staged(path)
            content = git("cat-file", "blob", entry["sha"], directory=directory)
            path.write_bytes(content)
            path.chmod(0o755 if entry["mode"] == "100755" else 0o644)
    return set(changed) | set(removed)


def active(unit):
    """Check whether a managed service is running."""
    return command("systemctl", "is-active", "--quiet", unit, check=False).returncode == 0


def ready(unit):
    """Wait for the restored runtime socket or web health endpoint."""
    deadline = monotonic() + 25
    opener = build_opener(ProxyHandler({}))
    while monotonic() < deadline:
        pid = command("systemctl", "show", "--value", "--property=MainPID", unit, capture=True).stdout.strip()
        if active(unit) and pid.isdigit() and int(pid):
            try:
                values = dict(item.split(b"=", 1) for item in Path(f"/proc/{int(pid)}/environ").read_bytes().split(b"\0")
                              if b"=" in item)
                if unit == UNITS[0]:
                    path = os.fsdecode(values.get(b"IP_MEDIA_TOOL_RUNTIME_SOCKET", b"/run/ip-media-tool/runtime.sock"))
                    if stat.S_ISSOCK(os.stat(path).st_mode):
                        return
                else:
                    host = values.get(b"IP_MEDIA_TOOL_BIND", b"0.0.0.0").decode()
                    host = "127.0.0.1" if host in {"0.0.0.0", ""} else "::1" if host == "::" else host
                    host = f"[{host}]" if ":" in host else host
                    port = int(values.get(b"IP_MEDIA_TOOL_PORT", b"8080"))
                    with opener.open(f"http://{host}:{port}/healthz", timeout=2) as response:
                        if json.load(response).get("application") == "IP_Media_tool":
                            return
            except (OSError, ValueError):
                pass
        sleep(1)
    raise ValueError(f"{unit} did not become ready.")


def atomic_file(path, data, mode):
    """Replace a managed file without exposing partially written contents."""
    with TemporaryDirectory(prefix=".update-", dir=path.parent) as temporary:
        source = Path(temporary) / "file"
        source.write_bytes(data)
        source.chmod(mode)
        source.replace(path)


def switch_release(link):
    """Atomically switch the current release symlink."""
    with TemporaryDirectory(prefix=".update-", dir=CURRENT.parent) as temporary:
        pointer = Path(temporary) / "current"
        pointer.symlink_to(link)
        pointer.replace(CURRENT)


def activate(stage, revision, paths, profile):
    """Install changed service files, switch releases and roll back on failure."""
    release = RELEASES / revision
    previous = os.readlink(CURRENT)
    previous_state = STATE.read_bytes()
    if release.exists() or release.is_symlink():
        raise ValueError(f"Release path already exists: {release}")
    writes, backups = {}, {}
    for name in sorted(paths & MANAGED.keys()):
        target, mode = MANAGED[name]
        if name.endswith("ip-media-tool-gstreamer.sh") and profile != "26.04":
            continue
        source, target = safe_path(stage, name), Path(target)
        if not source.is_file() or source.is_symlink() or target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError(f"Managed deployment file requires manual review: {name}")
        writes[target] = (source.read_bytes(), mode)
        if target.exists():
            backups[target] = (target.read_bytes(), stat.S_IMODE(target.stat().st_mode))
    reload_units = any(path.parent == Path("/etc/systemd/system") for path in writes)
    tmpfiles = Path("/etc/tmpfiles.d/ip-media-tool-update.conf")
    running = [unit for unit in UNITS if active(unit)]
    written = []
    stage.rename(release)
    try:
        for unit in reversed(running):
            command("systemctl", "stop", unit)
        for path, (data, mode) in writes.items():
            written.append(path)
            atomic_file(path, data, mode)
        if tmpfiles in written:
            command("systemd-tmpfiles", "--create", str(tmpfiles))
        switch_release(release)
        if reload_units:
            command("systemctl", "daemon-reload")
        for unit in running:
            command("systemctl", "start", unit)
            ready(unit)
        atomic_file(STATE, f"{revision}\nmain\n".encode(), 0o644)
    except BaseException:
        print("Code update failed; restoring the previous release.", file=sys.stderr)
        if CURRENT.is_symlink() and CURRENT.resolve() == release:
            for unit in reversed(running):
                command("systemctl", "stop", unit)
            switch_release(previous)
        for path in reversed(written):
            if path in backups:
                atomic_file(path, *backups[path])
            else:
                path.unlink(missing_ok=True)
        if reload_units:
            command("systemctl", "daemon-reload")
        if STATE.read_bytes() != previous_state:
            atomic_file(STATE, previous_state, 0o644)
        for unit in running:
            command("systemctl", "start", unit)
        shutil.rmtree(release)
        raise


@contextmanager
def installation_lock():
    """Exclude concurrent installs and other update requests during activation."""
    lock = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield lock
    finally:
        os.close(lock)


def apply_update(repository, revision, profile, expected):
    """Apply the Linux code delta or invoke dependency preparation when its inputs changed."""
    from converter.updates.selection import object_id

    object_id(revision)
    if profile not in {"24.04", "26.04"} or os.geteuid() != 0:
        raise ValueError("Run the Linux updater as root on Ubuntu 24.04 or 26.04.")
    os.umask(0o022)
    with installation_lock() as lock:
        current = object_id(STATE.read_text(encoding="ascii").splitlines()[0])
        if expected and current != expected:
            raise ValueError("The installed revision changed. Check for updates again.")
        baseline = RELEASES / current
        if not CURRENT.is_symlink() or CURRENT.resolve() != baseline or baseline.resolve() != baseline or baseline.stat().st_uid != 0:
            raise ValueError("The active release does not match the installed revision.")
        if current == revision:
            return
        with TemporaryDirectory(prefix=".update-", dir=RELEASES) as temporary:
            stage = Path(temporary) / "source"
            paths = git_delta(repository, current, revision, stage, baseline)
            if not paths:
                print("No Linux update available on main.")
                return
            print(f"Linux update: {len(paths)} changed or removed files.", flush=True)
            dependencies = dependency_changes(paths, profile)
            if dependencies:
                print("Dependency inputs changed: " + ", ".join(dependencies), flush=True)
                generated = stage / "lib"
                if generated.is_dir() and not generated.is_symlink():
                    shutil.rmtree(generated)
                env = {**os.environ, "IP_MEDIA_TOOL_REPOSITORY": repository, "IP_MEDIA_TOOL_UPDATE_LOCK_FD": str(lock)}
                subprocess.run(["bash", str(stage / "install.sh"), "--revision", revision,
                                "--restart-running", "--prepared-source", str(stage)],
                               check=True, pass_fds=(lock,), env=env)
            else:
                activate(stage, revision, paths, profile)
                print(f"Linux code updated to {revision}.")


def terminate(signum, frame):
    """Run the activation rollback when the updater receives a stop signal."""
    raise SystemExit(128 + signum)


def main():
    """Load the installed Git transport and apply the pinned target."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository")
    parser.add_argument("revision")
    parser.add_argument("profile")
    parser.add_argument("--expected")
    args = parser.parse_args()
    sys.path.insert(0, str(CURRENT.resolve() / "src"))
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    try:
        apply_update(args.repository, args.revision, args.profile, args.expected)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError) as error:
        parser.exit(1, f"Linux update failed: {error}\n")


if __name__ == "__main__":
    main()
