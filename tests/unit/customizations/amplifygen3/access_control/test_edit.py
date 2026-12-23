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
"""Tests for ``aws amplifygen3 access-control edit``."""

import contextlib
import io
import json
import unittest
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.access_control.edit import EditCommand
from awscli.customizations.amplifygen3.access_control.idp_config import (
    IDENTITY_PROVIDER_NAME,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    IN_PROGRESS_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.customizations.amplifygen3.waiter import WaitTimeout

_MOD = 'awscli.customizations.amplifygen3.access_control.edit'

_IDP_RESPONSE = {
    'AppName': 'my-app',
    'IdentityProviderName': IDENTITY_PROVIDER_NAME,
    'Status': 'ACTIVE',
    'IdentityProviderConfig': {
        'Oidc': {
            'IssuerUrl': 'https://login.example.com',
            'ClientId': '0oaabc123',
        }
    },
}

_AC_RESPONSE = {
    'EnvironmentName': 'preview',
    'ProviderType': 'OIDC',
    'Rule': {'AnyAuthenticatedUser': {}},
    'Scope': 'ALL_DEPLOYMENTS',
    'Status': 'UPDATING',
}

_RAW_SECRET = 'super-secret-oidc-value'


def _make_session():
    session = MagicMock()
    session.user_agent_extra = ''
    return session


def _make_parsed_globals(output=None):
    # query/color are real global args, so a live parsed_globals always
    # carries them; the formatter reads both.
    return SimpleNamespace(
        region='us-east-1',
        endpoint_url=None,
        output=output,
        query=None,
        color='off',
    )


def _make_parsed_args(**overrides):
    defaults = dict(
        app='my-app',
        env=None,
        watch=False,
        timeout=None,
        type=None,
        clear=False,
        issuer=None,
        client_id=None,
        client_secret=False,
        client_secret_arn=None,
        token_type=None,
        token_validation=None,
        authorization_endpoint=None,
        token_endpoint=None,
        grant_type=None,
        refresh_token_strategy=None,
        authorize_request_param=None,
        token_request_param=None,
        instance_arn=None,
        group_id=None,
        scope=None,
        rule=None,
        rule_conditions=None,
        client_token=None,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class _EditTestBase(unittest.TestCase):
    def _run(
        self,
        parsed_args,
        parsed_globals=None,
        api_mock=None,
        secret_value=_RAW_SECRET,
        idp_waiter=None,
        ac_waiter=None,
        confirm_mock=None,
    ):
        cmd = EditCommand(_make_session())
        if parsed_globals is None:
            parsed_globals = _make_parsed_globals()
        if api_mock is None:
            api_mock = MagicMock()
            api_mock.put_identity_provider_config.return_value = _IDP_RESPONSE
            api_mock.update_access_control.return_value = _AC_RESPONSE
            # PutIdentityProviderConfig returns only { Status, StatusReason }
            # now, so edit reads the record back to render it.
            api_mock.get_identity_provider_config.return_value = _IDP_RESPONSE
        # Env-scope edit confirms the terminal state (bounded wait on the
        # default path via confirm_access_control; --watch uses the waiter).
        # Default both to no-ops that settle successfully so existing tests
        # behave as before; confirm/failure/timeout tests pass their own.
        if ac_waiter is None:
            ac_waiter = MagicMock(
                return_value=dict(_AC_RESPONSE, Status='ENABLED')
            )
        if confirm_mock is None:
            confirm_mock = MagicMock(return_value=None)
        stdout, stderr = StringIO(), StringIO()
        patches = [
            patch(f'{_MOD}.resolve_app_or_raise', return_value='my-app'),
            patch(f'{_MOD}.validate_aws_credentials'),
            patch(f'{_MOD}.AmplifyApiClient', return_value=api_mock),
            patch(f'{_MOD}.resolve_client_secret', return_value=secret_value),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
            patch(f'{_MOD}.wait_for_access_control', ac_waiter),
            patch(f'{_MOD}.confirm_access_control', confirm_mock),
        ]
        if idp_waiter is not None:
            patches.append(
                patch(f'{_MOD}.wait_for_identity_provider', idp_waiter)
            )
        for p in patches:
            p.start()
        try:
            rc = cmd._run_main(parsed_args, parsed_globals)
        finally:
            for p in patches:
                p.stop()
        return rc, stdout.getvalue(), stderr.getvalue(), api_mock


class TestScopeDispatch(_EditTestBase):
    def test_no_env_routes_to_app_scope(self):
        args = _make_parsed_args(type='team')
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, 0)
        api.put_identity_provider_config.assert_called_once()
        api.update_access_control.assert_not_called()

    def test_env_routes_to_env_scope(self):
        args = _make_parsed_args(env=['preview'], scope='all')
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, 0)
        api.update_access_control.assert_called_once()
        api.put_identity_provider_config.assert_not_called()


