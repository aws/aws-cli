# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What ``aws configure credential-daemon install`` knows about this machine."""

import os
import platform
import subprocess
import sys

from botocore.utils import original_ld_library_path

LINUX_ARCHITECTURES = {'x86_64': 'x64', 'amd64': 'x64', 'aarch64': 'aarch64'}


# The macOS release is built for Apple silicon only.
MACOS_ARCHITECTURES = ('arm64',)


_SYSCTL = '/usr/sbin/sysctl'


def user_child_environ(environ):
    """``environ`` for a program the CLI runs as the user, without the bundled LD_LIBRARY_PATH."""
    environ = dict(environ)
    with original_ld_library_path(environ):
        return dict(environ)


def host_machine(system):
    """The machine to pick a release for; arm64 on Apple silicon even under Rosetta."""
    machine = platform.machine()
    if system != 'darwin' or machine in MACOS_ARCHITECTURES:
        return machine
    # sysctl runs as the user, as every program the CLI runs on macOS.
    try:
        reply = subprocess.run(
            [_SYSCTL, '-n', 'hw.optional.arm64'],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=user_child_environ(os.environ),
        )
    except (OSError, subprocess.SubprocessError):
        return machine
    # Intel Macs don't have the key, so sysctl fails there.
    if reply.returncode == 0 and reply.stdout.strip() == '1':
        return 'arm64'
    return machine


def install_supported(system=None, machine=None):
    """Whether ``install`` has a release for this machine."""
    # Only the architecture is checked; the installer reports anything else.
    system = system or sys.platform
    machine = machine or host_machine(system)
    if system == 'darwin':
        return machine in MACOS_ARCHITECTURES
    return system == 'linux' and machine in LINUX_ARCHITECTURES
