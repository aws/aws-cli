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
"""Tests for ``aws amplifygen3 access-control disable``."""

import unittest
import json
from io import StringIO
from unittest.mock import MagicMock, patch

import jmespath

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.access_control.disable import (
    DisableCommand,
)
from awscli.customizations.amplifygen3.exit_codes import GENERAL_ERROR_RC

_MOD = 'awscli.customizations.amplifygen3.access_control.disable'


def _make_session():
    session = MagicMock()
    session.user_agent_extra = ''
    return session


def _make_parsed_globals():
    pg = MagicMock()
    pg.region = 'us-east-1'
    pg.endpoint_url = None
    pg.output = None
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    pg.query = None
    pg.color = 'off'
    return pg


def _make_parsed_args(app='my-app', env=None, watch=False, timeout=None):
    args = MagicMock()
    args.app = app
    args.env = env if env is not None else ['preview']
    args.watch = watch
    args.timeout = timeout
    return args


def _run_disable(
    parsed_args=None, api_mock=None, parsed_globals=None, waiter_mock=None
):
    cmd = DisableCommand(_make_session())
    if parsed_args is None:
        parsed_args = _make_parsed_args()
    if api_mock is None:
        api_mock = MagicMock()
        api_mock.disable_access_control.return_value = None
    # --watch confirms the terminal state via the waiter; default it to a
    # no-op that settles DISABLED so non-watch tests are unaffected and
    # watch tests pass their own outcome.
    if waiter_mock is None:
        waiter_mock = MagicMock(return_value={'Status': 'DISABLED'})
    stdout, stderr = StringIO(), StringIO()
    patches = [
        patch(f'{_MOD}.resolve_app_or_raise', return_value='my-app'),
        patch(f'{_MOD}.validate_aws_credentials'),
        patch(f'{_MOD}.AmplifyApiClient', return_value=api_mock),
        patch('sys.stdout', stdout),
        patch('sys.stderr', stderr),
        patch(f'{_MOD}.wait_for_access_control_disabled', waiter_mock),
    ]
    for p in patches:
        p.start()
    try:
        rc = cmd._run_main(
            parsed_args, parsed_globals or _make_parsed_globals()
        )
    finally:
        for p in patches:
            p.stop()
    return rc, stdout.getvalue(), stderr.getvalue(), api_mock