class TestEnvScopeExplainsTheChange(_EditTestBase):
    """The env-scope edit says what it is changing, not just that it
    finished: ``run_multi_env`` on its own emits a bare check mark.
    """

    def test_summary_names_the_app_and_environment(self):
        args = _make_parsed_args(env=['preview'], scope='all')
        rc, stdout, _, _ = self._run(args)
        self.assertEqual(rc, 0)
        self.assertIn('Updating access control on environment preview', stdout)

    def test_summary_states_the_new_value_and_its_effect(self):
        args = _make_parsed_args(env=['preview'], scope='all')
        _, stdout, _, _ = self._run(args)
        # Whitespace-normalized: the effect text is wrapped.
        flat = ' '.join(stdout.split())
        self.assertIn('Scope: all', flat)
        self.assertIn(
            'every deployment requires sign-in, including the active '
            'deployment',
            flat,
        )

    def test_summary_says_the_update_is_asynchronous(self):
        # Explains what the check mark below it means.
        args = _make_parsed_args(env=['preview'], scope='all')
        _, stdout, _, _ = self._run(args)
        self.assertIn('asynchronous', stdout)

    def test_per_env_check_mark_still_rendered(self):
        args = _make_parsed_args(env=['preview'], scope='all')
        _, stdout, _, _ = self._run(args)
        self.assertIn('\u2713 preview', stdout)


class TestCrossScopeRejection(_EditTestBase):
    def test_env_flag_in_app_scope_rejected(self):
        args = _make_parsed_args(type='team', scope='all')
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--scope', stderr)
        self.assertIn('environment scope', stderr)
        api.put_identity_provider_config.assert_not_called()

    def test_app_flag_in_env_scope_rejected(self):
        args = _make_parsed_args(env=['preview'], type='oidc')
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--type', stderr)
        self.assertIn('app scope', stderr)
        api.update_access_control.assert_not_called()

    def test_idp_flag_in_env_scope_rejected(self):
        args = _make_parsed_args(env=['preview'], issuer='https://x')
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--issuer', stderr)
        api.update_access_control.assert_not_called()


class TestClear(_EditTestBase):
    def test_clear_deletes_identity_provider(self):
        args = _make_parsed_args(clear=True)
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, 0)
        api.delete_identity_provider_config.assert_called_once_with('my-app')
        api.put_identity_provider_config.assert_not_called()
        self.assertIn('cleared', stdout)

    def test_clear_with_type_rejected(self):
        args = _make_parsed_args(clear=True, type='oidc')
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--clear', stderr)
        api.delete_identity_provider_config.assert_not_called()

    def test_clear_with_config_flag_rejected(self):
        args = _make_parsed_args(clear=True, issuer='https://x')
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--issuer', stderr)
        api.delete_identity_provider_config.assert_not_called()

    def test_clear_while_envs_enabled_conflict(self):
        api = MagicMock()
        api.delete_identity_provider_config.side_effect = AmplifyError(
            'Cannot delete the identity provider config while access '
            'control is enabled. Disable access control on all '
            'environments first.'
        )
        args = _make_parsed_args(clear=True)
        rc, stdout, stderr, _ = self._run(args, api_mock=api)
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Disable access control', stderr)


