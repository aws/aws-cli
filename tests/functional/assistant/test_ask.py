# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import json
from unittest import mock

from urllib3.exceptions import ReadTimeoutError

from awscli.customizations.assistant.client import (
    LITE_SERVICE_NAME,
    SERVICE_NAME,
    TARGET_HEADER,
    TARGET_HEADER_VALUE,
)
from awscli.customizations.assistant.conversation import (
    DISCLAIMER,
    LITE_NOTICE,
)
from awscli.customizations.assistant.render import NOT_SHOWN_NOTE
from awscli.customizations.assistant.turn import Turn
from awscli.testutils import BaseCLIDriverTest
from tests.functional.assistant import (
    BaseAssistantTest,
    RawStream,
    account_access_notice,
    components,
    error_frame,
    event,
    lite_account_answer,
    metadata,
)


class TimingOutStream(RawStream):
    """Sends its frames, then the socket read times out."""

    def stream(self, **kwargs):
        yield self._data
        raise ReadTimeoutError(None, None, 'Read timed out.')


class BaseAskTest(BaseAssistantTest):
    def run_ask(self, *args):
        return self.run_cli('ask', *args)


class TestCommandTable(BaseCLIDriverTest):
    def test_generated_service_command_is_removed(self):
        command_table = self.driver._get_command_table()
        self.assertIn('ask', command_table)
        self.assertNotIn(SERVICE_NAME, command_table)
        self.assertNotIn(LITE_SERVICE_NAME, command_table)


class TestAskRequest(BaseAskTest):
    def test_socket_timeouts(self):
        timeouts = []

        def record_timeouts(context, **kwargs):
            config = context['client_config']
            timeouts.append((config.read_timeout, config.connect_timeout))

        self.session.register(
            f'before-call.{SERVICE_NAME}.SendMessage', record_timeouts
        )
        cases = [
            ([], (300, 60)),
            (['--cli-read-timeout', '30'], (30, 60)),
            (['--cli-connect-timeout', '0'], (300, None)),
            (
                ['--cli-read-timeout', '0', '--cli-connect-timeout', '3'],
                (None, 3),
            ),
        ]
        for flags, expected in cases:
            with self.subTest(flags=flags):
                timeouts.clear()
                rc, _, stderr = self.run_ask('q', *flags)
                self.assertEqual(rc, 0, stderr)
                self.assertEqual(timeouts, [expected])

    def test_request_identifies_the_cli(self):
        rc, _, _ = self.run_ask('how many buckets?')
        self.assertEqual(rc, 0)
        body = self.request['body']
        self.assertEqual(body['source'], 'AWS_CLI')
        state = body['conversationState']
        self.assertNotIn('conversationId', state)
        self.assertNotIn('history', state)
        self.assertEqual(self.context['consoleState'], {'region': 'us-east-1'})

    def test_target_header_is_signed(self):
        self.run_ask('q')
        headers = self.request['headers']
        self.assertEqual(headers[TARGET_HEADER], TARGET_HEADER_VALUE)
        signed = headers['Authorization'].split('SignedHeaders=')[1]
        self.assertIn(TARGET_HEADER, signed.split(',')[0].split(';'))
        self.assertNotIn('Origin', headers)

    def test_conversation_id_continues_a_conversation(self):
        self.run_ask('q', '--conversation-id', 'c-1')
        state = self.request['body']['conversationState']
        self.assertEqual(state['conversationId'], 'c-1')


