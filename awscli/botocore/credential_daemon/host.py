# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What this machine is: its platform, environment and user."""

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass

from botocore.exceptions import CredentialDaemonUnsupportedPlatformError


@dataclass(frozen=True)
class Host:
    """The platform and environment the credential daemon checks see."""

    platform: str
    environ: Mapping

    @classmethod
    def current(cls, environ=None, platform=None):
        return cls(
            sys.platform if platform is None else platform,
            os.environ if environ is None else environ,
        )

    def runs_credential_daemon(self):
        return self.platform == 'darwin' or self.platform.startswith('linux')

    @property
    def home(self):
        # From the environment, not the passwd entry. Unset, empty or relative
        # HOME gives None, so the path never resolves against / or the cwd.
        home = self.environ.get('HOME')
        if home and os.path.isabs(home):
            return home
        return None

    def sun_path_size(self):
        # sun_path's size, including the terminating NUL.
        if self.platform == 'darwin' or 'bsd' in self.platform:
            return 104
        return 108

    def sun_path_overflow(self, path):
        """``(size, limit)`` when ``path`` is too long to dial, else None."""
        size = len(os.fsencode(path))
        limit = self.sun_path_size()
        if size >= limit:
            return size, limit
        return None

    def effective_uid(self):
        """The caller's effective uid; raises if there's none to get."""
        geteuid = getattr(os, 'geteuid', None)
        try:
            euid = geteuid() if geteuid is not None else None
        except OSError:
            euid = None
        if not isinstance(euid, int) or isinstance(euid, bool) or euid < 0:
            raise _unsupported_platform(
                'your effective user ID can\'t be read'
            )
        return euid


def _unsupported_platform(reason):
    return CredentialDaemonUnsupportedPlatformError(
        error_msg=(
            'The credential daemon isn\'t available on this platform: '
            f'{reason}, so its socket can\'t be checked. Nothing was sent '
            'to it.'
        )
    )
