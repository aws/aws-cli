# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What ``aws configure credential-daemon install`` knows about this
machine: the architectures it has a release for, the machine to pick one
for, and the environment of a program the CLI runs as the user.

Only standard-library and botocore imports, so the install hint can ask
whether there's a release without importing the install modules."""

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
    """``environ`` for a program the CLI runs as the user (macOS): as
    botocore runs credential_process and the pager, without the bundled
    Python's LD_LIBRARY_PATH."""
    environ = dict(environ)
    with original_ld_library_path(environ):
        return dict(environ)


def host_machine(system):
    """The machine to pick a release for. On a Mac with Apple silicon it's
    arm64 even when Python runs under Rosetta, where platform.machine()
    says x86_64."""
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
    """Whether ``install`` has a release for this machine: macOS on arm64,
    or Linux on x86_64 or arm64.

    It doesn't check what else the release needs from the machine, such
    as a TPM on Linux: aws-credential-daemon's installer does, and its
    failure is reported as it says. A check of its own here would have
    to follow every release's needs, and could refuse a host the
    installer accepts. Runs at most sysctl (macOS when
    platform.machine() isn't arm64), and never the network.
    """
    system = system or sys.platform
    machine = machine or host_machine(system)
    if system == 'darwin':
        return machine in MACOS_ARCHITECTURES
    return system == 'linux' and machine in LINUX_ARCHITECTURES
