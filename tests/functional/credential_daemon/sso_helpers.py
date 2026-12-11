# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Helpers shared by the SSO tests that run against the fake credential
daemon."""

import io

from awscli.customizations.credential_daemon.client import (
    CredentialDaemonClient,
)
from awscli.errorhandler import construct_cli_error_handlers_chain
from tests import mock

START_HINT_TEXT = (
    'Start the credential daemon, or install it with \'aws configure '
    'credential-daemon install\', link its socket with \'aws configure '
    'credential-daemon link\', or set AWS_CREDENTIAL_DAEMON_SOCKET.'
)

# The authorization code flow failures the fake sends, with what the CLI
# prints for them after aws: [ERROR]:.
FLOW_FAILURES = [
    (
        'auth_code_refused',
        'IAM Identity Center refused the authorization-code sign-in: '
        'InvalidClientMetadataException; the device-code flow is available '
        'by bootstrapping with remote.\n'
        'To sign in with a device code instead, run this command again with '
        '--use-device-code.',
    ),
    (
        'redirect_timeout',
        'OAuth login timed out waiting for the browser redirect (5 '
        'minutes).\n'
        'If the browser is on another device, run this command again with '
        '--use-device-code (and --no-browser if this machine has none).',
    ),
]


def printed(error):
    """What the CLI prints for ``error`` on stderr, and its exit code."""
    stderr = io.StringIO()
    rc = construct_cli_error_handlers_chain().handle_exception(
        error, stdout=io.StringIO(), stderr=stderr
    )
    return stderr.getvalue(), rc


def no_credential_daemon_calls():
    """Fail on any request to the credential daemon."""
    return mock.patch.object(
        CredentialDaemonClient,
        '_call',
        side_effect=AssertionError('called the credential daemon'),
    )