class TestOidcHappyPath(_EditTestBase):
    def test_oidc_put_with_resolved_secret_and_name(self):
        args = _make_parsed_args(
            type='oidc',
            issuer='https://login.example.com',
            client_id='0oaabc123',
            client_secret_arn='arn:aws:secretsmanager:us-east-1:1:secret:x',
        )
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, 0)
        call = api.put_identity_provider_config.call_args
        self.assertEqual(call.args[0], 'my-app')
        self.assertEqual(call.args[1], IDENTITY_PROVIDER_NAME)
        self.assertEqual(call.args[2], 'oidc')
        config = call.args[3]
        self.assertEqual(config['ClientSecret'], _RAW_SECRET)
        self.assertEqual(config['IssuerUrl'], 'https://login.example.com')
        self.assertEqual(config['ClientId'], '0oaabc123')

    def test_oidc_secret_from_prompt(self):
        args = _make_parsed_args(
            type='oidc',
            issuer='https://login.example.com',
            client_id='0oaabc123',
            client_secret=True,
        )
        with patch(f'{_MOD}.secret_prompt', return_value='prompted-secret'):
            rc, stdout, stderr, api = self._run(
                args, secret_value='resolved-arn'
            )
        self.assertEqual(rc, 0)
        config = api.put_identity_provider_config.call_args.args[3]
        # Value comes from the prompt/stdin; the ARN resolver is not used.
        self.assertEqual(config['ClientSecret'], 'prompted-secret')

    def test_oidc_empty_prompted_secret_rejected(self):
        args = _make_parsed_args(
            type='oidc',
            issuer='https://login.example.com',
            client_id='0oaabc123',
            client_secret=True,
        )
        with patch(f'{_MOD}.secret_prompt', return_value=''):
            rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('client secret is required', stderr)
        api.put_identity_provider_config.assert_not_called()

    def test_oidc_ci_refusal_propagates_with_its_own_message(self):
        # ``_collect_client_secret`` converts KeyboardInterrupt/EOFError
        # into its own "Aborted" ValidationError. The CI refusal must
        # not be swallowed by that handler: the user needs to be told
        # to pipe the secret in, not that they aborted.
        args = _make_parsed_args(
            type='oidc',
            issuer='https://login.example.com',
            client_id='0oaabc123',
            client_secret=True,
        )
        with patch(
            f'{_MOD}.secret_prompt',
            side_effect=ValidationError(
                'Cannot prompt for the value of OIDC client secret in CI mode.'
            ),
        ):
            rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('Cannot prompt for the value of', stderr)
        self.assertNotIn('Aborted', stderr)
        api.put_identity_provider_config.assert_not_called()

    def test_oidc_both_client_secret_and_arn_rejected(self):
        args = _make_parsed_args(
            type='oidc',
            issuer='https://login.example.com',
            client_id='0oaabc123',
            client_secret=True,
            client_secret_arn='arn:aws:secretsmanager:us-east-1:1:secret:x',
        )
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('mutually exclusive', stderr)
        api.put_identity_provider_config.assert_not_called()

    def test_oidc_neither_client_secret_nor_arn_rejected(self):
        args = _make_parsed_args(
            type='oidc',
            issuer='https://login.example.com',
            client_id='0oaabc123',
        )
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--client-secret', stderr)
        api.put_identity_provider_config.assert_not_called()

    def test_oidc_missing_required_flag_rejected(self):
        args = _make_parsed_args(type='oidc', issuer='https://x')
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--client-id', stderr)
        self.assertIn('--client-secret-arn', stderr)
        api.put_identity_provider_config.assert_not_called()

    def test_advanced_flags_forwarded(self):
        args = _make_parsed_args(
            type='oidc',
            issuer='https://login.example.com',
            client_id='0oaabc123',
            client_secret_arn='arn:x',
            token_type='access',
            token_validation=['aud-check'],
            grant_type='code',
            refresh_token_strategy='no-scope',
            authorize_request_param=['prompt=select_account'],
            token_request_param=['audience=my-api'],
        )
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, 0)
        config = api.put_identity_provider_config.call_args.args[3]
        self.assertEqual(config['TokenType'], 'ACCESS')
        self.assertEqual(config['TokenValidations'], ['aud-check'])
        self.assertEqual(config['GrantType'], 'CODE')
        self.assertEqual(config['RefreshTokenStrategy'], 'NO_SCOPE')
        self.assertEqual(
            config['AuthorizeRequestParams'],
            {'prompt': 'select_account'},
        )
        self.assertEqual(config['TokenRequestParams'], {'audience': 'my-api'})

    def test_repeatable_flags_survive_real_argparse_parsing(self):
        """A single repeatable flag must not be rejected.

        Every other test in this class calls ``cmd._run_main(parsed_args,
        ...)`` with a hand-built ``parsed_args``, which starts *after*
        argparse and ``BasicCommand.__call__``'s schema-validation pass
        already ran. That skips the exact step where this bug lived:
        ``--token-validation``, ``--authorize-request-param``, and
        ``--token-request-param`` are declared with ``action='append'``
        (so argparse always produces a list, even for one occurrence),
        but their ``argument_model`` was never cleared. A ``CustomArgument``
        without ``nargs`` builds a scalar-string ``argument_model``, and
        ``BasicCommand.__call__`` validates the parsed list against that
        scalar shape -- raising a botocore ``ParamValidationError``
        ("Invalid type for parameter input, value: [...], type: list,
        valid types: str") before ``_run_main`` is ever reached. That made
        the flag unusable even for a single occurrence, exactly as
        reported: a single ``--authorize-request-param
        "scope=openid email profile"`` failed client-side validation and
        could never be sent, so a Cognito-backed ``user-claims`` rule
        matching on ``email`` silently denied everyone (the identity
        provider was never asked to include the email claim).

        This test drives the command the way the real CLI driver does --
        ``cmd(argv, parsed_globals)`` with a plain string ``argv`` -- so
        argparse and the schema-validation pass run for real, and asserts
        the parsed value reaches the wire body unchanged.
        """
        argv = [
            '--type',
            'oidc',
            '--issuer',
            'https://login.example.com',
            '--client-id',
            '0oaabc123',
            '--client-secret-arn',
            'arn:aws:secretsmanager:us-east-1:1:secret:x',
            '--authorize-request-param',
            'scope=openid email profile',
            '--token-request-param',
            'audience=my-api',
            '--token-validation',
            'aud=my-api',
        ]
        api = MagicMock()
        api.put_identity_provider_config.return_value = _IDP_RESPONSE
        api.get_identity_provider_config.return_value = _IDP_RESPONSE
        session = _make_session()
        session.emit_first_non_none_response.return_value = None

        with contextlib.ExitStack() as stack:
            stack.enter_context(
                patch(f'{_MOD}.resolve_app_or_raise', return_value='my-app')
            )
            stack.enter_context(patch(f'{_MOD}.validate_aws_credentials'))
            stack.enter_context(
                patch(f'{_MOD}.AmplifyApiClient', return_value=api)
            )
            stack.enter_context(
                patch(
                    f'{_MOD}.resolve_client_secret', return_value=_RAW_SECRET
                )
            )
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            cmd = EditCommand(session)
            rc = cmd(argv, _make_parsed_globals())

        self.assertEqual(rc, 0)
        config = api.put_identity_provider_config.call_args.args[3]
        self.assertEqual(
            config['AuthorizeRequestParams'],
            {'scope': 'openid email profile'},
        )
        self.assertEqual(config['TokenRequestParams'], {'audience': 'my-api'})
        self.assertEqual(config['TokenValidations'], ['aud=my-api'])

    def test_idc_flag_rejected_under_oidc(self):
        args = _make_parsed_args(
            type='oidc',
            issuer='https://x',
            client_id='c',
            client_secret_arn='arn:x',
            group_id='g-123',
        )
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--group-id', stderr)
        api.put_identity_provider_config.assert_not_called()

    def test_json_output_scrubs_secret(self):
        secret_response = {
            'Status': 'ACTIVE',
            'IdentityProviderConfig': {
                'Oidc': {'IssuerUrl': 'https://x', 'ClientSecret': 'LEAK'}
            },
        }
        api = MagicMock()
        # The rendered record comes from the read-back, not the put:
        # PutIdentityProviderConfig returns only { Status, StatusReason }.
        api.get_identity_provider_config.return_value = secret_response
        args = _make_parsed_args(
            type='oidc',
            issuer='https://x',
            client_id='c',
            client_secret_arn='arn:x',
        )
        rc, stdout, stderr, _ = self._run(
            args, parsed_globals=_make_parsed_globals('json'), api_mock=api
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('LEAK', stdout)
        json.loads(stdout)


class TestReadBackFailure(_EditTestBase):
    """A failed read-back must not fail an already-successful put.

    The put is what configures the provider; the follow-up
    GetIdentityProviderConfig only supplies the record to render. A
    read that fails on its own (eventual-consistency 404, a transient
    throttle) leaves the provider configured, so the command reports
    that rather than an error -- matching the best-effort read-back in
    ``domain edit``.
    """

    def _api_with_failing_read(
        self,
        error=None,
        put_response=None,
    ):
        api = MagicMock()
        api.put_identity_provider_config.return_value = (
            put_response
            if put_response is not None
            else {'Status': 'CREATING'}
        )
        api.get_identity_provider_config.side_effect = (
            error or AmplifyResourceNotFoundError('not found yet')
        )
        return api

    def _oidc_args(self):
        return _make_parsed_args(
            type='oidc',
            issuer='https://x',
            client_id='c',
            client_secret_arn='arn:x',
        )

    def test_failed_read_back_still_returns_rc_0(self):
        rc, _, _, api = self._run(
            self._oidc_args(),
            api_mock=self._api_with_failing_read(),
        )
        self.assertEqual(rc, 0)
        api.put_identity_provider_config.assert_called_once()

    def test_failed_read_back_is_reported_on_stderr(self):
        _, _, stderr, _ = self._run(
            self._oidc_args(),
            api_mock=self._api_with_failing_read(
                AmplifyError('Rate exceeded'),
            ),
        )
        self.assertIn('Rate exceeded', stderr)
        self.assertIn('access-control get', stderr)

    def test_failed_read_back_falls_back_to_the_put_response(self):
        # Thin, but the status is real -- and better than rendering an
        # empty record as if nothing had been configured.
        _, stdout, _, _ = self._run(
            self._oidc_args(),
            api_mock=self._api_with_failing_read(
                put_response={'Status': 'CREATING'},
            ),
        )
        self.assertIn('CREATING', stdout)

    def test_failed_read_back_keeps_json_stdout_parseable(self):
        _, stdout, stderr, _ = self._run(
            self._oidc_args(),
            parsed_globals=_make_parsed_globals('json'),
            api_mock=self._api_with_failing_read(
                put_response={'Status': 'CREATING'},
            ),
        )
        # The warning goes to stderr so --output json consumers still
        # get a clean payload on stdout.
        payload = json.loads(stdout)
        self.assertEqual(payload['Status'], 'CREATING')
        self.assertNotEqual(stderr, '')


class TestIdc(_EditTestBase):
    def test_idc_minimal(self):
        args = _make_parsed_args(type='team')
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, 0)
        call = api.put_identity_provider_config.call_args
        self.assertEqual(call.args[2], 'idc')
        self.assertEqual(call.args[3], {})

    def test_idc_with_group_id(self):
        args = _make_parsed_args(type='team', group_id='g-1')
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, 0)
        self.assertEqual(
            api.put_identity_provider_config.call_args.args[3],
            {'GroupId': 'g-1'},
        )


