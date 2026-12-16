# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import sys

from botocore.exceptions import NoCredentialsError

from awscli.compat import compat_shell_quote
from awscli.customizations.assistant.client import (
    SUPPORTED_REGIONS,
)
from awscli.customizations.assistant.conversation import (
    DISCLAIMER,
    LITE_ARGUMENT,
    LITE_DESCRIPTION,
    LITE_NOTICE,
    open_conversation,
)
from awscli.customizations.assistant.styles import (
    print_note,
    should_use_color,
)
from awscli.customizations.commands import BasicCommand
from awscli.customizations.exceptions import ParamValidationError
from awscli.customizations.utils import uni_print
from awscli.utils import is_a_tty, is_stdin_a_tty

WELCOME = (
    'Ask the AWS assistant a question. Type "exit" or press Ctrl+D to quit.'
)


class ChatCommand(BasicCommand):
    NAME = 'chat'
    DESCRIPTION = (
        'Chat with the AWS assistant in plain language at an interactive '
        'prompt. The AWS assistant is a generative AI-powered assistant, '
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
        'Each answer is shown as it arrives, and each question builds on '
        'the earlier ones. Press Ctrl+C to stop an answer, and type '
        '``exit`` or press Ctrl+D to quit. When you leave a full assistant '
        'conversation, the CLI prints a resume command on standard error. '
        'To ask a single question from a script, use ``aws ask``.'
    )
    SYNOPSIS = (
        'aws chat [<question>] [--conversation-id <value>] '
        '[--target-region <value>] [--lite]'
    )
    EXAMPLES = (
        'Start a conversation::\n\n'
        '    $ aws chat\n\n'
        'Start a conversation with a first question::\n\n'
        '    $ aws chat "list my Lambda functions"\n\n'
        'Resume an earlier conversation::\n\n'
        '    $ aws chat --conversation-id 1a2b3c4d-5e6f\n\n'
        'Run the assistant in us-east-1 and ask about resources in '
        'us-west-2::\n\n'
        '    $ aws chat --region us-east-1 --target-region us-west-2\n'
    )
    ARG_TABLE = [
        {
            'name': 'question',
            'positional_arg': True,
            'nargs': '?',
            'synopsis': '[<question>]',
            'help_text': (
                'A first question to ask when the chat starts. The chat '
                'continues at the prompt after it is answered.'
            ),
        },
        {
            'name': 'conversation-id',
            'help_text': (
                'Continue an earlier conversation, using the id printed by '
                'an earlier ``aws chat`` or ``aws ask``. The conversation is '
                'stored in the Region the assistant ran in, so use the same '
                '``--region``.'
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
        if not (is_stdin_a_tty() and is_a_tty()):
            raise ParamValidationError(
                'aws chat needs an interactive terminal. To ask a single '
                'question, use aws ask.'
            )
        # Resolve credentials eagerly in case we need to MFA prompt
        if parsed_globals.sign_request:
            self._resolve_credentials()
        conversation = open_conversation(
            self._session,
            parsed_globals,
            parsed_args.target_region,
            parsed_args.conversation_id,
            parsed_args.lite,
            probe=True,
        )

        # Imported here since prompt_toolkit is heavy
        from awscli.customizations.assistant.chat_ui import ChatUI

        should_color = should_use_color(parsed_globals, is_a_tty())
        ui = ChatUI(
            conversation,
            use_color=should_color,
            first_question=parsed_args.question,
        )
        if conversation.lite and not parsed_args.lite:
            uni_print(f'{LITE_NOTICE}\n', sys.stderr)
        uni_print(f'{WELCOME}\n', sys.stderr)
        print_note(DISCLAIMER, should_color)
        ui.run()
        if conversation.service_conversation_id:
            conversation_id = compat_shell_quote(
                conversation.service_conversation_id, shell=True
            )
            print_note(
                'Resume this conversation with:\n'
                f'  aws chat --conversation-id {conversation_id}',
                should_color,
            )
        return 0

    def _resolve_credentials(self):
        """Resolve credentials before the chat screen takes the terminal.

        botocore otherwise resolves them on the first request, in the turn
        thread, where a prompt for them (an MFA code for an assume-role
        profile) would compete with the chat input for the keyboard.
        Missing credentials also fail here, before the first question.
        """
        credentials = self._session.get_credentials()
        if credentials is None:
            raise NoCredentialsError()
        credentials.get_frozen_credentials()
