# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``aws ask``: one question to the AWS assistant, one answer.

The answer is printed once the turn has finished, not as it streams.
Standard output carries only the answer; the conversation id for a
follow-up goes to standard error.
"""

import logging
import sys

import colorama

from awscli.customizations.assistant.client import (
    SUPPORTED_REGIONS,
    resolve_target_region,
)
from awscli.customizations.assistant.conversation import (
    LITE_ARGUMENT,
    LITE_DESCRIPTION,
    open_conversation,
    uses_text_error_format,
)
from awscli.customizations.assistant.markdown import render
from awscli.customizations.assistant.render import (
    NOT_SHOWN_NOTE,
    render_turn,
)
from awscli.customizations.assistant.turn import Turn
from awscli.customizations.commands import BasicCommand
from awscli.customizations.exceptions import ParamValidationError
from awscli.customizations.utils import uni_print
from awscli.utils import is_a_tty

LOG = logging.getLogger(__name__)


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
        '``--color on`` formats it even when output is not a terminal.'
    )
    SYNOPSIS = (
        'aws ask <question> [--conversation-id <value>] '
        '[--target-region <value>] [--lite]'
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
        '--target-region us-west-2\n'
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
    ]

    def _run_main(self, parsed_args, parsed_globals):
        question = parsed_args.question
        if not question.strip():
            raise ParamValidationError('The question must not be empty.')
        target_region = resolve_target_region(
            self._session, parsed_args.target_region
        )

        conversation = open_conversation(
            self._session,
            parsed_globals,
            target_region,
            parsed_args.conversation_id,
            parsed_args.lite,
        )
        notice = conversation.notice
        # Keep structured stderr parseable if the Lite request fails.
        if notice and uses_text_error_format(self._session, parsed_globals):
            uni_print(f'{notice}\n', sys.stderr)
            notice = None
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
            self._print_turn(turn, parsed_globals)
            raise
        if notice:
            uni_print(f'{notice}\n', sys.stderr)
        self._print_turn(turn, parsed_globals)
        return 0

    def _print_turn(self, turn, parsed_globals):
        LOG.debug(
            'Turn timing: first text after %s s, total %s s',
            _seconds(turn.time_to_first_text),
            _seconds(turn.total_time),
        )
        answer, not_shown = render_turn(turn)
        if answer:
            uni_print(
                format_answer(answer, parsed_globals.color, is_a_tty()),
                sys.stdout,
            )
        if not_shown:
            uni_print(f'{NOT_SHOWN_NOTE}\n', sys.stderr)
        if turn.conversation_id:
            uni_print(f'Conversation ID: {turn.conversation_id}\n', sys.stderr)


def format_answer(answer, color, is_tty):
    if color == 'on':
        use_color = True
    elif is_tty:
        use_color = color != 'off'
    else:
        return answer
    if use_color:
        colorama.init(strip=False)  # noqa
    return render(answer, color=use_color)


def _seconds(value):
    return 'n/a' if value is None else f'{value:.2f}'
