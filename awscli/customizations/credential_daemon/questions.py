# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The yes/no questions aws login asks about a profile's session files."""

from awscli.customizations.credential_daemon.messages import (
    DELETE_LEFTOVER_QUESTION,
    delete_leftover_notice,
    session_overwrite_notice,
    session_overwrite_question,
)
from awscli.customizations.credential_daemon.notices import print_notice
from awscli.customizations.prompts import yes_no_choice
from awscli.utils import is_stdin_a_tty


def confirm_session_overwrite(
    profile_name, old, new, is_tty=None, ask=None, notice=print_notice
):
    """Ask before a profile signs in as a different identity, in the words
    aws login uses for session files.

    With no terminal the answer is no, so a script never changes who a
    profile signs in as. ``notice`` gets the text that says so.
    """
    if (is_tty or is_stdin_a_tty)():
        return (ask or yes_no_choice)(
            session_overwrite_question(profile_name, old, new)
        )
    notice(session_overwrite_notice(profile_name, old, new))
    return False


def confirm_delete_leftover(profile_name, path, is_tty=None, ask=None):
    """Offer to delete a session file an older CLI left next to a
    profile in the credential daemon.

    With no terminal the answer is no, so a script never deletes it.
    """
    if (is_tty or is_stdin_a_tty)():
        return (ask or yes_no_choice)(DELETE_LEFTOVER_QUESTION, default=False)
    print_notice(f'{delete_leftover_notice(profile_name)}\n')
    return False
