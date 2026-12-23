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
"""Unit tests for ``BranchDeleteCommand`` (``aws amplifygen3 branch delete``).

Coverage:
* Happy path with ``--yes`` -- one API call with ``(app, env, branch)``,
  RC 0, and a success line that says the deletion was *accepted* rather
  than finished, because the service removes the branch in the
  background.
* The production-branch guard: RC 252 with zero calls to
  ``validate_aws_credentials`` and zero calls to the API, so the one
  branch that can never be deleted costs no STS or service call.
  Asserted for the bare name and for a padded one.
* Confirmation: the prompt is consulted with ``skip=--yes``; declining
  returns RC 0, says nothing was deleted, and -- critically -- makes no
  credentials check and no wire call.
* Structured output for all three outcomes (deleted, declined, and the
  guard) emits exactly one JSON document, so a script never parses
  prose to learn what happened.
* Local rejections (bad name, bad ``--env``) return 252 with no wire
  call, and the name is checked before the app is resolved.
* Service failures map to their own codes: 404 -> 249, a service
  validation refusal -> its own code, a generic error -> 255, and
  ``KeyboardInterrupt`` -> 130 with no success output.
* Ordering is pinned directly: the guard runs before the prompt, and
  the prompt runs before the credentials check.
"""

import io
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.branch.delete import (
    BranchDeleteCommand,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    AuthError,
    ConfigError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)

_MODULE = 'awscli.customizations.amplifygen3.branch.delete'


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


def _make_session():
    """Return a minimal botocore session mock.

    ``get_config_variable`` answers from a real-looking map so the
    structured formatter can resolve a format when ``--output`` is
    absent.
    """
    session = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {'Account': '123456789012'}
    session.create_client.return_value = sts
    session.get_config_variable.side_effect = lambda name: {
        'output': 'json',
        'region': 'us-east-1',
    }.get(name)
    return session


def _make_command(session=None):
    return BranchDeleteCommand(session or _make_session())


def _make_parsed_args(
    name='feature-login', env='preview', app=None, config=None, yes=True
):
    args = MagicMock()
    args.name = name
    args.env = env
    args.app = app
    args.config = config
    # Defaults to True so the tests below drive the confirmed path
    # without knowing about the gate; TestConfirmation covers the gate.
    args.yes = yes
    return args


def _make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    pg.output = output
    # Real parsed_globals always carry these; a bare MagicMock would
    # make `query` truthy and flip every test into structured output.
    pg.query = None
    pg.color = 'off'
    return pg


def _run(
    cmd,
    parsed_args=None,
    parsed_globals=None,
    *,
    delete_side_effect=None,
    resolve_app_return='demo',
    resolve_app_side_effect=None,
    creds_side_effect=None,
    confirm_return=True,
):
    """Drive ``cmd._run_main`` with patched collaborators.

    Returns ``(rc, stdout, stderr, mock_api_cls, mock_creds,
    mock_confirm)``. ``_run_main`` rather than ``_execute`` so the error
    envelope -- and therefore the real exit codes -- are under test.
    """
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with (
        patch(f'{_MODULE}.AmplifyApiClient') as mock_api_cls,
        patch(f'{_MODULE}.validate_aws_credentials') as mock_creds,
        patch(f'{_MODULE}._resolve_app_or_exit') as mock_resolve,
        patch(f'{_MODULE}.confirm_deletion') as mock_confirm,
    ):
        api = mock_api_cls.return_value
        if delete_side_effect is not None:
            api.delete_branch.side_effect = delete_side_effect
        else:
            api.delete_branch.return_value = None

        if resolve_app_side_effect is not None:
            mock_resolve.side_effect = resolve_app_side_effect
        else:
            mock_resolve.return_value = resolve_app_return

        if creds_side_effect is not None:
            mock_creds.side_effect = creds_side_effect

        mock_confirm.return_value = confirm_return

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)

    return (
        rc,
        stdout.getvalue(),
        stderr.getvalue(),
        mock_api_cls,
        mock_creds,
        mock_confirm,
    )


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


