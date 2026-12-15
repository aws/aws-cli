# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Which assistant answers, and the conversation state each one needs.

The full assistant reads the caller's account and keeps the conversation
on the server, under an id. Callers it refuses get the documentation-only
assistant (Lite) instead. Lite has no server-side conversation to resume.
The client holds recent turns in memory and sends them with each question.
When enabled, CLI history can record these requests locally.
"""

import logging
import os
import re
import sys

from botocore.exceptions import ClientError

from awscli.customizations.assistant.client import (
    AssistantClient,
    LiteClient,
    add_error_hint,
    is_access_denied,
    resolve_assistant_region,
)
from awscli.customizations.exceptions import ParamValidationError
from awscli.customizations.utils import uni_print

LOG = logging.getLogger(__name__)

LITE_NOTICE = (
    'Using AWS public documentation only. The assistant cannot see your '
    'account resources.'
)
LITE_DESCRIPTION = (
    'If the assistant is denied access to your account because you lack the '
    'q:StartConversation and q:SendMessage permissions, it answers from '
    'public AWS documentation only. Pass ``--lite`` to use the limited mode '
    'directly. Lite has no server-side conversation to resume, though if you '
    'enable ``cli_history``, the CLI can record your prompts and '
    'prior answers locally.'
)
LITE_ARGUMENT = {
    'name': 'lite',
    'action': 'store_true',
    'help_text': (
        'Answer from AWS documentation only, without looking at your '
        'account. Lite has no server-side conversation to resume. '
        'If enabled, CLI history can record prompts and prior answers locally.'
    ),
}
# Shown while the probe runs, then erased.
PROBE_MESSAGE = "Checking the assistant's access to your account..."
# The most earlier turns Lite takes, and the longest each may be.
MAX_HISTORY = 20
MAX_TURN_LENGTH = 10240
# Citation markers in an answer, which mean nothing once sent back.
_CITATION_RE = re.compile(r'\$\{ref:\d+\}')


def open_conversation(
    session,
    parsed_globals,
    target_region,
    conversation_id,
    lite,
    probe=False,
):
    """The conversation the command talks to.

    With ``lite`` the documentation-only assistant is used directly; it is
    global, so the CLI's Region needn't be one the full assistant runs in.
    Otherwise the full assistant is tried, and Lite is used, with a notice,
    if it refuses the caller. With ``probe`` that is found out up front,
    for a command that must know before the first question; on a terminal
    it says so while the probe runs. Without it, the first question finds
    out, and the conversation's ``notice`` says so after it.
    """
    if lite and conversation_id:
        raise ParamValidationError(
            '--conversation-id cannot be used with --lite: the '
            'documentation-only assistant keeps no conversations.'
        )
    if lite:
        return LiteConversation(session, parsed_globals, target_region)
    region = resolve_assistant_region(session, parsed_globals)
    client = AssistantClient(session, parsed_globals, region)
    full = FullConversation(client, target_region, conversation_id)
    if not probe:
        if conversation_id:
            # A conversation can't move to Lite, so a denial is the error.
            return full
        return FallbackConversation(
            full, LiteConversation(session, parsed_globals, target_region)
        )
    # Say what the pause is for, unless stderr is read by a program.
    denial = _probe(client, target_region, _stderr_is_a_tty())
    if denial is None:
        return full
    if conversation_id:
        add_error_hint(denial, 'The conversation cannot be continued.')
        raise denial
    # The denial is expected here, so it is only logged.
    LOG.debug('The full assistant denied access: %s', denial)
    return LiteConversation(
        session, parsed_globals, target_region, notice=LITE_NOTICE
    )


def _probe(client, target_region, show):
    if not show:
        return client.probe(target_region)
    uni_print(PROBE_MESSAGE, sys.stderr)
    try:
        return client.probe(target_region)
    finally:
        # Spaces rather than an escape code, to work in any terminal.
        uni_print(f'\r{" " * len(PROBE_MESSAGE)}\r', sys.stderr)


def _stderr_is_a_tty():
    try:
        return os.isatty(sys.stderr.fileno())
    except Exception:
        return False


class FullConversation:
    """A conversation stored by the full assistant, under its id."""

    lite = False
    notice = None

    def __init__(self, client, target_region, conversation_id=None):
        self._client = client
        self._target_region = target_region
        self.conversation_id = conversation_id

    def send(self, question):
        return self._client.send_message(
            question, self._target_region, self.conversation_id
        )

    def record(self, question, conversation_id, answer, failed):
        if conversation_id:
            self.conversation_id = conversation_id


class FallbackConversation:
    """The full assistant, until it refuses the caller; then Lite."""

    def __init__(self, full, lite):
        self._current = full
        self._lite = lite

    @property
    def lite(self):
        return self._current.lite

    @property
    def notice(self):
        return self._current.notice

    @property
    def conversation_id(self):
        return self._current.conversation_id

    def send(self, question):
        if self._current.lite:
            return self._current.send(question)
        try:
            return self._current.send(question)
        except ClientError as e:
            if not is_access_denied(e):
                raise
            # The denial is expected here, so it is only logged.
            LOG.debug('The full assistant denied access: %s', e)
        self._lite.notice = LITE_NOTICE
        self._current = self._lite
        return self._current.send(question)

    def record(self, question, conversation_id, answer, failed):
        self._current.record(question, conversation_id, answer, failed)


class LiteConversation:
    """A conversation held in memory, for the documentation-only
    assistant."""

    lite = True
    conversation_id = None

    def __init__(
        self, session, parsed_globals, target_region, notice=None, client=None
    ):
        # ``client`` replaces the Lite client, for tests.
        self._client = client or LiteClient(session, parsed_globals)
        self._target_region = target_region
        self.notice = notice
        self._history = []

    def send(self, question):
        return self._client.send_message(
            question, self.history(), self._target_region
        )

    def record(self, question, conversation_id, answer, failed):
        # A failed or empty answer would only mislead the next one.
        answer = _CITATION_RE.sub('', answer or '').strip()
        if failed or not answer:
            return
        self._history.append(_turn('user', question))
        self._history.append(_turn('assistant', answer))

    def history(self):
        """The recent turns to send, oldest first, starting with a
        question."""
        history = self._history[-MAX_HISTORY:]
        if history and history[0]['role'] != 'user':
            history = history[1:]
        return history


def _turn(role, content):
    return {'role': role, 'content': content[:MAX_TURN_LENGTH]}
