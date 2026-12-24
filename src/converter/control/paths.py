"""Use the same persistent paths for web requests and console administration."""

import os
from pathlib import Path

from converter.security.store import IdentityStore


WINDOWS = os.name == "nt"


def state_path(variable, linux, windows):
    """Resolve a deployment override or the platform-specific state location."""
    default = linux
    if WINDOWS:
        from converter.runtime.windows_ipc import runtime_path

        default = runtime_path() / windows
    return Path(os.environ.get(variable, default))


def prepare_control_directory():
    """Create and check the private profile root before writing Windows state."""
    if WINDOWS:
        from converter.runtime.windows_ipc import runtime_directory

        runtime_directory(create=True)


def identity_store(audit_name):
    """Share one account store while web and console keep distinct audit streams."""
    log_dir = os.environ.get("IP_MEDIA_TOOL_LOG_DIR")
    if WINDOWS and not log_dir:
        log_dir = state_path("IP_MEDIA_TOOL_LOG_DIR", "", "logs")
    security = state_path("IP_MEDIA_TOOL_SECURITY_DIR", "/var/lib/ip-media-tool/security", "security")
    return IdentityStore(security, audit_path=Path(log_dir) / "audit" / audit_name if log_dir else None)
