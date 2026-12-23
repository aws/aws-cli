# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
"""Tests for ``aws amplifygen3 deployment authorize``.

``AmplifyApiClient``, ``resolve_app_name``, and
``validate_aws_credentials`` are mocked at the command's import site.
The tests assert that the positional commit hash reaches
``authorize_fork_pr_deployment`` normalized to lowercase, that the
``Outcome`` enum drives which message the user sees, and that a
malformed hash is rejected without any wire call.
"""

import io
import json
import pathlib
import unittest
from unittest.mock import MagicMock, patch

from awscli.botocore.loaders import create_loader
from awscli.botocore.model import ServiceModel
from awscli.customizations.amplifygen3.base import _resolve_error_format
from awscli.customizations.amplifygen3.deploy.authorize import (
    COMMIT_ARG_NAME,
    DeploymentAuthorizeCommand,
    _validate_commit_sha,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.errorhandler import VALID_ERROR_FORMATS
from awscli.customizations.amplifygen3.api import SERVICE_NAME

_SHA = 'a' * 40
_OTHER_SHA = '0123456789abcdef0123456789abcdef01234567'


def _make_parsed_args(
    commit=_SHA,
    app=None,
    env='preview',
    config='amplify.jsonc',
):
    args = MagicMock()
    # The positional's dest is its dashed name, so it can only be set
    # (and read) through setattr/getattr.
    setattr(args, COMMIT_ARG_NAME, commit)
    args.app = app
    args.env = env
    args.config = config
    return args


def _make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    g = MagicMock()
    g.region = region
    g.endpoint_url = endpoint_url
    g.output = output
    # Real parsed_globals always carry these three. Left as bare Mocks
    # they are each truthy and quietly divert the code under test:
    # ``query`` sends every test down the structured-output path, and
    # ``cli_error_format`` resolves to a value outside
    # VALID_ERROR_FORMATS, so ``write_amplify_error`` renders through its
    # invalid-format fallback instead of the enhanced path. That
    # fallback emits identical stderr, so the error assertions would
    # keep passing while never exercising the real path.
    g.query = None
    g.color = 'off'
    g.cli_error_format = 'enhanced'
    return g


def _run(
    response=None,
    side_effect=None,
    parsed_args=None,
    parsed_globals=None,
    resolved_app='my-app',
):
    cmd = DeploymentAuthorizeCommand(MagicMock())
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with (
        patch(
            'awscli.customizations.amplifygen3.deploy.authorize.AmplifyApiClient'
        ) as mock_client_cls,
        patch(
            'awscli.customizations.amplifygen3.deploy.authorize.resolve_app_name',
            return_value=resolved_app,
        ) as mock_resolve,
        patch(
            'awscli.customizations.amplifygen3.deploy.authorize.'
            'validate_aws_credentials'
        ) as mock_validate,
    ):
        api = mock_client_cls.return_value
        if side_effect is not None:
            api.authorize_fork_pr_deployment.side_effect = side_effect
        else:
            if response is None:
                response = {'Outcome': 'ACCEPTED'}
            api.authorize_fork_pr_deployment.return_value = response
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)
    return (
        rc,
        stdout.getvalue(),
        stderr.getvalue(),
        mock_client_cls,
        mock_resolve,
        mock_validate,
    )


