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
"""Tests for the ``aws amplifygen3 deployment abort`` control command.

``AmplifyApiClient``, ``resolve_app_name``, and ``validate_aws_credentials``
are mocked at the command's import site (``...deploy.control``). ``abort``
keys off ``-e/--env`` and resolves the environment (leader) alias whose name
is the lowercased environment name — never a canary deployment id / an
``--id`` flag.

The service stops only a rollout that is in progress. It refuses any
other with a ``ValidationException``, and the command then exits with
``SERVICE_VALIDATION_RC``. The help must say so. The remaining classes are
example/unit tests for the error and happy paths. The combined
``deployment get`` command (its rendering and
example tests) lives in ``test_get.py``; this file covers only ``abort`` and
subcommand discovery.
"""

import io
import json
import os
import unittest
from unittest.mock import MagicMock, patch

import jmespath

import awscli

from awscli.customizations.amplifygen3.deploy.control import (
    DeploymentAbortCommand,
)
from awscli.customizations.amplifygen3.deploy.deployer import (
    TRAFFIC_PROPAGATION_NOTE,
)

# ``deployment get`` is the single combined command living in ``deploy/get.py``
# (always-on deployment detail + an appended rollout block); imported here only
# for the subcommand-discovery assertions.
from awscli.customizations.amplifygen3.deploy.get import DeploymentGetCommand
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    SERVICE_NOT_FOUND_RC,
    SERVICE_VALIDATION_RC,
)


_PATCH_ROOT = 'awscli.customizations.amplifygen3.deploy.control'
_NOTE = TRAFFIC_PROPAGATION_NOTE + '\n'


# ---------------------------------------------------------------------------
# Test harness
# ---------------------------------------------------------------------------


def _make_parsed_args(env='preview', app=None, config='amplify.jsonc'):
    args = MagicMock()
    args.env = env
    args.app = app
    args.config = config
    # ``abort`` keys off the environment (leader) alias, not a canary
    # deployment id — there is no ``--id`` on the control commands.
    del args.id
    return args


def _make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    g = MagicMock()
    g.region = region
    g.endpoint_url = endpoint_url
    g.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    g.query = None
    g.color = 'off'
    return g


def _run_abort(
    stop_side_effect=None,
    parsed_args=None,
    parsed_globals=None,
    resolved_app='my-app',
):
    cmd = DeploymentAbortCommand(MagicMock())
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with (
        patch(f'{_PATCH_ROOT}.AmplifyApiClient') as mock_client_cls,
        patch(
            f'{_PATCH_ROOT}.resolve_app_name',
            return_value=resolved_app,
        ) as mock_resolve,
        patch(f'{_PATCH_ROOT}.validate_aws_credentials') as mock_validate,
    ):
        api = mock_client_cls.return_value
        if stop_side_effect is not None:
            api.stop_gradual_rollout.side_effect = stop_side_effect
        else:
            api.stop_gradual_rollout.return_value = {}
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


# ---------------------------------------------------------------------------
# Fixed example inputs (replacing the former Hypothesis strategies)
# ---------------------------------------------------------------------------

# Environment names: mixed case so we can prove the alias is resolved via
# ``env.lower()`` regardless of how the user typed the environment.
_EXAMPLE_ENVS = ['preview', 'Production', 'MyEnv123', 'staging', 'X']

# What the service says when the rollout is not in progress: it has
# finished or was stopped, or it has passed its last stage and the finalizer
# has not run.
_NOT_IN_PROGRESS_MESSAGES = [
    'There is no active gradual rollout on this alias to stop.',
    'The gradual rollout on this alias has reached 100% and can no longer '
    'be canceled.',
]


def _refusal(message):
    """The error the API client raises for the service's 400."""
    return ValidationError(
        message,
        wire_code='ValidationException',
        status=400,
    )


class TestAbortOfARolloutNotInProgress(unittest.TestCase):
    def test_a_rollout_not_in_progress_is_refused(self):
        for message in _NOT_IN_PROGRESS_MESSAGES:
            with self.subTest(message=message):
                rc, stdout, stderr, _, _, _ = _run_abort(
                    stop_side_effect=_refusal(message),
                )
                self.assertEqual(rc, SERVICE_VALIDATION_RC)
                self.assertIn(message, stderr)
                self.assertNotIn('Stopped rollout', stdout)
                self.assertNotIn(TRAFFIC_PROPAGATION_NOTE, stderr)

    def test_help_says_a_rollout_not_in_progress_is_refused(self):
        description = ' '.join(DeploymentAbortCommand.DESCRIPTION.split())
        self.assertNotIn(
            'exits 0',
            description,
            'abort help promises exit 0 for a finished or stopped rollout, '
            'which the service refuses',
        )
        self.assertIn('already finished, was already stopped', description)
        self.assertIn(f'exit {SERVICE_VALIDATION_RC}', description)

    def test_help_example_says_a_rollout_not_in_progress_is_refused(self):
        # The examples file is rendered under the DESCRIPTION, so a stale
        # claim there contradicts the help on the same page.
        path = os.path.join(
            os.path.dirname(awscli.__file__),
            'examples',
            'amplifygen3',
            'deployment',
            'abort.rst',
        )
        with open(path) as f:
            example = ' '.join(f.read().split())
        self.assertNotIn('exits 0', example)
        self.assertIn(f'exit {SERVICE_VALIDATION_RC}', example)


# ===========================================================================
# Example/unit tests (error + happy paths)
# ===========================================================================


