# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The names ``aws configure`` registers for ``credential-daemon``."""

from awscli.customizations.configure.credential_daemon_install.commands import (  # noqa: F401
    ConfigureCredentialDaemonCommand,
    InstallCredentialDaemonCommand,
    LinkCredentialDaemonCommand,
    UninstallCredentialDaemonCommand,
)
