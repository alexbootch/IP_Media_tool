"""Expose SHM commit notifications for the active platform."""

from converter.platform_layout import PLATFORM

if PLATFORM == "windows":
    from converter.node_sdk.windows_shm import ShmCommitEvents, ShmWakeup
else:
    from converter.node_sdk.linux_shm_wakeup import ShmCommitEvents, ShmWakeup

__all__ = ["ShmCommitEvents", "ShmWakeup"]