class TestDisableCommand(unittest.TestCase):
    _run = staticmethod(_run_disable)

    def test_disable_executes_immediately_without_prompt(self):
        with patch('builtins.input') as mock_input:
            rc, stdout, stderr, api = self._run()
        self.assertEqual(rc, 0)
        mock_input.assert_not_called()
        api.disable_access_control.assert_called_once_with('my-app', 'preview')
        self.assertIn('preview', stdout)

    def test_never_touches_identity_provider(self):
        rc, stdout, stderr, api = self._run()
        self.assertEqual(rc, 0)
        api.get_identity_provider_config.assert_not_called()
        api.put_identity_provider_config.assert_not_called()
        api.delete_identity_provider_config.assert_not_called()

    def test_not_enabled_is_idempotent_rc0(self):
        api = MagicMock()
        api.disable_access_control.side_effect = AmplifyResourceNotFoundError(
            'not enabled'
        )
        with patch('builtins.input') as mock_input:
            rc, stdout, stderr, _ = self._run(api_mock=api)
        self.assertEqual(rc, 0)
        mock_input.assert_not_called()
        self.assertIn('preview', stdout)

    def test_conflict_returns_rc1(self):
        api = MagicMock()
        api.disable_access_control.side_effect = AmplifyError(
            "Cannot disable access control for environment 'preview': busy"
        )
        rc, stdout, stderr, _ = self._run(api_mock=api)
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Cannot disable', stdout)

    def test_multi_env_all_succeed_rc0(self):
        rc, stdout, stderr, api = self._run(
            parsed_args=_make_parsed_args(env=['preview', 'prod'])
        )
        self.assertEqual(rc, 0)
        self.assertEqual(api.disable_access_control.call_count, 2)
        api.disable_access_control.assert_any_call('my-app', 'preview')
        api.disable_access_control.assert_any_call('my-app', 'prod')
        self.assertIn('preview', stdout)
        self.assertIn('prod', stdout)

    def test_multi_env_continue_on_failure_rc1(self):
        api = MagicMock()

        def _side_effect(app_name, env):
            if env == 'preview':
                raise AmplifyError(
                    "Cannot disable access control for environment "
                    "'preview': busy"
                )
            return None

        api.disable_access_control.side_effect = _side_effect
        rc, stdout, stderr, _ = self._run(
            parsed_args=_make_parsed_args(env=['preview', 'prod']),
            api_mock=api,
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        # Continue-on-failure: the second env is still attempted.
        self.assertEqual(api.disable_access_control.call_count, 2)
        api.disable_access_control.assert_any_call('my-app', 'prod')
        self.assertIn('preview', stdout)
        self.assertIn('prod', stdout)

    def test_multi_env_mixed_idempotent_and_success_rc0(self):
        api = MagicMock()

        def _side_effect(app_name, env):
            if env == 'preview':
                raise AmplifyResourceNotFoundError('not enabled')
            return None

        api.disable_access_control.side_effect = _side_effect
        rc, stdout, stderr, _ = self._run(
            parsed_args=_make_parsed_args(env=['preview', 'prod']),
            api_mock=api,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(api.disable_access_control.call_count, 2)

    def test_watch_polls_each_env(self):
        waiter = MagicMock(return_value={'Status': 'DISABLED'})
        rc, _, _, _ = self._run(
            parsed_args=_make_parsed_args(watch=True),
            waiter_mock=waiter,
        )
        self.assertEqual(rc, 0)
        waiter.assert_called_once()

    def test_watch_skips_poll_when_nothing_to_disable(self):
        # An env that was never enabled is an idempotent no-op; there is
        # nothing transitioning, so --watch must not poll it.
        api = MagicMock()
        api.disable_access_control.side_effect = AmplifyResourceNotFoundError(
            'not enabled'
        )
        waiter = MagicMock(return_value={'Status': 'DISABLED'})
        rc, _, _, _ = self._run(
            parsed_args=_make_parsed_args(watch=True),
            api_mock=api,
            waiter_mock=waiter,
        )
        self.assertEqual(rc, 0)
        waiter.assert_not_called()

    def test_watch_disable_failed_rc1(self):
        # A DISABLE_FAILED terminal makes the waiter raise, so the env is a
        # per-env failure, not a check mark.
        waiter = MagicMock(
            side_effect=AmplifyError(
                "Access control on 'preview' failed to disable"
            )
        )
        rc, _, _, _ = self._run(
            parsed_args=_make_parsed_args(watch=True),
            waiter_mock=waiter,
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)

    def test_capped_watch_reports_in_progress_not_success(self):
        # In CI the watch is capped. The env was accepted, so run_multi_env
        # sees no failure, but it is still DISABLING: the command must not
        # claim success.
        from awscli.customizations.amplifygen3.exit_codes import IN_PROGRESS_RC
        from awscli.customizations.amplifygen3.waiter import WaitTimeout

        waiter = MagicMock(
            side_effect=WaitTimeout('timed out', last_status='DISABLING')
        )
        with patch.dict('os.environ', {'CI': 'true'}, clear=True):
            rc, stdout, _, _ = self._run(
                parsed_args=_make_parsed_args(watch=True),
                waiter_mock=waiter,
            )
        self.assertEqual(rc, IN_PROGRESS_RC)
        self.assertNotEqual(rc, 0)
        # The result line agrees with the exit code: in progress, not a
        # check mark.
        self.assertNotIn('\u2713 preview', stdout)
        self.assertIn(
            "\u2026 preview: Access control on 'preview' is still disabling.",
            stdout,
        )


class TestDisableExplainsTheChange(unittest.TestCase):
    """Disable says what removing the gate exposes, not just that it
    finished: ``run_multi_env`` on its own emits a bare check mark.
    """

    _run = staticmethod(_run_disable)

    def test_summary_names_the_app_and_environment(self):
        rc, stdout, _, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertIn(
            "Disabling access control on environment preview of app 'my-app'.",
            stdout,
        )

    def test_summary_says_deployments_become_public(self):
        _, stdout, _, _ = self._run()
        flat = ' '.join(stdout.split())
        self.assertIn('publicly reachable again', flat)

    def test_summary_says_the_identity_provider_survives(self):
        _, stdout, _, _ = self._run()
        flat = ' '.join(stdout.split())
        self.assertIn('identity provider is left configured', flat)

    def test_summary_does_not_claim_the_removal_is_confirmed(self):
        # Disable never reads the record back, so the check mark means
        # accepted, not finished.
        _, stdout, _, _ = self._run()
        flat = ' '.join(stdout.split())
        self.assertIn('not confirmed by this command', flat)

    def test_summary_states_no_scope_or_rule(self):
        # Disable takes no such flags; naming them would imply it wrote
        # values it never sent.
        _, stdout, _, _ = self._run()
        self.assertNotIn('scope', stdout)
        self.assertNotIn('rule', stdout)

    def test_per_env_check_mark_still_rendered(self):
        _, stdout, _, _ = self._run()
        self.assertIn('\u2713 preview', stdout)

    def test_summary_suppressed_for_structured_output(self):
        pg = _make_parsed_globals()
        pg.output = 'json'
        _, stdout, _, _ = self._run(parsed_globals=pg)
        self.assertNotIn('Disabling access control', stdout)


class TestDisableStructuredOutput(unittest.TestCase):
    """``--output`` / ``--query`` print one document listing each
    environment's outcome, in place of the per-env result lines, and exit
    as the text path does."""

    _run = staticmethod(_run_disable)

    def _structured(self, query=None, **kwargs):
        pg = _make_parsed_globals()
        pg.output = 'json'
        pg.query = query
        return self._run(parsed_globals=pg, **kwargs)

    def test_single_env_document(self):
        rc, stdout, stderr, _ = self._structured()
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout),
            {
                'AppName': 'my-app',
                'Environments': [
                    {'EnvironmentName': 'preview', 'Status': 'SUCCEEDED'},
                ],
            },
        )
        self.assertEqual(stderr, '')

    def test_query_is_applied_to_the_document(self):
        rc, stdout, _, _ = self._structured(
            query=jmespath.compile('Environments[].EnvironmentName'),
            parsed_args=_make_parsed_args(env=['preview', 'prod']),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout), ['preview', 'prod'])

    def test_partial_failure_is_listed_and_exits_as_text_does(self):
        def _api():
            api = MagicMock()

            def _side_effect(app_name, env):
                if env == 'preview':
                    raise AmplifyError('busy')

            api.disable_access_control.side_effect = _side_effect
            return api

        rc, stdout, _, _ = self._structured(
            parsed_args=_make_parsed_args(env=['preview', 'prod']),
            api_mock=_api(),
        )
        rc_text, _, _, _ = self._run(
            parsed_args=_make_parsed_args(env=['preview', 'prod']),
            api_mock=_api(),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(rc, rc_text)
        self.assertEqual(
            json.loads(stdout)['Environments'],
            [
                {
                    'EnvironmentName': 'preview',
                    'Status': 'FAILED',
                    'Error': 'busy',
                },
                {'EnvironmentName': 'prod', 'Status': 'SUCCEEDED'},
            ],
        )
        self.assertNotIn('\u2713', stdout)
        self.assertNotIn('\u2717', stdout)

    def test_capped_watch_env_is_in_progress_not_succeeded(self):
        # The cap swallows the waiter's timeout and the watch returns
        # without raising, so the env must still be reported in progress:
        # the document and the exit code have to agree.
        from awscli.customizations.amplifygen3.exit_codes import IN_PROGRESS_RC
        from awscli.customizations.amplifygen3.waiter import WaitTimeout

        waiter = MagicMock(
            side_effect=WaitTimeout('timed out', last_status='DISABLING')
        )
        with patch.dict('os.environ', {'CI': 'true'}, clear=True):
            rc, stdout, _, _ = self._structured(
                parsed_args=_make_parsed_args(watch=True),
                waiter_mock=waiter,
            )
        self.assertEqual(rc, IN_PROGRESS_RC)
        environment = json.loads(stdout)['Environments'][0]
        self.assertEqual(environment['Status'], 'IN_PROGRESS')
        self.assertIn('still disabling', environment['Error'])


if __name__ == '__main__':
    unittest.main()