class TestAskRegions(BaseAskTest):
    def test_region_picks_the_endpoint(self):
        self.run_ask('q', '--region', 'eu-central-1')
        self.assertEqual(
            self.request['url'], 'https://q.eu-central-1.amazonaws.com/'
        )
        self.assertIn(
            '/eu-central-1/q/aws4_request',
            self.request['headers']['Authorization'],
        )

    def test_target_region_defaults_to_region_flag(self):
        self.environ['AWS_DEFAULT_REGION'] = 'eu-central-1'
        self.run_ask('q', '--region', 'us-east-1')
        self.assertEqual(self.context['consoleState'], {'region': 'us-east-1'})

    def test_target_region_overrides_region_flag(self):
        self.run_ask(
            'q', '--region', 'us-east-1', '--target-region', 'us-west-2'
        )
        self.assertEqual(self.context['consoleState'], {'region': 'us-west-2'})
        self.assertNotIn(
            'hasConsentedToCrossRegionCalls',
            self.context.get('userSettings', {}),
        )

    def test_unsupported_region_fails_before_sending(self):
        self.environ['AWS_DEFAULT_REGION'] = 'us-west-2'
        rc, _, stderr = self.run_ask('q')
        self.assertEqual(rc, 252)
        self.assertIn(
            'The AWS assistant does not run in us-west-2. Pass --region '
            'us-east-1 (or --region eu-central-1). To keep looking at '
            'resources in us-west-2, also pass --target-region us-west-2.',
            stderr,
        )
        self.assertEqual(self.sent, [])

    def test_unsupported_region_with_a_target_region_asks_only_for_region(
        self,
    ):
        for args in (
            ('--target-region', 'us-west-2'),
            ('--target-region', 'us-west-2', '--region', 'us-west-2'),
        ):
            with self.subTest(args=args):
                self.environ['AWS_DEFAULT_REGION'] = 'us-west-2'
                rc, _, stderr = self.run_ask('q', *args)
                self.assertEqual(rc, 252)
                self.assertIn('Pass --region us-east-1', stderr)
                self.assertNotIn('also pass --target-region', stderr)

    def test_missing_profile_is_reported_before_the_region(self):
        self.environ['AWS_DEFAULT_REGION'] = 'us-west-2'
        rc, _, stderr = self.run_ask('q', '--profile', 'nope')
        self.assertEqual(rc, 255)
        self.assertIn('nope', stderr)
        self.assertNotIn('does not run in', stderr)