class TestHappyPath(unittest.TestCase):
    def test_rc_0_on_success(self):
        rc, _, _, _, _, _ = _run(_make_command())
        self.assertEqual(rc, 0)

    def test_single_api_call_with_app_env_and_branch(self):
        rc, _, _, mock_api_cls, _, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(name='feature-login', env='preview'),
            resolve_app_return='demo',
        )
        self.assertEqual(rc, 0)
        mock_api_cls.return_value.delete_branch.assert_called_once_with(
            'demo', 'preview', 'feature-login'
        )

    def test_branch_name_is_stripped_before_the_call(self):
        _, _, _, mock_api_cls, _, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(name='  feature-login  '),
        )
        mock_api_cls.return_value.delete_branch.assert_called_once_with(
            'demo', 'preview', 'feature-login'
        )

    def test_success_line_names_branch_env_and_app(self):
        _, stdout, _, _, _, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(name='feature-login', env='qa'),
            resolve_app_return='my-app',
        )
        self.assertIn('feature-login', stdout)
        self.assertIn('qa', stdout)
        self.assertIn('my-app', stdout)

    def test_success_line_reports_acceptance_not_completion(self):
        # Deletion is asynchronous, so claiming the branch is gone would
        # be wrong.
        _, stdout, _, _, _, _ = _run(_make_command())
        self.assertIn('Deleting', stdout)
        self.assertIn('background', stdout)

    def test_success_line_carries_the_in_progress_mark(self):
        # An arrow, not a check: the deletion has started, not finished.
        _, stdout, _, _, _, _ = _run(_make_command())
        self.assertIn('\u2192 Deleting', stdout)
        self.assertNotIn('\u2713', stdout)

    def test_nothing_on_stderr(self):
        _, _, stderr, _, _, _ = _run(_make_command())
        self.assertEqual(stderr, '')


# ---------------------------------------------------------------------------
# Production guard
# ---------------------------------------------------------------------------


class TestProductionGuard(unittest.TestCase):
    """The production branch is refused locally, before any call."""

    def test_returns_252(self):
        rc, _, _, _, _, _ = _run(
            _make_command(), parsed_args=_make_parsed_args(name='production')
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_message_explains_why(self):
        _, _, stderr, _, _, _ = _run(
            _make_command(), parsed_args=_make_parsed_args(name='production')
        )
        self.assertIn('production branch', stderr)
        self.assertIn('cannot be deleted', stderr)

    def test_makes_no_api_call(self):
        _, _, _, mock_api_cls, _, _ = _run(
            _make_command(), parsed_args=_make_parsed_args(name='production')
        )
        mock_api_cls.return_value.delete_branch.assert_not_called()

    def test_checks_no_credentials(self):
        # The guard runs before validate_aws_credentials so the refusal
        # costs no STS call.
        _, _, _, _, mock_creds, _ = _run(
            _make_command(), parsed_args=_make_parsed_args(name='production')
        )
        mock_creds.assert_not_called()

    def test_never_prompts(self):
        # Nothing is at stake, so there is nothing to confirm.
        _, _, _, _, _, mock_confirm = _run(
            _make_command(), parsed_args=_make_parsed_args(name='production')
        )
        mock_confirm.assert_not_called()

    def test_padded_name_is_still_refused(self):
        rc, _, _, mock_api_cls, _, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(name='  production  '),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        mock_api_cls.return_value.delete_branch.assert_not_called()

    def test_a_name_merely_containing_production_is_allowed(self):
        # Only the exact production branch is special.
        rc, _, _, mock_api_cls, _, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(name='production-hotfix'),
        )
        self.assertEqual(rc, 0)
        mock_api_cls.return_value.delete_branch.assert_called_once_with(
            'demo', 'preview', 'production-hotfix'
        )


# ---------------------------------------------------------------------------
# Confirmation gate
# ---------------------------------------------------------------------------


class TestConfirmation(unittest.TestCase):
    def test_prompt_is_consulted_with_skip_from_yes_flag(self):
        _, _, _, _, _, mock_confirm = _run(
            _make_command(), parsed_args=_make_parsed_args(yes=True)
        )
        self.assertEqual(mock_confirm.call_args.kwargs['skip'], True)

    def test_prompt_not_skipped_without_the_yes_flag(self):
        _, _, _, _, _, mock_confirm = _run(
            _make_command(), parsed_args=_make_parsed_args(yes=False)
        )
        self.assertEqual(mock_confirm.call_args.kwargs['skip'], False)

    def test_prompt_warns_that_data_goes_too(self):
        _, _, _, _, _, mock_confirm = _run(_make_command())
        prompt = mock_confirm.call_args.args[0]
        self.assertIn('data', prompt)
        self.assertIn('cannot be undone', prompt)

    def test_prompt_names_branch_env_and_app(self):
        _, _, _, _, _, mock_confirm = _run(
            _make_command(),
            parsed_args=_make_parsed_args(name='feature-login', env='qa'),
            resolve_app_return='my-app',
        )
        prompt = mock_confirm.call_args.args[0]
        self.assertIn('feature-login', prompt)
        self.assertIn('qa', prompt)
        self.assertIn('my-app', prompt)

    def test_declining_returns_0(self):
        # Declining is a clean no-op: the user asked not to delete.
        rc, _, _, _, _, _ = _run(_make_command(), confirm_return=False)
        self.assertEqual(rc, 0)

    def test_declining_says_nothing_was_deleted(self):
        _, stdout, _, _, _, _ = _run(_make_command(), confirm_return=False)
        self.assertIn('was not deleted', stdout)

    def test_declining_makes_no_api_call(self):
        _, _, _, mock_api_cls, _, _ = _run(
            _make_command(), confirm_return=False
        )
        mock_api_cls.assert_not_called()
        mock_api_cls.return_value.delete_branch.assert_not_called()

    def test_declining_checks_no_credentials(self):
        # Confirmation precedes the credentials check, so a declined or
        # headless run needs no credentials at all.
        _, _, _, _, mock_creds, _ = _run(_make_command(), confirm_return=False)
        mock_creds.assert_not_called()


