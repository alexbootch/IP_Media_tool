"""Select a platform update from complete Git snapshots and the target manifest."""

import argparse
import base64
import json
import re
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


PLATFORMS = {"linux", "windows"}
OBJECT_ID = re.compile(r"[0-9a-f]{40}")
REPOSITORY = "alexbootch/IP_Media_tool"
REPOSITORY_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
MAX_RESPONSE = 4 * 1024 * 1024


def object_id(value):
    """Reject values that cannot identify a Git snapshot."""
    if not isinstance(value, str) or not OBJECT_ID.fullmatch(value):
        raise ValueError("Invalid Git object ID")
    return value


def commit_tree(read_json, revision):
    """Get the complete entry map for one verified commit."""
    revision = object_id(revision)
    commit = read_json(f"git/commits/{revision}")
    if commit["sha"] != revision:
        raise ValueError("GitHub returned a different commit")
    tree_id = object_id(commit["tree"]["sha"])
    tree = read_json(f"git/trees/{tree_id}?recursive=1")
    if tree["sha"] != tree_id or tree["truncated"] is not False:
        raise ValueError("GitHub returned an incomplete source tree")
    return {item["path"]: item for item in tree["tree"] if item["type"] != "tree"}


def update_rules(read_json, tree):
    """Read update eligibility from the manifest in the pinned target snapshot."""
    entry = tree["update-manifest.json"]
    if entry["type"] != "blob" or entry["mode"] not in {"100644", "100755"}:
        raise ValueError("Invalid update manifest entry")
    blob_id = object_id(entry["sha"])
    blob = read_json(f"git/blobs/{blob_id}")
    if blob["sha"] != blob_id or blob["encoding"] != "base64":
        raise ValueError("Invalid update manifest response")
    manifest = json.loads(base64.b64decode("".join(blob["content"].split()), validate=True))
    if (manifest["schema_version"] != 1 or set(manifest["platforms"]) != PLATFORMS
            or manifest["path_precedence"] != "exact_then_longest_prefix"):
        raise ValueError("Unsupported update manifest")
    files, prefixes = {}, {}
    for rule in manifest["path_rules"]:
        platforms = set(rule["platforms"])
        if not platforms or not platforms <= PLATFORMS:
            raise ValueError("Invalid update rule platforms")
        for field, mapping in (("files", files), ("prefixes", prefixes)):
            for path in rule.get(field, ()):
                parts = path.removesuffix("/").split("/")
                if (any(part in {"", ".", ".."} for part in parts) or "\\" in path
                        or path.endswith("/") != (field == "prefixes") or path in mapping):
                    raise ValueError("Invalid or duplicate update rule path")
                mapping[path] = platforms
    return files, sorted(prefixes.items(), key=lambda item: -len(item[0]))


def entry_identity(entry):
    """Include permissions and type changes in the file comparison."""
    if entry is None:
        return None
    return entry["mode"], entry["type"], entry["sha"]


def select_update(platform, installed, candidate, read_json):
    """Offer the pinned head only when the target platform has cumulative changes."""
    if platform not in PLATFORMS:
        raise ValueError("Unknown update platform")
    candidate = object_id(candidate)
    if installed == candidate:
        return None
    new_tree = commit_tree(read_json, candidate)
    files, prefixes = update_rules(read_json, new_tree)
    old_tree = commit_tree(read_json, installed) if installed else {}
    for path in new_tree.keys() | old_tree.keys():
        platforms = files.get(path)
        if platforms is None:
            platforms = next((scope for prefix, scope in prefixes if path.startswith(prefix)), ())
        if platform in platforms and entry_identity(new_tree.get(path)) != entry_identity(old_tree.get(path)):
            return candidate
    return None


class HTTPSOnlyRedirect(HTTPRedirectHandler):
    """Keep update metadata on authenticated HTTPS connections."""

    def redirect_request(self, request, fp, code, message, headers, new_url):
        """Reject redirects to a non-HTTPS or non-GitHub metadata host."""
        address = urlsplit(new_url)
        if address.scheme != "https" or address.hostname != "api.github.com":
            raise ValueError("Unexpected GitHub metadata redirect")
        return super().redirect_request(request, fp, code, message, headers, new_url)


def linux_github_json(repository, path):
    """Read bounded public Git metadata using Ubuntu's HTTPS trust store."""
    if not REPOSITORY_NAME.fullmatch(repository):
        raise ValueError("Invalid GitHub repository")
    request = Request(f"https://api.github.com/repos/{repository}/{path}",
                      headers={"Accept": "application/vnd.github+json", "User-Agent": "IP-Media-Tool"})
    with build_opener(HTTPSOnlyRedirect()).open(request, timeout=8) as response:
        data = response.read(MAX_RESPONSE + 1)
    if len(data) > MAX_RESPONSE:
        raise ValueError("GitHub metadata is too large")
    return json.loads(data)


def main():
    """Print the compatible Linux SHA, or none, for the installed shell updater."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository")
    parser.add_argument("installed")
    parser.add_argument("candidate")
    args = parser.parse_args()
    try:
        def read_json(path):
            """Resolve metadata from the selected public repository."""
            return linux_github_json(args.repository, path)

        target = select_update("linux", None if args.installed == "none" else args.installed, args.candidate, read_json)
    except (OSError, ValueError, TypeError, KeyError):
        parser.exit(1, "Could not verify the Linux update scope on GitHub.\n")
    print(target or "none")


if __name__ == "__main__":
    main()