class TestWatchSelection(_EditTestBase):
    def test_watch_app_scope_polls_identity_provider(self):
        idp_waiter = MagicMock(
            return_value=dict(_IDP_RESPONSE, Status='ACTIVE')
        )
        ac_waiter = MagicMock()
        args = _make_parsed_args(type='team', watch=True)
        rc, stdout, stderr, _ = self._run(
            args, idp_waiter=idp_waiter, ac_waiter=ac_waiter
        )
        self.assertEqual(rc, 0)
        idp_waiter.assert_called_once()
        ac_waiter.assert_not_called()

    def test_watch_env_scope_polls_access_control(self):
        idp_waiter = MagicMock()
        ac_waiter = MagicMock(
            return_value=dict(_AC_RESPONSE, Status='ENABLED')
        )
        args = _make_parsed_args(env=['preview'], scope='all', watch=True)
        rc, stdout, stderr, _ = self._run(
            args, idp_waiter=idp_waiter, ac_waiter=ac_waiter
        )
        self.assertEqual(rc, 0)
        ac_waiter.assert_called_once()
        idp_waiter.assert_not_called()


class TestEnvScope(_EditTestBase):
    def test_scope_mapped_to_wire(self):
        args = _make_parsed_args(env=['preview'], scope='non-active')
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, 0)
        call = api.update_access_control.call_args
        self.assertEqual(call.kwargs['scope'], 'NON_ACTIVE_DEPLOYMENTS')

    def test_nothing_to_update_rejected(self):
        args = _make_parsed_args(env=['preview'])
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('Nothing to update', stderr)

    def test_empty_rule_conditions_alone_is_nothing_to_update(self):
        # '[]' with no --rule selects no rule variant, so it changes
        # nothing; it must be the customer's validation error rather than
        # reach the API client's internal "no fields" guard.
        args = _make_parsed_args(env=['preview'], rule_conditions='[]')
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('Nothing to update', stderr)
        api.update_access_control.assert_not_called()

    def test_user_claims_without_conditions_rejected(self):
        args = _make_parsed_args(env=['preview'], rule='user-claims')
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        api.update_access_control.assert_not_called()

    def test_user_claims_with_conditions(self):
        conds = '[{"key": "email", "operator": "contains", "value": "@a.com"}]'
        args = _make_parsed_args(
            env=['preview'], rule='user-claims', rule_conditions=conds
        )
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, 0)
        call = api.update_access_control.call_args
        self.assertEqual(call.kwargs['rule'], 'USER_CLAIMS')
        self.assertEqual(len(call.kwargs['rule_conditions']), 1)

    def test_multi_env_all_succeed(self):
        args = _make_parsed_args(env=['preview', 'staging'], scope='all')
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, 0)
        self.assertEqual(api.update_access_control.call_count, 2)
        self.assertIn('preview', stdout)
        self.assertIn('staging', stdout)

    def test_multi_env_one_fails_returns_rc1_and_continues(self):
        api = MagicMock()

        def side_effect(app_name, env, **kwargs):
            if env == 'staging':
                raise AmplifyError('boom')
            return _AC_RESPONSE

        api.update_access_control.side_effect = side_effect
        args = _make_parsed_args(env=['preview', 'staging'], scope='all')
        rc, stdout, stderr, _ = self._run(args, api_mock=api)
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(api.update_access_control.call_count, 2)
        self.assertIn('preview', stdout)
        self.assertIn('staging', stdout)

    def test_disabled_env_surfaces_run_enable_first(self):
        api = MagicMock()
        api.update_access_control.side_effect = AmplifyResourceNotFoundError(
            "Access control is not enabled for environment 'preview'."
        )
        args = _make_parsed_args(env=['preview'], scope='all')
        rc, stdout, stderr, _ = self._run(args, api_mock=api)
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('enable', stdout)


