# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``aws ask``: one question to the AWS assistant, one answer.

The answer is printed once the turn has finished, not as it streams.
Standard output carries only the answer; the conversation id for a
follow-up goes to standard error.
"""

import functools
import json
import logging
import sys

import colorama

from awscli.customizations.assistant.client import (
    SUPPORTED_REGIONS,
)
from awscli.customizations.assistant.conversation import (
    DISCLAIMER,
    LITE_ARGUMENT,
    LITE_DESCRIPTION,
    is_stderr_a_tty,
    open_conversation,
)
from awscli.customizations.assistant.markdown import render
from awscli.customizations.assistant.render import (
    NOT_SHOWN_NOTE,
    answer_text,
    render_turn,
)
from awscli.customizations.assistant.styles import (
    print_note,
    should_use_color,
)
from awscli.customizations.assistant.turn import Turn
from awscli.customizations.commands import BasicCommand
from awscli.customizations.exceptions import ParamValidationError
from awscli.customizations.utils import uni_print
from awscli.formatter import get_formatter
from awscli.utils import is_a_tty

LOG = logging.getLogger(__name__)

NOT_JSON_MESSAGE = 'The assistant did not answer with valid JSON.'


class AskCommand(BasicCommand):
    NAME = 'ask'
    DESCRIPTION = (
        'Ask the AWS assistant a question in plain language and print its '
        'answer. The AWS assistant is a generative AI-powered assistant, '
        'formerly Amazon Q Developer in the AWS Management Console. It can '
        'explain AWS services and recommended practices, retrieve and '
        'analyze your resources and costs, help troubleshoot problems, and '
        'generate AWS CLI commands and code snippets.\n\n'
        'To answer questions about your account, the assistant makes '
        'read-only calls with your credentials, so it can see only the '
        'resources your IAM identity can access. Using it requires the '
        '``q:SendMessage`` IAM permission, and ``q:StartConversation`` to '
        'start a new conversation. For more information, see '
        'https://docs.aws.amazon.com/assistant/latest/userguide/what-is.html.'
        '\n\n'
        'The assistant runs in these AWS Regions: '
        f'{", ".join(SUPPORTED_REGIONS)}. ``--region`` picks one of them; '
        'with no Region configured, it runs in us-east-1. It looks at '
        'resources in ``--target-region``, which defaults to the Region '
        'it runs in.\n\n'
        f'{LITE_DESCRIPTION}\n\n'
        'The answer is printed when it is complete. For full assistant '
        'conversations, the CLI prints the conversation id on standard '
        'error. Pass it to ``--conversation-id`` to ask a follow-up.\n\n'
        'The answer is written in Markdown. In a terminal it is formatted '
        'for display; when output is redirected or piped, the Markdown is '
        'printed unchanged. ``--color off`` formats it without color, and '
        '``--color on`` formats it even when output is not a terminal.\n\n'
        'With ``--structured``, the assistant answers with one JSON '
        'document, printed in the format given by ``--output``. '
        '``--query`` selects from it.'
    )
    SYNOPSIS = (
        'aws ask <question> [--conversation-id <value>] '
        '[--target-region <value>] [--lite] [--structured]'
    )
    EXAMPLES = (
        'Ask about your account::\n\n'
        '    $ aws ask "how many EC2 instances am I running?"\n\n'
        'Ask a follow-up question in the same conversation::\n\n'
        '    $ aws ask "and how many are stopped?" '
        '--conversation-id 1a2b3c4d-5e6f\n\n'
        'Run the assistant in us-east-1 and ask about resources in '
        'us-west-2::\n\n'
        '    $ aws ask "list my Lambda functions" --region us-east-1 '
        '--target-region us-west-2\n\n'
        'Get the answer as JSON and select from it::\n\n'
        '    $ aws ask "list my S3 buckets and their Regions" --structured '
        '--query "[].name"\n'
    )
    ARG_TABLE = [
        {
            'name': 'question',
            'positional_arg': True,
            'synopsis': '<question>',
            'help_text': 'The question to ask the assistant.',
        },
        {
            'name': 'conversation-id',
            'help_text': (
                'Continue an earlier conversation, using the id printed by '
                'an earlier ``aws ask``. The conversation is stored in the '
                'Region the assistant ran in, so use the same ``--region``.'
            ),
        },
        {
            'name': 'target-region',
            'help_text': (
                'The AWS Region whose resources the assistant looks at. '
                'Defaults to ``--region`` or your configured Region. Set it '
                'to work with resources in a Region other than the one the '
                'assistant runs in.'
            ),
        },
        LITE_ARGUMENT,
        {
            'name': 'structured',
            'action': 'store_true',
            'help_text': (
                'Ask for the answer as one JSON document, and print it in '
                'the format given by ``--output``, so that ``--query`` can '
                'select from it. The shape of the document is up to the '
                'assistant. Cannot be used with ``--lite``.'
            ),
        },
    ]

    def _run_main(self, parsed_args, parsed_globals):
        question = parsed_args.question
        if not question.strip():
            raise ParamValidationError('The question must not be empty.')
        conversation = open_conversation(
            self._session,
            parsed_globals,
            parsed_args.target_region,
            parsed_args.conversation_id,
            parsed_args.lite,
            json_output=parsed_args.structured,
        )
        self._should_color_answer = should_use_color(
            parsed_globals, is_a_tty()
        )
        self._should_color_note = should_use_color(
            parsed_globals, is_stderr_a_tty()
        )
        if self._should_color_answer or self._should_color_note:
            # Lets Windows consoles that need it show ANSI codes.
            colorama.init(strip=False)  # noqa
        if parsed_args.structured:
            print_turn = functools.partial(
                self._print_structured_turn, parsed_globals=parsed_globals
            )
        else:
            print_turn = self._print_turn
        turn = Turn()
        stream = conversation.send(question)
        try:
            for event in stream:
                turn.add_event(event)
        except Exception:
            # Show what arrived so far before re-raising. This is broad on
            # purpose: the event stream is read from urllib3,
            # so a read timeout or dropped connection raises
            # urllib3's exception rather than botocore's
            print_turn(turn, failed=True)
            raise
        # Like the answer, the notice is printed once the turn is complete,
        # so a structured error before then is all that's on stderr.
        if conversation.notice:
            uni_print(f'{conversation.notice}\n', sys.stderr)
        print_turn(turn)
        print_note(DISCLAIMER, self._should_color_note)
        return 0

    def _print_turn(self, turn, failed=False):
        _log_timing(turn)
        answer, not_shown = render_turn(turn)
        if answer:
            uni_print(
                format_answer(answer, self._should_color_answer, is_a_tty()),
                sys.stdout,
            )
        if not_shown:
            uni_print(f'{NOT_SHOWN_NOTE}\n', sys.stderr)
        self._print_conversation_id(turn)

    def _print_structured_turn(self, turn, parsed_globals, failed=False):
        _log_timing(turn)
        # A partial document is of no use to a program, so nothing goes to
        # standard output unless the turn finished.
        if failed:
            self._print_conversation_id(turn)
            return
        text = answer_text(turn)
        try:
            document = json.loads(text)
        except ValueError:
            # The answer goes to standard error, so a program reading
            # standard output gets nothing rather than something that is
            # not JSON.
            uni_print(f'{text}\n', sys.stderr)
            self._print_conversation_id(turn)
            print_note(DISCLAIMER, self._should_color_note)
            raise RuntimeError(NOT_JSON_MESSAGE)
        output = parsed_globals.output or self._session.get_config_variable(
            'output'
        )
        get_formatter(output, parsed_globals)(self.NAME, document)
        self._print_conversation_id(turn)

    def _print_conversation_id(self, turn):
        if turn.conversation_id:
            print_note(
                f'Conversation ID: {turn.conversation_id}',
                self._should_color_note,
            )


def _log_timing(turn):
    LOG.debug(
        'Turn timing: first text after %s s, total %s s',
        _seconds(turn.time_to_first_text),
        _seconds(turn.total_time),
    )


def format_answer(answer, use_color, is_tty):
    """The answer as printed: rendered for a terminal, or for colour.
    Otherwise the Markdown as sent, for a program to read."""
    if not (use_color or is_tty):
        return answer
    return render(answer, color=use_color)


def _seconds(value):
    return 'n/a' if value is None else f'{value:.2f}'