# ---------------------------------------------------------------------------
# Structured output
# ---------------------------------------------------------------------------


class TestStructuredOutput(unittest.TestCase):
    def _json(self, **kwargs):
        rc, stdout, _, _, _, _ = _run(
            _make_command(),
            parsed_globals=_make_parsed_globals(output='json'),
            **kwargs,
        )
        return rc, json.loads(stdout)

    def test_success_payload_reports_deleted_true(self):
        rc, doc = self._json()
        self.assertEqual(rc, 0)
        self.assertTrue(doc['deleted'])

    def test_success_payload_identifies_the_branch(self):
        _, doc = self._json()
        self.assertEqual(doc['BranchName'], 'feature-login')
        self.assertEqual(doc['EnvironmentName'], 'preview')
        self.assertEqual(doc['AppName'], 'demo')

    def test_declined_payload_reports_deleted_false(self):
        rc, doc = self._json(confirm_return=False)
        self.assertEqual(rc, 0)
        self.assertFalse(doc['deleted'])
        self.assertIn('was not deleted', doc['message'])

    def test_declined_payload_is_exactly_one_document(self):
        # A script must not have to parse prose to learn nothing
        # happened.
        _, stdout, _, _, _, _ = _run(
            _make_command(),
            parsed_globals=_make_parsed_globals(output='json'),
            confirm_return=False,
        )
        self.assertEqual(len(json.loads(stdout)), 3)
        self.assertNotIn('\u2713', stdout)

    def test_success_prose_is_not_emitted(self):
        _, stdout, _, _, _, _ = _run(
            _make_command(),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertNotIn('background', stdout)


# ---------------------------------------------------------------------------
# Local rejections
# ---------------------------------------------------------------------------


class TestLocalRejections(unittest.TestCase):
    """A locally-rejectable input must cost no wire call."""

    def _assert_rejected(self, parsed_args):
        rc, _, stderr, mock_api_cls, mock_creds, _ = _run(
            _make_command(), parsed_args=parsed_args
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        mock_api_cls.return_value.delete_branch.assert_not_called()
        mock_creds.assert_not_called()
        return stderr

    def test_uppercase_name_returns_252(self):
        self.assertIn(
            'lowercase',
            self._assert_rejected(_make_parsed_args(name='Feature-Login')),
        )

    def test_empty_name_returns_252(self):
        self._assert_rejected(_make_parsed_args(name=''))

    def test_name_with_slash_returns_252(self):
        self._assert_rejected(_make_parsed_args(name='feature/login'))

    def test_invalid_env_returns_252(self):
        self.assertIn(
            '--env', self._assert_rejected(_make_parsed_args(env='Bad!Env'))
        )

    def test_name_is_validated_before_the_app_is_resolved(self):
        rc, _, _, _, _, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(name='BAD'),
            resolve_app_side_effect=ConfigError('No app name found'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_bad_name_never_prompts(self):
        _, _, _, _, _, mock_confirm = _run(
            _make_command(), parsed_args=_make_parsed_args(name='BAD')
        )
        mock_confirm.assert_not_called()


# ---------------------------------------------------------------------------
# Failure paths
# ---------------------------------------------------------------------------


class TestFailurePaths(unittest.TestCase):
    def test_missing_branch_returns_249(self):
        rc, stdout, stderr, _, _, _ = _run(
            _make_command(),
            delete_side_effect=AmplifyResourceNotFoundError(
                "Branch 'nope' not found"
            ),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('not found', stderr)
        self.assertNotIn('\u2713', stdout)

    def test_service_refusal_surfaces_its_own_wording(self):
        # The service also refuses the production branch; if it refuses
        # anything else, its message is what the user needs to see.
        rc, stdout, stderr, _, _, _ = _run(
            _make_command(),
            delete_side_effect=ValidationError(
                'The production branch cannot be deleted'
            ),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('production branch cannot be deleted', stderr)
        self.assertNotIn('\u2713', stdout)

    def test_auth_error_returns_253_and_makes_no_api_call(self):
        rc, _, _, mock_api_cls, _, _ = _run(
            _make_command(),
            creds_side_effect=AuthError('Invalid credentials'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        mock_api_cls.return_value.delete_branch.assert_not_called()

    def test_unresolvable_app_returns_253(self):
        rc, _, _, mock_api_cls, _, _ = _run(
            _make_command(),
            resolve_app_side_effect=ConfigError('No app name found'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        mock_api_cls.return_value.delete_branch.assert_not_called()

    def test_generic_service_error_returns_255(self):
        rc, stdout, stderr, _, _, _ = _run(
            _make_command(),
            delete_side_effect=AmplifyError('Failed to delete branch: boom'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Failed to delete branch', stderr)
        self.assertNotIn('\u2713', stdout)

    def test_keyboard_interrupt_returns_130(self):
        rc, stdout, stderr, _, _, _ = _run(
            _make_command(), delete_side_effect=KeyboardInterrupt()
        )
        self.assertEqual(rc, 130)
        self.assertIn('Cancelled.', stderr)
        self.assertNotIn('\u2713', stdout)


# ---------------------------------------------------------------------------
# Arg table
# ---------------------------------------------------------------------------


class TestArgTable(unittest.TestCase):
    def setUp(self):
        self.table = _make_command()._build_arg_table()

    def test_exposes_target_args_name_and_yes(self):
        self.assertEqual(
            list(self.table),
            [
                'env',
                'app',
                'config',
                'name',
                'yes',
                'allow-deployed-branch',
            ],
        )

    def test_allow_deployed_branch_is_not_required_and_defaults_false(self):
        arg = self.table['allow-deployed-branch']
        self.assertFalse(arg.required)
        self.assertFalse(arg._default)

    def test_allow_deployed_branch_help_says_yes_does_not_imply_it(self):
        self.assertIn(
            '--yes does not imply it',
            self.table['allow-deployed-branch'].documentation,
        )

    def test_name_is_documented_as_required(self):
        self.assertFalse(self.table['name'].required)
        self.assertTrue(self.table['name']._DOCUMENT_AS_REQUIRED)

    def test_yes_is_not_required(self):
        self.assertFalse(self.table['yes'].required)

    def test_yes_defaults_to_false(self):
        self.assertFalse(self.table['yes']._default)

    def test_yes_help_mentions_headless_ci(self):
        self.assertIn('CI=true', self.table['yes'].documentation)


class TestNamePicker(unittest.TestCase):
    """Without --name the branch is picked, production left out, and the
    pick is confirmed like a named one; in CI the missing flag is refused
    before any call."""

    def _run(self, confirm_return=True):
        with patch(
            f'{_MODULE}.pick_branch_name',
            return_value='feature-login',
        ) as pick:
            result = _run(
                _make_command(),
                parsed_args=_make_parsed_args(name=None, yes=False),
                confirm_return=confirm_return,
            )
        return result, pick

    def test_the_picked_branch_is_confirmed_then_deleted(self):
        (rc, _, _, mock_api_cls, _, mock_confirm), pick = self._run()
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        pick.assert_called_once_with(
            api,
            'demo',
            'preview',
            'delete',
            exclude=('production',),
        )
        self.assertIn(
            "Delete branch 'feature-login'", mock_confirm.call_args.args[0]
        )
        api.delete_branch.assert_called_once_with(
            'demo',
            'preview',
            'feature-login',
        )
        # One client for the pick and the delete.
        mock_api_cls.assert_called_once()

    def test_declining_the_picked_branch_deletes_nothing(self):
        (rc, out, _, mock_api_cls, _, _), _ = self._run(confirm_return=False)
        self.assertEqual(rc, 0)
        self.assertIn("Branch 'feature-login' was not deleted.", out)
        mock_api_cls.return_value.delete_branch.assert_not_called()

    def test_ci_without_name_is_refused_before_any_call(self):
        with (
            patch.dict('os.environ', {'CI': 'true'}),
            patch(f'{_MODULE}.pick_branch_name') as pick,
        ):
            rc, _, err, mock_api_cls, mock_creds, mock_confirm = _run(
                _make_command(),
                parsed_args=_make_parsed_args(name=None),
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--name is required', err)
        pick.assert_not_called()
        mock_creds.assert_not_called()
        mock_api_cls.assert_not_called()
        mock_confirm.assert_not_called()