class TestEnvScopeConfirmsTerminalState(_EditTestBase):
    """Env-scope edit confirms the terminal state on the default path:
    ENABLED -> success, *_FAILED -> failure, still-transient -> in-progress.
    """

    def test_confirms_terminal_without_watch(self):
        # The default path runs the bounded confirm for the env, handing it the
        # submitted scope so a pre-update read cannot pass as this update.
        confirm = MagicMock(return_value=None)
        args = _make_parsed_args(env=['preview'], scope='all')
        rc, stdout, stderr, _ = self._run(args, confirm_mock=confirm)
        self.assertEqual(rc, 0)
        confirm.assert_called_once()
        self.assertEqual(confirm.call_args.args[2], 'preview')
        self.assertEqual(
            confirm.call_args.kwargs['expected'],
            {'Scope': 'ALL_DEPLOYMENTS'},
        )
        self.assertIn('preview', stdout)

    def test_rule_edit_confirms_the_submitted_union(self):
        # A rule change runs through the async worker, so the confirm gets the
        # submitted Rule union to compare the record against.
        confirm = MagicMock(return_value=None)
        args = _make_parsed_args(
            env=['preview'],
            rule='user-claims',
            rule_conditions=json.dumps(
                [
                    {
                        'key': 'email',
                        'operator': 'contains',
                        'value': '@amazon.com',
                    }
                ]
            ),
        )
        rc, stdout, stderr, _ = self._run(args, confirm_mock=confirm)
        self.assertEqual(rc, 0)
        self.assertEqual(
            confirm.call_args.kwargs['expected'],
            {
                'Rule': {
                    'UserClaims': [
                        {
                            'Key': 'email',
                            'Operator': 'CONTAINS',
                            'Value': '@amazon.com',
                        },
                    ]
                }
            },
        )

    def test_preflight_read_precedes_the_update_for_each_env(self):
        # The confirm can only attribute an UPDATE_FAILED if the record was
        # read before submitting, so every env gets its own pre-flight read.
        api = MagicMock()
        api.get_access_control.return_value = dict(
            _AC_RESPONSE, Status='ENABLED'
        )
        confirm = MagicMock(return_value=None)
        args = _make_parsed_args(env=['preview', 'production'], scope='all')
        rc, stdout, stderr, _ = self._run(
            args, api_mock=api, confirm_mock=confirm
        )
        self.assertEqual(rc, 0)
        self.assertEqual(api.get_access_control.call_count, 2)
        self.assertEqual(api.update_access_control.call_count, 2)
        # The record each env carried beforehand is what the confirm compares
        # a later failure against.
        self.assertEqual(
            confirm.call_args.kwargs['prior'],
            dict(_AC_RESPONSE, Status='ENABLED'),
        )

    def test_preflight_record_is_handed_to_the_confirm(self):
        # A record already sitting in UPDATE_FAILED means a matching verdict
        # afterwards describes the previous attempt, not this one.
        prior = {'Status': 'UPDATE_FAILED', 'StatusReason': 'denied'}
        api = MagicMock()
        api.get_access_control.return_value = prior
        confirm = MagicMock(return_value=None)
        args = _make_parsed_args(env=['preview'], scope='all')
        rc, stdout, stderr, _ = self._run(
            args, api_mock=api, confirm_mock=confirm
        )
        self.assertEqual(rc, 0)
        self.assertEqual(confirm.call_args.kwargs['prior'], prior)

    def test_preflight_read_failure_does_not_fail_the_edit(self):
        # The pre-flight is best-effort: it only supplies attribution, so a
        # throttled read must not turn a good edit into a failed command.
        api = MagicMock()
        api.get_access_control.side_effect = AmplifyError('throttled')
        confirm = MagicMock(return_value=None)
        args = _make_parsed_args(env=['preview'], scope='all')
        rc, stdout, stderr, _ = self._run(
            args, api_mock=api, confirm_mock=confirm
        )
        self.assertEqual(rc, 0)
        self.assertIn('✓ preview', stdout)
        self.assertIsNone(confirm.call_args.kwargs['prior'])

    def test_provisioning_failure_reports_cross(self):
        # Confirm raises on *_FAILED -> the env is a failure, not a check mark.
        confirm = MagicMock(
            side_effect=AmplifyError(
                'access control failed (status UPDATE_FAILED): denied'
            )
        )
        args = _make_parsed_args(env=['preview'], scope='all')
        rc, stdout, stderr, _ = self._run(args, confirm_mock=confirm)
        self.assertNotEqual(rc, 0)
        self.assertIn('✗ preview', stdout)
        self.assertIn('UPDATE_FAILED', stdout)

    def test_timeout_reports_in_progress_not_success(self):
        # A WaitTimeout -> in-progress, never success. Message: test_utils.
        confirm = MagicMock(
            side_effect=WaitTimeout(
                "'preview' is still provisioning after 3s (last status: "
                "UPDATING). Check with 'aws amplifygen3 access-control get "
                "--env preview'.",
                last_status='UPDATING',
            )
        )
        args = _make_parsed_args(env=['preview'], scope='all')
        rc, stdout, stderr, _ = self._run(args, confirm_mock=confirm)
        self.assertEqual(rc, IN_PROGRESS_RC)
        self.assertNotIn('✓ preview', stdout)
        self.assertIn('access-control get --env preview', stdout)

    def test_multi_env_one_ok_one_failed(self):
        # One env applies, the other fails: each env's outcome is reported;
        # the call is a failure overall.
        def side_effect(api, app, env, **kwargs):
            if env == 'production':
                raise AmplifyError(
                    'access control failed (status UPDATE_FAILED): denied'
                )
            return None

        confirm = MagicMock(side_effect=side_effect)
        args = _make_parsed_args(env=['preview', 'production'], scope='all')
        rc, stdout, stderr, api = self._run(args, confirm_mock=confirm)
        self.assertNotEqual(rc, 0)
        self.assertEqual(api.update_access_control.call_count, 2)
        self.assertIn('✓ preview', stdout)
        self.assertIn('✗ production', stdout)
        self.assertIn('UPDATE_FAILED', stdout)

    def test_multi_env_one_in_progress_one_ok(self):
        # One env confirms, the other times out: the confirmed env is a
        # success, the other is in-progress, and the call is not a success.
        def side_effect(api, app, env, **kwargs):
            if env == 'production':
                raise WaitTimeout('still provisioning', last_status='UPDATING')
            return None

        confirm = MagicMock(side_effect=side_effect)
        args = _make_parsed_args(env=['preview', 'production'], scope='all')
        rc, stdout, stderr, api = self._run(args, confirm_mock=confirm)
        self.assertEqual(rc, IN_PROGRESS_RC)
        self.assertEqual(api.update_access_control.call_count, 2)
        self.assertIn('✓ preview', stdout)
        self.assertIn('production', stdout)
        self.assertNotIn('✓ production', stdout)


