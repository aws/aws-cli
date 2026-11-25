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
"""Unit tests for ``EnvEditCommand`` (``aws amplifygen3 env edit``).

Supported flags (mapped to real UpdateEnvironmentRequest fields):
  --role-arn         → EnvironmentRoleArn
  --skew-protection  → SkewProtectionConfig.IsEnabled
  --auto-promote     → EnvironmentAliasConfig.IsEnableRouteToLatest

NOT supported (absent from UpdateEnvironmentRequest wire contract):
  --name (rename)
"""

import io
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from awscli.botocore.loaders import create_loader
from awscli.customizations.amplifygen3.api import (
    SERVICE_NAME,
    AmplifyApiClient,
)
from awscli.customizations.amplifygen3.env import edit as edit_module
from awscli.customizations.amplifygen3.env.edit import (
    _SKEW_COOKIE_MAX_AGE_RANGE,
    EnvEditCommand,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    AuthError,
    ConfigError,
    SelectionCancelled,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
    SERVICE_NOT_FOUND_RC,
)

# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------

# A bucket for the tests that turn S3 delivery on, as typed and as sent.
# Every S3 delivery left on now sends a bucket (see logs.s3_buckets).
_BUCKET = 'my-log-bucket'
_BUCKET_ARN = 'arn:aws:s3:::my-log-bucket'
_STORED_ARN = 'arn:aws:s3:::stored-log-bucket'


def _make_session():
    session = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {'Account': '123456789012'}
    session.create_client.return_value = sts
    return session


def _make_command(session=None):
    return EnvEditCommand(session or _make_session())


def _make_parsed_args(
    env=None,
    role_arn=None,
    skew_protection=None,
    auto_promote=None,
    access_log_cwl_sampling_rate=None,
    access_log_s3_sampling_rate=None,
    firewall_log_cwl_sampling_rate=None,
    firewall_log_s3_sampling_rate=None,
    firewall_log_scope=None,
    database_log_cwl_sampling_rate=None,
    database_log_s3_sampling_rate=None,
    access_log_s3_bucket=None,
    firewall_log_s3_bucket=None,
    database_log_s3_bucket=None,
    managed_bucket=False,
    skew_cookie_max_age=None,
    auth_config=None,
    backup_retention_days=None,
    max_backend_capacity_units=None,
    rollout=None,
    role_permissions_mode=None,
    git_branch=None,
    deploy_on_push=None,
    deploy_on_pull_request=None,
    deploy_on_fork_pull_request=None,
    app=None,
    config=None,
):
    """Build a mock parsed_args.

    ``env=None`` simulates the flag being absent; the command uses
    ``parsed_args.env or PREVIEW_ENV`` so None collapses to 'preview'.
    """
    args = MagicMock()
    args.env = env
    args.role_arn = role_arn
    args.skew_protection = skew_protection
    args.auto_promote = auto_promote
    args.access_log_cwl_sampling_rate = access_log_cwl_sampling_rate
    args.access_log_s3_sampling_rate = access_log_s3_sampling_rate
    args.firewall_log_cwl_sampling_rate = firewall_log_cwl_sampling_rate
    args.firewall_log_s3_sampling_rate = firewall_log_s3_sampling_rate
    args.firewall_log_scope = firewall_log_scope
    args.database_log_cwl_sampling_rate = database_log_cwl_sampling_rate
    args.database_log_s3_sampling_rate = database_log_s3_sampling_rate
    args.access_log_s3_bucket = access_log_s3_bucket
    args.firewall_log_s3_bucket = firewall_log_s3_bucket
    args.database_log_s3_bucket = database_log_s3_bucket
    args.managed_bucket = managed_bucket
    args.skew_cookie_max_age = skew_cookie_max_age
    args.auth_config = auth_config
    args.backup_retention_days = backup_retention_days
    args.max_backend_capacity_units = max_backend_capacity_units
    args.rollout = rollout
    args.role_permissions_mode = role_permissions_mode
    args.git_branch = git_branch
    args.deploy_on_push = deploy_on_push
    args.deploy_on_pull_request = deploy_on_pull_request
    args.deploy_on_fork_pull_request = deploy_on_fork_pull_request
    args.app = app
    args.config = config
    return args


def _make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    # Real parsed_globals always carry these; a bare MagicMock would make
    # `output` and `query` truthy Mocks and select structured output.
    pg.output = output
    pg.query = None
    pg.color = 'off'
    return pg


_DEFAULT = object()


def _git_app(
    repository_url='https://github.com/acme/app', member='GitHubSource'
):
    """A GetApp response for an app with git-based deploys.

    The app-level ``SourceConfig`` union carries ``GitHubSource`` or
    ``GitLabSource`` -- NOT ``GitSource``, which belongs to the
    environment and deployment source configs. Using ``GitSource`` here
    would let the git-flag tests pass while the real read missed every
    connected app.
    """
    stored = {'RepositoryUrl': repository_url, 'ProductionBranch': 'main'}
    if member == 'GitLabSource':
        stored['Owner'] = 'acme'
    return {'AppName': 'my-app', 'SourceConfig': {member: stored}}


def _zip_app():
    """A GetApp response for an app with no Git repository."""
    return {'AppName': 'my-app'}


def _backend_git_app(status='READY'):
    """A GetApp response for an app with git-based deploys and a backend."""
    return {**_git_app(), 'Backend': {'Status': status}}


_TRIGGER_EVENTS = {
    'EnableDeployOnPush': 'PUSH',
    'EnableDeployOnPullRequest': 'PULL_REQUEST',
    'EnableDeployOnForkPullRequest': 'FORK_PULL_REQUEST',
}


def _git_environment(patterns=None, **triggers):
    """A GetEnvironment response carrying an environment GitSource.

    Triggers are still named with the old ``EnableDeployOn*`` keywords for
    readability at the call sites, but they are stored the way the model
    now expresses them: a single ``DeploymentTriggerEvents`` set holding
    only the enabled events. A trigger passed as ``False`` is therefore
    absent from the set rather than present-and-false.
    """
    git_source = {}
    if patterns is not None:
        git_source['BranchMatchPatterns'] = list(patterns)
    events = [
        event
        for keyword, event in _TRIGGER_EVENTS.items()
        if triggers.pop(keyword, False)
    ]
    if events:
        git_source['DeploymentTriggerEvents'] = events
    git_source.update(triggers)
    return {'SourceConfig': {'GitSource': git_source}}


def _run(
    cmd,
    parsed_args=None,
    parsed_globals=None,
    *,
    update_side_effect=None,
    resolve_app_return='my-app',
    resolve_app_side_effect=None,
    creds_side_effect=None,
    get_app_return=_DEFAULT,
    get_environment_return=_DEFAULT,
    get_environment_side_effect=None,
):
    """Drive ``cmd._run_main`` with patched collaborators.

    Returns ``(rc, stdout_str, stderr_str, mock_api_cls, mock_creds)``.
    """
    parsed_args = parsed_args or _make_parsed_args(
        role_arn='arn:aws:iam::123456789012:role/MyRole'
    )
    parsed_globals = parsed_globals or _make_parsed_globals()

    with (
        patch(
            'awscli.customizations.amplifygen3.env.edit.AmplifyApiClient'
        ) as mock_api_cls,
        patch(
            'awscli.customizations.amplifygen3.env.edit.validate_aws_credentials'
        ) as mock_creds,
        patch(
            'awscli.customizations.amplifygen3.env.edit._resolve_app_or_exit'
        ) as mock_resolve,
    ):
        api = mock_api_cls.return_value
        if update_side_effect is not None:
            api.update_environment.side_effect = update_side_effect
        else:
            api.update_environment.return_value = {}

        # Git branch tracking reads the app (to confirm git-based
        # deploys) and the environment (to carry forward stored patterns).
        # Default to a git-connected app with no tracked branches so
        # tests only override what they exercise. A real GetEnvironment
        # response is never empty (an empty read is treated as a missing
        # environment), so the default carries the name.
        if get_app_return is _DEFAULT:
            get_app_return = _git_app()
        api.get_app.return_value = get_app_return
        if get_environment_return is _DEFAULT:
            get_environment_return = {'EnvironmentName': 'preview'}
        api.get_environment.return_value = get_environment_return
        if get_environment_side_effect is not None:
            api.get_environment.side_effect = get_environment_side_effect

        if resolve_app_side_effect is not None:
            mock_resolve.side_effect = resolve_app_side_effect
        else:
            mock_resolve.return_value = resolve_app_return

        if creds_side_effect is not None:
            mock_creds.side_effect = creds_side_effect

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)

    return rc, stdout.getvalue(), stderr.getvalue(), mock_api_cls, mock_creds


# ---------------------------------------------------------------------------
# Zero-flag failure
# ---------------------------------------------------------------------------


class TestZeroFlagFailure(unittest.TestCase):
    """No per-setting flags in CI → RC 2 + exact message.

    Without a per-setting flag the command has nothing to update and, in
    CI, cannot prompt for what to change, so it is a usage error. Outside
    CI the same invocation opens the interactive edit flow instead (see
    ``TestInteractiveFlow``); these tests pin the CI branch, so each sets
    ``CI=true``.
    """

    _EXPECTED_MSG = (
        "'aws amplifygen3 env edit' requires at least one of --role-arn, "
        '--skew-protection, --auto-promote, '
        '--access-log-cwl-sampling-rate, '
        '--access-log-s3-sampling-rate, '
        '--firewall-log-cwl-sampling-rate, '
        '--firewall-log-s3-sampling-rate, '
        '--firewall-log-scope, '
        '--database-log-cwl-sampling-rate, '
        '--database-log-s3-sampling-rate, '
        '--access-log-s3-bucket, --firewall-log-s3-bucket, '
        '--database-log-s3-bucket, --managed-bucket, '
        '--skew-cookie-max-age, --auth-config, '
        '--backup-retention-days, '
        '--max-backend-capacity-units, --rollout, '
        '--role-permissions-mode, --git-branch, '
        '--deploy-on-push, --deploy-on-pull-request, '
        '--deploy-on-fork-pull-request.\n'
    )

    def test_rc2_when_no_flags_supplied(self):
        cmd = _make_command()
        with patch.dict(os.environ, {'CI': 'true'}):
            rc, _, _, _, _ = _run(cmd, parsed_args=_make_parsed_args())
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_exact_message_on_stderr(self):
        cmd = _make_command()
        with patch.dict(os.environ, {'CI': 'true'}):
            _, _, stderr, _, _ = _run(cmd, parsed_args=_make_parsed_args())
        self.assertEqual(stderr, self._EXPECTED_MSG)

    def test_zero_api_calls_when_no_flags(self):
        cmd = _make_command()
        with patch.dict(os.environ, {'CI': 'true'}):
            rc, _, _, mock_api_cls, _ = _run(
                cmd, parsed_args=_make_parsed_args()
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            mock_api_cls.return_value.update_environment.call_count, 0
        )

    def test_zero_creds_calls_when_no_flags(self):
        """No STS call when zero-flag check fires."""
        cmd = _make_command()
        with patch.dict(os.environ, {'CI': 'true'}):
            rc, _, _, _, mock_creds = _run(
                cmd, parsed_args=_make_parsed_args()
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(mock_creds.call_count, 0)


# ---------------------------------------------------------------------------
# Single-flag happy paths
# ---------------------------------------------------------------------------


class TestSingleFlagHappyPath(unittest.TestCase):
    """Each supported flag is forwarded as the only kwarg; RC 0."""

    def test_role_arn_forwarded(self):
        cmd = _make_command()
        arn = 'arn:aws:iam::123456789012:role/MyRole'
        rc, stdout, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(role_arn=arn, env='staging'),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.update_environment.assert_called_once()
        _, kwargs = api.update_environment.call_args
        self.assertEqual(kwargs.get('role_arn'), arn)
        self.assertNotIn('skew_protection', kwargs)
        self.assertNotIn('auto_promote', kwargs)
        self.assertNotIn('access_log_cwl_sampling_rate', kwargs)
        self.assertNotIn('access_log_s3_sampling_rate', kwargs)
        self.assertIn('role-arn', stdout)

    def test_skew_protection_enabled_forwarded(self):
        cmd = _make_command()
        rc, stdout, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                skew_protection='enable', env='staging'
            ),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.update_environment.assert_called_once()
        _, kwargs = api.update_environment.call_args
        self.assertEqual(kwargs.get('skew_protection'), 'enable')
        self.assertNotIn('role_arn', kwargs)
        self.assertNotIn('auto_promote', kwargs)
        self.assertIn('skew-protection', stdout)

    def test_skew_protection_disabled_forwarded(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                skew_protection='disable', env='staging'
            ),
        )
        self.assertEqual(rc, 0)
        _, kwargs = mock_api_cls.return_value.update_environment.call_args
        self.assertEqual(kwargs['skew_protection'], 'disable')

    def test_auto_promote_enabled_forwarded(self):
        cmd = _make_command()
        rc, stdout, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                auto_promote='enable', env='staging'
            ),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.update_environment.assert_called_once()
        _, kwargs = api.update_environment.call_args
        self.assertEqual(kwargs.get('auto_promote'), 'enable')
        self.assertNotIn('role_arn', kwargs)
        self.assertNotIn('skew_protection', kwargs)
        self.assertIn('auto-promote', stdout)

    def test_auto_promote_disabled_forwarded(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                auto_promote='disable', env='staging'
            ),
        )
        self.assertEqual(rc, 0)
        _, kwargs = mock_api_cls.return_value.update_environment.call_args
        self.assertEqual(kwargs['auto_promote'], 'disable')

    def test_rc_0_on_success(self):
        cmd = _make_command()
        arn = 'arn:aws:iam::123456789012:role/MyRole'
        rc, _, _, _, _ = _run(cmd, parsed_args=_make_parsed_args(role_arn=arn))
        self.assertEqual(rc, 0)

    def test_success_contains_tick_mark(self):
        cmd = _make_command()
        arn = 'arn:aws:iam::123456789012:role/MyRole'
        _, stdout, _, _, _ = _run(
            cmd, parsed_args=_make_parsed_args(role_arn=arn)
        )
        self.assertIn('\u2713', stdout)

    def test_success_contains_env_name(self):
        cmd = _make_command()
        arn = 'arn:aws:iam::123456789012:role/MyRole'
        _, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(role_arn=arn, env='staging'),
            resolve_app_return='my-app',
        )
        self.assertIn('staging', stdout)

    def test_success_contains_app_name(self):
        cmd = _make_command()
        arn = 'arn:aws:iam::123456789012:role/MyRole'
        _, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(role_arn=arn),
            resolve_app_return='other-app',
        )
        self.assertIn('other-app', stdout)

    def test_stderr_empty_on_success(self):
        cmd = _make_command()
        arn = 'arn:aws:iam::123456789012:role/MyRole'
        _, _, stderr, _, _ = _run(
            cmd, parsed_args=_make_parsed_args(role_arn=arn)
        )
        self.assertEqual(stderr, '')


# ---------------------------------------------------------------------------
# Multi-flag happy path
# ---------------------------------------------------------------------------


class TestMultiFlagHappyPath(unittest.TestCase):
    """All three flags at once; single api call."""

    def test_all_three_flags_single_call(self):
        cmd = _make_command()
        arn = 'arn:aws:iam::123456789012:role/MyRole'
        rc, stdout, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                env='staging',
                role_arn=arn,
                skew_protection='enable',
                auto_promote='disable',
            ),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        self.assertEqual(api.update_environment.call_count, 1)
        _, kwargs = api.update_environment.call_args
        self.assertEqual(kwargs['role_arn'], arn)
        self.assertEqual(kwargs['skew_protection'], 'enable')
        self.assertEqual(kwargs['auto_promote'], 'disable')

    def test_success_summary_lists_all_supplied_flags(self):
        cmd = _make_command()
        arn = 'arn:aws:iam::123456789012:role/MyRole'
        _, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                role_arn=arn,
                skew_protection='enable',
                auto_promote='disable',
            ),
        )
        self.assertIn('role-arn', stdout)
        self.assertIn('skew-protection', stdout)
        self.assertIn('auto-promote', stdout)


# ---------------------------------------------------------------------------
# --env defaulting to 'preview'
# ---------------------------------------------------------------------------


class TestEnvDefault(unittest.TestCase):
    """``--env`` defaults to ``preview`` when omitted."""

    def test_env_defaults_to_preview(self):
        cmd = _make_command()
        arn = 'arn:aws:iam::123456789012:role/MyRole'
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(role_arn=arn, env=None),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        pos_args, _ = mock_api_cls.return_value.update_environment.call_args
        self.assertEqual(pos_args[1], 'preview')

    def test_env_explicit_value_used(self):
        cmd = _make_command()
        arn = 'arn:aws:iam::123456789012:role/MyRole'
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(role_arn=arn, env='staging'),
        )
        self.assertEqual(rc, 0)
        pos_args, _ = mock_api_cls.return_value.update_environment.call_args
        self.assertEqual(pos_args[1], 'staging')