class TestAskOutput(BaseAskTest):
    def test_debug_timing_includes_the_request(self):
        def make_turn():
            # Five seconds elapse while the HTTP request is in flight.
            return Turn(clock=lambda: 5.0 if self.sent else 0.0)

        with mock.patch('awscli.customizations.assistant.ask.Turn', make_turn):
            rc, _, stderr = self.run_ask('q', '--debug')
        self.assertEqual(rc, 0, stderr)
        self.assertIn(
            'Turn timing: first text after 5.00 s, total 5.00 s', stderr
        )

    def test_answer_on_stdout_conversation_id_on_stderr(self):
        rc, stdout, stderr = self.run_ask('q')
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, 'Two buckets.\n')
        self.assertIn('Conversation ID: c-42', stderr)

    def test_disclaimer_follows_the_answer_on_stderr(self):
        rc, stdout, stderr = self.run_ask('q')
        self.assertEqual(rc, 0, stderr)
        self.assertNotIn(DISCLAIMER, stdout)
        self.assertTrue(stderr.endswith(f'{DISCLAIMER}\n'), stderr)

    def test_notes_are_dim_only_when_stderr_is_coloured(self):
        cases = (
            ('auto', False, False),
            ('auto', True, True),
            ('on', False, True),
            ('off', True, False),
        )
        for color, stderr_tty, dim in cases:
            with self.subTest(color=color, stderr_tty=stderr_tty):
                with mock.patch(
                    'awscli.customizations.assistant.ask.is_stderr_a_tty',
                    return_value=stderr_tty,
                ):
                    rc, stdout, stderr = self.run_ask('q', '--color', color)
                self.assertEqual(rc, 0, stderr)
                self.assertEqual(stdout, 'Two buckets.\n')
                for line in ('Conversation ID: c-42', DISCLAIMER):
                    expected = (
                        f'\x1b[2m{line}\x1b[0m\n' if dim else f'{line}\n'
                    )
                    self.assertIn(expected, stderr)

    def test_empty_conversation_id_is_rejected(self):
        rc, _, stderr = self.run_ask('q', '--conversation-id', '')
        self.assertEqual(rc, 252)
        self.assertIn('--conversation-id must not be empty', stderr)
        self.assertEqual(self.sent, [])

    def test_unknown_conversation_says_to_check_the_id_and_region(self):
        self.turns = [
            (400, 'ResourceNotFoundException', {'message': 'Not found'})
        ] * 2
        rc, _, stderr = self.run_ask(
            'q', '--conversation-id', 'c-1', '--region', 'eu-central-1'
        )
        self.assertEqual(rc, 254)
        self.assertIn('No conversation c-1 was found in eu-central-1.', stderr)
        rc, _, stderr = self.run_ask(
            'q', '--conversation-id', 'c-1', '--cli-error-format', 'json'
        )
        self.assertEqual(rc, 254)
        self.assertEqual(json.loads(stderr)['Message'], 'Not found')

    def test_unknown_event_and_component_are_tolerated(self):
        clarification = {
            'interactionComponentId': 'clarification_1',
            'interactionComponent': {'clarification': {'questions': []}},
        }
        self.frames = (
            metadata()
            + event('brandNewEvent', {'anything': True})
            + components(clarification)
            + event('assistantResponseEvent', {'content': 'Partly.'})
        )
        rc, stdout, stderr = self.run_ask('q')
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, 'Partly.\n')
        self.assertIn(NOT_SHOWN_NOTE, stderr)

    def test_mid_stream_error_keeps_the_partial_answer(self):
        self.frames = (
            metadata()
            + event('assistantResponseEvent', {'content': 'So far'})
            + error_frame()
        )
        rc, stdout, stderr = self.run_ask('q')
        self.assertEqual(rc, 254)
        self.assertEqual(stdout, 'So far\n')
        self.assertIn('InternalFailure', stderr)

    def test_read_timeout_keeps_the_partial_answer(self):
        # botocore reads the event stream straight from urllib3, so a
        # timeout mid-stream raises urllib3's error, not botocore's.
        frames = metadata() + event(
            'assistantResponseEvent', {'content': 'So far'}
        )
        self.turns = [TimingOutStream(event('initial-response', {}) + frames)]
        rc, stdout, stderr = self.run_ask('q')
        self.assertEqual(rc, 255)
        self.assertEqual(stdout, 'So far\n')
        self.assertIn('Read timed out', stderr)

    def test_piped_answer_keeps_its_markdown(self):
        self.frames = metadata() + event(
            'assistantResponseEvent', {'content': '## Buckets\n\n- **a**'}
        )
        rc, stdout, _ = self.run_ask('q')
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, '## Buckets\n\n- **a**\n')

    def test_color_on_renders_markdown_when_piped(self):
        self.frames = metadata() + event(
            'assistantResponseEvent', {'content': '## Buckets\n\n- **a**'}
        )
        rc, stdout, _ = self.run_ask('q', '--color', 'on')
        self.assertEqual(rc, 0)
        self.assertEqual(
            stdout,
            '\x1b[1;4mBuckets\x1b[0m\n\n' '\x1b[1m• \x1b[0m\x1b[1ma\x1b[0m\n',
        )

    def test_escape_sequences_from_the_service_are_removed(self):
        self.frames = metadata() + event(
            'assistantResponseEvent', {'content': 'ok\x1b]0;title\x07 done'}
        )
        rc, stdout, _ = self.run_ask('q', '--color', 'on')
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, 'ok]0;title done\n')


