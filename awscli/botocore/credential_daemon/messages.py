# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Messages about the credential daemon that name no tool's commands."""

from botocore.credential_daemon.text import (
    end_sentence,
    strip_control_characters,
)

# Said where the credential daemon doesn't run, such as Windows.
UNSUPPORTED_PLATFORM_MESSAGE = (
    'The credential daemon isn\'t available on this platform.'
)


def unavailable_here_message(subject=None, way_out=None):
    """What to say when ``subject`` uses the daemon on a platform it doesn't run on."""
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
    """The daemon's own approval instructions, from ``data.remediation``, or None."""
    if not isinstance(data, dict):
        return None
    remediation = data.get('remediation')
    if not isinstance(remediation, str):
        return None
    return strip_control_characters(remediation).strip() or None


def _with_approval_instructions(message, data):
    """Add the daemon's approval instructions to ``message``, if it sent any."""
    instructions = approval_instructions(data)
    if instructions is None:
        return message
    return f'{end_sentence(message)} {instructions}'
