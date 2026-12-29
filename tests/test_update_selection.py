"""Verify platform eligibility using synthetic Git snapshots."""

import base64
from pathlib import Path
import unittest

from converter.updates.selection import select_update


OLD, NEW, OLD_TREE, NEW_TREE, MANIFEST = (value * 40 for value in "12345")
UPDATE_MANIFEST = Path(__file__).resolve().parents[1] / "update-manifest.json"


class UpdateSelectionTests(unittest.TestCase):
    def targets(self, previous, latest):
        """Compare two snapshots using the actual repository path rules."""
        def tree(entries):
            """Build a complete tree containing the tracked manifest and app files."""
            return [{"path": path, "sha": sha, "mode": "100644", "type": "blob"}
                    for path, sha in {"update-manifest.json": MANIFEST, **entries}.items()]

        responses = {
            f"git/commits/{OLD}": {"sha": OLD, "tree": {"sha": OLD_TREE}},
            f"git/commits/{NEW}": {"sha": NEW, "tree": {"sha": NEW_TREE}},
            f"git/trees/{OLD_TREE}?recursive=1": {"sha": OLD_TREE, "truncated": False, "tree": tree(previous)},
            f"git/trees/{NEW_TREE}?recursive=1": {"sha": NEW_TREE, "truncated": False, "tree": tree(latest)},
            f"git/blobs/{MANIFEST}": {
                "sha": MANIFEST, "encoding": "base64",
                "content": base64.b64encode(UPDATE_MANIFEST.read_bytes()).decode("ascii"),
            },
        }
        return {platform for platform in ("linux", "windows")
                if select_update(platform, OLD, NEW, responses.__getitem__) == NEW}

    def test_platform_worker_only_updates_that_platform(self):
        """Ignore a platform's changes on the other platform, including deletions."""
        self.assertEqual(self.targets({}, {"Windows/plugins/sdi-input/worker.py": OLD}), {"windows"})
        self.assertEqual(self.targets({"Linux/plugins/sdi-input/worker.py": OLD}, {}), {"linux"})

    def test_shared_change_remains_visible_with_a_later_platform_change(self):
        """Compare cumulative snapshots and preserve earlier outstanding common changes."""
        common = {"frontend/web/assets/graph.css": OLD}
        latest = {**common, "Windows/plugins/sdi-input/worker.py": OLD}
        self.assertEqual(self.targets({}, latest), {"linux", "windows"})
        self.assertEqual(self.targets(common, latest), {"windows"})

    def test_exact_path_overrides_the_common_prefix(self):
        """Keep Windows updater changes Windows-only even inside shared src."""
        self.assertEqual(self.targets({}, {"src/converter/control/windows_update.py": OLD}), {"windows"})
