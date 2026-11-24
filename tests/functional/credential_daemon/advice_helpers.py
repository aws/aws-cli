# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""botocore sessions and event emitters with the CLI's advice on the
credential provider's errors, as the CLI's own session has it.

botocore's provider names no CLI command in its errors. The CLI adds the
commands through the ``explain-credential-daemon-error`` event, which a
plain ``botocore.session.Session`` doesn't handle.
"""

import botocore.session
from botocore.hooks import HierarchicalEmitter

from awscli.customizations.credential_daemon.advice import (
    register_credential_daemon_advice,
)


def cli_session(*args, **kwargs):
    """A ``botocore.session.Session`` whose credential provider gives the
    CLI's advice."""
    session = botocore.session.Session(*args, **kwargs)
    register_credential_daemon_advice(session.get_component('event_emitter'))
    return session


def cli_event_emitter():
    """An event emitter with the CLI's advice, for a
    ``CredentialDaemonProvider`` or ``CredentialDaemonFetcher`` made by
    hand."""
    emitter = HierarchicalEmitter()
    register_credential_daemon_advice(emitter)
    return emitter