class TestAskLite(BaseAskTest):
    def test_account_access_alert_is_rendered(self):
        self.lite_frames = components(
            {
                'interactionComponentId': 'account_access_required',
                'interactionComponent': {
                    'alert': {
                        'type': 'WARNING',
                        'content': [{'text': {'content': 'Access required.'}}],
                    }
                },
            }
        )
        rc, stdout, stderr = self.run_ask('q', '--lite')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(stdout, 'Warning: Access required.\n')

    def test_account_access_notices_surround_the_answer_and_sources(self):
        self.lite_frames = lite_account_answer()
        rc, stdout, stderr = self.run_ask('q', '--lite')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(
            stdout,
            'Access required.\n\nUse S3.\n\n'
            'Sources:\n- S3: https://example.com/s3\n\nTry again.\n',
        )

    def test_stream_error_preserves_the_notice_and_partial_answer(self):
        self.lite_frames = (
            account_access_notice(
                'account_access_required', 'Access required.'
            )
            + event('assistantResponseEvent', {'content': 'So far'})
            + error_frame()
        )
        rc, stdout, _ = self.run_ask('q', '--lite')
        self.assertEqual(rc, 254)
        self.assertEqual(stdout, 'Access required.\n\nSo far\n')

    def test_allowed_question_is_one_request(self):
        lite_clients = []
        self.session.register(
            'creating-client-class.qlite',
            lambda **kwargs: lite_clients.append(kwargs),
        )
        rc, _, stderr = self.run_ask('q')
        self.assertEqual(lite_clients, [])
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(self.probes, [])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.lite_sent, [])
        self.assertNotIn(LITE_NOTICE, stderr)

    def test_denied_question_falls_back_to_lite(self):
        lite_clients = []
        self.session.register(
            'creating-client-class.qlite',
            lambda **kwargs: lite_clients.append(kwargs),
        )
        self.turns = [
            (
                403,
                'AccessDeniedException',
                {'message': 'Denied q:SendMessage.'},
            )
        ]
        rc, stdout, stderr = self.run_ask('how do I make a bucket?')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(stdout, 'Use the S3 console.\n')
        self.assertIn(LITE_NOTICE, stderr)
        self.assertNotIn('Denied q:SendMessage.', stderr)
        self.assertEqual(len(lite_clients), 1)
        self.assertNotIn('Conversation ID', stderr)
        self.assertEqual(self.probes, [])
        self.assertEqual(len(self.sent), 1)
        (request,) = self.lite_sent
        self.assertEqual(
            request['url'], 'https://global.assistant.console.api.aws/'
        )
        self.assertEqual(
            request['body'],
            {
                'prompt': 'how do I make a bucket?',
                'regionContext': 'us-east-1',
            },
        )
        self.assertEqual(
            request['headers']['X-Amz-Target'],
            'AssistantService.SendMessageLite',
        )

    def test_lite_fallback_uses_the_same_explicit_endpoint(self):
        self.turns = [(403, 'AccessDeniedException')]
        rc, _, stderr = self.run_ask(
            'q',
            '--region',
            'eu-central-1',
            '--target-region',
            'eu-west-1',
            '--endpoint-url',
            'https://gk.example.com',
        )
        self.assertEqual(rc, 0, stderr)
        (denied,) = self.sent
        (request,) = self.lite_sent
        self.assertEqual(denied['url'], 'https://gk.example.com/')
        self.assertEqual(request['url'], denied['url'])
        self.assertIn(
            '/us-east-1/q/aws4_request', request['headers']['Authorization']
        )
        self.assertEqual(request['body']['regionContext'], 'eu-west-1')

    def test_explicit_lite_uses_the_endpoint_override(self):
        rc, _, stderr = self.run_ask(
            'q', '--lite', '--endpoint-url', 'https://lite.example.com'
        )
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(self.probes, [])
        (request,) = self.lite_sent
        self.assertEqual(request['url'], 'https://lite.example.com/')

    def test_denied_question_cannot_continue_a_conversation(self):
        message = 'Missing Authentication Token'
        self.turns = [(403, 'AccessDeniedException', {'message': message})] * 2
        rc, _, stderr = self.run_ask('q', '--conversation-id', 'c-1')
        self.assertEqual(rc, 254)
        self.assertIn(message, stderr)
        self.assertIn('start a new conversation with --lite', stderr)
        rc, _, stderr = self.run_ask(
            'q', '--conversation-id', 'c-1', '--cli-error-format', 'json'
        )
        self.assertEqual(rc, 254)
        details = json.loads(stderr)
        self.assertEqual(details['Code'], 'AccessDeniedException')
        self.assertEqual(details['Message'], message)
        self.assertEqual(self.probes, [])
        self.assertEqual(self.lite_sent, [])

    def test_denial_message_is_not_shown(self):
        message = 'User is not authorized to perform: q:SendMessage'
        self.turns = [(403, 'AccessDeniedException', {'message': message})]
        rc, stdout, stderr = self.run_ask('q')
        self.assertEqual(rc, 0, stderr)
        self.assertNotIn(message, stderr)
        self.assertEqual(stderr, f'{LITE_NOTICE}\n{DISCLAIMER}\n')
        self.assertEqual(stdout, 'Use the S3 console.\n')
        self.assertEqual(len(self.lite_sent), 1)

    def test_lite_needs_both_the_status_and_the_code(self):
        for status, code in (
            (400, 'AccessDeniedException'),
            (403, 'ExpiredTokenException'),
        ):
            with self.subTest(status=status, code=code):
                self.sent.clear()
                self.turns = [(status, code, {'message': 'Service detail'})]
                rc, _, stderr = self.run_ask('q', '--cli-error-format', 'json')
                self.assertEqual(rc, 254)
                details = json.loads(stderr)
                self.assertEqual(details['Code'], code)
                self.assertEqual(details['Message'], 'Service detail')
                self.assertEqual(len(self.sent), 1)
                self.assertEqual(self.lite_sent, [])

    def test_bad_credentials_are_not_a_denial(self):
        for state in ('invalid', 'expired'):
            with self.subTest(state=state):
                self.sent.clear()
                message = (
                    f'The security token included in the request is {state}.'
                )
                self.turns = [
                    (403, 'AccessDeniedException', {'message': message})
                ]
                rc, _, stderr = self.run_ask('q')
                self.assertEqual(rc, 254)
                self.assertIn(message, stderr)
                # Lite needs the same credentials, so it isn't offered.
                self.assertNotIn('--lite', stderr)
                self.assertNotIn(LITE_NOTICE, stderr)
                self.assertEqual(self.lite_sent, [])

    def test_lite_flag_skips_the_probe(self):
        rc, stdout, stderr = self.run_ask('q', '--lite')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(stdout, 'Use the S3 console.\n')
        self.assertNotIn(LITE_NOTICE, stderr)
        self.assertEqual(self.probes, [])
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.lite_sent), 1)

    def test_lite_flag_cannot_continue_a_conversation(self):
        rc, _, stderr = self.run_ask('q', '--lite', '--conversation-id', 'c')
        self.assertEqual(rc, 252)
        self.assertIn('--lite', stderr)
        self.assertEqual(self.lite_sent, [])

    def test_lite_prompt_limit_is_checked_before_sending(self):
        rc, _, stderr = self.run_ask('x' * 4001, '--lite')
        self.assertEqual(rc, 252)
        self.assertIn('4,000 characters', stderr)
        self.assertEqual(self.lite_sent, [])

    def test_lite_passes_through_service_errors(self):
        for status, code, message in (
            (403, 'AccessDeniedException', 'Expired session.'),
            (503, 'ServiceUnavailableException', 'Temporarily unavailable.'),
            (402, 'ServiceQuotaExceededException', 'Quota reached.'),
        ):
            with self.subTest(code=code):
                # botocore retries a 503, so answer every attempt.
                self.lite_turns = [(status, code, {'message': message})] * 5
                rc, _, stderr = self.run_ask('q', '--lite')
                self.assertEqual(rc, 254)
                self.assertIn(
                    f'An error occurred ({code}) when calling the '
                    'SendMessageLite operation',
                    stderr,
                )
                self.assertTrue(
                    stderr.rstrip().endswith(f': {message}'), stderr
                )

    def test_lite_flag_works_in_any_region(self):
        rc, _, stderr = self.run_ask('q', '--lite', '--region', 'us-west-2')
        self.assertEqual(rc, 0, stderr)
        (request,) = self.lite_sent
        self.assertEqual(request['body']['regionContext'], 'us-west-2')

    def test_lite_quota_error_preserves_json_and_exit_code(self):
        for flags in (['--lite'], []):
            with self.subTest(flags=flags):
                self.turns = [(403, 'AccessDeniedException')]
                self.lite_turns = [
                    (
                        402,
                        'ServiceQuotaExceededException',
                        {'message': 'Quota reached.', 'quotaCode': 'DAILY'},
                    )
                ]
                rc, stdout, stderr = self.run_ask(
                    'q', '--cli-error-format', 'json', *flags
                )
                self.assertEqual(rc, 254)
                self.assertEqual(stdout, '')
                details = json.loads(stderr)
                self.assertEqual(
                    details['Code'], 'ServiceQuotaExceededException'
                )
                self.assertEqual(details['Message'], 'Quota reached.')
                self.assertEqual(details['quotaCode'], 'DAILY')