class TestAuthorizeHappyPath(unittest.TestCase):
    def test_returns_rc_0(self):
        rc, _, stderr, _, _, _ = _run()
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')

    def test_validates_credentials(self):
        _, _, _, _, _, mock_validate = _run()
        mock_validate.assert_called_once()

    def test_calls_api_with_app_env_and_commit(self):
        _, _, _, mock_client_cls, _, _ = _run(
            parsed_args=_make_parsed_args(commit=_OTHER_SHA, env='staging'),
        )
        api = mock_client_cls.return_value
        api.authorize_fork_pr_deployment.assert_called_once_with(
            'my-app',
            'staging',
            _OTHER_SHA,
        )

    def test_env_defaults_to_preview(self):
        _, _, _, mock_client_cls, _, _ = _run()
        api = mock_client_cls.return_value
        args, _ = api.authorize_fork_pr_deployment.call_args
        self.assertEqual(args[1], 'preview')

    def test_resolves_app_with_app_and_config(self):
        _, _, _, _, mock_resolve, _ = _run(
            parsed_args=_make_parsed_args(
                app='explicit', config='custom.jsonc'
            ),
        )
        mock_resolve.assert_called_once_with('explicit', 'custom.jsonc')

    def test_uppercase_hash_is_lowercased_on_the_wire(self):
        # The CommitSha shape is lowercase-only; a hash pasted from a
        # browser is often not, and must not be rejected for it.
        _, _, _, mock_client_cls, _, _ = _run(
            parsed_args=_make_parsed_args(commit=_OTHER_SHA.upper()),
        )
        api = mock_client_cls.return_value
        args, _ = api.authorize_fork_pr_deployment.call_args
        self.assertEqual(args[2], _OTHER_SHA)

    def test_surrounding_whitespace_is_stripped(self):
        _, _, _, mock_client_cls, _, _ = _run(
            parsed_args=_make_parsed_args(commit=f'  {_OTHER_SHA}\n'),
        )
        api = mock_client_cls.return_value
        args, _ = api.authorize_fork_pr_deployment.call_args
        self.assertEqual(args[2], _OTHER_SHA)


class TestAuthorizeOutcomeMessages(unittest.TestCase):
    # The service replays a waiting event on every call and its response says
    # only whether the authorization was newly recorded, so neither message
    # may say whether a build started.

    def test_authorized_names_the_commit_and_env_and_says_when_a_build_starts(
        self,
    ):
        _, stdout, _, _, _, _ = _run(
            response={'Outcome': 'ACCEPTED'},
            parsed_args=_make_parsed_args(commit=_OTHER_SHA, env='staging'),
        )
        self.assertIn(
            f"Authorized commit {_OTHER_SHA[:7]} for deployment to "
            "environment 'staging'. If its pull-request event was already "
            'waiting, the build starts now; otherwise it starts when the '
            'event arrives.',
            stdout,
        )

    def test_authorized_does_not_claim_a_build_started(self):
        # A first authorization with no event waiting starts nothing yet.
        _, stdout, _, _, _, _ = _run(response={'Outcome': 'ACCEPTED'})
        self.assertNotIn('The preview build starts now', stdout)
        self.assertIn('If its pull-request event was already waiting', stdout)

    def test_authorized_warns_authorization_is_per_commit(self):
        # The per-commit scope is the whole security property; the
        # success message must not let the user assume the PR is now
        # trusted wholesale.
        _, stdout, _, _, _, _ = _run(response={'Outcome': 'ACCEPTED'})
        self.assertIn('this commit only', stdout)

    def test_already_authorized_says_a_waiting_event_was_sent(self):
        _, stdout, _, _, _, _ = _run(
            response={'Outcome': 'ALREADY_ACCEPTED'},
            parsed_args=_make_parsed_args(commit=_OTHER_SHA),
        )
        self.assertIn(
            f'Commit {_OTHER_SHA[:7]} was already authorized for '
            "environment 'preview'. If its pull-request event was waiting, "
            'it was sent now and the build starts.',
            stdout,
        )

    def test_already_authorized_does_not_claim_nothing_started(self):
        # The call replays a waiting event, so a build can start.
        _, stdout, _, _, _, _ = _run(response={'Outcome': 'ALREADY_ACCEPTED'})
        self.assertNotIn('No new deployment', stdout)
        self.assertNotIn('nothing new', stdout)

    def test_already_authorized_returns_rc_0(self):
        # Idempotent on the wire, so idempotent at the CLI too.
        rc, _, stderr, _, _, _ = _run(response={'Outcome': 'ALREADY_ACCEPTED'})
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')

    def test_the_command_help_does_not_say_a_repeat_starts_nothing(self):
        description = DeploymentAuthorizeCommand.DESCRIPTION
        self.assertNotIn('starts nothing new', description)
        self.assertIn('a waiting event is sent once', description)

    def test_the_example_shows_what_the_command_prints(self):
        # The example's output lines are the CLI's own messages, without the
        # check mark, so the two cannot drift apart again.
        import awscli

        example = (
            pathlib.Path(awscli.__file__).parent
            / 'examples'
            / 'amplifygen3'
            / 'deployment'
            / 'authorize.rst'
        ).read_text()
        self.assertNotIn('No new deployment was started', example)
        self.assertNotIn('The preview build starts now', example)
        for outcome in ('ACCEPTED', 'ALREADY_ACCEPTED'):
            with self.subTest(outcome):
                _, stdout, _, _, _, _ = _run(
                    response={'Outcome': outcome},
                    parsed_args=_make_parsed_args(
                        commit='a1b2c3d4e5f6' + '0' * 28
                    ),
                )
                first_line = stdout.splitlines()[0].replace('\u2713 ', '', 1)
                self.assertIn(first_line, example)

    def test_unknown_outcome_is_reported_verbatim(self):
        # The service models Outcome as an enum so it can grow; an
        # unrecognized value must not be described as one of the two
        # this version knows.
        rc, stdout, _, _, _, _ = _run(response={'Outcome': 'REFRESHED'})
        self.assertEqual(rc, 0)
        self.assertIn('REFRESHED', stdout)
        self.assertNotIn('already authorized', stdout)

    def test_message_points_at_deployment_list_for_status(self):
        _, stdout, _, _, _, _ = _run(
            parsed_args=_make_parsed_args(env='staging')
        )
        self.assertIn('aws amplifygen3 deployment list -e staging', stdout)

    def test_the_status_command_is_a_next_step_after_the_note(self):
        _, stdout, _, _, _, _ = _run(
            response={'Outcome': 'ACCEPTED'},
            parsed_args=_make_parsed_args(env='staging'),
        )
        self.assertTrue(
            stdout.endswith(
                '  Note: This covers this commit only. A new push to the '
                'pull request needs authorizing again.\n'
                '\n'
                'Next:\n'
                '  Track the deployment:\n'
                '    aws amplifygen3 deployment list -e staging\n'
            ),
            stdout,
        )


