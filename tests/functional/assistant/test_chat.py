# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import threading
from unittest import mock

from botocore.credentials import DeferredRefreshableCredentials
from prompt_toolkit.application import create_app_session, get_app_or_none
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import ColorDepth, DummyOutput

from awscli.customizations.assistant.chat import WELCOME
from awscli.customizations.assistant.chat_ui import CANCELLED
from tests.functional.assistant import (
    BaseAssistantTest,
    RawStream,
    components,
    error_frame,
    event,
    metadata,
)

# A test that leaves the chat waiting fails after this many seconds
# instead of hanging.
TIMEOUT = 10


def answer(text, conversation_id='c-42'):
    return metadata(conversation_id) + event(
        'assistantResponseEvent', {'content': text}
    )


class RaisingStream(RawStream):
    """A stream whose read raises ``error``."""

    def __init__(self, error):
        super().__init__(b'')
        self._error = error

    def stream(self, **kwargs):
        raise self._error


class BlockingStream(RawStream):
    """A stream whose read, and a close during it, block until the test
    releases them."""

    def __init__(self, data):
        super().__init__(data)
        self.started = threading.Event()
        self.allow_close = threading.Event()
        self.closed = threading.Event()

    def stream(self, **kwargs):
        yield self._data
        self.started.set()
        self.closed.wait(TIMEOUT)
        raise ValueError('I/O operation on closed file.')

    def close(self):
        self.allow_close.wait(TIMEOUT)
        self.closed.set()


class ChatOutput(DummyOutput):
    def __init__(self):
        self.used_color = False

    def set_attributes(self, attrs, color_depth):
        if attrs.color and color_depth != ColorDepth.DEPTH_1_BIT:
            self.used_color = True


class BaseChatTest(BaseAssistantTest):
    def run_chat(self, typed, *args, tty=True, then=None, output=None):
        """Run ``aws chat``, typing ``typed`` at the prompt.

        ``then(pipe_input)``, if given, runs in a thread to type more.
        """
        tty_patches = [
            mock.patch(
                f'awscli.customizations.assistant.chat.{name}',
                return_value=tty,
            )
            for name in ('is_stdin_a_tty', 'is_a_tty')
        ]
        with create_pipe_input() as pipe_input, tty_patches[0], tty_patches[1]:
            # Closing the input ends the chat, so a stuck test fails.
            guard = threading.Timer(TIMEOUT, pipe_input.close)
            guard.start()
            if then is not None:
                threading.Thread(target=then, args=(pipe_input,)).start()
            try:
                with create_app_session(
                    input=pipe_input, output=output or DummyOutput()
                ):
                    pipe_input.send_text(typed)
                    return self.run_cli('chat', *args)
            finally:
                guard.cancel()

    def questions(self):
        return [
            s['body']['conversationState']['currentMessage'][
                'userInputMessage'
            ]['content']
            for s in self.sent
        ]

    def conversation_ids(self):
        return [
            s['body']['conversationState'].get('conversationId')
            for s in self.sent
        ]


