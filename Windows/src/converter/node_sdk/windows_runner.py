"""Run the shared worker lifecycle with the Windows node registry."""

from converter.node_sdk import runner
from converter.node_sdk.windows_registry import WindowsModuleRegistry


def main():
    """Resolve native modules at bootstrap and leave lifecycle processing to the SDK."""
    load_worker = runner.load_worker

    def load_windows_worker(root, node_type, *, entry=None):
        """Load a platform-rooted node or use ordinary shared module resolution."""
        native = root / "Windows" / "plugins" / node_type
        if (native / "manifest.json").is_file() and entry is not None and entry.parent == native:
            root /= "Windows"
        return load_worker(root, node_type, entry=entry)

    runner.ModuleRegistry = WindowsModuleRegistry
    runner.load_worker = load_windows_worker
    return runner.main()


if __name__ == "__main__":
    raise SystemExit(main())
