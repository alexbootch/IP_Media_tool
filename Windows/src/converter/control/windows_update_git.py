"""Read pinned Git snapshots and source blobs with the bundled Windows Git client."""

import base64
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from converter.updates.selection import object_id, update_rules


class GitSource:
    """Use MinGit over HTTPS with Windows certificate validation."""

    def __init__(self, executable, repository):
        """Point to the Setup-owned executable and the public remote."""
        self.executable = Path(executable)
        self.remote = f"https://github.com/{repository}.git"

    def run(self, *args, directory=None, timeout=30, data=None):
        """Run Git privately without user configuration, prompts or credential helpers."""
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
                   GIT_ALLOW_PROTOCOL="https", LC_ALL="C")
        command = [str(self.executable), "-c", "http.sslBackend=schannel", "-c", "http.sslVerify=true",
                   "-c", "http.followRedirects=false", "-c", "http.lowSpeedLimit=1", "-c", "http.lowSpeedTime=10",
                   "-c", "credential.helper=", *args]
        input_options = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
        try:
            return subprocess.run(command, cwd=directory or self.executable.parent, env=env,
                                  capture_output=True, check=True, timeout=timeout,
                                  creationflags=subprocess.CREATE_NO_WINDOW, **input_options).stdout
        except subprocess.CalledProcessError as error:
            raise OSError(error.stderr.decode("utf-8", errors="replace").strip()[:500] or "Git request failed.") from None

    def head(self):
        """Resolve exactly the public main branch to a commit."""
        ref = "refs/heads/main"
        output = self.run("ls-remote", "--exit-code", "--", self.remote, ref, timeout=12)
        revision, actual = output.decode("ascii").strip().split("\t")
        if actual != ref:
            raise ValueError("Unexpected Git branch.")
        return object_id(revision)

    @contextmanager
    def snapshots(self, installed, candidate):
        """Fetch both commit trees in an isolated bare repository without checkout."""
        with TemporaryDirectory(prefix="ip-media-update-git-") as folder:
            self.run("init", "--bare", "--quiet", "--template=", directory=folder)
            self.run("remote", "add", "origin", self.remote, directory=folder)
            self.run("config", "remote.origin.promisor", "true", directory=folder)
            self.run("config", "remote.origin.partialclonefilter", "blob:none", directory=folder)
            self.run("fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-auto-gc",
                     "--depth=1", "--filter=blob:none", "origin", object_id(installed), object_id(candidate),
                     directory=folder)
            yield folder, self.tree(folder, installed), self.tree(folder, candidate)

    def tree(self, folder, revision):
        """Read blob IDs, modes and file names from NUL-delimited Git tree entries."""
        data = self.run("ls-tree", "-rz", "--full-tree", object_id(revision), directory=folder)
        if not data.endswith(b"\0"):
            raise ValueError("Empty or incomplete Git tree.")
        result = {}
        for item in data[:-1].split(b"\0"):
            metadata, path = item.split(b"\t", 1)
            mode, kind, sha = metadata.decode("ascii").split()
            result[path.decode("utf-8")] = {"sha": object_id(sha), "mode": mode, "type": kind}
        return result

    def rules(self, folder, tree):
        """Read the exact candidate manifest using the common rule validator."""
        def read_manifest(path):
            """Adapt one pinned Git blob to the common manifest reader."""
            sha = object_id(path.removeprefix("git/blobs/"))
            if int(self.run("cat-file", "-s", sha, directory=folder)) > 65536:
                raise ValueError("Update manifest exceeds 64 KiB.")
            content = self.read_blob(folder, sha)
            return {"sha": sha, "encoding": "base64", "content": base64.b64encode(content).decode("ascii")}

        return update_rules(read_manifest, tree)

    def fetch_blobs(self, folder, shas):
        """Fetch changed objects in batches, leaving unchanged blobs on the server."""
        ordered = sorted({object_id(sha) for sha in shas})
        for offset in range(0, len(ordered), 256):
            requested = "".join(f"{sha}\n" for sha in ordered[offset:offset + 256]).encode("ascii")
            self.run("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
                     "--no-auto-gc", "--filter=blob:none", "--stdin", "origin",
                     directory=folder, timeout=90, data=requested)

    def read_blob(self, folder, sha):
        """Read a blob whose identity was pinned by the candidate tree."""
        return self.run("cat-file", "blob", object_id(sha), directory=folder)
