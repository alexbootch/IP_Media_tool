"""Compose the Linux web service with Git-based update availability."""

import logging
import os
import subprocess
from time import monotonic

from converter.control import update
from converter.control.app import app as app
from converter.control.linux_updates import resolve_revision, select_linux_update
from converter.updates.selection import REPOSITORY


LOGGER = logging.getLogger(__name__)


class GitUpdateAvailability(update.LinuxUpdateAvailability):
    """Reuse the web updater's background check and status cache with Git transport."""

    def check(self, installed):
        """Resolve main and apply the Linux manifest against the installed revision."""
        repository = os.environ.get("IP_MEDIA_TOOL_REPOSITORY", REPOSITORY)
        try:
            revision = resolve_revision(repository)
            target = select_linux_update(repository, installed, revision)
            failed = False
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError) as error:
            LOGGER.warning("Linux update check over Git HTTPS failed: %s", error)
            target, failed = None, True
        with self.lock:
            self.target, self.failed = target, failed
            self.checked = monotonic()
            self.checking = False


update.LINUX_AVAILABILITY = GitUpdateAvailability()