class TestAuthorizeJsonOutput(unittest.TestCase):
    def test_json_output_dumps_response_without_metadata(self):
        response = {
            'Outcome': 'ACCEPTED',
            'ResponseMetadata': {'HTTPStatusCode': 200},
        }
        _, stdout, _, _, _, _ = _run(
            response=response,
            parsed_globals=_make_parsed_globals(output='json'),
        )
        payload = json.loads(stdout)
        self.assertEqual(payload['Outcome'], 'ACCEPTED')
        self.assertNotIn('ResponseMetadata', payload)

    def test_json_output_suppresses_human_message(self):
        _, stdout, _, _, _, _ = _run(
            response={'Outcome': 'ACCEPTED'},
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertNotIn('Authorized commit', stdout)


class TestAuthorizeCommitValidation(unittest.TestCase):
    def test_abbreviated_hash_is_rejected_and_skips_wire_call(self):
        # PARAM_VALIDATION_ERROR_RC (252), not SERVICE_VALIDATION_RC:
        # the CLI refused the input and never called the service. The code
        # rides on ValidationError rather than being hardcoded here.
        rc, _, stderr, mock_client_cls, _, _ = _run(
            parsed_args=_make_parsed_args(commit='abc1234'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('not a valid commit hash', stderr)
        api = mock_client_cls.return_value
        api.authorize_fork_pr_deployment.assert_not_called()

    def test_abbreviated_hash_error_explains_why(self):
        # The hint points at the PR's head commit rather than local
        # HEAD: a maintainer authorizing someone else's fork PR does not
        # have that commit checked out.
        _, _, stderr, _, _, _ = _run(
            parsed_args=_make_parsed_args(commit='abc1234'),
        )
        self.assertIn('40-character', stderr)
        self.assertIn('headRefOid', stderr)

    def test_non_hex_hash_is_rejected(self):
        rc, _, stderr, mock_client_cls, _, _ = _run(
            parsed_args=_make_parsed_args(commit='z' * 40),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('not a valid commit hash', stderr)
        mock_client_cls.return_value.authorize_fork_pr_deployment.assert_not_called()

    def test_validation_runs_before_credentials_and_app_lookup(self):
        # A typo must be reported as a typo, not as a credential or
        # app-resolution failure.
        _, _, _, _, mock_resolve, mock_validate = _run(
            parsed_args=_make_parsed_args(commit='nope'),
        )
        mock_resolve.assert_not_called()
        mock_validate.assert_not_called()

    def test_helper_accepts_valid_hash(self):
        self.assertEqual(_validate_commit_sha(_OTHER_SHA), _OTHER_SHA)

    def test_helper_rejects_none(self):
        with self.assertRaises(ValidationError):
            _validate_commit_sha(None)

    def test_helper_rejects_41_chars(self):
        with self.assertRaises(ValidationError):
            _validate_commit_sha('a' * 41)

    def test_helper_rejects_embedded_newline(self):
        # \A / \Z rather than ^ / $ so a hash with a trailing newline
        # plus junk cannot slip through.
        with self.assertRaises(ValidationError):
            _validate_commit_sha(f'{_SHA}\nrm -rf /')


class TestAuthorizeErrors(unittest.TestCase):
    def test_parsed_globals_double_resolves_a_real_error_format(self):
        # Guards the test double rather than the command. If
        # ``cli_error_format`` is left as a bare Mock, it resolves to a
        # value outside VALID_ERROR_FORMATS and ``write_amplify_error``
        # renders via its invalid-format fallback. That produces byte
        # identical stderr, so every assertion below would keep passing
        # while the intended enhanced path went untested.
        self.assertEqual(
            _resolve_error_format(_make_parsed_globals(), MagicMock()),
            'enhanced',
        )
        self.assertIn('enhanced', VALID_ERROR_FORMATS)

    def test_unclassified_api_error_writes_stderr(self):
        # A bare AmplifyError is unclassified by definition, so it carries
        # GENERAL_ERROR_RC. Named subclasses get their own service-side
        # codes; see the not-found case below.
        rc, _, stderr, _, _, _ = _run(
            side_effect=AmplifyError(
                'Failed to authorize fork pull-request deployment: nope'
            )
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Failed to authorize', stderr)

    def test_not_found_renders_service_message(self):
        # A missing app, environment, or fork-PR event surfaces as a
        # plain ResourceNotFoundException; the error
        # envelope renders whatever message the service sends, with no
        # hint attached.
        rc, _, stderr, _, _, _ = _run(
            side_effect=AmplifyResourceNotFoundError(
                'No pending fork pull-request event for this commit.',
                status=404,
            )
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('No pending fork pull-request event', stderr)


class TestAuthorizeHelpTextAccuracy(unittest.TestCase):
    """The help text must not describe behavior the model lacks.

    An earlier draft said fork PRs "wait in 'aws amplifygen3 deployment list'
    with a pending-authorization state". ``DeploymentStatus`` has no such
    value, and no deployment exists until this call replays the pending
    event, so the claim was unsupportable.
    """

    def test_deployment_state_has_no_pending_authorization_value(self):
        # The premise of the tests below. If the service ever adds such a
        # state this fails, prompting a revisit of the wording.
        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        # The enum is DeploymentStatus. This asserted on 'DeploymentState',
        # a shape that has never existed in the model, so it raised
        # NoShapeFoundError instead of checking anything.
        states = service_model.shape_for('DeploymentStatus').enum
        self.assertNotIn('PENDING_AUTHORIZATION', states)
        self.assertFalse([s for s in states if 'AUTH' in s.upper()])

    def test_description_claims_no_pending_state_in_list(self):
        description = DeploymentAuthorizeCommand.DESCRIPTION
        self.assertNotIn('pending-authorization state', description)

    def test_description_says_no_deployment_exists_until_authorized(self):
        description = DeploymentAuthorizeCommand.DESCRIPTION
        self.assertIn('no deployment is created', description)

    def test_description_names_the_fork_pr_trigger(self):
        # An earlier draft pointed at --deploy-on-pull-request, which
        # writes the same-repo trigger and never parks a
        # PendingForkPREvent, so following it would not clear the error
        # this command reports.
        description = DeploymentAuthorizeCommand.DESCRIPTION
        self.assertIn('--deploy-on-fork-pull-request enable', description)
        self.assertNotIn(
            "'aws amplifygen3 env edit --deploy-on-pull-request enable'",
            description,
        )

    def test_commit_help_points_at_pr_head_not_local_head(self):
        # 'git rev-parse HEAD' is wrong for the actual use case: the
        # maintainer does not have the contributor's commit checked out.
        help_text = [
            e
            for e in DeploymentAuthorizeCommand.ARG_TABLE
            if e['name'] == COMMIT_ARG_NAME
        ][0]['help_text']
        self.assertIn('headRefOid', help_text)
        self.assertNotIn('git rev-parse HEAD', help_text)

    def test_help_strings_avoid_angle_bracket_placeholders(self):
        # The docs renderer treats <number> as markup in the OPTIONS
        # block and drops it, turning the example into
        # 'gh pr view --json headRefOid' -- a command that fails. Keep
        # every rendered help string bracket-free.
        strings = [DeploymentAuthorizeCommand.DESCRIPTION]
        strings += [
            e['help_text'] for e in DeploymentAuthorizeCommand.ARG_TABLE
        ]
        for text in strings:
            self.assertNotIn('<', text)
            self.assertNotIn('>', text)


class TestAuthorizeArgTable(unittest.TestCase):
    def setUp(self):
        self.cmd = DeploymentAuthorizeCommand(MagicMock())
        self.arg_table = self.cmd._build_arg_table()

    def test_commit_is_a_positional(self):
        arg = self.arg_table[COMMIT_ARG_NAME]
        self.assertTrue(arg.positional_arg)
        self.assertEqual(arg.cli_name, COMMIT_ARG_NAME)

    def test_commit_positional_is_not_marked_required(self):
        # argparse raises TypeError for `required` on a positional; a
        # positional without nargs is already required.
        self.assertFalse(self.arg_table[COMMIT_ARG_NAME].required)

    def test_env_has_short_alias_and_preview_default(self):
        env_arg = self.arg_table['env']
        parser = MagicMock()
        env_arg.add_to_parser(parser)
        args, kwargs = parser.add_argument.call_args
        self.assertEqual(args, ('--env', '-e'))
        self.assertEqual(kwargs['default'], 'preview')

    def test_app_and_config_have_short_aliases(self):
        for name, short in (('app', '-a'), ('config', '-c')):
            parser = MagicMock()
            self.arg_table[name].add_to_parser(parser)
            args, _ = parser.add_argument.call_args
            self.assertEqual(args, (f'--{name}', short))

    def test_declarative_arg_table_matches_built_table(self):
        # ARG_TABLE is what the doc generator reads; it must not drift
        # from the table argparse actually gets.
        declared = [entry['name'] for entry in self.cmd.ARG_TABLE]
        self.assertEqual(declared, list(self.arg_table))


class TestAuthorizeRegistration(unittest.TestCase):
    def test_registered_under_the_deployment_group(self):
        from awscli.customizations.amplifygen3.deploy.command import (
            DeploymentCommand,
        )

        entry = [
            s
            for s in DeploymentCommand.SUBCOMMANDS
            if s['name'] == 'authorize'
        ]
        self.assertEqual(len(entry), 1)
        self.assertIs(entry[0]['command_class'], DeploymentAuthorizeCommand)


if __name__ == '__main__':
    unittest.main()
