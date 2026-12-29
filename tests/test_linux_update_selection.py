"""Linux Git transport and manifest selection regressions without a live GitHub request."""

from pathlib import Path
import unittest
from unittest.mock import patch

from converter.control import linux_updates


ROOT = Path(__file__).resolve().parents[1]
OLD, NEW, BLOB = (value * 40 for value in "123")
REPOSITORY = "owner/repository"


class LinuxGitUpdateTests(unittest.TestCase):
    """Check the platform decision against complete Git tree records."""

    def setUp(self):
        """Give every synthetic remote fixture a fresh comparison cache."""
        linux_updates.select_linux_update.cache_clear()
        self.addCleanup(linux_updates.select_linux_update.cache_clear)

    def compare(self, old, new):
        """Compare two snapshots through the Linux selector with recorded Git output."""
        manifest = (ROOT / "update-manifest.json").read_bytes()

        def git_reply(*args, **options):
            """Return Git's NUL-separated entries and the manifest blob."""
            if args[0] == "ls-tree":
                entries = old if args[-1] == OLD else new
                paths = {"update-manifest.json": BLOB, **entries}
                return b"".join(f"100644 blob {sha}\t{path}\0".encode() for path, sha in paths.items())
            if args[0] == "cat-file":
                self.assertEqual(args[-1], BLOB)
                return str(len(manifest)).encode() if args[1] == "-s" else manifest
            return b""

        with patch.object(linux_updates, "git", side_effect=git_reply):
            return linux_updates.select_linux_update(REPOSITORY, OLD, NEW)

    def test_windows_only_change_does_not_offer_linux_update(self):
        """Ignore a Windows path while still evaluating the target's manifest."""
        self.assertIsNone(self.compare({}, {"Windows/plugins/sdi-input/worker.py": NEW}))

    def test_deleted_linux_file_offers_linux_update(self):
        """Compare cumulative changes including removed files."""
        self.assertEqual(self.compare({"Linux/plugins/sdi-input/worker.py": OLD}, {}), NEW)

    def test_resolve_annotated_tag_uses_peeled_commit(self):
        """Use the commit ID for an archive request when the tag is annotated."""
        reply = f"{OLD}\trefs/tags/v1.2.3\n{NEW}\trefs/tags/v1.2.3^{{}}\n".encode()
        with patch.object(linux_updates, "git", return_value=reply):
            self.assertEqual(linux_updates.resolve_revision(REPOSITORY, "v1.2.3"), NEW)
