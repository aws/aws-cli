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
"""Tests for ``aws amplifygen3 access-control enable``."""

import json
import unittest
from io import StringIO
from unittest.mock import MagicMock, patch

import jmespath

from awscli.customizations.amplifygen3.access_control.enable import (
    EnableCommand,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    IN_PROGRESS_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.customizations.amplifygen3.waiter import WaitTimeout

_MOD = 'awscli.customizations.amplifygen3.access_control.enable'

_RESPONSE = {
    'EnvironmentName': 'preview',
    'ProviderType': 'OIDC',
    'Rule': {'AnyAuthenticatedUser': {}},
    'Scope': 'ALL_DEPLOYMENTS',
    'Status': 'ENABLING',
}


def _make_session():
    session = MagicMock()
    session.user_agent_extra = ''
    return session


def _make_parsed_globals(output=None):
    pg = MagicMock()
    pg.region = 'us-east-1'
    pg.endpoint_url = None
    pg.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    pg.query = None
    pg.color = 'off'
    return pg


def _make_parsed_args(
    app='my-app',
    env=None,
    rule='any-authenticated-user',
    scope='all',
    rule_conditions=None,
    client_token=None,
    watch=False,
    timeout=None,
):
    args = MagicMock()
    args.app = app
    # --env is repeatable (append) -> a list of environment names.
    args.env = env if env is not None else ['preview']
    args.rule = rule
    args.scope = scope
    args.rule_conditions = rule_conditions
    args.client_token = client_token
    args.watch = watch
    args.timeout = timeout
    return args


def _make_api(enabled_envs=()):
    """Build an api mock.

    ``get_identity_provider_config`` succeeds (an IdP is configured).
    ``get_access_control`` raises NotFound for envs not in
    ``enabled_envs`` (so enable proceeds) and returns a config for envs
    that are already enabled.
    """
    api = MagicMock()
    api.get_identity_provider_config.return_value = {
        'IdentityProviderConfig': {'Oidc': {}},
    }

    def _get_ac(app_name, env):
        if env in enabled_envs:
            return {'EnvironmentName': env, 'Status': 'ENABLED'}
        raise AmplifyResourceNotFoundError('not enabled')

    api.get_access_control.side_effect = _get_ac
    api.enable_access_control.return_value = _RESPONSE
    return api


def _run_enable(
    parsed_args=None,
    parsed_globals=None,
    api_mock=None,
    waiter_mock=None,
    confirm_mock=None,
):
    cmd = EnableCommand(_make_session())
    if parsed_args is None:
        parsed_args = _make_parsed_args()
    if parsed_globals is None:
        parsed_globals = _make_parsed_globals()
    if api_mock is None:
        api_mock = _make_api()
    # Env-scope enable confirms the terminal state (bounded wait on the
    # default path via confirm_access_control; --watch uses the waiter).
    # Default both to no-ops that settle successfully so existing tests
    # behave as before; confirm/failure/timeout tests pass their own.
    if waiter_mock is None:
        waiter_mock = MagicMock(return_value={'Status': 'ENABLED'})
    if confirm_mock is None:
        confirm_mock = MagicMock(return_value=None)
    stdout, stderr = StringIO(), StringIO()
    patches = [
        patch(f'{_MOD}.resolve_app_or_raise', return_value='my-app'),
        patch(f'{_MOD}.validate_aws_credentials'),
        patch(f'{_MOD}.AmplifyApiClient', return_value=api_mock),
        patch('sys.stdout', stdout),
        patch('sys.stderr', stderr),
        patch(f'{_MOD}.wait_for_access_control', waiter_mock),
        patch(f'{_MOD}.confirm_access_control', confirm_mock),
    ]
    for p in patches:
        p.start()
    try:
        rc = cmd._run_main(parsed_args, parsed_globals)
    finally:
        for p in patches:
            p.stop()
    return rc, stdout.getvalue(), stderr.getvalue(), api_mock


class TestEnableCommand(unittest.TestCase):
    _run = staticmethod(_run_enable)

    def test_happy_path_defaults(self):
        # --scope defaults to 'all' -> 'ALL_DEPLOYMENTS'; --rule defaults
        # to 'any-authenticated-user' -> 'ANY_AUTHENTICATED_USER'.
        rc, stdout, stderr, api = self._run()
        self.assertEqual(rc, 0)
        self.assertIn('preview', stdout)
        call = api.enable_access_control.call_args
        self.assertEqual(call.args[0], 'my-app')
        self.assertEqual(call.args[1], 'preview')
        self.assertEqual(call.kwargs['scope'], 'ALL_DEPLOYMENTS')
        self.assertEqual(call.kwargs['rule'], 'ANY_AUTHENTICATED_USER')
        self.assertIsNone(call.kwargs['rule_conditions'])

    def test_scope_non_active_maps_to_wire(self):
        args = _make_parsed_args(scope='non-active')
        rc, stdout, stderr, api = self._run(parsed_args=args)
        self.assertEqual(rc, 0)
        call = api.enable_access_control.call_args
        self.assertEqual(call.kwargs['scope'], 'NON_ACTIVE_DEPLOYMENTS')

    def test_user_claims_with_conditions_maps_to_wire(self):
        conds = '[{"key": "email", "operator": "contains", "value": "@a.com"}]'
        args = _make_parsed_args(rule='user-claims', rule_conditions=conds)
        rc, stdout, stderr, api = self._run(parsed_args=args)
        self.assertEqual(rc, 0)
        call = api.enable_access_control.call_args
        self.assertEqual(call.kwargs['rule'], 'USER_CLAIMS')
        self.assertEqual(len(call.kwargs['rule_conditions']), 1)
        cond = call.kwargs['rule_conditions'][0]
        self.assertEqual(cond['Key'], 'email')
        self.assertEqual(cond['Operator'], 'CONTAINS')
        self.assertEqual(cond['Value'], '@a.com')

    def test_user_claims_without_conditions_rc1(self):
        args = _make_parsed_args(rule='user-claims')
        rc, stdout, stderr, api = self._run(parsed_args=args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('rule-conditions', stderr)
        api.enable_access_control.assert_not_called()

    def test_conditions_with_any_rule_rc1(self):
        conds = '[{"key": "email", "operator": "contains", "value": "@a.com"}]'
        args = _make_parsed_args(
            rule='any-authenticated-user', rule_conditions=conds
        )
        rc, stdout, stderr, api = self._run(parsed_args=args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        api.enable_access_control.assert_not_called()

    def test_no_identity_provider_rc1(self):
        api = _make_api()
        api.get_identity_provider_config.side_effect = (
            AmplifyResourceNotFoundError('no idp')
        )
        rc, stdout, stderr, _ = self._run(api_mock=api)
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('identity provider', stderr.lower())
        self.assertIn('access-control edit', stderr)
        api.enable_access_control.assert_not_called()

    def test_already_enabled_rc1(self):
        # get_access_control returns a config -> env is already enabled.
        api = _make_api(enabled_envs=('preview',))
        rc, stdout, stderr, _ = self._run(api_mock=api)
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        # per-env failure is reported on stdout by run_multi_env
        self.assertIn('already enabled', stdout)
        self.assertIn('access-control edit --env', stdout)
        api.enable_access_control.assert_not_called()

    def test_not_live_statuses_are_re_enabled(self):
        # The service returns a record (not a 404) for these, but access
        # control is not serving: DISABLED after a disable, ENABLE_FAILED
        # after a failed enable. Both must proceed, mirroring the service's check.
        for status in ('DISABLED', 'ENABLE_FAILED'):
            with self.subTest(status=status):
                api = _make_api()
                api.get_access_control.side_effect = None
                api.get_access_control.return_value = {
                    'EnvironmentName': 'preview',
                    'Status': status,
                }
                rc, stdout, stderr, _ = self._run(api_mock=api)
                self.assertEqual(rc, 0)
                self.assertNotIn('already enabled', stdout)
                api.enable_access_control.assert_called_once()

    def test_live_statuses_are_refused(self):
        # In-flight or serving (UPDATE_FAILED still serves the previous
        # rule) -> "already enabled", exactly the set the service rejects.
        for status in ('ENABLING', 'ENABLED', 'UPDATING', 'UPDATE_FAILED'):
            with self.subTest(status=status):
                api = _make_api()
                api.get_access_control.side_effect = None
                api.get_access_control.return_value = {
                    'EnvironmentName': 'preview',
                    'Status': status,
                }
                rc, stdout, stderr, _ = self._run(api_mock=api)
                self.assertEqual(rc, SERVICE_CONFLICT_RC)
                self.assertIn('already enabled', stdout)
                api.enable_access_control.assert_not_called()

    def test_watch_polls_each_env(self):
        api = _make_api()
        final = dict(_RESPONSE, Status='ENABLED')
        waiter = MagicMock(return_value=final)
        rc, stdout, stderr, _ = self._run(
            parsed_args=_make_parsed_args(watch=True),
            api_mock=api,
            waiter_mock=waiter,
        )
        self.assertEqual(rc, 0)
        waiter.assert_called_once()

    def test_capped_watch_reports_in_progress_not_success(self):
        # In CI the watch is capped. Every env was accepted, so
        # run_multi_env sees no failure, but the resources are still
        # ENABLING: the command must not claim success.
        from awscli.customizations.amplifygen3.exit_codes import IN_PROGRESS_RC
        from awscli.customizations.amplifygen3.waiter import WaitTimeout

        api = _make_api()
        waiter = MagicMock(
            side_effect=WaitTimeout('timed out', last_status='ENABLING')
        )
        with patch.dict('os.environ', {'CI': 'true'}, clear=True):
            rc, _, stderr, _ = self._run(
                parsed_args=_make_parsed_args(watch=True),
                api_mock=api,
                waiter_mock=waiter,
            )
        self.assertEqual(rc, IN_PROGRESS_RC)
        self.assertNotEqual(rc, 0)

    def test_capped_watch_prints_no_check_mark(self):
        # The result line agrees with the exit code: in progress, as when
        # the bounded confirm gives up, not a check mark.
        waiter = MagicMock(
            side_effect=WaitTimeout('timed out', last_status='ENABLING')
        )
        with patch.dict('os.environ', {'CI': 'true'}, clear=True):
            rc, stdout, _, _ = self._run(
                parsed_args=_make_parsed_args(watch=True),
                waiter_mock=waiter,
            )
        self.assertEqual(rc, IN_PROGRESS_RC)
        self.assertNotIn('\u2713 preview', stdout)
        self.assertIn(
            "\u2026 preview: Access control on 'preview' is still enabling.",
            stdout,
        )

    def test_capped_watch_shares_one_budget_across_envs(self):
        # A per-env cap would multiply into the long block the cap exists to
        # prevent: three envs must not mean three minutes. The budget is
        # wall-clock, so what is asserted is that no env is handed a fresh
        # cap -- each timeout is within the cap and never larger than the
        # one before it.
        from awscli.customizations.amplifygen3.ci_wait import (
            CI_WAIT_CAP_SECONDS,
        )
        from awscli.customizations.amplifygen3.waiter import WaitTimeout

        api = _make_api()
        waiter = MagicMock(
            side_effect=WaitTimeout('timed out', last_status='ENABLING')
        )
        with patch.dict('os.environ', {'CI': 'true'}, clear=True):
            self._run(
                parsed_args=_make_parsed_args(
                    env=['preview', 'staging', 'prod'],
                    watch=True,
                ),
                api_mock=api,
                waiter_mock=waiter,
            )
        timeouts = [c.kwargs['timeout'] for c in waiter.call_args_list]
        self.assertTrue(timeouts, 'the waiter was never called')
        for t in timeouts:
            self.assertLessEqual(t, CI_WAIT_CAP_SECONDS)
        self.assertEqual(
            timeouts,
            sorted(timeouts, reverse=True),
            f'each env got a fresh cap instead of the remainder: {timeouts}',
        )

    def test_uncapped_watch_still_returns_zero(self):
        api = _make_api()
        waiter = MagicMock(return_value=dict(_RESPONSE, Status='ENABLED'))
        with patch.dict('os.environ', {}, clear=True):
            rc, _, _, _ = self._run(
                parsed_args=_make_parsed_args(watch=True),
                api_mock=api,
                waiter_mock=waiter,
            )
        self.assertEqual(rc, 0)

    def test_multi_env_all_succeed_rc0(self):
        api = _make_api()
        args = _make_parsed_args(env=['preview', 'staging'])
        rc, stdout, stderr, _ = self._run(parsed_args=args, api_mock=api)
        self.assertEqual(rc, 0)
        self.assertEqual(api.enable_access_control.call_count, 2)
        self.assertIn('preview', stdout)
        self.assertIn('staging', stdout)

    def test_multi_env_one_fails_rc1_continues(self):
        # 'staging' is already enabled -> that env fails, but 'preview'
        # still runs; aggregate RC is non-zero (R13.4).
        api = _make_api(enabled_envs=('staging',))
        args = _make_parsed_args(env=['preview', 'staging'])
        rc, stdout, stderr, _ = self._run(parsed_args=args, api_mock=api)
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        # preview succeeded (enable called once, for preview only)
        self.assertEqual(api.enable_access_control.call_count, 1)
        enabled_env = api.enable_access_control.call_args.args[1]
        self.assertEqual(enabled_env, 'preview')
        self.assertIn('staging', stdout)

    def test_api_conflict_error_reports_conflict_rc(self):
        # A service conflict is recorded as a per-env failure, and with every
        # env failing the same way the aggregate reports that conflict
        # rather than a code invented for the fan-out.
        api = _make_api()
        api.enable_access_control.side_effect = AmplifyResourceConflictError(
            'Failed to enable access control: Access control is already '
            "enabled on environment 'preview'. Use UpdateAccessControl "
            'to modify or DisableAccessControl to remove.'
        )
        rc, stdout, stderr, _ = self._run(api_mock=api)
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertIn('preview', stdout)

    # --- terminal-state confirm ------------------------------------------

    def test_confirms_terminal_without_watch(self):
        # The default path runs the bounded confirm for the env.
        confirm = MagicMock(return_value=None)
        rc, stdout, stderr, _ = self._run(confirm_mock=confirm)
        self.assertEqual(rc, 0)
        confirm.assert_called_once()
        self.assertEqual(confirm.call_args.args[2], 'preview')

    def test_provisioning_failure_reports_cross(self):
        # Confirm raises on ENABLE_FAILED -> per-env failure, not a check mark.
        confirm = MagicMock(
            side_effect=AmplifyError(
                'access control failed (status ENABLE_FAILED): boom'
            )
        )
        rc, stdout, stderr, _ = self._run(confirm_mock=confirm)
        self.assertNotEqual(rc, 0)
        self.assertIn('✗ preview', stdout)
        self.assertIn('ENABLE_FAILED', stdout)

    def test_timeout_reports_in_progress_not_success(self):
        # A WaitTimeout -> in-progress, never success. Message: test_utils.
        confirm = MagicMock(
            side_effect=WaitTimeout(
                "'preview' is still provisioning after 3s (last status: "
                "ENABLING). Check with 'aws amplifygen3 access-control get "
                "--env preview'.",
                last_status='ENABLING',
            )
        )
        rc, stdout, stderr, _ = self._run(confirm_mock=confirm)
        self.assertEqual(rc, IN_PROGRESS_RC)
        self.assertNotIn('✓ preview', stdout)
        self.assertIn('access-control get --env preview', stdout)


class TestEnableExplainsTheChange(unittest.TestCase):
    """Enable says what gating the environments does, not just that it
    finished: ``run_multi_env`` on its own emits a bare check mark.
    """

    _run = staticmethod(_run_enable)

    def test_summary_names_the_app_and_environment(self):
        rc, stdout, _, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertIn(
            "Enabling access control on environment preview of app 'my-app':",
            stdout,
        )

    def test_summary_states_the_defaults_and_their_effect(self):
        # Both flags always carry a default, so both are always explained.
        _, stdout, _, _ = self._run()
        flat = ' '.join(stdout.split())
        self.assertIn('Scope: all', flat)
        self.assertIn(
            'every deployment requires sign-in, including the active '
            'deployment',
            flat,
        )
        self.assertIn('Rule: any-authenticated-user', flat)
        self.assertIn('any user who signs in', flat)

    def test_summary_names_the_identity_provider(self):
        api = _make_api()
        api.get_identity_provider_config.return_value = {
            'IdentityProviderConfig': {'Oidc': {'IssuerUrl': 'https://idp'}},
        }
        _, stdout, _, _ = self._run(api_mock=api)
        flat = ' '.join(stdout.split())
        self.assertIn('Users sign in through OIDC at https://idp.', flat)

    def test_provider_line_costs_no_extra_call(self):
        # It reuses the response the --type pre-flight already fetched.
        _, _, _, api = self._run()
        api.get_identity_provider_config.assert_called_once_with('my-app')

    def test_summary_says_provisioning_is_asynchronous(self):
        _, stdout, _, _ = self._run()
        flat = ' '.join(stdout.split())
        self.assertIn('Provisioning is asynchronous', flat)
        self.assertIn('confirmed once it reaches a terminal state', flat)

    def test_per_env_check_mark_still_rendered(self):
        _, stdout, _, _ = self._run()
        self.assertIn('\u2713 preview', stdout)

    def test_summary_suppressed_for_structured_output(self):
        _, stdout, _, _ = self._run(
            parsed_globals=_make_parsed_globals(output='json')
        )
        self.assertNotIn('Enabling access control', stdout)


class TestEnableStructuredOutput(unittest.TestCase):
    """``--output`` / ``--query`` print one document listing each
    environment's outcome, in place of the per-env result lines, and exit
    as the text path does."""

    _run = staticmethod(_run_enable)

    def _structured(self, query=None, **kwargs):
        pg = _make_parsed_globals(output='json')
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
            query=jmespath.compile('Environments[0].Status'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout), 'SUCCEEDED')

    def test_partial_failure_is_listed_and_exits_as_text_does(self):
        args = _make_parsed_args(env=['preview', 'staging'])
        rc, stdout, _, api = self._structured(
            parsed_args=args,
            api_mock=_make_api(enabled_envs=('staging',)),
        )
        rc_text, _, _, _ = self._run(
            parsed_args=_make_parsed_args(env=['preview', 'staging']),
            api_mock=_make_api(enabled_envs=('staging',)),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertEqual(rc, rc_text)
        environments = json.loads(stdout)['Environments']
        self.assertEqual(
            [(e['EnvironmentName'], e['Status']) for e in environments],
            [('preview', 'SUCCEEDED'), ('staging', 'FAILED')],
        )
        self.assertIn('already enabled', environments[1]['Error'])
        self.assertNotIn('\u2713', stdout)
        self.assertNotIn('\u2717', stdout)

    def test_unconfirmed_env_is_in_progress(self):
        confirm = MagicMock(
            side_effect=WaitTimeout('still enabling', last_status='ENABLING')
        )
        rc, stdout, _, _ = self._structured(confirm_mock=confirm)
        self.assertEqual(rc, IN_PROGRESS_RC)
        self.assertEqual(
            json.loads(stdout)['Environments'][0]['Status'],
            'IN_PROGRESS',
        )

    def test_capped_watch_env_is_in_progress_not_succeeded(self):
        # The cap swallows the waiter's timeout and the watch returns
        # without raising, so the env must still be reported in progress:
        # the document and the exit code have to agree.
        waiter = MagicMock(
            side_effect=WaitTimeout('timed out', last_status='ENABLING')
        )
        with patch.dict('os.environ', {'CI': 'true'}, clear=True):
            rc, stdout, _, _ = self._structured(
                parsed_args=_make_parsed_args(
                    env=['preview', 'staging'],
                    watch=True,
                ),
                waiter_mock=waiter,
            )
        self.assertEqual(rc, IN_PROGRESS_RC)
        environments = json.loads(stdout)['Environments']
        self.assertEqual(
            [(e['EnvironmentName'], e['Status']) for e in environments],
            [('preview', 'IN_PROGRESS'), ('staging', 'IN_PROGRESS')],
        )
        self.assertIn('still enabling', environments[0]['Error'])


class TestEnablePreviewDefault(unittest.TestCase):
    """``enable`` without -e turns access control on for preview."""

    _run = staticmethod(_run_enable)

    def test_env_is_optional_and_says_so(self):
        arg = EnableCommand(MagicMock())._build_arg_table()['env']
        self.assertFalse(arg.required)
        self.assertIn('Defaults to preview', arg.documentation)

    def test_no_env_enables_preview(self):
        args = _make_parsed_args()
        args.env = None
        rc, stdout, stderr, api = self._run(parsed_args=args)
        self.assertEqual(rc, 0)
        api.enable_access_control.assert_called_once()
        self.assertEqual(
            api.enable_access_control.call_args.args[1], 'preview'
        )


if __name__ == '__main__':
    unittest.main()