class TestAskStructured(BaseAskTest):
    DOCUMENT = {'buckets': [{'name': 'a', 'region': 'us-east-1'}]}

    def setUp(self):
        super().setUp()
        self.frames = metadata() + event(
            'assistantResponseEvent', {'content': json.dumps(self.DOCUMENT)}
        )

    def test_structured_asks_for_json(self):
        rc, _, stderr = self.run_ask('q', '--structured')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(
            self.context['additionalContext'],
            [
                {
                    'name': 'json-output-requested',
                    'description': (
                        'The client wants the answer as one JSON document.'
                    ),
                    'innerContext': 'true',
                }
            ],
        )

    def test_without_structured_no_additional_context(self):
        self.run_ask('q')
        self.assertNotIn('additionalContext', self.context)

    def test_document_is_printed_as_json(self):
        rc, stdout, stderr = self.run_ask('q', '--structured')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(
            stdout,
            '{\n'
            '    "buckets": [\n'
            '        {\n'
            '            "name": "a",\n'
            '            "region": "us-east-1"\n'
            '        }\n'
            '    ]\n'
            '}\n',
        )
        self.assertEqual(stderr, f'Conversation ID: c-42\n{DISCLAIMER}\n')

    def test_output_picks_the_format(self):
        cases = [
            ('yaml', 'buckets:\n- name: a\n  region: us-east-1\n'),
            ('text', 'BUCKETS\ta\tus-east-1\n'),
        ]
        for output, expected in cases:
            with self.subTest(output=output):
                rc, stdout, stderr = self.run_ask(
                    'q', '--structured', '--output', output
                )
                self.assertEqual(rc, 0, stderr)
                self.assertEqual(stdout, expected)

    def test_query_selects_from_the_document(self):
        rc, stdout, stderr = self.run_ask(
            'q',
            '--structured',
            '--query',
            'buckets[].name',
            '--output',
            'text',
        )
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(stdout, 'a\n')

    def test_code_fence_is_not_json(self):
        fenced = f'```json\n{json.dumps(self.DOCUMENT)}\n```'
        self.frames = metadata() + event(
            'assistantResponseEvent', {'content': fenced}
        )
        rc, stdout, stderr = self.run_ask('q', '--structured')
        self.assertEqual(rc, 255)
        self.assertEqual(stdout, '')
        self.assertIn(fenced, stderr)

    def test_answer_that_is_not_json_is_an_error(self):
        self.frames = metadata() + event(
            'assistantResponseEvent', {'content': 'You have one bucket.'}
        )
        rc, stdout, stderr = self.run_ask('q', '--structured')
        self.assertEqual(rc, 255)
        self.assertEqual(stdout, '')
        self.assertEqual(
            stderr,
            'You have one bucket.\n'
            'Conversation ID: c-42\n'
            f'{DISCLAIMER}\n'
            '\n'
            'aws: [ERROR]: The assistant did not answer with valid JSON.\n',
        )

    def test_stream_failure_prints_nothing_on_stdout(self):
        self.frames = (
            metadata()
            + event('assistantResponseEvent', {'content': '{"buckets": ['})
            + error_frame()
        )
        rc, stdout, stderr = self.run_ask('q', '--structured')
        self.assertEqual(rc, 254)
        self.assertEqual(stdout, '')
        self.assertIn('Conversation ID: c-42', stderr)

    def test_structured_cannot_be_used_with_lite(self):
        rc, stdout, stderr = self.run_ask('q', '--structured', '--lite')
        self.assertEqual(rc, 252)
        self.assertEqual(stdout, '')
        self.assertIn(
            '--structured cannot be used with --lite: the '
            'documentation-only assistant cannot answer in JSON.',
            stderr,
        )
        self.assertEqual(self.sent, [])
        self.assertEqual(self.lite_sent, [])

    def test_denied_question_does_not_fall_back_to_lite(self):
        self.turns = [
            (
                403,
                'AccessDeniedException',
                {'message': 'Denied q:SendMessage.'},
            )
        ]
        rc, stdout, stderr = self.run_ask('q', '--structured')
        self.assertEqual(rc, 254)
        self.assertEqual(stdout, '')
        self.assertIn('Denied q:SendMessage.', stderr)
        self.assertNotIn('--lite', stderr)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.lite_sent, [])
