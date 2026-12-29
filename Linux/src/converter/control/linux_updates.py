"""Resolve public Linux updates over Git HTTPS and inspect commit trees without checkout."""

import argparse
import base64
from functools import lru_cache
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

if __name__ == "__main__":
    # The installed updater invokes this file with isolated system Python.
    sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "src"))

from converter.updates.selection import REPOSITORY_NAME, entry_identity, object_id, update_rules


MAIN = "refs/heads/main"
TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9.-]+)?")


def repository_url(repository):
    """Accept only a public repository name on GitHub."""
    if not REPOSITORY_NAME.fullmatch(repository):
        raise ValueError("Invalid public GitHub repository.")
    return f"https://github.com/{repository}.git"


def git(*args, directory=None, timeout=25):
    """Run bounded, noninteractive Git commands with normal HTTPS certificate verification."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null", GIT_TERMINAL_PROMPT="0",
               GIT_ALLOW_PROTOCOL="https", LC_ALL="C")
    command = ["/usr/bin/git", "-c", "http.followRedirects=false", "-c", "http.lowSpeedLimit=1",
               "-c", "http.lowSpeedTime=10", *args]
    try:
        return subprocess.run(command, cwd=directory, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, check=True, timeout=timeout).stdout
    except subprocess.CalledProcessError as error:
        raise ValueError(error.stderr.decode("utf-8", errors="replace").strip()[:500] or "Git request failed.") from None


def resolve_revision(repository, tag=None):
    """Resolve main or a release tag, peeling an annotated tag to its commit."""
    if tag is not None and not TAG.fullmatch(tag):
        raise ValueError("Invalid release tag.")
    ref = MAIN if tag is None else f"refs/tags/{tag}"
    refs = (ref,) if tag is None else (ref, f"{ref}^{{}}")
    reply = git("ls-remote", "--exit-code", "--", repository_url(repository), *refs, directory="/", timeout=12)
    objects = {}
    for line in reply.decode("ascii").splitlines():
        revision, name = line.split("\t")
        if name not in refs or name in objects:
            raise ValueError("Unexpected Git reference.")
        objects[name] = object_id(revision)
    if ref not in objects:
        raise ValueError("Git reference is missing.")
    return objects.get(f"{ref}^{{}}", objects[ref])


def tree_entries(output):
    """Read Git's NUL-separated tree including symlinks, modes and gitlinks."""
    if output and not output.endswith(b"\0"):
        raise ValueError("Incomplete Git tree.")
    entries = {}
    for entry in output.split(b"\0")[:-1]:
        meta, path = entry.split(b"\t", 1)
        mode, kind, revision = meta.decode("ascii").split(" ")
        entries[os.fsdecode(path)] = {"mode": mode, "type": kind, "sha": object_id(revision)}
    return entries


@lru_cache(maxsize=8)
def select_linux_update(repository, installed, candidate):
    """Offer the pinned revision only when a manifest-scoped Linux path differs."""
    candidate = object_id(candidate)
    if installed is not None:
        installed = object_id(installed)
    if installed == candidate:
        return None
    with TemporaryDirectory(prefix="ip-media-update-git-") as directory:
        git("init", "--bare", "--quiet", "--template=", directory=directory)
        git("remote", "add", "origin", repository_url(repository), directory=directory)
        git("config", "remote.origin.promisor", "true", directory=directory)
        git("config", "remote.origin.partialclonefilter", "blob:none", directory=directory)
        revisions = (candidate, installed) if installed else (candidate,)
        git("fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-auto-gc",
            "--depth=1", "--filter=blob:none", "origin", *revisions, directory=directory)
        target = tree_entries(git("ls-tree", "-rz", "--full-tree", candidate, directory=directory))
        previous = tree_entries(git("ls-tree", "-rz", "--full-tree", installed, directory=directory)) if installed else {}

        def manifest_blob(path):
            """Supply the common manifest parser with the blob from the pinned Git tree."""
            revision = object_id(path.removeprefix("git/blobs/"))
            if int(git("cat-file", "-s", revision, directory=directory)) > 65536:
                raise ValueError("Update manifest exceeds 64 KiB.")
            content = git("cat-file", "blob", revision, directory=directory)
            return {"sha": revision, "encoding": "base64", "content": base64.b64encode(content).decode("ascii")}

        files, prefixes = update_rules(manifest_blob, target)
    for path in target.keys() | previous.keys():
        platforms = files.get(path)
        if platforms is None:
            platforms = next((scope for prefix, scope in prefixes if path.startswith(prefix)), ())
        if "linux" in platforms and entry_identity(target.get(path)) != entry_identity(previous.get(path)):
            return candidate
    return None


def main():
    """Resolve the same Linux target for the shell updater as for the web API."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository")
    parser.add_argument("installed", nargs="?", help="Select a Linux update against this SHA, or use none.")
    parser.add_argument("--tag")
    args = parser.parse_args()
    try:
        revision = resolve_revision(args.repository, args.tag)
        if args.installed is not None:
            revision = select_linux_update(args.repository, None if args.installed == "none" else args.installed, revision)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError) as error:
        parser.exit(1, f"Could not check the Linux update over Git HTTPS: {error}\n")
    print(revision or "none")


if __name__ == "__main__":
    main()