class TestAbortExamples(unittest.TestCase):
    def test_a_missing_environment_reports_not_found(self):
        # The service's 404 names a missing app, environment or alias;
        # a rollout that is not in progress is a 400 (above). The command
        # picks no code: the error's own SERVICE_NOT_FOUND_RC reaches the
        # exit status through the shared envelope.
        rc, stdout, stderr, mock_client_cls, _, _ = _run_abort(
            stop_side_effect=AmplifyResourceNotFoundError(
                "Environment 'preview' not found"
            ),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn("Environment 'preview' not found", stderr)

    def test_abort_keys_off_env_leader_alias_not_canary_id(self):
        # abort resolves the environment (leader) alias (env.lower()) and
        # never a canary deployment id / --id.
        for env in _EXAMPLE_ENVS:
            with self.subTest(env=env):
                rc, _, _, mock_client_cls, _, _ = _run_abort(
                    parsed_args=_make_parsed_args(env=env),
                )
                self.assertEqual(rc, 0)
                api = mock_client_cls.return_value
                api.stop_gradual_rollout.assert_called_once_with(
                    'my-app',
                    env,
                    env.lower(),
                )
                # No canary-id-keyed operations were used to identify the
                # rollout.
                api.get_deployment.assert_not_called()
                api.list_deployments.assert_not_called()

    def test_happy_path_calls_stop_with_env_leader_alias(self):
        rc, stdout, stderr, mock_client_cls, _, _ = _run_abort(
            parsed_args=_make_parsed_args(env='Production'),
        )
        self.assertEqual(rc, 0)
        api = mock_client_cls.return_value
        # (app, env, env.lower())
        api.stop_gradual_rollout.assert_called_once_with(
            'my-app',
            'Production',
            'production',
        )

    def test_happy_path_prints_confirmation(self):
        rc, stdout, stderr, _, _, _ = _run_abort(
            parsed_args=_make_parsed_args(env='Production'),
        )
        self.assertEqual(rc, 0)
        self.assertIn('Production', stdout)
        self.assertIn('reverted', stdout)
        self.assertEqual(stderr, _NOTE)

    def test_validates_credentials(self):
        _, _, _, _, _, mock_validate = _run_abort()
        mock_validate.assert_called_once()


class TestAbortStructuredOutput(unittest.TestCase):
    """``--output`` / ``--query`` print one document in place of the
    confirmation line; a refusal still goes to the error envelope."""

    def _globals(self, query=None):
        g = _make_parsed_globals(output='json')
        g.query = query
        return g

    def test_document_names_the_environment_and_the_cancelled_state(self):
        rc, stdout, stderr, _, _, _ = _run_abort(
            parsed_args=_make_parsed_args(env='Production'),
            parsed_globals=self._globals(),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout),
            {
                'AppName': 'my-app',
                'EnvironmentName': 'Production',
                'GradualRolloutState': 'CANCELLED',
            },
        )
        self.assertNotIn('Stopped rollout', stdout)
        self.assertEqual(stderr, _NOTE)

    def test_query_is_applied_to_the_document(self):
        rc, stdout, _, _, _, _ = _run_abort(
            parsed_globals=self._globals(
                query=jmespath.compile('GradualRolloutState'),
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout), 'CANCELLED')

    def test_a_refusal_prints_no_document(self):
        rc, stdout, stderr, _, _, _ = _run_abort(
            stop_side_effect=_refusal(_NOT_IN_PROGRESS_MESSAGES[0]),
            parsed_globals=self._globals(),
        )
        self.assertEqual(rc, SERVICE_VALIDATION_RC)
        self.assertEqual(stdout, '')
        self.assertIn(_NOT_IN_PROGRESS_MESSAGES[0], stderr)


# ===========================================================================
# Help discovery / subcommand registration
# ===========================================================================


class TestControlSubcommandDiscovery(unittest.TestCase):
    """``aws amplifygen3 deployment`` must surface the control ``abort`` leaf and
    the single combined ``get`` command, and the deferred ``pause``/``resume``
    must NOT be registered (P1, Post-GA).

    ``get`` maps to the single combined ``deploy.get.DeploymentGetCommand``
    (always-on deployment detail plus an appended rollout block, keyed off the
    optional ``--id`` flag and ``-e/--env``); ``abort`` maps to
    ``control.DeploymentAbortCommand``. There is no separate ``get`` class in
    ``control.py``.
    """

    def _subcommand_map(self):
        from awscli.customizations.amplifygen3.deploy.command import (
            DeploymentCommand,
        )

        return {
            s['name']: s['command_class']
            for s in DeploymentCommand.SUBCOMMANDS
        }

    def test_abort_registered_to_control_command(self):
        self.assertIs(
            self._subcommand_map().get('abort'), DeploymentAbortCommand
        )

    def test_get_registered_to_merged_command(self):
        # ``get`` is the single merged command from ``deploy/get.py``.
        self.assertIs(self._subcommand_map().get('get'), DeploymentGetCommand)

    def test_create_and_get_present(self):
        names = self._subcommand_map()
        self.assertIn('create', names)
        self.assertIn('get', names)

    def test_pause_and_resume_not_registered(self):
        names = self._subcommand_map()
        # Deferred to P1 (Post-GA) — GA models no PAUSED state.
        self.assertNotIn('pause', names)
        self.assertNotIn('resume', names)

    def test_control_commands_report_name_and_description(self):
        # Each control command must advertise a NAME and a non-empty
        # DESCRIPTION so it appears in ``aws amplifygen3 deployment help``.
        for cmd_cls in (DeploymentAbortCommand, DeploymentGetCommand):
            self.assertTrue(cmd_cls.NAME)
            self.assertTrue(cmd_cls.DESCRIPTION)
            self.assertTrue(cmd_cls.DESCRIPTION.strip())

    def test_abort_command_name_is_abort(self):
        self.assertEqual(DeploymentAbortCommand.NAME, 'abort')


if __name__ == '__main__':
    unittest.main()
