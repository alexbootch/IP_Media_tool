"""Locate the active platform tree inside this application release."""

import os
from pathlib import Path


RELEASE_ROOT = Path(__file__).resolve().parents[2]
PLATFORM = "windows" if os.name == "nt" else "linux"
PLATFORM_DIRECTORY = {"linux": "Linux", "windows": "Windows"}[PLATFORM]


def add_platform_package(package_paths, package_file):
    """Expose platform-only modules beside the selected common Python package."""
    common = Path(package_file).resolve().parent.relative_to(RELEASE_ROOT / "src")
    path = RELEASE_ROOT / PLATFORM_DIRECTORY / "src" / common
    if path.is_dir() and path.resolve() == path:
        package_paths.append(str(path))
