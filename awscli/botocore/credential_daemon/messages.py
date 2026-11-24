# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Messages about the credential daemon that name no tool's commands."""

from botocore.credential_daemon.text import (
    end_sentence,
    strip_control_characters,
)

# What the client and the credential provider say where the credential
# daemon doesn't run, such as Windows (unavailable_here_message). Nothing
# that can't work there, such as starting or installing it.
UNSUPPORTED_PLATFORM_MESSAGE = (
    'The credential daemon isn\'t available on this platform.'
)


def unavailable_here_message(subject=None, way_out=None):
    """What to say when ``subject``, such as ``profile 'dev'``, uses the
    credential daemon on a platform it doesn't run on, such as Windows.

    ``way_out``, from the caller, says how to use files instead. With
    neither, only that the credential daemon isn't available.
    """
    if subject is None:
        message = UNSUPPORTED_PLATFORM_MESSAGE
    else:
        message = (
            'The credential daemon isn\'t available on this platform, so '
            f'{subject} can\'t be used here.'
        )
    if way_out:
        message = f'{message} {way_out}'
    return message


def approval_instructions(data):
    """The credential daemon's own instructions for approving what an
    ``APPROVAL_REQUIRED`` error holds, from ``data.remediation``, or None.

    They're shown as sent, with control characters removed, rather than
    replaced with other text. ``data.challenge`` is an object nothing here
    reads.
    """
    if not isinstance(data, dict):
        return None
    remediation = data.get('remediation')
    if not isinstance(remediation, str):
        return None
    return strip_control_characters(remediation).strip() or None


def _with_approval_instructions(message, data):
    """Add the credential daemon's instructions for approving to
    ``message``. Without them, the message stays as the credential daemon
    sent it.
    """
    instructions = approval_instructions(data)
    if instructions is None:
        return message
    return f'{end_sentence(message)} {instructions}'