class TestChat(BaseChatTest):
    def test_command_is_registered(self):
        self.assertIn('chat', self.driver._get_command_table())

    def test_turns_continue_one_conversation(self):
        self.turns = [answer('First.'), answer('Second.')]
        # Both questions are typed before the first answer arrives; the
        # second waits its turn.
        rc, stdout, stderr = self.run_chat('one\rtwo\rexit\r')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(self.questions(), ['one', 'two'])
        self.assertEqual(self.conversation_ids(), [None, 'c-42'])
        self.assertEqual(stdout, '> one\nFirst.\n\n> two\nSecond.\n\n')
        self.assertIn(
            'Resume this conversation with:\n'
            '  aws chat --conversation-id c-42\n',
            stderr,
        )

    def test_color_option_controls_colour_and_markdown_styles(self):
        self.environ['NO_COLOR'] = '1'
        step = {'id': 0, 'state': 'SUCCEEDED', 'label': 's3 ListBuckets'}
        self.frames = (
            metadata()
            + components(
                {
                    'interactionComponentId': 'p',
                    'interactionComponent': {
                        'progress': {'content': [{'step': step}]}
                    },
                }
            )
            + event('assistantResponseEvent', {'content': '**Two** buckets.'})
        )
        for color in ('auto', 'on', 'off'):
            with self.subTest(color=color):
                screen = ChatOutput()
                rc, stdout, stderr = self.run_chat(
                    'one\rexit\r', '--color', color, output=screen
                )
                self.assertEqual(rc, 0, stderr)
                self.assertEqual(screen.used_color, color != 'off')
                if color == 'off':
                    glyph, two = '✓', 'Two'
                else:
                    glyph, two = '\x1b[32m✓\x1b[0m', '\x1b[1mTwo\x1b[0m'
                self.assertEqual(
                    stdout,
                    f'> one\n{glyph} s3 ListBuckets\n\n{two} buckets.\n\n',
                )

    def test_conversation_id_picks_up_a_conversation(self):
        self.run_chat('one\rexit\r', '--conversation-id', 'c-7')
        self.assertEqual(self.conversation_ids(), ['c-7'])

    def test_resume_hint_only_includes_the_conversation_id(self):
        self.session.full_config['profiles']['dev'] = {}
        rc, _, stderr = self.run_chat(
            'one\rexit\r',
            '--profile',
            'dev',
            '--region',
            'eu-central-1',
            '--target-region',
            'us-west-2',
            '--endpoint-url',
            'https://example.invalid',
            '--no-sign-request',
        )
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(
            stderr.splitlines()[-1].strip(), 'aws chat --conversation-id c-42'
        )

    def test_blank_lines_are_skipped_and_exit_quits(self):
        rc, _, stderr = self.run_chat('\r  \rone\rexit\rnever\r')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(self.questions(), ['one'])

    def test_ctrl_d_quits(self):
        rc, _, stderr = self.run_chat('\x04')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(self.sent, [])

    def test_ctrl_c_twice_at_an_empty_prompt_quits(self):
        rc, _, stderr = self.run_chat('\x03\x03')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(self.sent, [])

    def test_ctrl_c_on_a_typed_line_clears_it_and_does_not_count(self):
        # Ctrl+C clears "abc", the next one arms quitting, typing and
        # deleting a character disarms it, so the one after only arms again.
        rc, _, stderr = self.run_chat('abc\x03\x03x\x7f\x03one\rexit\r')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(self.questions(), ['one'])

    def test_failed_turn_returns_to_the_prompt(self):
        self.turns = [
            metadata()
            + event('assistantResponseEvent', {'content': 'Par'})
            + error_frame(),
            answer('Second.'),
        ]
        rc, stdout, stderr = self.run_chat('one\rtwo\rexit\r')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(stdout, '> one\nPar\n\n> two\nSecond.\n\n')
        self.assertIn('InternalFailure', stderr)
        self.assertEqual(self.conversation_ids(), [None, 'c-42'])

    def run_chat_with_blocked_close(self, keys):
        blocked = BlockingStream(event('initial-response', {}) + answer('Par'))
        self.turns.insert(0, blocked)

        def interrupt(pipe_input):
            blocked.started.wait(TIMEOUT)
            pipe_input.send_text(keys)

        try:
            result = self.run_chat('one\r', then=interrupt)
            self.assertFalse(blocked.closed.is_set())
        finally:
            blocked.allow_close.set()
        self.assertTrue(blocked.closed.wait(TIMEOUT))
        return result

    def test_ctrl_c_starts_the_next_turn_while_close_is_blocked(self):
        self.turns = [answer('Second.')]
        rc, stdout, stderr = self.run_chat_with_blocked_close(
            '\x03two\rexit\r'
        )
        self.assertEqual(rc, 0, stderr)
        self.assertIn(CANCELLED, stderr)
        self.assertTrue(stdout.endswith('> two\nSecond.\n\n'), stdout)

    def test_ctrl_d_quits_while_close_is_blocked(self):
        rc, stdout, stderr = self.run_chat_with_blocked_close('queued\r\x04')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(self.questions(), ['one'])
        self.assertEqual(stdout, '> one\nPar\n\n')
        self.assertIn('aws chat --conversation-id c-42', stderr)

    def test_failure_without_a_message_names_the_error(self):
        self.turns = [RaisingStream(ConnectionError())]
        rc, _, stderr = self.run_chat('one\rexit\r')
        self.assertEqual(rc, 0, stderr)
        self.assertIn('ConnectionError', stderr)

    def test_credentials_are_resolved_before_the_screen_starts(self):
        def fetch():
            # A prompt here, such as for an MFA code, must run before the
            # screen starts, not in a turn's thread.
            fetched.append(get_app_or_none() is None)
            fetched.append(
                threading.current_thread() is threading.main_thread()
            )
            return {
                'access_key': 'a',
                'secret_key': 's',
                'token': None,
                'expiry_time': '2100-01-01T00:00:00Z',
            }

        fetched = []
        credentials = DeferredRefreshableCredentials(fetch, 'assume-role')
        with mock.patch.object(
            self.session, 'get_credentials', return_value=credentials
        ):
            rc, _, stderr = self.run_chat('one\rexit\r')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(fetched, [True, True])
        self.assertEqual(self.questions(), ['one'])

    def test_missing_credentials_fail_before_the_screen_starts(self):
        with mock.patch.object(
            self.session, 'get_credentials', return_value=None
        ):
            rc, _, stderr = self.run_chat('one\rexit\r')
        self.assertEqual(rc, 253)
        self.assertIn('Unable to locate credentials', stderr)
        self.assertNotIn(WELCOME, stderr)
        self.assertEqual(self.sent, [])

    def test_needs_an_interactive_terminal(self):
        rc, _, stderr = self.run_chat('one\r', tty=False)
        self.assertEqual(rc, 252)
        self.assertIn('aws ask', stderr)
        self.assertEqual(self.sent, [])