# ---------------------------------------------------------------------------
# Validation failures — no wire calls
# ---------------------------------------------------------------------------


class TestValidationFailures(unittest.TestCase):
    """Local validation fails before any wire call."""

    def test_invalid_role_arn_rc2(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(role_arn='not-a-valid-arn'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--role-arn must be a valid IAM role ARN', stderr)
        self.assertEqual(
            mock_api_cls.return_value.update_environment.call_count, 0
        )

    def test_invalid_role_arn_zero_creds_calls(self):
        """No STS call on role-arn validation failure."""
        cmd = _make_command()
        _, _, _, _, mock_creds = _run(
            cmd,
            parsed_args=_make_parsed_args(role_arn='bad-arn'),
        )
        self.assertEqual(mock_creds.call_count, 0)

    def test_role_arn_message_includes_got_value(self):
        cmd = _make_command()
        _, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(role_arn='bad-arn'),
        )
        self.assertIn("got 'bad-arn'", stderr)


# ---------------------------------------------------------------------------
# Arg-table choices validated at arg level
# ---------------------------------------------------------------------------


class TestArgTableChoices(unittest.TestCase):
    """choices= on --skew-protection and --auto-promote."""

    def _assert_choices(self, arg_name, expected):
        cmd = _make_command()
        arg = cmd.arg_table.get(arg_name)
        self.assertIsNotNone(arg, f'{arg_name} not in arg_table')
        self.assertEqual(sorted(arg._choices or []), sorted(expected))

    def test_skew_protection_choices(self):
        self._assert_choices('skew-protection', ['enable', 'disable'])

    def test_auto_promote_choices(self):
        self._assert_choices('auto-promote', ['enable', 'disable'])

    def test_rollout_choices_are_the_preset_catalog(self):
        """argparse rejects an off-catalog --rollout at RC 2 with
        'invalid choice' because choices= is the fixed preset catalog."""
        from awscli.customizations.amplifygen3.env.utils import ROLLOUT_PRESETS

        self._assert_choices('rollout', list(ROLLOUT_PRESETS))


# ---------------------------------------------------------------------------
# --rollout flag
# ---------------------------------------------------------------------------


class TestRolloutFlag(unittest.TestCase):
    """--rollout preview-only guard and wire forwarding."""

    _S315_MSG_FRAGMENT = (
        'Gradual rollouts are not supported on the preview environment'
    )

    def test_rollout_alone_forwarded_on_production(self):
        cmd = _make_command()
        rc, stdout, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                rollout='canary-10pct-15m', env='production'
            ),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.update_environment.assert_called_once()
        _, kwargs = api.update_environment.call_args
        self.assertEqual(kwargs.get('rollout'), 'canary-10pct-15m')
        self.assertNotIn('role_arn', kwargs)
        self.assertIn('rollout', stdout)

    def test_rollout_alone_forwarded_on_custom_env(self):
        cmd = _make_command()
        rc, stdout, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                rollout='linear-10pct-3m', env='staging'
            ),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.update_environment.assert_called_once()
        _, kwargs = api.update_environment.call_args
        self.assertEqual(kwargs.get('rollout'), 'linear-10pct-3m')
        self.assertIn('rollout', stdout)

    def test_rollout_batched_with_other_flags_single_call(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                rollout='canary-10pct-5m',
                auto_promote='disable',
                env='production',
            ),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        self.assertEqual(api.update_environment.call_count, 1)
        _, kwargs = api.update_environment.call_args
        self.assertEqual(kwargs.get('rollout'), 'canary-10pct-5m')
        self.assertEqual(kwargs.get('auto_promote'), 'disable')

    def test_non_instant_rejected_on_preview_rc1(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls, mock_creds = _run(
            cmd,
            parsed_args=_make_parsed_args(
                rollout='canary-10pct-15m', env='preview'
            ),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(self._S315_MSG_FRAGMENT, stderr)
        self.assertIn("cannot set --rollout canary-10pct-15m", stderr)
        self.assertEqual(mock_creds.call_count, 0)
        self.assertEqual(
            mock_api_cls.return_value.update_environment.call_count, 0
        )
        self.assertEqual(stdout, '')

    def test_non_instant_rejected_on_preview_alias_rc1(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls, mock_creds = _run(
            cmd,
            parsed_args=_make_parsed_args(
                rollout='linear-10pct-1m', env='preview-pr-123'
            ),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(self._S315_MSG_FRAGMENT, stderr)
        self.assertEqual(mock_creds.call_count, 0)
        self.assertEqual(
            mock_api_cls.return_value.update_environment.call_count, 0
        )

    def test_instant_accepted_on_preview(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(rollout='instant', env='preview'),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.update_environment.assert_called_once()
        _, kwargs = api.update_environment.call_args
        self.assertEqual(kwargs.get('rollout'), 'instant')

    def test_instant_accepted_on_preview_alias(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                rollout='instant', env='preview-pr-9'
            ),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        _, kwargs = mock_api_cls.return_value.update_environment.call_args
        self.assertEqual(kwargs.get('rollout'), 'instant')

    def test_success_summary_contains_rollout_bullet(self):
        cmd = _make_command()
        _, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                rollout='canary-10pct-30m', env='production'
            ),
        )
        self.assertIn('rollout', stdout)
        self.assertIn('canary-10pct-30m', stdout)


# ---------------------------------------------------------------------------
# App resolution failure
# ---------------------------------------------------------------------------


class TestAppResolutionFailure(unittest.TestCase):
    def test_rc2_on_unresolvable_app(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(auto_promote='disable'),
            resolve_app_side_effect=ConfigError(
                "Could not resolve app name. Pass --app, run "
                "from a directory with amplify.jsonc, or run 'aws amplifygen3 "
                "create' first."
            ),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('Could not resolve app name', stderr)

    def test_no_api_call_on_unresolvable_app(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(auto_promote='disable'),
            resolve_app_side_effect=ConfigError('Could not resolve'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(
            mock_api_cls.return_value.update_environment.call_count, 0
        )

    def test_no_creds_call_on_unresolvable_app(self):
        cmd = _make_command()
        _, _, _, _, mock_creds = _run(
            cmd,
            parsed_args=_make_parsed_args(auto_promote='disable'),
            resolve_app_side_effect=ConfigError('Could not resolve'),
        )
        self.assertEqual(mock_creds.call_count, 0)


# ---------------------------------------------------------------------------
# AuthError
# ---------------------------------------------------------------------------


class TestAuthFailure(unittest.TestCase):
    def test_auth_error_returns_rc1(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(auto_promote='disable'),
            creds_side_effect=AuthError(
                'AWS credentials not found. Configure credentials and try again.'
            ),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('credentials', stderr)

    def test_auth_error_no_api_call(self):
        """No service call when auth fails."""
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(auto_promote='disable'),
            creds_side_effect=AuthError('No credentials.'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(
            mock_api_cls.return_value.update_environment.call_count, 0
        )

    def test_auth_error_no_stdout(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(auto_promote='disable'),
            creds_side_effect=AuthError('No credentials.'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# KeyboardInterrupt
# ---------------------------------------------------------------------------


class TestKeyboardInterrupt(unittest.TestCase):
    def test_keyboard_interrupt_returns_rc_130(self):
        cmd = _make_command()
        rc, _, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(auto_promote='disable'),
            update_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(rc, 130)

    def test_keyboard_interrupt_writes_cancelled(self):
        cmd = _make_command()
        _, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(auto_promote='disable'),
            update_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(stderr, 'Cancelled.\n')

    def test_keyboard_interrupt_stdout_is_empty(self):
        cmd = _make_command()
        _, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(auto_promote='disable'),
            update_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# Service / wire errors
# ---------------------------------------------------------------------------


class TestCPErrors(unittest.TestCase):
    def test_not_found_exception(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                auto_promote='disable', env='staging'
            ),
            update_side_effect=AmplifyError(
                "Not found: Environment 'staging' not found in app 'my-app'."
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Not found', stderr)

    def test_auth_error_from_service(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(auto_promote='disable'),
            update_side_effect=AmplifyError(
                'Authentication failed: Access denied by IAM policy.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Authentication failed', stderr)

    def test_internal_failure_exception(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(auto_promote='disable'),
            update_side_effect=AmplifyError(
                'Internal error; try again in a moment.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Internal error', stderr)

    def test_invalid_request_exception(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(auto_promote='disable'),
            update_side_effect=AmplifyError(
                'Invalid request: Unrecognized field.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Invalid request', stderr)

    def test_network_error(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(auto_promote='disable'),
            update_side_effect=AmplifyError(
                'Network error calling Amplify: Connection refused.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Network error', stderr)

    def test_stdout_empty_on_service_error(self):
        cmd = _make_command()
        _, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(auto_promote='disable'),
            update_side_effect=AmplifyError('Something went wrong.'),
        )
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# --app / --config forwarded
# ---------------------------------------------------------------------------


class TestAppConfigOverrides(unittest.TestCase):
    def test_app_override_forwarded(self):
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.edit.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.edit.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.edit._resolve_app_or_exit'
            ) as mock_resolve,
        ):
            mock_resolve.return_value = 'explicit-app'
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                cmd._run_main(
                    _make_parsed_args(
                        auto_promote='disable',
                        app='explicit-app',
                    ),
                    _make_parsed_globals(),
                )
            passed_args = mock_resolve.call_args[0][0]
            self.assertEqual(passed_args.app, 'explicit-app')

    def test_config_override_forwarded(self):
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.edit.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.edit.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.edit._resolve_app_or_exit'
            ) as mock_resolve,
        ):
            mock_resolve.return_value = 'my-app'
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                cmd._run_main(
                    _make_parsed_args(
                        auto_promote='disable',
                        config='/tmp/custom.jsonc',
                    ),
                    _make_parsed_globals(),
                )
            passed_args = mock_resolve.call_args[0][0]
            self.assertEqual(passed_args.config, '/tmp/custom.jsonc')


# ---------------------------------------------------------------------------
# Access log sampling rate flags
# ---------------------------------------------------------------------------


class TestAccessLogFlags(unittest.TestCase):
    """--access-log-cwl-sampling-rate and --access-log-s3-sampling-rate."""

    def test_cwl_rate_forwarded_as_int(self):
        cmd = _make_command()
        rc, stdout, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                access_log_cwl_sampling_rate='50', env='staging'
            ),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        _, kwargs = mock_api_cls.return_value.update_environment.call_args
        self.assertEqual(kwargs.get('access_log_cwl_sampling_rate'), 50)
        self.assertNotIn('access_log_s3_sampling_rate', kwargs)

    def test_s3_rate_forwarded_as_int(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                access_log_s3_sampling_rate='5',
                env='staging',
                access_log_s3_bucket=_BUCKET,
            ),
        )
        self.assertEqual(rc, 0)
        _, kwargs = mock_api_cls.return_value.update_environment.call_args
        self.assertEqual(kwargs.get('access_log_s3_sampling_rate'), 5)
        self.assertEqual(
            kwargs.get('access_log_s3_bucket_arn'),
            _BUCKET_ARN,
        )
        self.assertNotIn('access_log_cwl_sampling_rate', kwargs)

    def test_both_rates_forwarded(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                access_log_cwl_sampling_rate='100',
                access_log_s3_sampling_rate='0',
            ),
        )
        self.assertEqual(rc, 0)
        _, kwargs = mock_api_cls.return_value.update_environment.call_args
        self.assertEqual(kwargs.get('access_log_cwl_sampling_rate'), 100)
        self.assertEqual(kwargs.get('access_log_s3_sampling_rate'), 0)

    def test_zero_is_valid(self):
        cmd = _make_command()
        rc, _, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(access_log_cwl_sampling_rate='0'),
        )
        self.assertEqual(rc, 0)

    def test_hundred_is_valid(self):
        cmd = _make_command()
        rc, _, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(access_log_cwl_sampling_rate='100'),
        )
        self.assertEqual(rc, 0)

    def test_out_of_range_high_rc2(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(access_log_cwl_sampling_rate='101'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('0 and 100', stderr)
        self.assertEqual(
            mock_api_cls.return_value.update_environment.call_count, 0
        )

    def test_out_of_range_negative_rc2(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(access_log_s3_sampling_rate='-1'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('0 and 100', stderr)

    def test_non_integer_rc2(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                access_log_cwl_sampling_rate='fifty'
            ),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('integer', stderr)

    def test_success_summary_contains_cwl_label(self):
        cmd = _make_command()
        _, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(access_log_cwl_sampling_rate='75'),
        )
        self.assertIn('access-log-cwl-sampling-rate', stdout)

    def test_success_summary_contains_s3_label(self):
        cmd = _make_command()
        _, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                access_log_s3_sampling_rate='10',
                access_log_s3_bucket=_BUCKET,
            ),
        )
        self.assertIn('access-log-s3-sampling-rate', stdout)


# ---------------------------------------------------------------------------
# Arg-table structure
# ---------------------------------------------------------------------------


class TestArgTable(unittest.TestCase):
    def setUp(self):
        self.cmd = _make_command()
        self.arg_table = self.cmd.arg_table

    def test_env_arg_present_and_optional(self):
        self.assertIn('env', self.arg_table)
        self.assertFalse(self.arg_table['env'].required)

    def test_role_arn_arg_present_and_optional(self):
        self.assertIn('role-arn', self.arg_table)
        self.assertFalse(self.arg_table['role-arn'].required)

    def test_skew_protection_arg_present(self):
        self.assertIn('skew-protection', self.arg_table)

    def test_auto_promote_arg_present(self):
        self.assertIn('auto-promote', self.arg_table)

    def test_app_arg_present_and_optional(self):
        self.assertIn('app', self.arg_table)
        self.assertFalse(self.arg_table['app'].required)

    def test_config_arg_present_and_optional(self):
        self.assertIn('config', self.arg_table)
        self.assertFalse(self.arg_table['config'].required)

    def test_name_arg_not_present(self):
        """--name (rename) is not on the wire contract — must not appear."""
        self.assertNotIn('name', self.arg_table)

    def test_access_log_cwl_arg_present(self):
        self.assertIn('access-log-cwl-sampling-rate', self.arg_table)

    def test_access_log_s3_arg_present(self):
        self.assertIn('access-log-s3-sampling-rate', self.arg_table)

    def test_per_setting_flags(self):
        self.assertEqual(
            set(EnvEditCommand._PER_SETTING_FLAGS),
            {
                'role_arn',
                'skew_protection',
                'auto_promote',
                'access_log_cwl_sampling_rate',
                'access_log_s3_sampling_rate',
                'firewall_log_cwl_sampling_rate',
                'firewall_log_s3_sampling_rate',
                'firewall_log_scope',
                'database_log_cwl_sampling_rate',
                'database_log_s3_sampling_rate',
                'skew_cookie_max_age',
                'auth_config',
                'backup_retention_days',
                'max_backend_capacity_units',
                'rollout',
                'role_permissions_mode',
                'git_branch',
                'deploy_on_push',
                'deploy_on_pull_request',
                'deploy_on_fork_pull_request',
            },
        )

    def test_git_flags_are_per_setting_flags(self):
        # Every git flag must be a recognized setting, otherwise it would
        # be silently dropped before the wire call.
        self.assertTrue(
            set(EnvEditCommand._GIT_FLAGS).issubset(
                set(EnvEditCommand._PER_SETTING_FLAGS)
            )
        )

    def test_git_branch_arg_present_and_optional(self):
        self.assertIn('git-branch', self.arg_table)
        self.assertFalse(self.arg_table['git-branch'].required)

    def test_git_branch_is_repeatable(self):
        # action='append' is what makes the flag repeatable.
        self.assertEqual(self.arg_table['git-branch']._action, 'append')

    def test_git_branch_clears_argument_model(self):
        # A scalar argument_model would make BasicCommand.__call__ reject
        # the appended list before _run_main ever runs.
        self.assertIsNone(self.arg_table['git-branch'].argument_model)

    def test_git_branch_has_no_default(self):
        # argparse appends onto the default object, so a scalar default
        # would raise AttributeError on the first occurrence.
        self.assertIsNone(self.arg_table['git-branch']._default)

    def test_deploy_trigger_args_present(self):
        self.assertIn('deploy-on-push', self.arg_table)
        self.assertIn('deploy-on-pull-request', self.arg_table)
        self.assertIn('deploy-on-fork-pull-request', self.arg_table)

    def test_deploy_trigger_choices(self):
        for name in (
            'deploy-on-push',
            'deploy-on-pull-request',
            'deploy-on-fork-pull-request',
        ):
            self.assertEqual(
                self.arg_table[name].choices,
                ['enable', 'disable'],
            )

    def test_fork_trigger_help_names_the_pull_request_trigger(self):
        # The fork trigger has an effect only while --deploy-on-pull-request
        # is also on; the help is where a user turning it on would look.
        help_text = self.arg_table['deploy-on-fork-pull-request'].documentation
        self.assertIn('--deploy-on-pull-request', help_text)

    def test_fork_trigger_help_points_at_authorize(self):
        # Enabling the trigger only parks the event; the help must not
        # imply fork PRs start building on their own.
        help_text = self.arg_table['deploy-on-fork-pull-request'].documentation
        self.assertIn('aws amplifygen3 deployment authorize', help_text)

    def test_fork_trigger_help_says_a_backend_app_cannot_enable_it(self):
        help_text = self.arg_table['deploy-on-fork-pull-request'].documentation
        self.assertIn("An app with a backend can't enable it", help_text)

    def test_sampling_rate_flags_are_per_setting_flags(self):
        # Every rate that gets validated must also be a recognized setting,
        # otherwise it would be silently dropped before the wire call.
        self.assertTrue(
            set(EnvEditCommand._SAMPLING_RATE_FLAGS).issubset(
                set(EnvEditCommand._PER_SETTING_FLAGS)
            )
        )

    def test_rollout_arg_present(self):
        self.assertIn('rollout', self.arg_table)

    # One unit name, BCU, defined where the help first uses it.
    def test_capacity_help_names_the_bcu_unit(self):
        help_text = self.arg_table['max-backend-capacity-units'].documentation
        self.assertIn('in backend capacity units (BCUs), 1 to 256', help_text)
        self.assertIn('BCU-hours', help_text)
        self.assertNotIn('in capacity units', help_text)

    def test_role_permissions_mode_arg_present_and_optional(self):
        arg = self.arg_table['role-permissions-mode']
        self.assertFalse(arg.required)

    def test_role_permissions_mode_help_names_both_modes(self):
        help_text = self.arg_table['role-permissions-mode'].documentation
        self.assertIn('scoped', help_text)
        self.assertIn('full', help_text)

    def test_role_permissions_mode_has_no_argparse_choices(self):
        """Case-insensitive input is handled by the normalizer, not argparse."""
        arg = self.arg_table['role-permissions-mode']
        self.assertEqual(arg.choices, [])


# ---------------------------------------------------------------------------
# amplify.jsonc mtime unchanged
# ---------------------------------------------------------------------------


class TestAmplifyJsoncMtimeUnchanged(unittest.TestCase):
    """amplify.jsonc is never written on any code path."""

    _CONTENT = '{"name": "my-app"}\n'

    def _setup(self, tmpdir):
        path = os.path.join(tmpdir, 'amplify.jsonc')
        with open(path, 'w') as f:
            f.write(self._CONTENT)
        stat = os.stat(path)
        with open(path, 'rb') as f:
            content = f.read()
        return path, stat.st_mtime_ns, content

    def _assert_unchanged(self, path, mtime_ns, content):
        stat = os.stat(path)
        with open(path, 'rb') as f:
            new_content = f.read()
        self.assertEqual(mtime_ns, stat.st_mtime_ns)
        self.assertEqual(content, new_content)

    def test_happy_path_does_not_mutate_amplify_jsonc(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path, mtime_ns, content = self._setup(tmpdir)
            cmd = _make_command()
            with (
                patch(
                    'awscli.customizations.amplifygen3.env.edit.AmplifyApiClient'
                ),
                patch(
                    'awscli.customizations.amplifygen3.env.edit.validate_aws_credentials'
                ),
                patch(
                    'awscli.customizations.amplifygen3.env.edit._resolve_app_or_exit',
                    return_value='my-app',
                ),
            ):
                stdout = io.StringIO()
                stderr = io.StringIO()
                with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                    cmd._run_main(
                        _make_parsed_args(auto_promote='disable', config=path),
                        _make_parsed_globals(),
                    )
            self._assert_unchanged(path, mtime_ns, content)

    def test_service_error_does_not_mutate_amplify_jsonc(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path, mtime_ns, content = self._setup(tmpdir)
            cmd = _make_command()
            with (
                patch(
                    'awscli.customizations.amplifygen3.env.edit.AmplifyApiClient'
                ) as mock_api_cls,
                patch(
                    'awscli.customizations.amplifygen3.env.edit.validate_aws_credentials'
                ),
                patch(
                    'awscli.customizations.amplifygen3.env.edit._resolve_app_or_exit',
                    return_value='my-app',
                ),
            ):
                mock_api_cls.return_value.update_environment.side_effect = (
                    AmplifyError('Internal error; try again in a moment.')
                )
                stdout = io.StringIO()
                stderr = io.StringIO()
                with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                    cmd._run_main(
                        _make_parsed_args(auto_promote='disable', config=path),
                        _make_parsed_globals(),
                    )
            self._assert_unchanged(path, mtime_ns, content)

    def test_auth_failure_does_not_mutate_amplify_jsonc(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path, mtime_ns, content = self._setup(tmpdir)
            cmd = _make_command()
            with (
                patch(
                    'awscli.customizations.amplifygen3.env.edit.AmplifyApiClient'
                ),
                patch(
                    'awscli.customizations.amplifygen3.env.edit.validate_aws_credentials',
                    side_effect=AuthError('No credentials.'),
                ),
                patch(
                    'awscli.customizations.amplifygen3.env.edit._resolve_app_or_exit',
                    return_value='my-app',
                ),
            ):
                stdout = io.StringIO()
                stderr = io.StringIO()
                with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                    cmd._run_main(
                        _make_parsed_args(auto_promote='disable', config=path),
                        _make_parsed_globals(),
                    )
            self._assert_unchanged(path, mtime_ns, content)


# ---------------------------------------------------------------------------
# --role-permissions-mode
# ---------------------------------------------------------------------------


class TestApplicationRolePermissionMode(unittest.TestCase):
    """The flag maps to the top-level UpdateEnvironment field."""

    _PINNED_ERROR = '--role-permissions-mode must be SCOPED or FULL.\n'

    def test_lowercase_normalized_and_forwarded(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                role_permissions_mode='full', env='staging'
            ),
        )
        self.assertEqual(rc, 0)
        _, kwargs = mock_api_cls.return_value.update_environment.call_args
        self.assertEqual(kwargs.get('role_permissions_mode'), 'FULL')

    def test_uppercase_forwarded(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(role_permissions_mode='SCOPED'),
        )
        self.assertEqual(rc, 0)
        _, kwargs = mock_api_cls.return_value.update_environment.call_args
        self.assertEqual(kwargs.get('role_permissions_mode'), 'SCOPED')

    def test_satisfies_at_least_one_setting_guard(self):
        """The flag alone is a valid edit -- no RC 2 zero-flag failure."""
        cmd = _make_command()
        rc, _, stderr, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(role_permissions_mode='full'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertEqual(
            mock_api_cls.return_value.update_environment.call_count, 1
        )

    def test_omitted_is_not_forwarded(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd, parsed_args=_make_parsed_args(auto_promote='enable')
        )
        self.assertEqual(rc, 0)
        _, kwargs = mock_api_cls.return_value.update_environment.call_args
        self.assertNotIn('role_permissions_mode', kwargs)

    def test_invalid_value_returns_rc_2_with_pinned_message(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(role_permissions_mode='scope'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(stderr, self._PINNED_ERROR)
        self.assertEqual(
            mock_api_cls.return_value.update_environment.call_count, 0
        )

    def test_invalid_value_skips_credential_check(self):
        cmd = _make_command()
        rc, _, _, _, mock_creds = _run(
            cmd,
            parsed_args=_make_parsed_args(role_permissions_mode='bogus'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(mock_creds.call_count, 0)

    def test_batches_with_other_settings_in_one_call(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                auto_promote='enable',
                role_permissions_mode='full',
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            mock_api_cls.return_value.update_environment.call_count, 1
        )
        _, kwargs = mock_api_cls.return_value.update_environment.call_args
        self.assertEqual(kwargs.get('auto_promote'), 'enable')
        self.assertEqual(kwargs.get('role_permissions_mode'), 'FULL')

    def test_summary_uses_hyphenated_flag_label(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(role_permissions_mode='full'),
        )
        self.assertEqual(rc, 0)
        self.assertIn('role-permissions-mode: FULL', stdout)
        self.assertNotIn('role_permissions_mode', stdout)


# ---------------------------------------------------------------------------
# Firewall (WAF) log sampling rates
# ---------------------------------------------------------------------------


class TestFirewallLogSamplingRates(unittest.TestCase):
    """--firewall-log-{cwl,s3}-sampling-rate mirror the access-log rates:
    validated to int in [0, 100] and forwarded to update_environment."""

    def _invoke(self, **overrides):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(**overrides),
        )
        api = mock_api_cls.return_value
        kwargs = (
            api.update_environment.call_args[1]
            if api.update_environment.call_args
            else {}
        )
        return rc, stdout, stderr, kwargs

    def test_cwl_rate_forwarded_as_int(self):
        rc, _, _, kwargs = self._invoke(
            firewall_log_cwl_sampling_rate='25',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('firewall_log_cwl_sampling_rate'), 25)

    def test_s3_rate_forwarded_as_int(self):
        rc, _, _, kwargs = self._invoke(
            firewall_log_s3_sampling_rate='50',
            firewall_log_s3_bucket=_BUCKET,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('firewall_log_s3_sampling_rate'), 50)
        self.assertEqual(
            kwargs.get('firewall_log_s3_bucket_arn'),
            _BUCKET_ARN,
        )

    def test_only_supplied_rate_is_forwarded(self):
        # The other destination must be omitted so the service's merge leaves it
        # untouched.
        _, _, _, kwargs = self._invoke(
            firewall_log_cwl_sampling_rate='10',
        )
        self.assertIn('firewall_log_cwl_sampling_rate', kwargs)
        self.assertNotIn('firewall_log_s3_sampling_rate', kwargs)

    def test_firewall_rates_do_not_leak_into_access_rates(self):
        _, _, _, kwargs = self._invoke(
            firewall_log_cwl_sampling_rate='10',
        )
        self.assertNotIn('access_log_cwl_sampling_rate', kwargs)
        self.assertNotIn('access_log_s3_sampling_rate', kwargs)

    def test_zero_is_accepted_and_forwarded(self):
        # 0 is a meaningful value (disable delivery), not "absent".
        rc, _, _, kwargs = self._invoke(
            firewall_log_cwl_sampling_rate='0',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('firewall_log_cwl_sampling_rate'), 0)

    def test_hundred_is_accepted(self):
        rc, _, _, kwargs = self._invoke(
            firewall_log_s3_sampling_rate='100',
            firewall_log_s3_bucket=_BUCKET,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('firewall_log_s3_sampling_rate'), 100)

    def test_both_rates_forwarded_together(self):
        rc, _, _, kwargs = self._invoke(
            firewall_log_cwl_sampling_rate='5',
            firewall_log_s3_sampling_rate='95',
            firewall_log_s3_bucket=_BUCKET,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('firewall_log_cwl_sampling_rate'), 5)
        self.assertEqual(kwargs.get('firewall_log_s3_sampling_rate'), 95)

    def test_rate_above_range_rejected_rc2(self):
        rc, _, stderr, kwargs = self._invoke(
            firewall_log_cwl_sampling_rate='101',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--firewall-log-cwl-sampling-rate', stderr)
        self.assertEqual(kwargs, {})

    def test_negative_rate_rejected_rc2(self):
        rc, _, stderr, _ = self._invoke(
            firewall_log_s3_sampling_rate='-1',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--firewall-log-s3-sampling-rate', stderr)

    def test_non_integer_rate_rejected_rc2(self):
        rc, _, stderr, _ = self._invoke(
            firewall_log_cwl_sampling_rate='abc',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--firewall-log-cwl-sampling-rate', stderr)

    def test_satisfies_zero_flag_requirement(self):
        # A firewall rate alone passes the at-least-one-flag check.
        rc, _, stderr, _ = self._invoke(
            firewall_log_cwl_sampling_rate='25',
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('requires at least one', stderr)

    def test_rate_appears_in_summary(self):
        _, stdout, _, _ = self._invoke(
            firewall_log_cwl_sampling_rate='25',
        )
        # Now that the setting is in _SETTING_DISPLAY_KEYS, the summary uses
        # the hyphenated label rather than the raw underscore fallback.
        self.assertIn('firewall-log-cwl-sampling-rate: 25', stdout)

    def test_arg_table_exposes_both_flags(self):
        arg_table = _make_command()._build_arg_table()
        self.assertIn('firewall-log-cwl-sampling-rate', arg_table)
        self.assertIn('firewall-log-s3-sampling-rate', arg_table)


# ---------------------------------------------------------------------------
# Firewall (WAF) log scope
# ---------------------------------------------------------------------------


class TestDatabaseLogRateFlags(unittest.TestCase):
    """env edit carries the same database log flags as logs-config edit:
    a CloudWatch and an S3 rate, where 0 turns that delivery off, as for
    the access and firewall logs. There is no status flag.
    """

    def _invoke(self, **overrides):
        run_kwargs = {
            key: overrides.pop(key)
            for key in ('get_environment_return',)
            if key in overrides
        }
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(**overrides),
            **run_kwargs,
        )
        api = mock_api_cls.return_value
        kwargs = (
            api.update_environment.call_args[1]
            if api.update_environment.call_args
            else {}
        )
        return rc, stdout, stderr, kwargs

    def test_cwl_rate_forwarded(self):
        rc, _, _, kwargs = self._invoke(database_log_cwl_sampling_rate='25')
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('database_log_cwl_sampling_rate'), 25)
        self.assertNotIn('database_log_cwl_status', kwargs)

    def test_rate_zero_forwarded_to_turn_delivery_off(self):
        rc, _, _, kwargs = self._invoke(
            database_log_cwl_sampling_rate='0',
            database_log_s3_sampling_rate='0',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('database_log_cwl_sampling_rate'), 0)
        self.assertEqual(kwargs.get('database_log_s3_sampling_rate'), 0)
        # S3 delivery turned off sends no bucket.
        self.assertNotIn('database_log_s3_bucket_arn', kwargs)

    def test_with_another_setting(self):
        rc, _, _, kwargs = self._invoke(
            database_log_cwl_sampling_rate='0',
            skew_protection='disable',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('database_log_cwl_sampling_rate'), 0)
        self.assertEqual(kwargs.get('skew_protection'), 'disable')

    def test_no_access_log_rate_is_added(self):
        _, _, _, kwargs = self._invoke(database_log_cwl_sampling_rate='10')
        self.assertNotIn('access_log_cwl_sampling_rate', kwargs)

    def test_s3_rate_forwarded_with_bucket(self):
        rc, _, _, kwargs = self._invoke(
            database_log_s3_sampling_rate='40',
            database_log_s3_bucket=_BUCKET,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('database_log_s3_sampling_rate'), 40)
        self.assertEqual(
            kwargs.get('database_log_s3_bucket_arn'),
            _BUCKET_ARN,
        )

    def test_s3_rate_turns_disabled_delivery_back_on(self):
        # The stored status does not matter: a rate above 0 turns the
        # delivery on, to the bucket the environment kept.
        rc, _, _, kwargs = self._invoke(
            database_log_s3_sampling_rate='10',
            get_environment_return={
                'EnvironmentName': 'preview',
                'Backend': {
                    'DatabaseLogConfig': {
                        'S3Config': {
                            'Status': 'DISABLED',
                            'BucketArn': _STORED_ARN,
                        }
                    }
                },
            },
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('database_log_s3_sampling_rate'), 10)
        self.assertEqual(
            kwargs.get('database_log_s3_bucket_arn'),
            _STORED_ARN,
        )

    def test_summary_lists_new_settings(self):
        _, stdout, _, _ = self._invoke(
            database_log_s3_sampling_rate='40',
            database_log_s3_bucket=_BUCKET,
        )
        self.assertIn('database-log-s3-sampling-rate', stdout)
        self.assertIn('database-log-s3-bucket', stdout)
        self.assertIn(_BUCKET_ARN, stdout)
        self.assertNotIn('-status', stdout)

    def test_readers_share_one_get_environment(self):
        # Firewall-scope carry-forward and the backend-config
        # read-modify-write both read the environment; they must share a
        # single GetEnvironment.
        env = {
            'EnvironmentName': 'preview',
            'WafLogConfigs': [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 10,
                    }
                },
            ],
            'Backend': {
                'DatabaseLogConfig': {
                    'CloudWatchLogsConfig': {'Status': 'ENABLED'},
                },
                'Database': {'BackupRetentionDays': 7},
            },
        }
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(
                firewall_log_scope='blocked-only',
                database_log_cwl_sampling_rate='50',
                backup_retention_days='14',
            ),
            get_environment_return=env,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            mock_api_cls.return_value.get_environment.call_count,
            1,
        )

    def test_rate_above_100_rejected(self):
        rc, _, _, _ = self._invoke(database_log_cwl_sampling_rate='101')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_picker_reads_backend_nested_database_config(self):
        # GetEnvironment returns the config under Backend.DatabaseLogConfig,
        # so the picker must read it there (not top-level) or it would show
        # every database row as "(not set)". A disabled destination shows
        # 0, the rate that turns it off, since the service stores none.
        env = {
            'Backend': {
                'DatabaseLogConfig': {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 50,
                    },
                    'S3Config': {'Status': 'DISABLED'},
                }
            },
        }
        rows = _make_command()._generate_select_rows(env)
        by_flag = {flag: row for row, flag in rows.items()}
        self.assertTrue(
            by_flag['database_log_cwl_sampling_rate'].endswith(' 50'),
        )
        self.assertTrue(
            by_flag['database_log_s3_sampling_rate'].endswith(' 0'),
        )
        self.assertNotIn('database_log_cwl_status', by_flag)
        self.assertNotIn('database_log_s3_status', by_flag)

    def test_picker_shows_unset_rate_as_not_set(self):
        # Enabled with no stored rate (the service's database-log
        # default) and never configured both read as "(not set)".
        for env in (
            {
                'Backend': {
                    'DatabaseLogConfig': {
                        'CloudWatchLogsConfig': {'Status': 'ENABLED'},
                    }
                }
            },
            {},
        ):
            with self.subTest(env=env):
                rows = _make_command()._generate_select_rows(env)
                by_flag = {flag: row for row, flag in rows.items()}
                self.assertIn(
                    '(not set)',
                    by_flag['database_log_cwl_sampling_rate'],
                )

    def test_arg_table_has_rate_flags_and_no_status_flags(self):
        arg_table = _make_command()._build_arg_table()
        for name in (
            'database-log-cwl-sampling-rate',
            'database-log-s3-sampling-rate',
        ):
            self.assertIn(name, arg_table)
            self.assertIn(
                '0 turns these logs off',
                arg_table[name].documentation,
            )
        for name in (
            'database-log-cwl-status',
            'database-log-s3-status',
            'backend-access-log-cwl-status',
        ):
            self.assertNotIn(name, arg_table)
        # The bucket flag takes a name or an ARN, so it is not
        # spelled -arn.
        self.assertIn('database-log-s3-bucket', arg_table)
        self.assertNotIn('database-log-s3-bucket-arn', arg_table)


class TestFirewallLogScope(unittest.TestCase):
    """--firewall-log-scope sets WafLogConfigs[0].{CloudWatchLogsConfig,
    S3Config}.Scope for whichever destination(s) also carry a rate in
    the same command -- either supplied here, or (when neither rate flag
    is given) the environment's existing rate, carried forward so Scope
    has a Status/SamplingRate to attach to on the wire.
    """

    def _invoke(self, **overrides):
        run_kwargs = {
            key: overrides.pop(key)
            for key in ('get_environment_return',)
            if key in overrides
        }
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(**overrides),
            **run_kwargs,
        )
        api = mock_api_cls.return_value
        kwargs = (
            api.update_environment.call_args[1]
            if api.update_environment.call_args
            else {}
        )
        return rc, stdout, stderr, kwargs, api

    def test_arg_table_exposes_flag(self):
        arg_table = _make_command()._build_arg_table()
        self.assertIn('firewall-log-scope', arg_table)

    def test_satisfies_zero_flag_requirement(self):
        rc, _, stderr, _, _ = self._invoke(
            firewall_log_scope='blocked-only',
            firewall_log_cwl_sampling_rate='10',
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('requires at least one', stderr)

    def test_translated_to_wire_enum_blocked_only(self):
        rc, _, _, kwargs, _ = self._invoke(
            firewall_log_scope='blocked-only',
            firewall_log_cwl_sampling_rate='40',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('firewall_log_scope'), 'BLOCKED_ONLY')
        self.assertEqual(kwargs.get('firewall_log_cwl_sampling_rate'), 40)

    def test_translated_to_wire_enum_all_requests(self):
        rc, _, _, kwargs, _ = self._invoke(
            firewall_log_scope='all-requests',
            firewall_log_s3_sampling_rate='60',
            firewall_log_s3_bucket=_BUCKET,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('firewall_log_scope'), 'ALL_REQUESTS')
        self.assertEqual(kwargs.get('firewall_log_s3_sampling_rate'), 60)

    def test_summary_shows_friendly_word_not_wire_enum(self):
        _, stdout, _, _, _ = self._invoke(
            firewall_log_scope='blocked-only',
            firewall_log_cwl_sampling_rate='40',
        )
        self.assertIn('firewall-log-scope:', stdout)
        self.assertIn('blocked-only', stdout)
        self.assertNotIn('BLOCKED_ONLY', stdout)

    def test_scope_alone_carries_forward_existing_cwl_rate(self):
        # No firewall rate flag supplied: the environment's existing WAF
        # CloudWatch rate is read and sent alongside the new Scope so
        # Status/SamplingRate are not silently dropped.
        rc, _, _, kwargs, api = self._invoke(
            firewall_log_scope='blocked-only',
            get_environment_return={
                'WafLogConfigs': [
                    {
                        'CloudWatchLogsConfig': {
                            'Status': 'ENABLED',
                            'SamplingRate': 30,
                        }
                    },
                ],
            },
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('firewall_log_scope'), 'BLOCKED_ONLY')
        self.assertEqual(kwargs.get('firewall_log_cwl_sampling_rate'), 30)
        api.get_environment.assert_called_once()

    def test_scope_alone_carries_forward_existing_s3_rate(self):
        rc, _, _, kwargs, _ = self._invoke(
            firewall_log_scope='all-requests',
            get_environment_return={
                'WafLogConfigs': [
                    {
                        'S3Config': {
                            'Status': 'ENABLED',
                            'SamplingRate': 45,
                            'BucketArn': _STORED_ARN,
                        }
                    },
                ],
            },
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('firewall_log_scope'), 'ALL_REQUESTS')
        self.assertEqual(kwargs.get('firewall_log_s3_sampling_rate'), 45)
        self.assertEqual(
            kwargs.get('firewall_log_s3_bucket_arn'),
            _STORED_ARN,
        )

    def test_scope_alone_carries_forward_both_existing_rates(self):
        rc, _, _, kwargs, _ = self._invoke(
            firewall_log_scope='blocked-only',
            get_environment_return={
                'WafLogConfigs': [
                    {
                        'CloudWatchLogsConfig': {
                            'Status': 'ENABLED',
                            'SamplingRate': 30,
                        },
                        'S3Config': {
                            'Status': 'ENABLED',
                            'SamplingRate': 45,
                            'BucketArn': _STORED_ARN,
                        },
                    }
                ],
            },
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('firewall_log_cwl_sampling_rate'), 30)
        self.assertEqual(kwargs.get('firewall_log_s3_sampling_rate'), 45)

    def test_scope_alone_carried_forward_rate_excluded_from_summary(self):
        # The carried-forward rate is sent on the wire (checked above)
        # but must not be reported in the summary as something the user
        # changed -- only the scope is.
        _, stdout, _, _, _ = self._invoke(
            firewall_log_scope='blocked-only',
            get_environment_return={
                'WafLogConfigs': [
                    {
                        'CloudWatchLogsConfig': {
                            'Status': 'ENABLED',
                            'SamplingRate': 30,
                        }
                    },
                ],
            },
        )
        self.assertIn('firewall-log-scope', stdout)
        self.assertNotIn('firewall-log-cwl-sampling-rate', stdout)
        self.assertNotIn('30', stdout)

    def test_scope_alone_with_no_existing_waf_config_raises(self):
        # Nothing for Scope to attach to: environment has no WAF log
        # config on either destination.
        rc, _, stderr, kwargs, _ = self._invoke(
            firewall_log_scope='blocked-only',
            get_environment_return={},
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            'no firewall log destination to apply to',
            stderr,
        )
        self.assertEqual(kwargs, {})

    def test_scope_with_both_rates_supplied_does_not_read_environment(self):
        rc, _, _, kwargs, api = self._invoke(
            firewall_log_scope='all-requests',
            firewall_log_cwl_sampling_rate='10',
            firewall_log_s3_sampling_rate='20',
            firewall_log_s3_bucket=_BUCKET,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('firewall_log_cwl_sampling_rate'), 10)
        self.assertEqual(kwargs.get('firewall_log_s3_sampling_rate'), 20)
        api.get_environment.assert_not_called()

    def test_scope_batches_with_other_settings_single_call(self):
        rc, _, _, kwargs, api = self._invoke(
            role_arn='arn:aws:iam::123456789012:role/MyRole',
            firewall_log_scope='blocked-only',
            firewall_log_cwl_sampling_rate='40',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(api.update_environment.call_count, 1)
        self.assertEqual(
            kwargs.get('role_arn'),
            'arn:aws:iam::123456789012:role/MyRole',
        )
        self.assertEqual(kwargs.get('firewall_log_scope'), 'BLOCKED_ONLY')

    def test_rate_alone_keeps_stored_blocked_only_scope(self):
        # A WAF destination sent without Scope is reset to ALL_REQUESTS by
        # the service, so a rate-only edit must send the stored scope back.
        rc, _, _, kwargs, _ = self._invoke(
            firewall_log_cwl_sampling_rate='35',
            get_environment_return={
                'WafLogConfigs': [
                    {
                        'CloudWatchLogsConfig': {
                            'Status': 'ENABLED',
                            'SamplingRate': 10,
                            'Scope': 'BLOCKED_ONLY',
                        }
                    }
                ],
            },
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('firewall_log_cwl_sampling_rate'), 35)
        self.assertEqual(kwargs.get('firewall_log_scope'), 'BLOCKED_ONLY')

    def test_rate_alone_keeps_stored_scope_from_s3_destination(self):
        rc, _, _, kwargs, _ = self._invoke(
            firewall_log_s3_sampling_rate='20',
            get_environment_return={
                'WafLogConfigs': [
                    {
                        'S3Config': {
                            'Status': 'ENABLED',
                            'SamplingRate': 50,
                            'Scope': 'BLOCKED_ONLY',
                            'BucketArn': _STORED_ARN,
                        }
                    }
                ],
            },
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('firewall_log_scope'), 'BLOCKED_ONLY')

    def test_rate_alone_with_no_stored_scope_sends_none(self):
        rc, _, _, kwargs, _ = self._invoke(
            firewall_log_cwl_sampling_rate='35',
            get_environment_return={
                'WafLogConfigs': [
                    {
                        'CloudWatchLogsConfig': {
                            'Status': 'ENABLED',
                            'SamplingRate': 10,
                        }
                    }
                ],
            },
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('firewall_log_scope', kwargs)

    def test_rate_alone_kept_scope_excluded_from_summary(self):
        # The scope is sent on the wire but the user did not change it.
        _, stdout, _, _, _ = self._invoke(
            firewall_log_cwl_sampling_rate='35',
            get_environment_return={
                'WafLogConfigs': [
                    {
                        'CloudWatchLogsConfig': {
                            'Status': 'ENABLED',
                            'SamplingRate': 10,
                            'Scope': 'BLOCKED_ONLY',
                        }
                    }
                ],
            },
        )
        self.assertIn('firewall-log-cwl-sampling-rate: 35', stdout)
        self.assertNotIn('firewall-log-scope', stdout)


# ---------------------------------------------------------------------------
# Git branch tracking
# ---------------------------------------------------------------------------


class TestGitSourceRequestBody(unittest.TestCase):
    """The HTTP body ``env edit`` sends for the git settings: the real command
    and the real request building, with only the network replaced."""

    STORED = {
        'EnvironmentName': 'agent-b',
        'AppName': 'my-app',
        'Type': 'CUSTOM',
        'SourceConfig': {
            'GitSource': {
                'BranchMatchPatterns': ['agent-b/*'],
                'DeploymentTriggerEvents': ['PUSH', 'PULL_REQUEST'],
            }
        },
    }
    # The GetApp response; None is _git_app().
    APP = None

    def _sent(self, **flags):
        """The ``PATCH`` body (a dict) the command sends, and its exit code."""
        import json

        from awscli.botocore.awsrequest import AWSResponse
        from awscli.botocore.session import Session as BotocoreSession

        class Raw:
            def __init__(self, body):
                self.body = body

            def stream(self, *args, **kwargs):
                yield self.body

        sent = []

        def serve(request, **_):
            is_environment = request.url.split('?')[0].endswith(
                '/environments/agent-b'
            )
            if request.method == 'PATCH':
                sent.append(json.loads(request.body))
                data = {}
            else:
                data = (
                    self.STORED if is_environment else (self.APP or _git_app())
                )
            return AWSResponse(
                request.url,
                200,
                {'content-type': 'application/json'},
                Raw(json.dumps(data, default=str).encode()),
            )

        session = BotocoreSession()
        session.set_credentials('AKIATEST', 'secret')
        api = AmplifyApiClient(session, region_name='us-east-2')
        api._client.meta.events.register('before-send.*.*', serve)
        with (
            patch.object(edit_module, 'AmplifyApiClient', return_value=api),
            patch.object(edit_module, 'validate_aws_credentials'),
            patch.object(
                edit_module, '_resolve_app_or_exit', return_value='my-app'
            ),
            patch('sys.stdout', io.StringIO()),
        ):
            rc = _make_command()._run_main(
                _make_parsed_args(env='agent-b', **flags),
                _make_parsed_globals(),
            )
        return rc, sent

    def test_git_branch_alone_sends_only_the_branches(self):
        rc, sent = self._sent(git_branch=['shared/tN'])
        self.assertEqual(rc, 0)
        self.assertEqual(
            sent,
            [
                {
                    'SourceConfig': {
                        'GitSource': {'BranchMatchPatterns': ['shared/tN']}
                    }
                },
            ],
        )

    def test_a_trigger_alone_sends_the_stored_branches_and_the_whole_set(self):
        # BranchMatchPatterns is required, and the set is sent whole.
        rc, sent = self._sent(deploy_on_pull_request='disable')
        self.assertEqual(rc, 0)
        self.assertEqual(
            sent,
            [
                {
                    'SourceConfig': {
                        'GitSource': {
                            'BranchMatchPatterns': ['agent-b/*'],
                            'DeploymentTriggerEvents': ['PUSH'],
                        }
                    }
                }
            ],
        )

    def test_full_mode_sends_the_stored_role_on_the_wire(self):
        # The service rejects FULL without EnvironmentRoleArn in the same
        # request, so a mode-only edit carries the stored one.
        role = 'arn:aws:iam::123456789012:role/StoredRole'
        self.STORED = dict(self.STORED, EnvironmentRoleArn=role)
        rc, sent = self._sent(role_permissions_mode='full')
        self.assertEqual(rc, 0)
        self.assertEqual(
            sent,
            [
                {
                    'EnvironmentRoleArn': role,
                    'EnvironmentRolePermissionMode': 'FULL',
                }
            ],
        )

    def test_scoped_mode_sends_no_role_on_the_wire(self):
        self.STORED = dict(
            self.STORED,
            EnvironmentRoleArn='arn:aws:iam::123456789012:role/StoredRole',
        )
        rc, sent = self._sent(role_permissions_mode='scoped')
        self.assertEqual(rc, 0)
        self.assertEqual(sent, [{'EnvironmentRolePermissionMode': 'SCOPED'}])

    def test_a_branch_and_a_trigger_send_both(self):
        rc, sent = self._sent(
            git_branch=['shared/tN'], deploy_on_push='disable'
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            sent,
            [
                {
                    'SourceConfig': {
                        'GitSource': {
                            'BranchMatchPatterns': ['shared/tN'],
                            'DeploymentTriggerEvents': ['PULL_REQUEST'],
                        }
                    }
                }
            ],
        )

    def test_clearing_the_branches_sends_no_source(self):
        rc, sent = self._sent(git_branch=[])
        self.assertEqual(rc, 0)
        self.assertEqual(sent, [{'SourceConfig': {'NoSource': {}}}])

    def test_backend_app_leaves_a_stored_fork_trigger_out_of_the_set(self):
        # UpdateEnvironment refuses FORK_PULL_REQUEST for an app with a
        # backend, so the stored one is not sent back.
        self.APP = _backend_git_app()
        self.STORED = dict(
            self.STORED,
            SourceConfig={
                'GitSource': {
                    'BranchMatchPatterns': ['agent-b/*'],
                    'DeploymentTriggerEvents': [
                        'PUSH',
                        'PULL_REQUEST',
                        'FORK_PULL_REQUEST',
                    ],
                }
            },
        )
        rc, sent = self._sent(deploy_on_push='disable')
        self.assertEqual(rc, 0)
        self.assertEqual(
            sent,
            [
                {
                    'SourceConfig': {
                        'GitSource': {
                            'BranchMatchPatterns': ['agent-b/*'],
                            'DeploymentTriggerEvents': ['PULL_REQUEST'],
                        }
                    }
                }
            ],
        )


class TestGitBranchTracking(unittest.TestCase):
    """--git-branch sets the branch-match patterns an environment tracks.

    Repeating the flag replaces the stored set wholesale; the empty string
    clears it. The flag requires the app to be connected to a Git
    repository.
    """

    def _invoke(self, **overrides):
        run_kwargs = {
            key: overrides.pop(key)
            for key in (
                'get_app_return',
                'get_environment_return',
                'get_environment_side_effect',
            )
            if key in overrides
        }
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(**overrides),
            **run_kwargs,
        )
        api = mock_api_cls.return_value
        kwargs = (
            api.update_environment.call_args[1]
            if api.update_environment.call_args
            else {}
        )
        return rc, stdout, stderr, kwargs, api

    # -- single and multiple patterns ------------------------------------

    def test_single_branch_forwarded_as_list(self):
        rc, _, _, kwargs, _ = self._invoke(
            git_branch=['nextjs16'],
            env='n16',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('git_branch'), ['nextjs16'])

    def test_multiple_patterns_forwarded_in_order(self):
        rc, _, _, kwargs, _ = self._invoke(
            git_branch=['release/*', 'hotfix'],
            env='staging',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('git_branch'), ['release/*', 'hotfix'])

    def test_patterns_are_stripped(self):
        _, _, _, kwargs, _ = self._invoke(git_branch=['  main  '])
        self.assertEqual(kwargs.get('git_branch'), ['main'])

    def test_repeated_pattern_deduplicated(self):
        # The supplied set replaces the stored set, so a repeat is
        # redundant rather than an error.
        _, _, _, kwargs, _ = self._invoke(
            git_branch=['main', 'main', 'dev'],
        )
        self.assertEqual(kwargs.get('git_branch'), ['main', 'dev'])

    def test_bare_string_accepted(self):
        # Defensive: a single occurrence that bypassed argparse's append.
        _, _, _, kwargs, _ = self._invoke(git_branch='main')
        self.assertEqual(kwargs.get('git_branch'), ['main'])

    def test_fifty_patterns_accepted(self):
        patterns = [f'branch-{i}' for i in range(50)]
        rc, _, _, kwargs, _ = self._invoke(git_branch=patterns)
        self.assertEqual(rc, 0)
        self.assertEqual(len(kwargs.get('git_branch')), 50)

    def test_fifty_one_patterns_rejected_rc2(self):
        patterns = [f'branch-{i}' for i in range(51)]
        rc, _, stderr, kwargs, _ = self._invoke(git_branch=patterns)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('at most 50', stderr)
        self.assertEqual(kwargs, {})

    def test_overlong_pattern_rejected_rc2(self):
        rc, _, stderr, kwargs, _ = self._invoke(git_branch=['x' * 257])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('256 characters', stderr)
        self.assertEqual(kwargs, {})

    def test_max_length_pattern_accepted(self):
        rc, _, _, kwargs, _ = self._invoke(git_branch=['x' * 256])
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('git_branch'), ['x' * 256])

    # -- clearing --------------------------------------------------------

    def test_empty_string_clears_patterns(self):
        rc, _, _, kwargs, _ = self._invoke(git_branch=[''], env='n16')
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('git_branch'), [])

    def test_whitespace_only_clears_patterns(self):
        rc, _, _, kwargs, _ = self._invoke(git_branch=['   '])
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('git_branch'), [])

    def test_clear_reads_no_environment(self):
        # Clearing needs nothing from the stored state.
        _, _, _, _, api = self._invoke(git_branch=[''])
        self.assertEqual(api.get_environment.call_count, 0)

    def test_clear_summary_says_cleared(self):
        _, stdout, _, _, _ = self._invoke(git_branch=[''])
        self.assertIn('git-branch', stdout)
        self.assertIn('(cleared)', stdout)

    def test_mixing_empty_and_pattern_rejected_rc2(self):
        rc, _, stderr, kwargs, _ = self._invoke(
            git_branch=['main', ''],
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('cannot be combined with a branch pattern', stderr)
        self.assertEqual(kwargs, {})

    def test_mixing_pattern_and_empty_rejected_regardless_of_order(self):
        rc, _, stderr, _, _ = self._invoke(git_branch=['', 'main'])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--git-branch ""', stderr)

    def test_clear_with_deploy_trigger_rejected_rc2(self):
        # SourceConfig is a union: NoSource cannot carry triggers.
        rc, _, stderr, kwargs, _ = self._invoke(
            git_branch=[''],
            deploy_on_push='enable',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('cannot be combined with', stderr)
        self.assertEqual(kwargs, {})

    # -- git-based-deploys precondition ---------------------------------

    def test_non_git_app_rejected_rc1(self):
        rc, _, stderr, kwargs, _ = self._invoke(
            git_branch=['main'],
            get_app_return=_zip_app(),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertIn('not connected to a Git repository', stderr)
        self.assertEqual(kwargs, {})

    def test_non_git_app_does_not_partially_apply_other_edits(self):
        # The precondition runs before UpdateEnvironment, so the --role-arn
        # in the same invocation is not applied either.
        rc, stdout, _, kwargs, api = self._invoke(
            git_branch=['main'],
            role_arn='arn:aws:iam::123456789012:role/MyRole',
            get_app_return=_zip_app(),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertEqual(api.update_environment.call_count, 0)
        self.assertEqual(kwargs, {})
        self.assertEqual(stdout, '')

    def test_non_git_app_message_names_the_flags(self):
        _, _, stderr, _, _ = self._invoke(
            deploy_on_push='enable',
            get_app_return=_zip_app(),
        )
        self.assertIn('--deploy-on-push', stderr)

    def test_missing_app_rejected_rc1(self):
        rc, _, stderr, kwargs, _ = self._invoke(
            git_branch=['main'],
            get_app_return=None,
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('does not exist', stderr)
        self.assertEqual(kwargs, {})

    def test_non_git_flags_do_not_read_the_app(self):
        # The precondition is only paid when a git flag is supplied.
        _, _, _, _, api = self._invoke(auto_promote='disable')
        self.assertEqual(api.get_app.call_count, 0)

    # -- deploy triggers -------------------------------------------------

    def test_deploy_on_push_carries_existing_patterns(self):
        # BranchMatchPatterns is required, so the stored set is resent.
        rc, _, _, kwargs, _ = self._invoke(
            deploy_on_push='disable',
            env='staging',
            get_environment_return=_git_environment(['release/*']),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('deploy_on_push'), 'disable')
        self.assertEqual(kwargs.get('git_branch'), ['release/*'])

    def test_both_triggers_forwarded_together(self):
        rc, _, _, kwargs, _ = self._invoke(
            deploy_on_push='disable',
            deploy_on_pull_request='enable',
            env='staging',
            get_environment_return=_git_environment(['main']),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('deploy_on_push'), 'disable')
        self.assertEqual(kwargs.get('deploy_on_pull_request'), 'enable')

    def test_untouched_trigger_carried_forward(self):
        # The whole GitSource union member is replaced, so a trigger the
        # user did not name must not be silently reset.
        _, _, _, kwargs, _ = self._invoke(
            deploy_on_push='disable',
            get_environment_return=_git_environment(
                ['main'],
                EnableDeployOnPullRequest=True,
            ),
        )
        self.assertEqual(kwargs.get('deploy_on_pull_request'), True)

    def test_git_branch_alone_sends_no_trigger(self):
        # A branch edit names no trigger, so none is sent: the stored set is
        # not rewritten from this read (a concurrent trigger edit that landed
        # since would be undone). The environment has triggers on.
        rc, _, _, kwargs, _ = self._invoke(
            git_branch=['main'],
            get_environment_return=_git_environment(
                ['dev'],
                EnableDeployOnPush=True,
                EnableDeployOnPullRequest=True,
                EnableDeployOnForkPullRequest=True,
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('git_branch'), ['main'])
        for flag in (
            'deploy_on_push',
            'deploy_on_pull_request',
            'deploy_on_fork_pull_request',
        ):
            self.assertNotIn(flag, kwargs)

    def test_git_branch_alone_on_an_environment_with_no_triggers_sends_none(
        self,
    ):
        _, _, _, kwargs, _ = self._invoke(
            git_branch=['main'],
            get_environment_return=_git_environment(['dev']),
        )
        self.assertNotIn('deploy_on_push', kwargs)

    def test_git_branch_with_a_trigger_sends_the_whole_set(self):
        # The set is sent whole, so the triggers the user did not name are
        # filled in from the stored set.
        _, _, _, kwargs, _ = self._invoke(
            git_branch=['main'],
            deploy_on_push='disable',
            get_environment_return=_git_environment(
                ['dev'],
                EnableDeployOnPush=True,
                EnableDeployOnForkPullRequest=True,
            ),
        )
        self.assertEqual(kwargs.get('deploy_on_push'), 'disable')
        self.assertEqual(kwargs.get('deploy_on_pull_request'), False)
        self.assertEqual(kwargs.get('deploy_on_fork_pull_request'), True)

    def test_the_summary_names_only_what_was_asked_for(self):
        _, stdout, _, _, _ = self._invoke(
            git_branch=['main'],
            get_environment_return=_git_environment(
                ['dev'], EnableDeployOnPush=True
            ),
        )
        self.assertEqual(
            stdout.splitlines(),
            [
                "✓ Updated environment 'preview' in app 'my-app'",
                '  • git-branch: main',
            ],
        )

    def test_fork_trigger_forwarded(self):
        rc, stdout, _, kwargs, _ = self._invoke(
            deploy_on_fork_pull_request='enable',
            env='staging',
            get_environment_return=_git_environment(['main']),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('deploy_on_fork_pull_request'), 'enable')
        self.assertEqual(kwargs.get('git_branch'), ['main'])
        self.assertIn('deploy-on-fork-pull-request', stdout)

    def _fork_note(self, **overrides):
        """stdout lines of the ``Note:`` kind from an edit."""
        rc, stdout, _, _, _ = self._invoke(**overrides)
        self.assertEqual(rc, 0)
        return [line for line in stdout.splitlines() if 'Note:' in line]

    def test_fork_trigger_alone_says_the_pull_request_trigger_is_off(self):
        notes = self._fork_note(
            deploy_on_fork_pull_request='enable',
            get_environment_return=_git_environment(['main']),
        )
        self.assertEqual(
            notes,
            [
                "  Note: --deploy-on-pull-request is not enabled on "
                "environment 'preview', and fork pull requests build only "
                "while it is. Enable it with 'aws amplifygen3 env edit "
                "--app my-app --env preview --deploy-on-pull-request "
                "enable'."
            ],
        )

    def test_no_note_when_the_stored_pull_request_trigger_is_on(self):
        self.assertEqual(
            self._fork_note(
                deploy_on_fork_pull_request='enable',
                get_environment_return=_git_environment(
                    ['main'], EnableDeployOnPullRequest=True
                ),
            ),
            [],
        )

    def test_no_note_when_both_triggers_are_enabled_together(self):
        self.assertEqual(
            self._fork_note(
                deploy_on_fork_pull_request='enable',
                deploy_on_pull_request='enable',
                get_environment_return=_git_environment(['main']),
            ),
            [],
        )

    def test_note_when_the_same_command_turns_the_pull_request_trigger_off(self):
        notes = self._fork_note(
            deploy_on_fork_pull_request='enable',
            deploy_on_pull_request='disable',
            get_environment_return=_git_environment(
                ['main'], EnableDeployOnPullRequest=True
            ),
        )
        self.assertEqual(len(notes), 1)
        self.assertIn('--deploy-on-pull-request is not enabled', notes[0])

    def test_no_note_for_a_fork_trigger_the_edit_only_carried_forward(self):
        # Stored: fork on, same-repo PR off. Enabling push must not print a
        # note about a trigger this edit never touched.
        stored = _git_environment(['main'], EnableDeployOnForkPullRequest=True)
        for overrides in (
            {'deploy_on_push': 'enable'},
            {'deploy_on_push': 'disable'},
            {'git_branch': ['main', 'dev']},
            {'deploy_on_pull_request': 'disable'},
        ):
            with self.subTest(overrides):
                self.assertEqual(
                    self._fork_note(get_environment_return=stored, **overrides),
                    [],
                )

    def test_note_when_the_user_names_a_fork_trigger_that_is_already_on(self):
        # Naming it is asking for it, so the note still applies.
        notes = self._fork_note(
            deploy_on_fork_pull_request='enable',
            get_environment_return=_git_environment(
                ['main'], EnableDeployOnForkPullRequest=True
            ),
        )
        self.assertEqual(len(notes), 1)

    def test_no_note_unless_the_edit_enables_the_fork_trigger(self):
        for overrides in (
            {'deploy_on_fork_pull_request': 'disable'},
            {'deploy_on_pull_request': 'enable'},
            {'deploy_on_push': 'enable'},
            {'git_branch': ['main']},
        ):
            with self.subTest(overrides):
                self.assertEqual(
                    self._fork_note(
                        get_environment_return=_git_environment(['main']),
                        **overrides,
                    ),
                    [],
                )

    def test_fork_trigger_does_not_set_the_same_repo_trigger(self):
        # The two are separate wire members: enabling fork PRs must not
        # turn same-repo PR previews on as a side effect.
        _, _, _, kwargs, _ = self._invoke(
            deploy_on_fork_pull_request='enable',
            get_environment_return=_git_environment(['main']),
        )
        self.assertNotIn('deploy_on_pull_request', kwargs)

    def test_supplied_trigger_wins_over_stored_value(self):
        _, _, _, kwargs, _ = self._invoke(
            deploy_on_push='enable',
            get_environment_return=_git_environment(
                ['main'],
                EnableDeployOnPush=False,
            ),
        )
        self.assertEqual(kwargs.get('deploy_on_push'), 'enable')

    def test_git_branch_replaces_stored_patterns(self):
        _, _, _, kwargs, _ = self._invoke(
            git_branch=['hotfix'],
            get_environment_return=_git_environment(['main', 'dev']),
        )
        self.assertEqual(kwargs.get('git_branch'), ['hotfix'])

    def test_trigger_without_tracked_branch_is_refused(self):
        # A deploy trigger with no branch to act on is refused rather
        # than absorbed, so a caller branching on the exit code can tell
        # "trigger enabled" from "trigger ignored".
        rc, stdout, stderr, kwargs, api = self._invoke(
            deploy_on_push='enable',
            env='n16',
            get_environment_return=_git_environment(),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertEqual(api.update_environment.call_count, 0)
        self.assertEqual(kwargs, {})
        # The explanation goes to stderr with the failure; stdout must
        # not carry it, or a success-parsing caller still sees a message
        # where it expects a summary.
        self.assertIn('does not track any branch', stderr)
        self.assertIn('--git-branch', stderr)
        self.assertNotIn('does not track any branch', stdout)

    def test_trigger_refusal_does_not_partially_apply_other_edits(self):
        # An unappliable trigger batched with a valid setting writes
        # nothing: applying only the valid one and exiting 0 would
        # report a partial edit as success.
        rc, stdout, stderr, kwargs, api = self._invoke(
            deploy_on_push='enable',
            auto_promote='disable',
            get_environment_return=_git_environment(),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertEqual(api.update_environment.call_count, 0)
        self.assertEqual(kwargs, {})
        self.assertIn('does not track any branch', stderr)
        self.assertNotIn('does not track any branch', stdout)

    def test_trigger_refusal_names_the_corrective_invocation(self):
        _, _, stderr, _, _ = self._invoke(
            deploy_on_push='enable',
            env='n16',
            get_environment_return=_git_environment(),
        )
        # The hint has to run as printed: the app and environment the
        # command acted on (so it cannot land on another app resolved
        # from the current directory), the flag that fixes the request,
        # and a value for the trigger. '--deploy-on-push' alone is a
        # usage error (exit 252).
        self.assertIn(
            "'aws amplifygen3 env edit --app my-app --env n16 "
            "--git-branch main --deploy-on-push enable'",
            stderr,
        )

    def test_trigger_refusal_hint_names_only_the_enabled_triggers(self):
        # A disable already holds, so the hint repeats only the
        # triggers that need a branch, in the flag order of the help.
        rc, _, stderr, _, api = self._invoke(
            deploy_on_fork_pull_request='enable',
            deploy_on_push='disable',
            deploy_on_pull_request='enable',
            env='preview',
            get_environment_return=_git_environment(),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertEqual(api.update_environment.call_count, 0)
        self.assertIn(
            '--git-branch main --deploy-on-pull-request enable '
            "--deploy-on-fork-pull-request enable'",
            stderr,
        )
        self.assertNotIn('--deploy-on-push', stderr)

    def test_disable_without_tracked_branch_is_a_no_op(self):
        # The environment tracks no branch, so no trigger is on: the
        # asked-for state already holds and the command succeeds.
        rc, stdout, stderr, kwargs, api = self._invoke(
            deploy_on_push='disable',
            env='production',
            get_environment_return=_git_environment(),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(api.update_environment.call_count, 0)
        self.assertEqual(kwargs, {})
        self.assertEqual(
            stdout,
            "Environment 'production' does not track any branch, so "
            '--deploy-on-push is already off. Nothing to do.\n',
        )
        self.assertEqual(stderr, '')

    def test_disable_without_any_git_source_is_a_no_op(self):
        # Same outcome when GetEnvironment carries no SourceConfig at all.
        rc, stdout, _, _, api = self._invoke(
            deploy_on_push='disable',
            deploy_on_pull_request='disable',
            deploy_on_fork_pull_request='disable',
            env='production',
            get_environment_return={'EnvironmentName': 'production'},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(api.update_environment.call_count, 0)
        self.assertIn(
            '--deploy-on-push, --deploy-on-pull-request and '
            '--deploy-on-fork-pull-request are already off. Nothing to do.',
            stdout,
        )

    def test_disable_is_refused_when_stored_triggers_remain(self):
        # The no-op needs proof that no trigger is on. A stored event
        # without patterns is outside the model, so it fails closed with
        # the refusal instead of claiming "already off".
        rc, stdout, stderr, _, api = self._invoke(
            deploy_on_push='disable',
            env='production',
            get_environment_return=_git_environment(
                EnableDeployOnPush=True,
            ),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertEqual(api.update_environment.call_count, 0)
        self.assertNotIn('already off', stdout)
        self.assertIn(
            "--git-branch main --deploy-on-push disable'",
            stderr,
        )

    def test_disable_is_refused_for_an_unknown_source_member(self):
        # botocore parses a union member newer than the bundled model as
        # SDK_UNKNOWN_MEMBER; that is not proof the triggers are off.
        rc, stdout, _, _, api = self._invoke(
            deploy_on_push='disable',
            get_environment_return={
                'SourceConfig': {'SDK_UNKNOWN_MEMBER': {'name': 'Other'}},
            },
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertEqual(api.update_environment.call_count, 0)
        self.assertNotIn('already off', stdout)

    def test_disable_with_git_branch_on_untracked_env_is_written(self):
        # With --git-branch in the same command there is a branch to act
        # on, so the disable is written, not dropped.
        rc, _, _, kwargs, api = self._invoke(
            git_branch=['main'],
            deploy_on_push='disable',
            get_environment_return={'EnvironmentName': 'production'},
        )
        self.assertEqual(rc, 0)
        api.update_environment.assert_called_once()
        self.assertEqual(kwargs.get('git_branch'), ['main'])
        self.assertEqual(kwargs.get('deploy_on_push'), 'disable')

    def test_disable_on_missing_app_is_not_found(self):
        rc, stdout, stderr, _, api = self._invoke(
            deploy_on_push='disable',
            get_app_return=None,
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertEqual(api.update_environment.call_count, 0)
        self.assertIn('does not exist', stderr)
        self.assertNotIn('Nothing to do', stdout)

    def test_disable_without_tracked_branch_applies_other_settings(self):
        # The disable is dropped, not the rest of the edit: the other
        # setting is written in the one call, the summary lists only it,
        # and a note says why the trigger was not written.
        rc, stdout, _, kwargs, api = self._invoke(
            deploy_on_push='disable',
            auto_promote='disable',
            env='production',
            get_environment_return=_git_environment(),
        )
        self.assertEqual(rc, 0)
        api.update_environment.assert_called_once()
        self.assertEqual(kwargs, {'auto_promote': 'disable'})
        self.assertIn("Updated environment 'production'", stdout)
        self.assertIn(
            "  Note: Environment 'production' does not track any branch, "
            'so --deploy-on-push is already off.\n',
            stdout,
        )
        self.assertNotIn('Nothing to do', stdout)

    def test_disable_on_missing_environment_is_not_found(self):
        # A mistyped environment name must still fail: the no-op is for
        # an environment that exists and tracks no branch, not for one
        # the service cannot find.
        rc, stdout, stderr, _, api = self._invoke(
            deploy_on_push='disable',
            env='prodution',
            get_environment_side_effect=AmplifyResourceNotFoundError(
                "Environment with name 'prodution' not found in app 'my-app'",
                wire_code='ResourceNotFoundException',
                status=404,
            ),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertEqual(api.update_environment.call_count, 0)
        self.assertIn("'prodution' not found", stderr)
        self.assertNotIn('Nothing to do', stdout)

    def test_trigger_on_empty_environment_read_is_not_found(self):
        # An empty GetEnvironment read means the environment is missing,
        # so it must not be reported as "already off" (exit 0) or as an
        # environment that tracks no branch (exit 248).
        for value in ('disable', 'enable'):
            with self.subTest(deploy_on_push=value):
                rc, stdout, stderr, _, api = self._invoke(
                    deploy_on_push=value,
                    env='prodution',
                    get_environment_return=None,
                )
                self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
                self.assertEqual(api.update_environment.call_count, 0)
                self.assertIn(
                    'cannot find an environment with name prodution',
                    stderr,
                )
                self.assertNotIn('Nothing to do', stdout)
                self.assertNotIn('does not track any branch', stderr)

    def test_disable_on_app_without_git_is_still_refused(self):
        # Only the no-branch case changed: an app with no repository
        # connected still gets the connect-a-repository error.
        rc, _, stderr, _, api = self._invoke(
            deploy_on_push='disable',
            get_app_return=_zip_app(),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertEqual(api.update_environment.call_count, 0)
        self.assertIn('not connected to a Git repository', stderr)

    def test_trigger_with_git_branch_needs_no_carry_over(self):
        rc, _, _, kwargs, _ = self._invoke(
            git_branch=['main'],
            deploy_on_push='enable',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('git_branch'), ['main'])
        self.assertEqual(kwargs.get('deploy_on_push'), 'enable')

    # -- fork pull requests on an app with a backend ---------------------

    def test_backend_app_sends_a_stored_fork_trigger_off(self):
        # Preview of a backend app connected to git before the service
        # stopped supporting fork PRs for it still stores
        # FORK_PULL_REQUEST. Carrying it forward would make
        # UpdateEnvironment refuse the edit the user asked for.
        for status in ('READY', 'CREATING', 'DELETING'):
            with self.subTest(status=status):
                rc, stdout, _, kwargs, _ = self._invoke(
                    deploy_on_push='disable',
                    get_app_return=_backend_git_app(status),
                    get_environment_return=_git_environment(
                        ['*', '!main'],
                        EnableDeployOnPush=True,
                        EnableDeployOnPullRequest=True,
                        EnableDeployOnForkPullRequest=True,
                    ),
                )
                self.assertEqual(rc, 0)
                self.assertEqual(kwargs.get('deploy_on_push'), 'disable')
                self.assertEqual(kwargs.get('deploy_on_pull_request'), True)
                self.assertEqual(
                    kwargs.get('deploy_on_fork_pull_request'), False
                )
                # The summary names only what was asked for.
                self.assertNotIn('deploy-on-fork-pull-request', stdout)

    def test_app_without_backend_carries_the_fork_trigger_forward(self):
        _, _, _, kwargs, _ = self._invoke(
            deploy_on_push='disable',
            get_environment_return=_git_environment(
                ['*', '!main'],
                EnableDeployOnPush=True,
                EnableDeployOnForkPullRequest=True,
            ),
        )
        self.assertEqual(kwargs.get('deploy_on_fork_pull_request'), True)

    def test_backend_app_git_branch_alone_still_sends_no_trigger(self):
        # With no trigger flag no set is sent, so nothing to correct.
        rc, _, _, kwargs, _ = self._invoke(
            git_branch=['main'],
            get_app_return=_backend_git_app(),
            get_environment_return=_git_environment(
                ['dev'],
                EnableDeployOnPush=True,
                EnableDeployOnForkPullRequest=True,
            ),
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('deploy_on_fork_pull_request', kwargs)

    def test_backend_app_refuses_enabling_fork_pull_requests(self):
        rc, stdout, stderr, kwargs, api = self._invoke(
            deploy_on_fork_pull_request='enable',
            auto_promote='disable',
            get_app_return=_backend_git_app(),
            get_environment_return=_git_environment(
                ['*', '!main'],
                EnableDeployOnPush=True,
            ),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        # Refused before the environment is read or anything is written.
        self.assertEqual(api.get_environment.call_count, 0)
        self.assertEqual(api.update_environment.call_count, 0)
        self.assertEqual(kwargs, {})
        self.assertEqual(stdout, '')
        self.assertIn(
            "App 'my-app' has a backend, so environment 'preview' can't "
            'deploy pull requests from forked repositories',
            stderr,
        )
        self.assertIn('No settings were changed.', stderr)
        self.assertIn('--deploy-on-pull-request enable', stderr)
        # The service's wording names API fields; this one does not.
        self.assertNotIn('DeploymentTriggerEvents', stderr)

    def test_backend_app_accepts_disabling_fork_pull_requests(self):
        rc, _, _, kwargs, _ = self._invoke(
            deploy_on_fork_pull_request='disable',
            get_app_return=_backend_git_app(),
            get_environment_return=_git_environment(
                ['*', '!main'],
                EnableDeployOnPush=True,
                EnableDeployOnForkPullRequest=True,
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('deploy_on_fork_pull_request'), 'disable')
        self.assertEqual(kwargs.get('deploy_on_push'), True)

    # -- batching and summary -------------------------------------------

    def test_git_branch_batched_with_other_settings_single_call(self):
        rc, _, _, kwargs, api = self._invoke(
            git_branch=['main'],
            auto_promote='disable',
            env='staging',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(api.update_environment.call_count, 1)
        self.assertEqual(kwargs.get('git_branch'), ['main'])
        self.assertEqual(kwargs.get('auto_promote'), 'disable')

    def test_summary_lists_patterns(self):
        _, stdout, _, _, _ = self._invoke(
            git_branch=['release/*', 'hotfix'],
            env='staging',
        )
        self.assertIn('git-branch', stdout)
        self.assertIn('release/*, hotfix', stdout)

    def test_summary_omits_carried_over_values(self):
        # Only what the user asked to change is reported.
        _, stdout, _, _, _ = self._invoke(
            deploy_on_push='disable',
            get_environment_return=_git_environment(
                ['main'],
                EnableDeployOnPullRequest=True,
            ),
        )
        self.assertIn('deploy-on-push', stdout)
        self.assertNotIn('deploy-on-pull-request', stdout)
        self.assertNotIn('git-branch', stdout)

    def test_git_branch_satisfies_zero_flag_requirement(self):
        rc, _, stderr, _, _ = self._invoke(git_branch=['main'])
        self.assertEqual(rc, 0)
        self.assertNotIn('requires at least one', stderr)

    def test_deploy_trigger_satisfies_zero_flag_requirement(self):
        rc, _, stderr, _, _ = self._invoke(
            deploy_on_push='enable',
            get_environment_return=_git_environment(['main']),
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('requires at least one', stderr)

    def test_validation_failure_makes_no_reads(self):
        _, _, _, _, api = self._invoke(git_branch=['main', ''])
        self.assertEqual(api.get_app.call_count, 0)
        self.assertEqual(api.get_environment.call_count, 0)


# ---------------------------------------------------------------------------
# Interactive edit flow (no per-setting flags, not CI)
# ---------------------------------------------------------------------------


class TestInteractiveFlow(unittest.TestCase):
    """A no-flag invocation outside CI opens the interactive picker,
    prompts per chosen field, and writes a single UpdateEnvironment."""

    def _run_interactive(
        self,
        select_fn,
        *,
        input_return='',
        get_environment_return=None,
        get_app_return=_DEFAULT,
        ci=False,
    ):
        """Drive the interactive flow with ``select`` / ``input`` patched.

        ``select_fn(prompt, items, multi=False, **kw)`` stands in for the
        shared selector: the ``multi`` call is the field picker, later calls
        are the per-field enum menus. Returns
        ``(rc, stdout, stderr, api_mock)``.
        """
        cmd = _make_command()
        parsed_args = _make_parsed_args()  # no per-setting flags
        pg = _make_parsed_globals()
        env_return = (
            {'EnvironmentName': 'preview'}
            if get_environment_return is None
            else get_environment_return
        )
        with (
            patch(
                'awscli.customizations.amplifygen3.env.edit.AmplifyApiClient'
            ) as mock_api_cls,
            patch(
                'awscli.customizations.amplifygen3.env.edit.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.edit._resolve_app_or_exit',
                return_value='my-app',
            ),
            patch(
                'awscli.customizations.amplifygen3.env.edit.select',
                side_effect=select_fn,
            ),
            patch('builtins.input', return_value=input_return),
        ):
            api = mock_api_cls.return_value
            api.update_environment.return_value = {}
            api.get_app.return_value = (
                _git_app() if get_app_return is _DEFAULT else get_app_return
            )
            api.get_environment.return_value = env_return
            stdout, stderr = io.StringIO(), io.StringIO()
            # CI='' is not CI mode; 'true' is. Present either way so
            # _enable_ci_for_agentic_caller does not override it.
            with (
                patch.dict(os.environ, {'CI': 'true' if ci else ''}),
                patch('sys.stdout', stdout),
                patch('sys.stderr', stderr),
            ):
                rc = cmd._run_main(parsed_args, pg)
        return rc, stdout.getvalue(), stderr.getvalue(), api

    def test_enum_field_prompted_and_forwarded(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {r for r in items if r.startswith('skew-protection')}
            return {'enable'}  # enum sub-menu

        rc, stdout, _, api = self._run_interactive(fake_select)
        self.assertEqual(rc, 0)
        api.update_environment.assert_called_once()
        _, kwargs = api.update_environment.call_args
        self.assertEqual(kwargs, {'skew_protection': 'enable'})
        self.assertIn('skew-protection: enable', stdout)

    def test_free_text_role_arn_prompted_and_validated(self):
        arn = 'arn:aws:iam::123456789012:role/MyRole'

        def fake_select(prompt, items, multi=False, **kw):
            return {r for r in items if r.startswith('role-arn')}

        rc, _, _, api = self._run_interactive(fake_select, input_return=arn)
        self.assertEqual(rc, 0)
        _, kwargs = api.update_environment.call_args
        self.assertEqual(kwargs.get('role_arn'), arn)

    def test_empty_selection_makes_no_changes(self):
        def fake_select(prompt, items, multi=False, **kw):
            return set()

        rc, stdout, _, api = self._run_interactive(fake_select)
        self.assertEqual(rc, 0)
        self.assertIn('No changes.', stdout)
        api.update_environment.assert_not_called()

    def test_cancelling_the_picker_makes_no_changes(self):
        # Cancelling (q/esc/ctrl+c) is the other way to select nothing;
        # select() raises SelectionCancelled on cancel, which must land on the
        # same "No changes." result as an empty selection rather than
        # propagating as an uncaught error.
        def fake_select(prompt, items, multi=False, **kw):
            raise SelectionCancelled('Selection cancelled.')

        rc, stdout, stderr, api = self._run_interactive(fake_select)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertIn('No changes.', stdout)
        api.update_environment.assert_not_called()

    def test_ci_no_flag_errors_without_prompting(self):
        calls = []

        def fake_select(*a, **k):
            calls.append(a)
            return set()

        rc, _, stderr, api = self._run_interactive(fake_select, ci=True)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(calls, [])  # never prompted
        api.update_environment.assert_not_called()

    def test_deploy_trigger_routes_through_git_resolution(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {r for r in items if r.startswith('deploy-on-push')}
            return {'enable'}

        rc, _, _, api = self._run_interactive(
            fake_select,
            get_environment_return=_git_environment(patterns=['main']),
            get_app_return=_git_app(),
        )
        self.assertEqual(rc, 0)
        _, kwargs = api.update_environment.call_args
        self.assertEqual(kwargs.get('deploy_on_push'), 'enable')
        # _resolve_git_source carried the tracked branch forward.
        self.assertEqual(kwargs.get('git_branch'), ['main'])

    def test_fork_trigger_enable_on_a_backend_app_is_refused(self):
        # The picker shares the flag path's refusal.
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {
                    r
                    for r in items
                    if r.startswith('deploy-on-fork-pull-request')
                }
            return {'enable'}

        rc, _, stderr, api = self._run_interactive(
            fake_select,
            get_environment_return=_git_environment(
                patterns=['*', '!main'],
                EnableDeployOnPush=True,
            ),
            get_app_return=_backend_git_app(),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        api.update_environment.assert_not_called()
        self.assertIn("App 'my-app' has a backend", stderr)

    def test_disable_trigger_without_tracked_branch_is_a_no_op(self):
        # The picker shares the flag path's resolution, so a disable on
        # an environment that tracks no branch writes nothing and exits 0.
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {r for r in items if r.startswith('deploy-on-push')}
            return {'disable'}

        rc, stdout, _, api = self._run_interactive(
            fake_select,
            get_environment_return=_git_environment(),
            get_app_return=_git_app(),
        )
        self.assertEqual(rc, 0)
        api.update_environment.assert_not_called()
        self.assertIn(
            "Environment 'preview' does not track any branch, so "
            '--deploy-on-push is already off. Nothing to do.',
            stdout,
        )

    def test_disable_trigger_without_branch_with_other_setting(self):
        # The other picked setting is written and the trigger is noted,
        # the same as the flag path.
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {
                    r
                    for r in items
                    if r.startswith(('skew-protection', 'deploy-on-push'))
                }
            return {'enable'} if prompt.startswith('skew') else {'disable'}

        rc, stdout, _, api = self._run_interactive(
            fake_select,
            get_environment_return=_git_environment(),
            get_app_return=_git_app(),
        )
        self.assertEqual(rc, 0)
        api.update_environment.assert_called_once()
        _, kwargs = api.update_environment.call_args
        self.assertEqual(kwargs, {'skew_protection': 'enable'})
        self.assertIn('skew-protection: enable', stdout)
        self.assertIn(
            "  Note: Environment 'preview' does not track any branch, so "
            '--deploy-on-push is already off.\n',
            stdout,
        )

    def test_enable_trigger_without_branch_is_refused(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {r for r in items if r.startswith('deploy-on-push')}
            return {'enable'}

        rc, _, stderr, api = self._run_interactive(
            fake_select,
            get_environment_return=_git_environment(),
            get_app_return=_git_app(),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        api.update_environment.assert_not_called()
        self.assertIn(
            "'aws amplifygen3 env edit --app my-app --env preview "
            "--git-branch main --deploy-on-push enable'",
            stderr,
        )

    def _enable_fork_interactively(self, stored_events):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {r for r in items if r.startswith('deploy-on-fork')}
            return {'enable'}

        env = _git_environment(['main'])
        env['SourceConfig']['GitSource']['DeploymentTriggerEvents'] = stored_events
        rc, stdout, _, api = self._run_interactive(
            fake_select, get_environment_return=env
        )
        self.assertEqual(rc, 0)
        api.update_environment.assert_called_once()
        return stdout

    def test_interactive_fork_trigger_says_the_pull_request_trigger_is_off(self):
        stdout = self._enable_fork_interactively(['PUSH'])
        self.assertIn('--deploy-on-pull-request is not enabled', stdout)

    def test_interactive_edit_of_push_does_not_note_a_stored_fork_trigger(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {r for r in items if r.startswith('deploy-on-push')}
            return {'enable'}

        env = _git_environment(['main'], EnableDeployOnForkPullRequest=True)
        rc, stdout, _, api = self._run_interactive(
            fake_select, get_environment_return=env
        )
        self.assertEqual(rc, 0)
        _, kwargs = api.update_environment.call_args
        self.assertTrue(kwargs['deploy_on_fork_pull_request'])
        self.assertNotIn('Note:', stdout)

    def test_interactive_fork_trigger_is_quiet_when_pull_requests_are_on(self):
        stdout = self._enable_fork_interactively(['PULL_REQUEST'])
        self.assertNotIn('Note:', stdout)

    def test_picker_rows_show_friendly_current_values(self):
        captured = {}

        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                captured['items'] = list(items)
                return set()
            return {'enable'}

        env = {'Web': {'SkewProtectionConfig': {'Status': 'ENABLED'}}}
        self._run_interactive(fake_select, get_environment_return=env)
        rows = '\n'.join(captured['items'])
        self.assertIn('skew-protection:', rows)
        self.assertIn('enable', rows)  # friendly word
        self.assertNotIn('ENABLED', rows)  # not the raw wire enum

    def test_picker_translates_mode_rollout_and_trigger(self):
        # Exercises the rest of the wire->friendly display mapping so the
        # translation table can't silently drift for these fields.
        captured = {}

        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                captured['items'] = list(items)
                return set()
            return {'enable'}

        env = {
            'EnvironmentRolePermissionMode': 'SCOPED',
            'GradualRolloutConfig': {
                'PresetConfig': {'Preset': 'CANARY_10_PERCENT_15_MINUTES'},
            },
            'SourceConfig': {
                'GitSource': {
                    'BranchMatchPatterns': ['main'],
                    'DeploymentTriggerEvents': ['PUSH'],
                }
            },
        }
        self._run_interactive(fake_select, get_environment_return=env)
        rows = {row.split(':')[0].strip(): row for row in captured['items']}
        self.assertIn('scoped', rows['role-permissions-mode'])
        self.assertNotIn('SCOPED', rows['role-permissions-mode'])
        self.assertIn('canary-10pct-15m', rows['rollout'])
        self.assertNotIn('CANARY', rows['rollout'])
        self.assertIn('enable', rows['deploy-on-push'])

    def test_picker_database_rate_is_typed_and_forwarded(self):
        captured = {}

        def fake_select(prompt, items, multi=False, **kw):
            captured['items'] = list(items)
            return {
                r
                for r in items
                if r.startswith('database-log-cwl-sampling-rate')
            }

        env = {
            'Backend': {
                'DatabaseLogConfig': {
                    'CloudWatchLogsConfig': {'Status': 'DISABLED'},
                }
            },
        }
        rc, _, _, api = self._run_interactive(
            fake_select,
            input_return='30',
            get_environment_return=env,
        )
        self.assertEqual(rc, 0)
        rows = {row.split(':')[0].strip(): row for row in captured['items']}
        self.assertTrue(
            rows['database-log-cwl-sampling-rate'].endswith(' 0'),
        )
        self.assertNotIn('database-log-cwl-status', rows)
        self.assertNotIn('backend-access-log-cwl-status', rows)
        kwargs = api.update_environment.call_args[1]
        self.assertEqual(kwargs.get('database_log_cwl_sampling_rate'), 30)

    def test_picker_shows_firewall_log_scope_current_value(self):
        captured = {}

        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                captured['items'] = list(items)
                return set()
            return {'enable'}

        env = {
            'WafLogConfigs': [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 30,
                        'Scope': 'BLOCKED_ONLY',
                    }
                },
            ],
        }
        self._run_interactive(fake_select, get_environment_return=env)
        rows = {row.split(':')[0].strip(): row for row in captured['items']}
        self.assertIn('blocked-only', rows['firewall-log-scope'])
        self.assertNotIn('BLOCKED_ONLY', rows['firewall-log-scope'])

    def test_picker_shows_not_set_when_no_waf_config(self):
        captured = {}

        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                captured['items'] = list(items)
                return set()
            return {'enable'}

        self._run_interactive(
            fake_select,
            get_environment_return={'EnvironmentName': 'preview'},
        )
        rows = {row.split(':')[0].strip(): row for row in captured['items']}
        self.assertIn('(not set)', rows['firewall-log-scope'])

    def test_interactive_scope_selection_forwarded(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {r for r in items if r.startswith('firewall-log-scope')}
            return {'blocked-only'}  # enum sub-menu

        env = {
            'WafLogConfigs': [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 30,
                    }
                },
            ],
        }
        rc, stdout, _, api = self._run_interactive(
            fake_select,
            get_environment_return=env,
        )
        self.assertEqual(rc, 0)
        _, kwargs = api.update_environment.call_args
        self.assertEqual(kwargs.get('firewall_log_scope'), 'BLOCKED_ONLY')
        # Carried forward from the existing config, and not double-read
        # (env was already fetched to build the picker).
        self.assertEqual(kwargs.get('firewall_log_cwl_sampling_rate'), 30)
        self.assertEqual(api.get_environment.call_count, 1)
        self.assertIn('firewall-log-scope', stdout)
        self.assertNotIn('firewall-log-cwl-sampling-rate', stdout)


# ---------------------------------------------------------------------------
# Skew protection cookie max age
# ---------------------------------------------------------------------------


class TestSkewCookieMaxAge(unittest.TestCase):
    """--skew-cookie-max-age is coerced to an int in [0, 604800] and
    forwarded to update_environment, or rejected before any wire call.

    The bounds are spelled literally here rather than read from
    ``_SKEW_COOKIE_MAX_AGE_RANGE``: a test that imported the constant
    would still pass if the constant itself drifted.
    ``test_range_matches_the_shipped_service_model`` ties it back to the
    model.
    """

    def _invoke(self, **overrides):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(**overrides),
        )
        api = mock_api_cls.return_value
        kwargs = (
            api.update_environment.call_args[1]
            if api.update_environment.call_args
            else {}
        )
        return rc, stdout, stderr, kwargs

    # -- accepted values ---------------------------------------------------

    def test_value_coerced_to_int(self):
        # The flag arrives as a string from argparse; the wire member is
        # an integer shape, so the coercion is load-bearing.
        rc, _, _, kwargs = self._invoke(skew_cookie_max_age='3600')
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('skew_cookie_max_age'), 3600)
        self.assertIsInstance(kwargs.get('skew_cookie_max_age'), int)

    def test_zero_is_accepted_and_forwarded(self):
        # 0 is the low bound and a real value, not "absent" -- it must
        # not be dropped by a falsy check on the way to the wire.
        rc, _, _, kwargs = self._invoke(skew_cookie_max_age='0')
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('skew_cookie_max_age'), 0)

    def test_upper_bound_is_accepted(self):
        # Exactly 604800 is in range; catches a ``<`` where ``<=`` belongs.
        rc, _, _, kwargs = self._invoke(skew_cookie_max_age='604800')
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('skew_cookie_max_age'), 604800)

    def test_sent_alone_without_skew_protection(self):
        # Either member of SkewProtectionConfig may travel alone; the
        # other must be omitted so the service's merge keeps it.
        rc, _, _, kwargs = self._invoke(skew_cookie_max_age='60')
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs.get('skew_cookie_max_age'), 60)
        self.assertNotIn('skew_protection', kwargs)

    def test_satisfies_zero_flag_requirement(self):
        rc, _, stderr, _ = self._invoke(skew_cookie_max_age='60')
        self.assertEqual(rc, 0)
        self.assertNotIn('requires at least one', stderr)

    def test_value_appears_in_summary(self):
        _, stdout, _, _ = self._invoke(skew_cookie_max_age='3600')
        self.assertIn('skew-cookie-max-age: 3600', stdout)

    # -- rejected values ---------------------------------------------------

    def test_one_past_upper_bound_rejected_rc2(self):
        # 604801 rather than a wildly large number: an off-by-one in the
        # bound is the regression worth catching.
        rc, _, stderr, kwargs = self._invoke(skew_cookie_max_age='604801')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--skew-cookie-max-age', stderr)
        self.assertIn('604800', stderr)
        self.assertEqual(kwargs, {})

    def test_negative_rejected_rc2(self):
        rc, _, stderr, kwargs = self._invoke(skew_cookie_max_age='-1')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--skew-cookie-max-age', stderr)
        self.assertEqual(kwargs, {})

    def test_non_integer_rejected_rc2(self):
        rc, _, stderr, kwargs = self._invoke(skew_cookie_max_age='abc')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--skew-cookie-max-age', stderr)
        # The rejected input is echoed so the user can see what was read.
        self.assertIn('abc', stderr)
        self.assertEqual(kwargs, {})

    def test_fractional_rejected_rc2(self):
        # int('60.5') raises, so a fractional value is refused rather
        # than silently truncated to 60.
        rc, _, stderr, kwargs = self._invoke(skew_cookie_max_age='60.5')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--skew-cookie-max-age', stderr)
        self.assertEqual(kwargs, {})

    def test_empty_string_rejected_rc2(self):
        # '' is supplied-but-unparseable, which is not the same as the
        # flag being absent.
        rc, _, stderr, kwargs = self._invoke(skew_cookie_max_age='')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--skew-cookie-max-age', stderr)
        self.assertEqual(kwargs, {})

    def test_rejection_mentions_both_bounds(self):
        rc, _, stderr, _ = self._invoke(skew_cookie_max_age='999999')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('0', stderr)
        self.assertIn('604800', stderr)

    # -- the bounds themselves --------------------------------------------

    def test_range_matches_the_shipped_service_model(self):
        # The validator exists to fail fast instead of paying a round
        # trip, so its bounds have to be the model's bounds.
        shapes = create_loader().load_service_model(
            SERVICE_NAME, 'service-2', '2025-09-18'
        )['shapes']
        cookie = shapes['CookieMaxAgeSeconds']
        self.assertEqual(
            _SKEW_COOKIE_MAX_AGE_RANGE,
            (cookie['min'], cookie['max']),
        )


class TestBackendSettingsFlags(unittest.TestCase):
    """``--auth-config``, ``--max-backend-capacity-units`` and
    ``--backup-retention-days`` become the ``Auth`` / ``Database`` that
    ``update_environment`` sends in ``Backend``."""

    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.auth_path = os.path.join(tmpdir.name, 'backend-auth.jsonc')
        with open(self.auth_path, 'w') as f:
            f.write(
                '// sign-in\n'
                '{"emailAndPassword": {"enabled": true}, '
                '"trustedOrigins": ["https://shop.example"]}'
            )

    def _sent(self, get_environment_return=_DEFAULT, **flags):
        rc, stdout, stderr, mock_api_cls, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(**flags),
            get_environment_return=get_environment_return,
        )
        self.assertEqual(rc, 0, stderr)
        api = mock_api_cls.return_value
        _, kwargs = api.update_environment.call_args
        return kwargs, api, stdout

    def test_auth_config_sends_the_document_and_reads_nothing(self):
        kwargs, api, stdout = self._sent(auth_config=self.auth_path)
        self.assertEqual(
            kwargs['backend_config'],
            {
                'Auth': (
                    '{"emailAndPassword":{"enabled":true},'
                    '"trustedOrigins":["https://shop.example"]}'
                ),
            },
        )
        # The file is the whole document, and the service keeps the
        # stored database settings when Database is left out, so there
        # is nothing to read or carry forward.
        api.get_environment.assert_not_called()
        self.assertNotIn('auth_config', kwargs)
        self.assertIn('auth', stdout.lower())

    def test_auth_config_does_not_resend_stored_database_settings(self):
        kwargs, _, _ = self._sent(
            auth_config=self.auth_path,
            get_environment_return={
                'Backend': {
                    'Database': {'MaxBackendCapacityUnits': 8},
                }
            },
        )
        self.assertNotIn('Database', kwargs['backend_config'])

    def test_auth_config_with_a_log_flag(self):
        kwargs, _, _ = self._sent(
            auth_config=self.auth_path,
            database_log_cwl_sampling_rate='20',
        )
        self.assertIn('Auth', kwargs['backend_config'])
        self.assertEqual(kwargs['database_log_cwl_sampling_rate'], 20)

    def test_empty_auth_config_resets_to_defaults(self):
        with open(self.auth_path, 'w') as f:
            f.write('// back to the defaults\n')
        kwargs, _, _ = self._sent(auth_config=self.auth_path)
        self.assertEqual(kwargs['backend_config'], {'Auth': '{}'})

    def test_database_flag_carries_the_other_stored_setting_forward(self):
        kwargs, api, _ = self._sent(
            backup_retention_days='7',
            get_environment_return={
                'Backend': {
                    'Database': {
                        'MaxBackendCapacityUnits': 8,
                        'BackupRetentionDays': 1,
                    },
                    'Auth': '{"stored":true}',
                }
            },
        )
        api.get_environment.assert_called_once()
        self.assertEqual(api.get_environment.call_args.args[0], 'my-app')
        # The stored Auth is not sent back: the service keeps it.
        self.assertEqual(
            kwargs['backend_config'],
            {
                'Database': {
                    'MaxBackendCapacityUnits': 8,
                    'BackupRetentionDays': 7,
                }
            },
        )

    def test_database_flag_without_stored_settings(self):
        kwargs, _, _ = self._sent(
            max_backend_capacity_units='4',
            get_environment_return={},
        )
        self.assertEqual(
            kwargs['backend_config'],
            {
                'Database': {'MaxBackendCapacityUnits': 4},
            },
        )

    def test_unknown_backend_config_key_is_not_carried_forward(self):
        kwargs, _, _ = self._sent(
            backup_retention_days='7',
            get_environment_return={
                'BackendConfig': {
                    'Database': {'MaxBackendCapacityUnits': 8},
                }
            },
        )
        self.assertEqual(
            kwargs['backend_config'],
            {
                'Database': {'BackupRetentionDays': 7},
            },
        )

    def test_auth_and_database_flags_together(self):
        kwargs, _, _ = self._sent(
            auth_config=self.auth_path,
            max_backend_capacity_units='16',
            get_environment_return={
                'Backend': {
                    'Database': {'BackupRetentionDays': 3},
                }
            },
        )
        self.assertEqual(
            kwargs['backend_config']['Database'],
            {'MaxBackendCapacityUnits': 16, 'BackupRetentionDays': 3},
        )
        self.assertIn('Auth', kwargs['backend_config'])

    def test_invalid_auth_config_fails_before_any_call(self):
        with open(self.auth_path, 'w') as f:
            f.write('{"trustedOrigins": "not-a-list"}')
        rc, _, stderr, mock_api_cls, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(auth_config=self.auth_path),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--auth-config', stderr)
        mock_api_cls.return_value.update_environment.assert_not_called()

    def test_picker_reads_current_values_from_backend(self):
        from awscli.customizations.amplifygen3.env.utils import (
            _SETTING_DISPLAY_KEYS,
        )

        env = {
            'Backend': {
                'Auth': '{"stored":true}',
                'Database': {
                    'MaxBackendCapacityUnits': 8,
                    'BackupRetentionDays': 5,
                },
            }
        }
        rows = {
            row.split(':')[0].strip(): row.split(':', 1)[1].strip()
            for row in EnvEditCommand(MagicMock())._generate_select_rows(env)
        }
        labels = {
            flag: _SETTING_DISPLAY_KEYS.get(flag, flag)
            for flag in (
                'auth_config',
                'max_backend_capacity_units',
                'backup_retention_days',
            )
        }
        self.assertEqual(rows[labels['auth_config']], '(set)')
        self.assertEqual(rows[labels['max_backend_capacity_units']], '8')
        self.assertEqual(rows[labels['backup_retention_days']], '5')


# ---------------------------------------------------------------------------
# S3 buckets (shared with logs-config edit through logs.s3_buckets)
# ---------------------------------------------------------------------------

# Per log type: the flags that turn its S3 delivery on, its bucket flag
# (parsed_args attribute and option), and the update_environment kwarg
# its bucket is sent as. The three must behave the same way.
_S3_LOG_TYPES = (
    (
        'access',
        {'access_log_s3_sampling_rate': '10'},
        'access_log_s3_bucket',
        '--access-log-s3-bucket',
        'access_log_s3_bucket_arn',
    ),
    (
        'firewall',
        {'firewall_log_s3_sampling_rate': '10'},
        'firewall_log_s3_bucket',
        '--firewall-log-s3-bucket',
        'firewall_log_s3_bucket_arn',
    ),
    (
        'database',
        {'database_log_s3_sampling_rate': '10'},
        'database_log_s3_bucket',
        '--database-log-s3-bucket',
        'database_log_s3_bucket_arn',
    ),
)


def _managed_arn(key):
    return f'arn:aws:s3:::ag3-{key}-logs-my-app-123456789012-us-east-1-an'


class TestS3Buckets(unittest.TestCase):
    """The bucket flags and --managed-bucket behave in ``env edit`` exactly
    as in ``logs-config edit``, for all three log types."""

    def setUp(self):
        patcher = patch(
            'awscli.customizations.amplifygen3.env.edit.ManagedLogBuckets'
        )
        self.managed_cls = patcher.start()
        self.addCleanup(patcher.stop)
        self.managed = self.managed_cls.return_value
        self.managed.partition = 'aws'
        self.managed.side_effect = lambda lt: (_managed_arn(lt.key), False)
        self.managed.name.side_effect = lambda lt: _managed_arn(lt.key).split(
            ':::'
        )[1]
        self.managed.shared.return_value = False

    def _invoke(self, **overrides):
        run_kwargs = {
            key: overrides.pop(key)
            for key in ('get_environment_return',)
            if key in overrides
        }
        rc, stdout, stderr, mock_api_cls, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(**overrides),
            **run_kwargs,
        )
        api = self.api = mock_api_cls.return_value
        kwargs = (
            api.update_environment.call_args[1]
            if api.update_environment.call_args
            else {}
        )
        return rc, stdout, stderr, kwargs

    def test_a_bucket_name_is_sent_as_its_arn(self):
        for key, on, flag, option, wire in _S3_LOG_TYPES:
            with self.subTest(log_type=key):
                rc, stdout, _, kwargs = self._invoke(**on, **{flag: _BUCKET})
                self.assertEqual(rc, 0)
                self.assertEqual(kwargs[wire], _BUCKET_ARN)
                self.assertNotIn(flag, kwargs)
                self.assertIn(f'{option[2:]}:', stdout)
                self.assertIn(_BUCKET_ARN, stdout)
        self.managed.assert_not_called()

    def test_s3_delivery_without_a_bucket_fails_before_any_write(self):
        for key, on, flag, option, wire in _S3_LOG_TYPES:
            with self.subTest(log_type=key):
                rc, _, stderr, kwargs = self._invoke(**on)
                self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                self.assertIn('needs a bucket', stderr)
                self.assertIn(option, stderr)
                self.assertIn('--managed-bucket', stderr)
                self.assertEqual(kwargs, {})
        self.managed.assert_not_called()

    def test_managed_bucket_for_every_log_type_delivered_to_s3(self):
        rc, stdout, _, kwargs = self._invoke(
            access_log_s3_sampling_rate='10',
            firewall_log_s3_sampling_rate='20',
            database_log_s3_sampling_rate='30',
            managed_bucket=True,
        )
        self.assertEqual(rc, 0)
        self.managed_cls.assert_called_once()
        self.assertEqual(self.managed_cls.call_args.args[2], 'my-app')
        # It lists the app's environments to see whether one already
        # delivers to the managed bucket.
        self.assertIs(self.managed_cls.call_args.args[3], self.api)
        for key, _, flag, option, wire in _S3_LOG_TYPES:
            self.assertEqual(kwargs[wire], _managed_arn(key))
            self.assertIn(f'{_managed_arn(key)} (managed bucket)', stdout)
        self.assertNotIn('managed_bucket', kwargs)
        self.assertNotIn('managed-bucket', stdout)

    def test_the_stored_bucket_rides_with_a_carried_forward_rate(self):
        # --firewall-log-scope alone carries the stored S3 rate forward,
        # which keeps S3 delivery on, so the stored bucket goes with it.
        rc, stdout, _, kwargs = self._invoke(
            firewall_log_scope='blocked-only',
            get_environment_return={
                'WafLogConfigs': [
                    {
                        'S3Config': {
                            'Status': 'ENABLED',
                            'SamplingRate': 45,
                            'BucketArn': _STORED_ARN,
                        }
                    }
                ],
            },
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kwargs['firewall_log_s3_sampling_rate'], 45)
        self.assertEqual(kwargs['firewall_log_s3_bucket_arn'], _STORED_ARN)
        self.assertNotIn('firewall-log-s3-bucket', stdout)

    def test_a_bucket_for_delivery_that_is_off_fails(self):
        rc, _, stderr, kwargs = self._invoke(
            access_log_s3_sampling_rate='0',
            access_log_s3_bucket=_BUCKET,
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--access-log-s3-bucket was given', stderr)
        self.assertEqual(kwargs, {})

    def test_bucket_choice_batches_with_other_settings(self):
        rc, _, _, kwargs = self._invoke(
            role_arn='arn:aws:iam::123456789012:role/MyRole',
            database_log_s3_sampling_rate='100',
            database_log_s3_bucket='arn:aws:s3:::db-logs',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            kwargs['role_arn'],
            'arn:aws:iam::123456789012:role/MyRole',
        )
        self.assertEqual(
            kwargs['database_log_s3_bucket_arn'],
            'arn:aws:s3:::db-logs',
        )

    def test_arg_table_offers_the_bucket_flags(self):
        arg_table = _make_command()._build_arg_table()
        for name in (
            'access-log-s3-bucket',
            'firewall-log-s3-bucket',
            'database-log-s3-bucket',
            'managed-bucket',
        ):
            self.assertIn(name, arg_table)

    def test_bucket_flags_are_not_picker_rows(self):
        rows = _make_command()._generate_select_rows({})
        self.assertFalse(any('bucket' in row for row in rows))

    def test_interactive_s3_rate_asks_for_a_bucket(self):
        prompts = []

        def fake_select(prompt, items, multi=False, **kw):
            prompts.append(prompt)
            if multi:
                return {
                    r
                    for r in items
                    if r.startswith('access-log-s3-sampling-rate')
                }
            return {next(i for i in items if i.startswith('Use another'))}

        # Both free-text prompts (the rate, then the bucket) read input.
        answers = iter(['15', 'typed-bucket'])
        with (
            patch(
                'awscli.customizations.amplifygen3.env.edit.AmplifyApiClient'
            ) as mock_api_cls,
            patch(
                'awscli.customizations.amplifygen3.env.edit.'
                'validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.edit._resolve_app_or_exit',
                return_value='my-app',
            ),
            patch(
                'awscli.customizations.amplifygen3.env.edit.select',
                side_effect=fake_select,
            ),
            patch('builtins.input', side_effect=lambda: next(answers)),
        ):
            api = mock_api_cls.return_value
            api.get_environment.return_value = {'EnvironmentName': 'preview'}
            stdout = io.StringIO()
            with (
                patch.dict(os.environ, {'CI': ''}),
                patch('sys.stdout', stdout),
                patch('sys.stderr', io.StringIO()),
            ):
                rc = _make_command()._run_main(
                    _make_parsed_args(),
                    _make_parsed_globals(),
                )
        self.assertEqual(rc, 0)
        self.assertIn('S3 bucket for the access logs:', prompts)
        _, kwargs = api.update_environment.call_args
        self.assertEqual(
            kwargs,
            {
                'access_log_s3_sampling_rate': 15,
                'access_log_s3_bucket_arn': 'arn:aws:s3:::typed-bucket',
            },
        )
        self.assertIn('access-log-s3-bucket:', stdout.getvalue())


# ---------------------------------------------------------------------------
# --role-permissions-mode full carries the stored role ARN
# ---------------------------------------------------------------------------

_STORED_ROLE = 'arn:aws:iam::123456789012:role/StoredRole'


class TestFullModeCarriesStoredRole(unittest.TestCase):
    """The service rejects FULL without EnvironmentRoleArn.

    It wants the role in the same request even when the role is not
    changing, so a mode-only edit sends the one the environment has.
    """

    def _env(self, role=_STORED_ROLE, **extra):
        env = {'EnvironmentName': 'preview'}
        if role is not None:
            env['EnvironmentRoleArn'] = role
        env.update(extra)
        return env

    def _edit(self, *, env=None, **flags):
        flags.setdefault('role_permissions_mode', 'full')
        return _run(
            _make_command(),
            parsed_args=_make_parsed_args(**flags),
            get_environment_return=self._env() if env is None else env,
        )

    def _sent(self, mock_api_cls):
        _, kwargs = mock_api_cls.return_value.update_environment.call_args
        return kwargs

    def test_mode_alone_sends_the_stored_role(self):
        rc, _, stderr, mock_api_cls, _ = self._edit()
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        kwargs = self._sent(mock_api_cls)
        self.assertEqual(kwargs['role_permissions_mode'], 'FULL')
        self.assertEqual(kwargs['role_arn'], _STORED_ROLE)
        mock_api_cls.return_value.get_environment.assert_called_once()

    def test_uppercase_mode_is_covered_too(self):
        _, _, _, mock_api_cls, _ = self._edit(role_permissions_mode='FULL')
        self.assertEqual(self._sent(mock_api_cls)['role_arn'], _STORED_ROLE)

    def test_the_summary_does_not_claim_the_role_changed(self):
        _, stdout, _, _, _ = self._edit()
        self.assertIn('role-permissions-mode: FULL', stdout)
        self.assertNotIn('role-arn', stdout)

    def test_an_explicit_role_wins_and_costs_no_read(self):
        explicit = 'arn:aws:iam::123456789012:role/Explicit'
        _, _, _, mock_api_cls, _ = self._edit(role_arn=explicit)
        self.assertEqual(self._sent(mock_api_cls)['role_arn'], explicit)
        mock_api_cls.return_value.get_environment.assert_not_called()

    def test_scoped_does_not_send_the_role(self):
        _, _, _, mock_api_cls, _ = self._edit(role_permissions_mode='scoped')
        self.assertNotIn('role_arn', self._sent(mock_api_cls))
        mock_api_cls.return_value.get_environment.assert_not_called()

    def test_other_edits_do_not_send_the_role(self):
        _, _, _, mock_api_cls, _ = self._edit(
            role_permissions_mode=None,
            auto_promote='enable',
        )
        self.assertNotIn('role_arn', self._sent(mock_api_cls))

    def test_an_environment_without_a_role_is_sent_unchanged(self):
        rc, _, _, mock_api_cls, _ = self._edit(env=self._env(role=None))
        self.assertEqual(rc, 0)
        kwargs = self._sent(mock_api_cls)
        self.assertEqual(kwargs['role_permissions_mode'], 'FULL')
        self.assertNotIn('role_arn', kwargs)

    def test_it_shares_the_one_environment_read(self):
        env = self._env(
            Backend={'Database': {'BackupRetentionDays': 7}},
        )
        _, _, _, mock_api_cls, _ = self._edit(
            env=env,
            backup_retention_days='14',
        )
        self.assertEqual(self._sent(mock_api_cls)['role_arn'], _STORED_ROLE)
        self.assertEqual(
            mock_api_cls.return_value.get_environment.call_count,
            1,
        )

    def test_the_interactive_picker_carries_it_too(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {
                    r for r in items if r.startswith('role-permissions-mode')
                }
            return {'full'}

        rc, stdout, _, api = TestInteractiveFlow()._run_interactive(
            fake_select,
            get_environment_return=self._env(),
        )
        self.assertEqual(rc, 0)
        _, kwargs = api.update_environment.call_args
        self.assertEqual(kwargs['role_permissions_mode'], 'FULL')
        self.assertEqual(kwargs['role_arn'], _STORED_ROLE)
        self.assertEqual(api.get_environment.call_count, 1)
        self.assertNotIn('role-arn:', stdout)


if __name__ == '__main__':
    unittest.main()


class TestStructuredOutput(unittest.TestCase):
    """``--output`` / ``--query`` print one document of the settings sent,
    keyed by option name, instead of the settings summary."""

    def _run_json(self, **arg_kwargs):
        session = _make_session()
        # A real session resolves an unset ``output`` config to None.
        session.get_config_variable.return_value = None
        return _run(
            _make_command(session),
            parsed_args=_make_parsed_args(**arg_kwargs),
            parsed_globals=_make_parsed_globals(output='json'),
        )

    def test_json_document_lists_each_setting_sent(self):
        rc, stdout, stderr, _, _ = self._run_json(
            env='staging',
            auto_promote='disable',
            access_log_cwl_sampling_rate='25',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout),
            {
                'AppName': 'my-app',
                'EnvironmentName': 'staging',
                'Changes': {
                    'auto-promote': 'disable',
                    'access-log-cwl-sampling-rate': 25,
                },
            },
        )
        self.assertNotIn('Updated environment', stdout + stderr)

    def test_query_selects_from_the_document(self):
        import jmespath

        session = _make_session()
        session.get_config_variable.return_value = None
        globals_ = _make_parsed_globals(output='json')
        globals_.query = jmespath.compile('Changes."auto-promote"')
        rc, stdout, _, _, _ = _run(
            _make_command(session),
            parsed_args=_make_parsed_args(auto_promote='enable'),
            parsed_globals=globals_,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout), 'enable')
