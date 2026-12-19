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
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)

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
    # The app's environments are read before anything is disabled. Unless a
    # test says otherwise, the app has every environment it is asked about.
    if isinstance(api_mock.list_environments.return_value, MagicMock):
        api_mock.list_environments.return_value = [
            {'EnvironmentName': env} for env in parsed_args.env
        ]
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


_APP_NOT_FOUND = "App with name 'my-app' not found"


def _app_with(*environments, disable_error=None):
    api = MagicMock()
    api.list_environments.return_value = [
        {'EnvironmentName': name} for name in environments
    ]
    if disable_error is not None:
        api.disable_access_control.side_effect = disable_error
    return api


class TestDisableChecksTheAppAndItsEnvironments(unittest.TestCase):
    """DisableAccessControl answers "not found" for a missing app, a missing
    environment and an environment with no access control alike. The last is
    a success, so the first two have to be told apart before it is called."""

    _run = staticmethod(_run_disable)

    def _missing_app(self, **kwargs):
        api = MagicMock()
        api.list_environments.side_effect = AmplifyResourceNotFoundError(
            _APP_NOT_FOUND
        )
        return self._run(api_mock=api, **kwargs)

    def test_a_missing_app_fails_as_list_does(self):
        rc, stdout, stderr, api = self._missing_app()
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertEqual(stderr.strip(), _APP_NOT_FOUND)
        api.disable_access_control.assert_not_called()

    def test_a_missing_app_is_said_before_anything_claims_to_be_disabled(self):
        _, stdout, _, _ = self._missing_app()
        self.assertEqual(stdout, '')

    def test_a_missing_app_is_the_same_error_in_structured_output(self):
        pg = _make_parsed_globals()
        pg.output = 'json'
        rc, stdout, stderr, api = self._missing_app(parsed_globals=pg)
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertEqual(stdout, '')
        self.assertEqual(stderr.strip(), _APP_NOT_FOUND)
        api.disable_access_control.assert_not_called()

    def test_a_missing_environment_fails_in_the_services_words(self):
        api = _app_with('production')
        rc, stdout, _, _ = self._run(api_mock=api)
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn(
            "Environment with name 'preview' not found in app 'my-app'", stdout
        )
        self.assertIn('\u2717 preview', stdout)
        self.assertNotIn('\u2713 preview', stdout)
        api.disable_access_control.assert_not_called()

    def test_only_the_missing_environment_fails(self):
        api = _app_with('preview')
        rc, stdout, _, _ = self._run(
            parsed_args=_make_parsed_args(env=['preview', 'nope']), api_mock=api,
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        api.disable_access_control.assert_called_once_with('my-app', 'preview')
        self.assertIn('\u2713 preview', stdout)
        self.assertIn(
            "\u2717 nope: Environment with name 'nope' not found in app 'my-app'", stdout
        )

    def test_a_missing_environment_is_listed_in_structured_output(self):
        pg = _make_parsed_globals()
        pg.output = 'json'
        api = _app_with('preview')
        rc, stdout, _, _ = self._run(
            parsed_args=_make_parsed_args(env=['preview', 'nope']),
            api_mock=api, parsed_globals=pg,
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        by_env = {e['EnvironmentName']: e for e in json.loads(stdout)['Environments']}
        self.assertEqual(by_env['preview']['Status'], 'SUCCEEDED')
        self.assertNotEqual(by_env['nope']['Status'], 'SUCCEEDED')
        self.assertIn('not found in app', json.dumps(by_env['nope']))

    def test_an_environment_with_no_access_control_is_still_a_success(self):
        api = _app_with(
            'preview',
            disable_error=AmplifyResourceNotFoundError(
                "Access control is not enabled on environment 'preview' in app 'my-app'."
            ),
        )
        rc, stdout, stderr, _ = self._run(api_mock=api)
        self.assertEqual(rc, 0)
        self.assertIn('\u2713 preview', stdout)
        self.assertEqual(stderr, '')
        api.disable_access_control.assert_called_once_with('my-app', 'preview')

    def test_the_environments_are_read_once_whatever_their_number(self):
        api = _app_with('a', 'b', 'c')
        self._run(parsed_args=_make_parsed_args(env=['a', 'b', 'c']), api_mock=api)
        api.list_environments.assert_called_once_with('my-app')

    def test_environment_names_are_matched_exactly(self):
        api = _app_with('preview')
        rc, stdout, _, _ = self._run(
            parsed_args=_make_parsed_args(env=['Preview']), api_mock=api,
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        api.disable_access_control.assert_not_called()

    def test_environments_that_cannot_be_read_do_not_block_the_disable(self):
        # No permission to list environments says nothing about the app: the
        # DisableAccessControl call decides, as it did before the check.
        api = MagicMock()
        api.list_environments.side_effect = AmplifyError('access denied')
        rc, stdout, _, _ = self._run(api_mock=api)
        self.assertEqual(rc, 0)
        api.disable_access_control.assert_called_once_with('my-app', 'preview')
        self.assertIn('\u2713 preview', stdout)

    def test_a_missing_app_under_watch_never_waits(self):
        waiter = MagicMock()
        rc, _, _, _ = self._missing_app(
            parsed_args=_make_parsed_args(watch=True), waiter_mock=waiter,
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        waiter.assert_not_called()


if __name__ == '__main__':
    unittest.main()