class TestTypeDefault(_EditTestBase):
    def test_an_identity_center_flag_without_type_means_team(self):
        args = _make_parsed_args(
            instance_arn='arn:aws:sso:::instance/ssoins-1234567890abcdef',
        )
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, 0)
        call = api.put_identity_provider_config.call_args
        self.assertEqual(call.args[2], 'idc')
        api.put_identity_provider_config.assert_called_once()


class TestPreviewDefault(_EditTestBase):
    """Without -e, an environment flag edits preview, and only an
    identity provider flag edits the provider."""

    def test_scope_without_env_edits_preview(self):
        args = _make_parsed_args(scope='all')
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, 0)
        api.update_access_control.assert_called_once()
        self.assertEqual(
            api.update_access_control.call_args.args[1], 'preview'
        )
        api.put_identity_provider_config.assert_not_called()
        self.assertIn('Updating access control on environment preview', stdout)

    def test_type_without_env_edits_the_identity_provider(self):
        args = _make_parsed_args(type='team')
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, 0)
        api.put_identity_provider_config.assert_called_once()
        api.update_access_control.assert_not_called()

    def test_no_flags_is_nothing_to_update_on_preview(self):
        rc, stdout, stderr, api = self._run(_make_parsed_args())
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('Nothing to update', stderr)
        self.assertIn('pass --type team or --type oidc', stderr)
        api.put_identity_provider_config.assert_not_called()
        api.update_access_control.assert_not_called()

    def test_named_env_nothing_to_update_has_no_provider_hint(self):
        rc, _, stderr, _ = self._run(_make_parsed_args(env=['production']))
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertNotIn('--type team', stderr)

    def test_provider_and_environment_flags_together_are_refused(self):
        args = _make_parsed_args(type='team', scope='all')
        rc, stdout, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--scope belong to environment scope', stderr)
        api.put_identity_provider_config.assert_not_called()
        api.update_access_control.assert_not_called()


if __name__ == '__main__':
    unittest.main()
