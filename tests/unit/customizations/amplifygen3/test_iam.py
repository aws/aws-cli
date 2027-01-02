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
import io
import json
import unittest
from unittest.mock import MagicMock, call, patch

import botocore.exceptions as botocore_exceptions
import pytest

from awscli.customizations.amplifygen3.constants import SERVICE_PRINCIPAL
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyQuotaExceededError,
    AuthError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    SERVICE_NOT_AUTHORIZED_RC,
    SERVICE_QUOTA_RC,
)
from awscli.customizations.amplifygen3.iam import (
    _build_role_name,
    create_iam_role_for_env,
    create_iam_roles,
    delete_iam_role_for_env,
)


# Disable the IAM propagation wait for every test in this module so the
# create_iam_roles tests don't sleep 15s each. The TestIamPropagationWait
# class re-enables it explicitly via patch.dict to verify the wait behavior.
@pytest.fixture(autouse=True)
def _skip_iam_propagation_wait(monkeypatch):
    monkeypatch.setenv('AWS_AMPLIFY_SKIP_IAM_PROPAGATION_WAIT', '1')


# Fixed role names used throughout the test module. Tests patch
# _build_role_name to return these predictable values so assertions
# on IAM API calls remain deterministic.
_PROD_ROLE = 'Amplify-proj-production-role-aabbccdd'
_PREVIEW_ROLE = 'Amplify-proj-preview-role-eeff0011'
_MYAPP_PROD_ROLE = 'Amplify-myapp-production-role-22334455'
_MYAPP_PREVIEW_ROLE = 'Amplify-myapp-preview-role-66778899'


def _client_error(code):
    return botocore_exceptions.ClientError(
        {'Error': {'Code': code, 'Message': code}}, 'operation'
    )


def _no_such_entity():
    return _client_error('NoSuchEntity')


def _role_quota_error():
    """IAM's CreateRole error when the account is at its roles quota."""
    return botocore_exceptions.ClientError(
        {
            'Error': {
                'Type': 'Sender',
                'Code': 'LimitExceeded',
                'Message': 'Cannot exceed quota for RolesPerAccount: 1200',
            },
            'ResponseMetadata': {
                'HTTPStatusCode': 409,
                'RequestId': 'req-quota',
            },
        },
        'CreateRole',
    )


_TAG_ROLE_DENIED_MESSAGE = (
    'User: arn:aws:sts::123456789012:assumed-role/Dev/dev is not '
    'authorized to perform: iam:TagRole on resource: '
    f'arn:aws:iam::123456789012:role/{_PROD_ROLE} because no '
    'identity-based policy allows the iam:TagRole action'
)


def _tag_role_denied_error():
    """IAM's CreateRole error for a tagged role when the caller lacks
    iam:TagRole."""
    return botocore_exceptions.ClientError(
        {
            'Error': {
                'Type': 'Sender',
                'Code': 'AccessDenied',
                'Message': _TAG_ROLE_DENIED_MESSAGE,
            },
            'ResponseMetadata': {
                'HTTPStatusCode': 403,
                'RequestId': 'req-tag-role',
            },
        },
        'CreateRole',
    )


def _proj_role_names():
    """Return a side_effect callable for _build_role_name that yields the
    fixed prod/preview role names for 'proj'."""
    names = iter([_PROD_ROLE, _PREVIEW_ROLE])
    return lambda *args, **kwargs: next(names)


def _myapp_role_names():
    """Return a side_effect callable for _build_role_name that yields the
    fixed prod/preview role names for 'myapp'."""
    names = iter([_MYAPP_PROD_ROLE, _MYAPP_PREVIEW_ROLE])
    return lambda *args, **kwargs: next(names)


# Account ID the mocked STS GetCallerIdentity returns, used to scope the
# trust policy's aws:SourceAccount / aws:SourceArn conditions.
_ACCOUNT_ID = '123456789012'


def _make_session(get_role_side_effect=None, create_role_side_effect=None):
    """Build a mock session + iam client.

    By default, both roles are treated as missing (get_role raises
    NoSuchEntity) and create_role succeeds with the fixed role names.

    ``session.create_client`` is dispatched by service name: ``'iam'``
    returns the IAM mock, ``'sts'`` returns an STS mock whose
    ``get_caller_identity`` reports ``_ACCOUNT_ID`` for the trust policy.
    """
    mock_iam = MagicMock()

    if get_role_side_effect is None:
        mock_iam.get_role.side_effect = [_no_such_entity(), _no_such_entity()]
    else:
        mock_iam.get_role.side_effect = get_role_side_effect

    if create_role_side_effect is None:
        mock_iam.create_role.side_effect = [
            {'Role': {'Arn': f'arn:aws:iam::123:role/{_PROD_ROLE}'}},
            {'Role': {'Arn': f'arn:aws:iam::123:role/{_PREVIEW_ROLE}'}},
        ]
    else:
        mock_iam.create_role.side_effect = create_role_side_effect

    mock_sts = MagicMock()
    mock_sts.get_caller_identity.return_value = {'Account': _ACCOUNT_ID}

    def _create_client(service_name, **kwargs):
        if service_name == 'sts':
            return mock_sts
        return mock_iam

    mock_session = MagicMock()
    mock_session.create_client.side_effect = _create_client
    # The region the user configured: where the service places the
    # environment, so the region in the trust policy's SourceArn.
    mock_session.get_config_variable.return_value = 'us-east-2'
    return mock_session, mock_iam


class TestBuildRoleName(unittest.TestCase):
    """Tests for the :func:`_build_role_name` naming convention."""

    def test_format_matches_convention(self):
        name = _build_role_name('myapp', 'staging')
        self.assertTrue(name.startswith('Amplify-'))
        self.assertIn('-role-', name)

    def test_fits_within_64_char_iam_limit(self):
        # Use max-length inputs to verify the hard limit is respected.
        long_app = 'a' * 50
        long_env = 'b' * 50
        name = _build_role_name(long_app, long_env)
        self.assertLessEqual(len(name), 64)

    def test_app_truncated_to_18_chars(self):
        name = _build_role_name('a' * 30, 'env')
        parts = name.split('-')
        # Format: Amplify - <app> - <env> - role - <hash>
        app_part = parts[1]
        self.assertEqual(len(app_part), 18)

    def test_env_truncated_to_16_chars(self):
        name = _build_role_name('proj', 'e' * 30)
        parts = name.split('-')
        env_part = parts[2]
        self.assertEqual(len(env_part), 16)

    def test_hash_suffix_is_8_chars(self):
        name = _build_role_name('proj', 'prod')
        hash_part = name.split('-')[-1]
        self.assertEqual(len(hash_part), 8)

    def test_hash_is_non_deterministic(self):
        """Each call produces a unique role name (random hash)."""
        self.assertNotEqual(
            _build_role_name('proj', 'prod'),
            _build_role_name('proj', 'prod'),
        )

    def test_short_name_not_padded(self):
        name = _build_role_name('p', 'e')
        parts = name.split('-')
        self.assertEqual(parts[1], 'p')
        self.assertEqual(parts[2], 'e')

    def test_prefix_is_amplify(self):
        name = _build_role_name('proj', 'prod')
        self.assertTrue(name.startswith('Amplify-'))

    def test_worst_case_length_leaves_headroom(self):
        """The format budgets 7 + 1 + 18 + 1 + 16 + 6 + 8 = 57 characters,
        so a max-length name keeps 7 characters of slack under IAM's 64."""
        name = _build_role_name('a' * 50, 'b' * 50)
        self.assertEqual(len(name), 57)


class TestAssumeRolePolicy(unittest.TestCase):
    """The trust policy sent to CreateRole names exactly one principal.

    The one statement grants ``sts:AssumeRole`` to the stage's service
    principal and nothing else. Asserted on the document actually passed to
    ``create_role`` rather than on the module constant so a future refactor
    that stops sending it is caught too.
    """

    def setUp(self):
        self._patch = patch(
            'awscli.customizations.amplifygen3.iam._build_role_name',
            side_effect=_proj_role_names(),
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def _sent_policy(self):
        session, iam = _make_session()
        create_iam_roles(session, 'proj')
        document = iam.create_role.call_args_list[0].kwargs[
            'AssumeRolePolicyDocument'
        ]
        return json.loads(document)

    def test_the_source_arn_names_the_region_given(self):
        session, iam = _make_session()
        create_iam_roles(session, 'proj', region_name='eu-west-1')
        document = json.loads(
            iam.create_role.call_args_list[0].kwargs[
                'AssumeRolePolicyDocument'
            ]
        )
        source_arn = document['Statement'][0]['Condition']['ArnEquals'][
            'aws:SourceArn'
        ]
        self.assertTrue(
            source_arn.startswith('arn:aws:amplifygen3:eu-west-1:'),
            source_arn,
        )

    def test_the_source_arn_names_the_configured_region_when_none_is_given(
        self,
    ):
        session, iam = _make_session()
        session.get_config_variable.return_value = 'ap-southeast-2'
        create_iam_roles(session, 'proj')
        document = json.loads(
            iam.create_role.call_args_list[0].kwargs[
                'AssumeRolePolicyDocument'
            ]
        )
        source_arn = document['Statement'][0]['Condition']['ArnEquals'][
            'aws:SourceArn'
        ]
        self.assertTrue(
            source_arn.startswith('arn:aws:amplifygen3:ap-southeast-2:'),
            source_arn,
        )

    def test_no_region_anywhere_fails_before_any_role_is_created(self):
        session, iam = _make_session()
        session.get_config_variable.return_value = None
        with self.assertRaises(ValidationError):
            create_iam_roles(session, 'proj')
        iam.create_role.assert_not_called()

    def test_single_statement_trusts_the_service_principal(self):
        policy = self._sent_policy()
        self.assertEqual(policy['Version'], '2012-10-17')
        self.assertEqual(
            policy['Statement'],
            [
                {
                    'Sid': 'AWSAmplifyGen3Service',
                    'Effect': 'Allow',
                    'Principal': {
                        'Service': SERVICE_PRINCIPAL,
                    },
                    'Action': 'sts:AssumeRole',
                    'Condition': {
                        'StringEquals': {
                            'aws:SourceAccount': _ACCOUNT_ID,
                        },
                        'ArnEquals': {
                            'aws:SourceArn': (
                                f'arn:aws:amplifygen3:'
                                f'us-east-2:'
                                f'{_ACCOUNT_ID}:'
                                f'app/proj/environment/production'
                            ),
                        },
                    },
                },
            ],
        )

    def test_condition_scopes_source_account_and_source_arn(self):
        """The statement carries both confused-deputy guards:
        aws:SourceAccount and aws:SourceArn."""
        policy = self._sent_policy()
        condition = policy['Statement'][0]['Condition']
        self.assertEqual(
            condition['StringEquals']['aws:SourceAccount'],
            _ACCOUNT_ID,
        )
        source_arn = condition['ArnEquals']['aws:SourceArn']
        self.assertTrue(source_arn.startswith('arn:aws:amplifygen3:'))
        self.assertIn(f':{_ACCOUNT_ID}:', source_arn)
        self.assertTrue(source_arn.endswith('/environment/production'))

    def test_source_arn_is_scoped_per_environment(self):
        """Each role's aws:SourceArn names its own environment, so the two
        documents differ."""
        session, iam = _make_session()
        create_iam_roles(session, 'proj')
        source_arns = {
            json.loads(c.kwargs['AssumeRolePolicyDocument'])['Statement'][0][
                'Condition'
            ]['ArnEquals']['aws:SourceArn']
            for c in iam.create_role.call_args_list
        }
        self.assertEqual(len(source_arns), 2)
        self.assertTrue(
            any(a.endswith('/environment/production') for a in source_arns)
        )
        self.assertTrue(
            any(a.endswith('/environment/preview') for a in source_arns)
        )

    def test_source_account_is_identical_for_both_environments(self):
        """The aws:SourceAccount condition is the caller's account for both
        roles."""
        session, iam = _make_session()
        create_iam_roles(session, 'proj')
        source_accounts = {
            json.loads(c.kwargs['AssumeRolePolicyDocument'])['Statement'][0][
                'Condition'
            ]['StringEquals']['aws:SourceAccount']
            for c in iam.create_role.call_args_list
        }
        self.assertEqual(source_accounts, {_ACCOUNT_ID})


class TestCreateIamRoles(unittest.TestCase):
    def setUp(self):
        self._patch = patch(
            'awscli.customizations.amplifygen3.iam._build_role_name',
            side_effect=_proj_role_names(),
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def test_both_roles_created_when_none_exist(self):
        session, iam = _make_session()
        create_iam_roles(session, 'proj')

        self.assertEqual(iam.get_role.call_count, 2)
        self.assertEqual(iam.create_role.call_count, 2)
        role_names = [
            c.kwargs['RoleName'] for c in iam.create_role.call_args_list
        ]
        self.assertIn(_PROD_ROLE, role_names)
        self.assertIn(_PREVIEW_ROLE, role_names)

    def test_returns_correct_environment_types(self):
        session, _ = _make_session()
        result = create_iam_roles(session, 'proj')

        env_types = {r['environment_type'] for r in result}
        self.assertEqual(env_types, {'production', 'preview'})

    def test_returns_role_name_in_result(self):
        session, _ = _make_session()
        result = create_iam_roles(session, 'proj')

        prod = next(r for r in result if r['environment_type'] == 'production')
        preview = next(r for r in result if r['environment_type'] == 'preview')
        self.assertEqual(prod['role_name'], _PROD_ROLE)
        self.assertEqual(preview['role_name'], _PREVIEW_ROLE)

    def test_returns_correct_arns_when_created(self):
        session, _ = _make_session()
        result = create_iam_roles(session, 'proj')

        arns = {r['role_arn'] for r in result}
        self.assertIn(f'arn:aws:iam::123:role/{_PROD_ROLE}', arns)
        self.assertIn(f'arn:aws:iam::123:role/{_PREVIEW_ROLE}', arns)

    def test_existing_role_is_reused_without_calling_create(self):
        existing_arn = f'arn:aws:iam::123:role/{_PROD_ROLE}'
        session, iam = _make_session(
            get_role_side_effect=[
                {'Role': {'Arn': existing_arn}},
                _no_such_entity(),
            ],
            create_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PREVIEW_ROLE}'}},
            ],
        )
        result = create_iam_roles(session, 'proj')

        iam.get_role.assert_any_call(RoleName=_PROD_ROLE)
        created_role_names = [
            c.kwargs['RoleName'] for c in iam.create_role.call_args_list
        ]
        self.assertNotIn(_PROD_ROLE, created_role_names)
        self.assertIn(_PREVIEW_ROLE, created_role_names)

        prod = next(r for r in result if r['environment_type'] == 'production')
        self.assertEqual(prod['role_arn'], existing_arn)

    def test_existing_role_reuse_emits_warning(self):
        session, _ = _make_session(
            get_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PROD_ROLE}'}},
                _no_such_entity(),
            ],
            create_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PREVIEW_ROLE}'}},
            ],
        )
        with self.assertLogs(
            'awscli.customizations.amplifygen3.iam', level='WARNING'
        ) as log:
            create_iam_roles(session, 'proj')
        self.assertTrue(any('already exists' in msg for msg in log.output))

    def test_both_roles_exist_create_role_never_called(self):
        session, iam = _make_session(
            get_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PROD_ROLE}'}},
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PREVIEW_ROLE}'}},
            ],
            create_role_side_effect=[],
        )
        result = create_iam_roles(session, 'proj')

        iam.create_role.assert_not_called()
        self.assertEqual(len(result), 2)

    def test_non_not_found_error_from_get_role_raises_amplify_error(self):
        session, _ = _make_session(
            get_role_side_effect=[_client_error('AccessDenied')],
        )
        with self.assertRaises(AmplifyError) as ctx:
            create_iam_roles(session, 'proj')
        self.assertIn('Failed to check role', str(ctx.exception))

    def test_no_such_entity_exception_shape_form_is_accepted(self):
        """Both the wire code ('NoSuchEntity') and the Smithy shape name
        ('NoSuchEntityException') should be treated as a missing role."""
        session, iam = _make_session(
            get_role_side_effect=[
                _client_error('NoSuchEntityException'),
                _client_error('NoSuchEntityException'),
            ],
        )
        create_iam_roles(session, 'proj')
        self.assertEqual(iam.create_role.call_count, 2)

    def test_create_role_failure_raises_amplify_error(self):
        session, _ = _make_session(
            create_role_side_effect=[_client_error('AccessDenied')],
        )
        with self.assertRaises(AmplifyError) as ctx:
            create_iam_roles(session, 'proj')
        self.assertIn('Failed to create app role', str(ctx.exception))
        # Only the roles quota is a quota error; anything else stays generic.
        self.assertNotIsInstance(ctx.exception, AmplifyQuotaExceededError)
        self.assertEqual(ctx.exception.exit_code, GENERAL_ERROR_RC)

    def test_roles_quota_failure_raises_quota_error(self):
        quota = _role_quota_error()
        session, _ = _make_session(create_role_side_effect=[quota])
        with self.assertRaises(AmplifyQuotaExceededError) as ctx:
            create_iam_roles(session, 'proj')
        error = ctx.exception
        self.assertEqual(error.exit_code, SERVICE_QUOTA_RC)
        self.assertEqual(
            str(error),
            'Failed to create app role: Cannot exceed quota for '
            'RolesPerAccount: 1200',
        )
        self.assertIn('aws amplifygen3 app delete', error.hint)
        self.assertIn('Service Quotas', error.hint)
        self.assertIs(error.retryable, False)
        self.assertEqual(error.wire_code, 'LimitExceeded')
        self.assertEqual(error.request_id, 'req-quota')
        self.assertIs(error.__cause__, quota)

    def test_modeled_quota_code_is_also_a_quota_error(self):
        session, _ = _make_session(
            create_role_side_effect=[_client_error('LimitExceededException')],
        )
        with self.assertRaises(AmplifyQuotaExceededError) as ctx:
            create_iam_roles(session, 'proj')
        self.assertEqual(ctx.exception.exit_code, SERVICE_QUOTA_RC)

    def test_concurrent_create_race_falls_back_to_existing_role(self):
        """Simulates a TOCTOU race: get_role sees the role missing, but
        by the time create_role runs another caller has created it.
        The new role's ARN should be re-fetched and reused without raising.
        """
        raced_arn = f'arn:aws:iam::123:role/{_PROD_ROLE}'
        session, iam = _make_session(
            get_role_side_effect=[
                _no_such_entity(),  # probe before create_role for prod
                {'Role': {'Arn': raced_arn}},  # re-read after conflict
                _no_such_entity(),  # probe before create_role for preview
            ],
            create_role_side_effect=[
                _client_error('EntityAlreadyExists'),
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PREVIEW_ROLE}'}},
            ],
        )
        result = create_iam_roles(session, 'proj')

        prod = next(r for r in result if r['environment_type'] == 'production')
        self.assertEqual(prod['role_arn'], raced_arn)
        self.assertEqual(iam.get_role.call_count, 3)

    def test_concurrent_create_race_exception_shape_form_is_accepted(self):
        raced_arn = f'arn:aws:iam::123:role/{_PROD_ROLE}'
        session, _ = _make_session(
            get_role_side_effect=[
                _no_such_entity(),
                {'Role': {'Arn': raced_arn}},
                _no_such_entity(),
            ],
            create_role_side_effect=[
                _client_error('EntityAlreadyExistsException'),
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PREVIEW_ROLE}'}},
            ],
        )
        result = create_iam_roles(session, 'proj')

        prod = next(r for r in result if r['environment_type'] == 'production')
        self.assertEqual(prod['role_arn'], raced_arn)

    def test_race_followed_by_get_role_failure_raises_amplify_error(self):
        """If create_role raises EntityAlreadyExists but the follow-up
        get_role also fails, the original create_role error surfaces.
        """
        session, _ = _make_session(
            get_role_side_effect=[
                _no_such_entity(),
                _client_error('AccessDenied'),
            ],
            create_role_side_effect=[_client_error('EntityAlreadyExists')],
        )
        with self.assertRaises(AmplifyError) as ctx:
            create_iam_roles(session, 'proj')
        self.assertIn('Failed to check role', str(ctx.exception))

    def test_region_name_passed_to_iam_client(self):
        session, _ = _make_session()
        create_iam_roles(session, 'proj', region_name='us-west-2')
        session.create_client.assert_any_call('iam', region_name='us-west-2')

    def test_role_names_use_app_name(self):
        self._patch.stop()
        with patch(
            'awscli.customizations.amplifygen3.iam._build_role_name',
            side_effect=_myapp_role_names(),
        ):
            session, iam = _make_session(
                create_role_side_effect=[
                    {
                        'Role': {
                            'Arn': f'arn:aws:iam::123:role/{_MYAPP_PROD_ROLE}'
                        }
                    },
                    {
                        'Role': {
                            'Arn': f'arn:aws:iam::123:role/{_MYAPP_PREVIEW_ROLE}'
                        }
                    },
                ]
            )
            create_iam_roles(session, 'myapp')

        role_names = [
            c.kwargs['RoleName'] for c in iam.create_role.call_args_list
        ]
        self.assertIn(_MYAPP_PROD_ROLE, role_names)
        self.assertIn(_MYAPP_PREVIEW_ROLE, role_names)
        # Restart the patch for teardown
        self._patch.start()

    def test_power_user_access_attached_to_both_roles(self):
        session, iam = _make_session()
        create_iam_roles(session, 'proj')

        self.assertEqual(iam.attach_role_policy.call_count, 2)
        expected_calls = [
            call(
                RoleName=_PROD_ROLE,
                PolicyArn='arn:aws:iam::aws:policy/PowerUserAccess',
            ),
            call(
                RoleName=_PREVIEW_ROLE,
                PolicyArn='arn:aws:iam::aws:policy/PowerUserAccess',
            ),
        ]
        iam.attach_role_policy.assert_has_calls(expected_calls, any_order=True)

    def test_power_user_access_attached_when_role_already_exists(self):
        session, iam = _make_session(
            get_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PROD_ROLE}'}},
                _no_such_entity(),
            ],
            create_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PREVIEW_ROLE}'}},
            ],
        )
        create_iam_roles(session, 'proj')

        self.assertEqual(iam.attach_role_policy.call_count, 2)

    def test_attach_role_policy_failure_raises_amplify_error(self):
        session, iam = _make_session()
        iam.attach_role_policy.side_effect = _client_error('AccessDenied')

        with self.assertRaises(AmplifyError) as ctx:
            create_iam_roles(session, 'proj')
        self.assertIn('Failed to attach PowerUserAccess', str(ctx.exception))


class TestAccountIdReuse(unittest.TestCase):
    """A caller-supplied account_id is reused for the trust policy instead
    of making a second STS GetCallerIdentity call; when omitted, the account
    ID is resolved from STS as a fallback."""

    def setUp(self):
        self._patch = patch(
            'awscli.customizations.amplifygen3.iam._build_role_name',
            side_effect=_proj_role_names(),
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    @staticmethod
    def _requested_services(session):
        return [c.args[0] for c in session.create_client.call_args_list]

    def test_create_iam_roles_reuses_supplied_account_id(self):
        session, iam = _make_session()
        create_iam_roles(session, 'proj', account_id='999988887777')

        # No STS client is created when the account ID is handed in.
        self.assertNotIn('sts', self._requested_services(session))
        # And the supplied value lands in the trust policy.
        source_accounts = {
            json.loads(c.kwargs['AssumeRolePolicyDocument'])['Statement'][0][
                'Condition'
            ]['StringEquals']['aws:SourceAccount']
            for c in iam.create_role.call_args_list
        }
        self.assertEqual(source_accounts, {'999988887777'})

    def test_create_iam_roles_falls_back_to_sts_when_account_id_absent(self):
        session, iam = _make_session()
        create_iam_roles(session, 'proj')

        # STS is consulted for the account ID when none is supplied.
        self.assertIn('sts', self._requested_services(session))
        source_accounts = {
            json.loads(c.kwargs['AssumeRolePolicyDocument'])['Statement'][0][
                'Condition'
            ]['StringEquals']['aws:SourceAccount']
            for c in iam.create_role.call_args_list
        }
        self.assertEqual(source_accounts, {_ACCOUNT_ID})

    def test_create_iam_role_for_env_reuses_supplied_account_id(self):
        session, iam = _make_session(
            get_role_side_effect=[_no_such_entity()],
            create_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PROD_ROLE}'}},
            ],
        )
        create_iam_role_for_env(
            session,
            'proj',
            'staging',
            account_id='999988887777',
        )

        self.assertNotIn('sts', self._requested_services(session))
        policy = json.loads(
            iam.create_role.call_args.kwargs['AssumeRolePolicyDocument']
        )
        condition = policy['Statement'][0]['Condition']
        self.assertEqual(
            condition['StringEquals']['aws:SourceAccount'],
            '999988887777',
        )
        self.assertIn(
            ':999988887777:',
            condition['ArnEquals']['aws:SourceArn'],
        )

    def test_create_iam_role_for_env_falls_back_to_sts(self):
        session, _ = _make_session(
            get_role_side_effect=[_no_such_entity()],
            create_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PROD_ROLE}'}},
            ],
        )
        create_iam_role_for_env(session, 'proj', 'staging')
        self.assertIn('sts', self._requested_services(session))


class TestNoBotocoreProseInMessages(unittest.TestCase):
    """No iam.py message interpolates a raw botocore exception.

    ``str(ClientError)`` renders ``An error occurred (Code) when calling
    the Op operation: ...`` -- the operation-name-and-exception-class
    prose that ``exceptions._no_message_fallback`` already documents as
    the thing to keep away from customers. These paths talk to a bare
    ``iam`` client rather than a ``_TranslatingClient``, so nothing
    upstream strips it; each one must go through ``_error_message``.
    """

    _ROLE_NAME = 'Amplify-myapp-production-role-22334455'
    _PROSE = 'An error occurred'

    def setUp(self):
        # Pin the generated role names so the message assertions below
        # can be exact rather than substring matches.
        self._patch = patch(
            'awscli.customizations.amplifygen3.iam._build_role_name',
            side_effect=_proj_role_names(),
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def _assert_clean(self, exception, expected):
        message = str(exception)
        self.assertNotIn(self._PROSE, message)
        self.assertNotIn('when calling the', message)
        self.assertEqual(message, expected)

    def test_get_role_failure(self):
        session, _ = _make_session(
            get_role_side_effect=[_client_error('AccessDenied')],
        )
        with self.assertRaises(AmplifyError) as ctx:
            create_iam_roles(session, 'proj')
        self._assert_clean(
            ctx.exception,
            f'Failed to check role {_PROD_ROLE}: AccessDenied',
        )

    def test_create_role_failure(self):
        session, _ = _make_session(
            create_role_side_effect=[_client_error('AccessDenied')],
        )
        with self.assertRaises(AmplifyError) as ctx:
            create_iam_roles(session, 'proj')
        self._assert_clean(
            ctx.exception,
            'Failed to create app role: AccessDenied',
        )

    def test_attach_policy_failure(self):
        session, iam = _make_session()
        iam.attach_role_policy.side_effect = _client_error('AccessDenied')
        with self.assertRaises(AmplifyError) as ctx:
            create_iam_roles(session, 'proj')
        self._assert_clean(
            ctx.exception,
            f'Failed to attach PowerUserAccess to role {_PROD_ROLE}: '
            f'AccessDenied',
        )

    def _delete_session(self):
        mock_iam = MagicMock()
        mock_iam.get_role.return_value = {
            'Role': {'Arn': f'arn:aws:iam::123:role/{self._ROLE_NAME}'}
        }
        mock_iam.list_attached_role_policies.return_value = {
            'AttachedPolicies': [
                {'PolicyArn': 'arn:aws:iam::aws:policy/AdministratorAccess'}
            ]
        }
        mock_session = MagicMock()
        mock_session.create_client.return_value = mock_iam
        return mock_session, mock_iam

    def test_detach_policies_failure(self):
        session, iam = self._delete_session()
        iam.list_attached_role_policies.side_effect = _client_error(
            'AccessDenied'
        )
        with self.assertRaises(AmplifyError) as ctx:
            delete_iam_role_for_env(session, self._ROLE_NAME)
        self._assert_clean(
            ctx.exception,
            f'Failed to detach policies from role {self._ROLE_NAME}: '
            f'AccessDenied',
        )

    def test_delete_role_failure(self):
        session, iam = self._delete_session()
        iam.delete_role.side_effect = _client_error('AccessDenied')
        with self.assertRaises(AmplifyError) as ctx:
            delete_iam_role_for_env(session, self._ROLE_NAME)
        self._assert_clean(
            ctx.exception,
            f'Failed to delete role {self._ROLE_NAME}: AccessDenied',
        )


class TestIamPropagationWait(unittest.TestCase):
    def setUp(self):
        # Always patch sleep so tests don't actually wait, regardless of
        # whether the env-var bypass happens to be set in the runner env.
        # The wait sleeps through the progress ticker, so that is where the
        # sleep to patch lives.
        self._sleep_patcher = patch(
            'awscli.customizations.amplifygen3._progress.time.sleep'
        )
        self.mock_sleep = self._sleep_patcher.start()
        self.addCleanup(self._sleep_patcher.stop)

        # Pin the ticker off, so the backoff schedule these tests assert on
        # is one sleep per delay. Not left to the ambient terminal: with the
        # ticker on, a delay is slept in tick-sized slices, so a run under
        # ``pytest -s`` on a TTY would otherwise see a different number of
        # sleeps than a captured one. TestIamPropagationTicker covers the
        # animated path.
        self._ticker_patcher = patch(
            'awscli.customizations.amplifygen3.iam.progress_enabled',
            return_value=False,
        )
        self._ticker_patcher.start()
        self.addCleanup(self._ticker_patcher.stop)

        # Patch _build_role_name for predictable role names.
        self._role_patcher = patch(
            'awscli.customizations.amplifygen3.iam._build_role_name',
            side_effect=_proj_role_names(),
        )
        self._role_patcher.start()
        self.addCleanup(self._role_patcher.stop)

    @staticmethod
    def _power_user_attached():
        return {
            'AttachedPolicies': [
                {'PolicyArn': 'arn:aws:iam::aws:policy/PowerUserAccess'},
            ],
        }

    @staticmethod
    def _no_attached():
        return {'AttachedPolicies': []}

    def test_polls_visibility_and_exits_early_when_visible(self):
        """First probe sees PowerUserAccess on both roles, so no
        retry sleeps run."""
        from awscli.customizations.amplifygen3 import iam as iam_mod

        with patch.dict(iam_mod.os.environ, {}, clear=False):
            iam_mod.os.environ.pop(
                iam_mod._SKIP_PROPAGATION_WAIT_ENV_VAR,
                None,
            )
            session, iam = _make_session()
            iam.list_attached_role_policies.return_value = (
                self._power_user_attached()
            )
            create_iam_roles(session, 'proj')
        # One probe per role, no retry sleeps.
        self.assertEqual(iam.list_attached_role_policies.call_count, 2)
        self.mock_sleep.assert_not_called()

    def test_polls_with_incremental_backoff_until_visible(self):
        """First probe sees the role missing on read plane, second probe
        (after a 1s sleep) sees PowerUserAccess attached."""
        from awscli.customizations.amplifygen3 import iam as iam_mod

        with patch.dict(iam_mod.os.environ, {}, clear=False):
            iam_mod.os.environ.pop(
                iam_mod._SKIP_PROPAGATION_WAIT_ENV_VAR,
                None,
            )
            session, iam = _make_session()
            # First two probes (one per role): empty AttachedPolicies
            # — role exists but attachment hasn't replicated.
            # Next two probes: both visible.
            iam.list_attached_role_policies.side_effect = [
                self._no_attached(),
                self._no_attached(),
                self._power_user_attached(),
                self._power_user_attached(),
            ]
            create_iam_roles(session, 'proj')
        # Two probe rounds (4 calls) and exactly one retry sleep of 1s.
        self.assertEqual(iam.list_attached_role_policies.call_count, 4)
        self.assertEqual(self.mock_sleep.call_count, 1)
        self.assertEqual(self.mock_sleep.call_args.args[0], 1)

    def test_treats_no_such_entity_as_not_visible_yet(self):
        """get_role-style NoSuchEntity from list_attached_role_policies
        means the role hasn't replicated yet — keep polling, don't fail."""
        from awscli.customizations.amplifygen3 import iam as iam_mod

        with patch.dict(iam_mod.os.environ, {}, clear=False):
            iam_mod.os.environ.pop(
                iam_mod._SKIP_PROPAGATION_WAIT_ENV_VAR,
                None,
            )
            session, iam = _make_session()
            iam.list_attached_role_policies.side_effect = [
                _no_such_entity(),
                _no_such_entity(),
                self._power_user_attached(),
                self._power_user_attached(),
            ]
            create_iam_roles(session, 'proj')
        self.assertEqual(iam.list_attached_role_policies.call_count, 4)
        self.assertEqual(self.mock_sleep.call_count, 1)

    def test_warns_when_budget_exhausted(self):
        """If every probe returns not-visible, log a warning and proceed
        rather than raise."""
        from awscli.customizations.amplifygen3 import iam as iam_mod

        with patch.dict(iam_mod.os.environ, {}, clear=False):
            iam_mod.os.environ.pop(
                iam_mod._SKIP_PROPAGATION_WAIT_ENV_VAR,
                None,
            )
            session, iam = _make_session()
            iam.list_attached_role_policies.return_value = self._no_attached()
            with self.assertLogs(
                'awscli.customizations.amplifygen3.iam',
                level='WARNING',
            ) as log:
                create_iam_roles(session, 'proj')
        self.assertTrue(any('not visible' in msg for msg in log.output))
        # 6 probe rounds total (initial + 5 retries) × 2 roles = 12 calls,
        # and 5 retry sleeps summing to 15s.
        self.assertEqual(iam.list_attached_role_policies.call_count, 12)
        self.assertEqual(self.mock_sleep.call_count, 5)
        self.assertEqual(
            sum(c.args[0] for c in self.mock_sleep.call_args_list),
            15,
        )

    def test_skips_wait_when_all_roles_already_existed(self):
        session, iam = _make_session(
            get_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PROD_ROLE}'}},
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PREVIEW_ROLE}'}},
            ],
        )
        create_iam_roles(session, 'proj')
        self.mock_sleep.assert_not_called()
        # No visibility probes either when nothing was freshly created.
        iam.list_attached_role_policies.assert_not_called()

    def test_env_var_disables_wait(self):
        with patch.dict(
            'awscli.customizations.amplifygen3.iam.os.environ',
            {'AWS_AMPLIFY_SKIP_IAM_PROPAGATION_WAIT': '1'},
            clear=False,
        ):
            session, iam = _make_session()
            create_iam_roles(session, 'proj')
        self.mock_sleep.assert_not_called()
        iam.list_attached_role_policies.assert_not_called()

    def test_unexpected_error_from_probe_propagates(self):
        """A non-NoSuchEntity error from list_attached_role_policies
        (e.g. AccessDenied) propagates instead of burning the budget."""
        from awscli.customizations.amplifygen3 import iam as iam_mod

        with patch.dict(iam_mod.os.environ, {}, clear=False):
            iam_mod.os.environ.pop(
                iam_mod._SKIP_PROPAGATION_WAIT_ENV_VAR,
                None,
            )
            session, iam = _make_session()
            iam.list_attached_role_policies.side_effect = _client_error(
                'AccessDenied'
            )
            with self.assertRaises(
                botocore_exceptions.ClientError,
            ):
                create_iam_roles(session, 'proj')
        # Probe failed on the first call, no retries.
        self.mock_sleep.assert_not_called()


class TestCreateIamRoleForEnv(unittest.TestCase):
    """Tests for :func:`create_iam_role_for_env` (``env create``)."""

    _ROLE_NAME = 'Amplify-myapp-staging-role-abcd1234'
    _ROLE_ARN = f'arn:aws:iam::123:role/{_ROLE_NAME}'

    def setUp(self):
        self._patch = patch(
            'awscli.customizations.amplifygen3.iam._build_role_name',
            return_value=self._ROLE_NAME,
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def test_creates_role_attaches_power_user_and_returns_dict(self):
        mock_iam = MagicMock()
        mock_iam.get_role.side_effect = _no_such_entity()
        mock_iam.create_role.return_value = {'Role': {'Arn': self._ROLE_ARN}}
        session = MagicMock()
        session.create_client.return_value = mock_iam

        result = create_iam_role_for_env(
            session,
            'myapp',
            'staging',
            region_name='us-west-2',
            account_id="999988887777",
        )

        self.assertEqual(
            result, {'role_name': self._ROLE_NAME, 'role_arn': self._ROLE_ARN}
        )
        session.create_client.assert_called_once_with(
            'iam', region_name='us-west-2'
        )
        mock_iam.create_role.assert_called_once()
        self.assertEqual(
            mock_iam.create_role.call_args.kwargs['RoleName'], self._ROLE_NAME
        )
        mock_iam.attach_role_policy.assert_called_once_with(
            RoleName=self._ROLE_NAME,
            PolicyArn='arn:aws:iam::aws:policy/PowerUserAccess',
        )
        mock_iam.acquire_role.assert_not_called()

    def test_roles_quota_failure_raises_quota_error(self):
        # `env create` makes one role; at the roles quota it fails the same
        # way `create` does, before attaching anything.
        mock_iam = MagicMock()
        mock_iam.get_role.side_effect = _no_such_entity()
        mock_iam.create_role.side_effect = _role_quota_error()
        session = MagicMock()
        session.create_client.return_value = mock_iam

        with self.assertRaises(AmplifyQuotaExceededError) as ctx:
            create_iam_role_for_env(
                session,
                'myapp',
                'staging',
                region_name='us-west-2',
                account_id='999988887777',
            )

        self.assertEqual(ctx.exception.exit_code, SERVICE_QUOTA_RC)
        self.assertIn('Service Quotas', ctx.exception.hint)
        mock_iam.attach_role_policy.assert_not_called()
        mock_iam.delete_role.assert_not_called()


class TestRoleTags(unittest.TestCase):
    """``--tags`` reaches ``CreateRole`` as IAM's ``Tags`` list, only for
    the roles a call creates.
    """

    _TAGS = {'team': 'web', 'stage': 'qa'}
    _ROLE_TAGS = [
        {'Key': 'team', 'Value': 'web'},
        {'Key': 'stage', 'Value': 'qa'},
    ]

    def setUp(self):
        self._patch = patch(
            'awscli.customizations.amplifygen3.iam._build_role_name',
            side_effect=_proj_role_names(),
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def _sent_tags(self, iam):
        return [c.kwargs.get('Tags') for c in iam.create_role.call_args_list]

    def test_both_app_roles_are_tagged(self):
        session, iam = _make_session()
        create_iam_roles(session, 'proj', tags=self._TAGS)
        self.assertEqual(
            self._sent_tags(iam), [self._ROLE_TAGS, self._ROLE_TAGS]
        )

    def test_no_tags_member_without_tags(self):
        session, iam = _make_session()
        create_iam_roles(session, 'proj')
        self.assertEqual(self._sent_tags(iam), [None, None])

    def test_no_tags_member_for_an_empty_map(self):
        session, iam = _make_session()
        create_iam_roles(session, 'proj', tags={})
        self.assertEqual(self._sent_tags(iam), [None, None])

    def test_a_reused_role_is_not_tagged(self):
        session, iam = _make_session(
            get_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PROD_ROLE}'}},
                _no_such_entity(),
            ],
            create_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PREVIEW_ROLE}'}},
            ],
        )
        create_iam_roles(session, 'proj', tags=self._TAGS)
        self.assertEqual(iam.create_role.call_count, 1)
        self.assertEqual(
            iam.create_role.call_args.kwargs['RoleName'], _PREVIEW_ROLE
        )
        self.assertEqual(self._sent_tags(iam), [self._ROLE_TAGS])

    def test_the_env_role_is_tagged(self):
        session, iam = _make_session(
            get_role_side_effect=[_no_such_entity()],
            create_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PROD_ROLE}'}},
            ],
        )
        create_iam_role_for_env(
            session, 'proj', 'staging', account_id=_ACCOUNT_ID, tags=self._TAGS
        )
        self.assertEqual(self._sent_tags(iam), [self._ROLE_TAGS])

    def test_fifty_tags_are_allowed(self):
        session, iam = _make_session()
        create_iam_roles(
            session, 'proj', tags={f'k{i}': 'v' for i in range(50)}
        )
        self.assertEqual(len(iam.create_role.call_args.kwargs['Tags']), 50)

    def test_missing_tag_role_permission_gets_its_own_hint(self):
        denied = _tag_role_denied_error()
        for create in (
            lambda session: create_iam_roles(session, 'proj', tags=self._TAGS),
            lambda session: create_iam_role_for_env(
                session,
                'proj',
                'staging',
                account_id=_ACCOUNT_ID,
                tags=self._TAGS,
            ),
        ):
            session, iam = _make_session(create_role_side_effect=[denied])
            with self.assertRaises(AuthError) as caught:
                create(session)
            error = caught.exception
            self.assertEqual(
                str(error),
                f'Failed to create app role: {_TAG_ROLE_DENIED_MESSAGE}',
            )
            self.assertIn('iam:TagRole', error.hint)
            self.assertIn('without --tags', error.hint)
            self.assertIs(error.retryable, False)
            self.assertEqual(error.exit_code, SERVICE_NOT_AUTHORIZED_RC)
            self.assertEqual(error.request_id, 'req-tag-role')
            self.assertIs(error.__cause__, denied)
            # IAM denied the whole call, so there is no role to delete.
            self.assertEqual(iam.create_role.call_count, 1)
            iam.delete_role.assert_not_called()

    def test_other_access_denied_with_tags_stays_generic(self):
        session, _ = _make_session(
            create_role_side_effect=[_client_error('AccessDenied')],
        )
        with self.assertRaises(AmplifyError) as caught:
            create_iam_roles(session, 'proj', tags=self._TAGS)
        self.assertNotIsInstance(caught.exception, AuthError)
        self.assertIsNone(caught.exception.hint)

    def test_tag_role_hint_needs_tags_to_have_been_sent(self):
        session, _ = _make_session(
            create_role_side_effect=[_tag_role_denied_error()],
        )
        with self.assertRaises(AmplifyError) as caught:
            create_iam_roles(session, 'proj')
        self.assertNotIsInstance(caught.exception, AuthError)
        self.assertIsNone(caught.exception.hint)


class TestDeleteIamRoleForEnv(unittest.TestCase):
    """Tests for :func:`delete_iam_role_for_env`."""

    _ROLE_NAME = 'Amplify-myapp-staging-role-abcd1234'

    def _make_iam_session(self, role_exists=True):
        mock_iam = MagicMock()
        if role_exists:
            mock_iam.get_role.return_value = {
                'Role': {'Arn': f'arn:aws:iam::123:role/{self._ROLE_NAME}'}
            }
            mock_iam.list_attached_role_policies.return_value = {
                'AttachedPolicies': [
                    {
                        'PolicyArn': 'arn:aws:iam::aws:policy/AdministratorAccess'
                    }
                ]
            }
        else:
            mock_iam.get_role.side_effect = _no_such_entity()
        mock_session = MagicMock()
        mock_session.create_client.return_value = mock_iam
        return mock_session, mock_iam

    def test_returns_true_when_role_exists_and_deleted(self):
        session, _ = self._make_iam_session(role_exists=True)
        result = delete_iam_role_for_env(session, self._ROLE_NAME)
        self.assertTrue(result)

    def test_returns_false_when_role_does_not_exist(self):
        session, _ = self._make_iam_session(role_exists=False)
        result = delete_iam_role_for_env(session, self._ROLE_NAME)
        self.assertFalse(result)

    def test_detaches_policies_before_deleting(self):
        session, iam = self._make_iam_session(role_exists=True)
        delete_iam_role_for_env(session, self._ROLE_NAME)
        iam.detach_role_policy.assert_called_once_with(
            RoleName=self._ROLE_NAME,
            PolicyArn='arn:aws:iam::aws:policy/AdministratorAccess',
        )

    def test_delete_role_called_with_correct_name(self):
        session, iam = self._make_iam_session(role_exists=True)
        delete_iam_role_for_env(session, self._ROLE_NAME)
        iam.delete_role.assert_called_once_with(RoleName=self._ROLE_NAME)

    def test_no_delete_call_when_role_missing(self):
        session, iam = self._make_iam_session(role_exists=False)
        delete_iam_role_for_env(session, self._ROLE_NAME)
        iam.delete_role.assert_not_called()

    def test_detach_failure_raises_amplify_error(self):
        session, iam = self._make_iam_session(role_exists=True)
        iam.list_attached_role_policies.side_effect = _client_error(
            'AccessDenied'
        )
        with self.assertRaises(AmplifyError) as ctx:
            delete_iam_role_for_env(session, self._ROLE_NAME)
        self.assertIn('Failed to detach policies', str(ctx.exception))

    def test_delete_role_failure_raises_amplify_error(self):
        session, iam = self._make_iam_session(role_exists=True)
        iam.delete_role.side_effect = _client_error('AccessDenied')
        with self.assertRaises(AmplifyError) as ctx:
            delete_iam_role_for_env(session, self._ROLE_NAME)
        self.assertIn('Failed to delete role', str(ctx.exception))

    def test_region_name_passed_to_iam_client(self):
        session, _ = self._make_iam_session(role_exists=False)
        delete_iam_role_for_env(
            session, self._ROLE_NAME, region_name='eu-west-1'
        )
        session.create_client.assert_called_once_with(
            'iam', region_name='eu-west-1'
        )

    def test_no_policies_attached_still_deletes_role(self):
        session, iam = self._make_iam_session(role_exists=True)
        iam.list_attached_role_policies.return_value = {'AttachedPolicies': []}
        result = delete_iam_role_for_env(session, self._ROLE_NAME)
        self.assertTrue(result)
        iam.delete_role.assert_called_once()


class TestCreateIamRolesRollback(unittest.TestCase):
    """A failure part-way through :func:`create_iam_roles` deletes the roles
    that call created, so none are orphaned, then re-raises the original
    error. Reused roles are never deleted."""

    _POLICY = 'arn:aws:iam::aws:policy/PowerUserAccess'

    def setUp(self):
        self._patch = patch(
            'awscli.customizations.amplifygen3.iam._build_role_name',
            side_effect=_proj_role_names(),
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def _attached(self, iam):
        iam.list_attached_role_policies.return_value = {
            'AttachedPolicies': [{'PolicyArn': self._POLICY}],
        }

    def _deleted(self, iam):
        return [c.kwargs['RoleName'] for c in iam.delete_role.call_args_list]

    def test_second_create_role_failure_deletes_the_first_role(self):
        # Production is created and preview's CreateRole fails: production
        # is deleted, not left behind.
        session, iam = _make_session(
            create_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PROD_ROLE}'}},
                _client_error('LimitExceeded'),
            ]
        )
        self._attached(iam)
        with self.assertRaises(AmplifyError) as raised:
            create_iam_roles(session, 'proj')
        self.assertIn('LimitExceeded', str(raised.exception))
        iam.detach_role_policy.assert_called_once_with(
            RoleName=_PROD_ROLE,
            PolicyArn=self._POLICY,
        )
        self.assertEqual(self._deleted(iam), [_PROD_ROLE])

    def test_attach_failure_on_the_second_role_deletes_both(self):
        session, iam = _make_session()
        self._attached(iam)
        iam.attach_role_policy.side_effect = [
            None,
            _client_error('AccessDenied'),
        ]
        with self.assertRaises(AmplifyError) as raised:
            create_iam_roles(session, 'proj')
        self.assertIn('PowerUserAccess', str(raised.exception))
        self.assertEqual(self._deleted(iam), [_PROD_ROLE, _PREVIEW_ROLE])

    def test_ctrl_c_during_the_propagation_wait_deletes_both(self):
        session, iam = _make_session()
        self._attached(iam)
        with patch(
            'awscli.customizations.amplifygen3.iam._wait_for_role_visibility',
            side_effect=KeyboardInterrupt,
        ):
            with self.assertRaises(KeyboardInterrupt):
                create_iam_roles(session, 'proj')
        self.assertEqual(self._deleted(iam), [_PROD_ROLE, _PREVIEW_ROLE])

    def test_a_reused_role_is_never_deleted(self):
        # Production's name already exists (reused); preview's CreateRole
        # fails, so this call created nothing to roll back.
        session, iam = _make_session(
            get_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PROD_ROLE}'}},
                _no_such_entity(),
            ],
            create_role_side_effect=[_client_error('LimitExceeded')],
        )
        with self.assertRaises(AmplifyError):
            create_iam_roles(session, 'proj')
        iam.delete_role.assert_not_called()
        iam.detach_role_policy.assert_not_called()

    def test_a_failed_cleanup_keeps_the_original_error_and_names_the_role(
        self,
    ):
        session, iam = _make_session(
            create_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PROD_ROLE}'}},
                _client_error('LimitExceeded'),
            ]
        )
        self._attached(iam)
        iam.delete_role.side_effect = _client_error('AccessDenied')
        with patch('sys.stderr', new_callable=io.StringIO) as err:
            with self.assertRaises(AmplifyError) as raised:
                create_iam_roles(session, 'proj')
        self.assertIn('LimitExceeded', str(raised.exception))
        self.assertIn(
            f'could not delete IAM role {_PROD_ROLE}', err.getvalue()
        )
        self.assertIn(
            f'aws iam delete-role --role-name {_PROD_ROLE}',
            err.getvalue(),
        )

    def test_the_warning_detaches_the_policy_before_deleting_the_role(self):
        # IAM refuses to delete a role that still has a managed policy
        # attached, so `delete-role` alone would fail on the role we made.
        session, iam = _make_session(
            create_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PROD_ROLE}'}},
                _client_error('LimitExceeded'),
            ]
        )
        self._attached(iam)
        iam.delete_role.side_effect = _client_error('AccessDenied')
        with patch('sys.stderr', new_callable=io.StringIO) as err:
            with self.assertRaises(AmplifyError):
                create_iam_roles(session, 'proj')
        detach = (
            f'aws iam detach-role-policy --role-name {_PROD_ROLE} '
            '--policy-arn arn:aws:iam::aws:policy/PowerUserAccess'
        )
        delete = f'aws iam delete-role --role-name {_PROD_ROLE}'
        self.assertIn(f'{detach} && {delete}', err.getvalue())

    def test_the_error_names_the_roles_it_could_not_delete(self):
        session, iam = _make_session(
            create_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PROD_ROLE}'}},
                _client_error('LimitExceeded'),
            ]
        )
        self._attached(iam)
        iam.delete_role.side_effect = _client_error('AccessDenied')
        with patch('sys.stderr', new_callable=io.StringIO):
            with self.assertRaises(AmplifyError) as raised:
                create_iam_roles(session, 'proj')
        self.assertEqual(raised.exception.left_behind_roles, [_PROD_ROLE])

    def test_an_error_after_a_clean_rollback_names_no_roles(self):
        session, iam = _make_session(
            create_role_side_effect=[
                {'Role': {'Arn': f'arn:aws:iam::123:role/{_PROD_ROLE}'}},
                _client_error('LimitExceeded'),
            ]
        )
        self._attached(iam)
        with self.assertRaises(AmplifyError) as raised:
            create_iam_roles(session, 'proj')
        self.assertFalse(hasattr(raised.exception, 'left_behind_roles'))

    def test_success_deletes_nothing(self):
        session, iam = _make_session()
        create_iam_roles(session, 'proj')
        iam.delete_role.assert_not_called()


class TestCreateIamRoleForEnvRollback(unittest.TestCase):
    """The single-role ``env create`` path cleans up the same way."""

    _ROLE_NAME = 'Amplify-myapp-staging-role-abcd1234'
    _ROLE_ARN = f'arn:aws:iam::123:role/{_ROLE_NAME}'

    def setUp(self):
        self._patch = patch(
            'awscli.customizations.amplifygen3.iam._build_role_name',
            return_value=self._ROLE_NAME,
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def _session(self, role_exists=False):
        iam = MagicMock()
        if role_exists:
            iam.get_role.return_value = {'Role': {'Arn': self._ROLE_ARN}}
        else:
            iam.get_role.side_effect = _no_such_entity()
            iam.create_role.return_value = {'Role': {'Arn': self._ROLE_ARN}}
        iam.list_attached_role_policies.return_value = {'AttachedPolicies': []}
        session = MagicMock()
        session.create_client.return_value = iam
        return session, iam

    def _run(self, session):
        return create_iam_role_for_env(
            session,
            'myapp',
            'staging',
            region_name='us-west-2',
            account_id='999988887777',
        )

    def test_attach_failure_deletes_the_created_role(self):
        session, iam = self._session()
        iam.attach_role_policy.side_effect = _client_error('AccessDenied')
        with self.assertRaises(AmplifyError):
            self._run(session)
        iam.delete_role.assert_called_once_with(RoleName=self._ROLE_NAME)

    def test_ctrl_c_during_the_wait_deletes_the_created_role(self):
        session, iam = self._session()
        with patch(
            'awscli.customizations.amplifygen3.iam._wait_for_role_visibility',
            side_effect=KeyboardInterrupt,
        ):
            with self.assertRaises(KeyboardInterrupt):
                self._run(session)
        iam.delete_role.assert_called_once_with(RoleName=self._ROLE_NAME)

    def test_a_reused_role_is_not_deleted(self):
        session, iam = self._session(role_exists=True)
        iam.attach_role_policy.side_effect = _client_error('AccessDenied')
        with self.assertRaises(AmplifyError):
            self._run(session)
        iam.delete_role.assert_not_called()


if __name__ == '__main__':
    unittest.main()


class TestIamPropagationTicker(unittest.TestCase):
    """The role-visibility wait animates on a terminal, prints a line off one.

    A static "Waiting for IAM role..." line and a silent block read the same
    whether the wait is probing or wedged, so a terminal gets a clock.
    """

    def setUp(self):
        from awscli.customizations.amplifygen3 import iam as iam_mod

        self.iam_mod = iam_mod
        role = patch.object(
            iam_mod,
            '_build_role_name',
            side_effect=_proj_role_names(),
        )
        role.start()
        self.addCleanup(role.stop)
        env = patch.dict(iam_mod.os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        iam_mod.os.environ.pop(iam_mod._SKIP_PROPAGATION_WAIT_ENV_VAR, None)
        # A fake clock that only moves when the code sleeps. Patching sleep
        # alone would leave the ticker spinning against the real clock,
        # busy-drawing frames for the whole backoff -- seconds of CPU and
        # megabytes of captured output per test.
        self.now = [0.0]
        sleep = patch(
            'awscli.customizations.amplifygen3._progress.time.sleep',
            side_effect=lambda seconds: self.now.__setitem__(
                0,
                self.now[0] + seconds,
            ),
        )
        sleep.start()
        self.addCleanup(sleep.stop)
        monotonic = patch(
            'awscli.customizations.amplifygen3._progress.time.monotonic',
            side_effect=lambda: self.now[0],
        )
        monotonic.start()
        self.addCleanup(monotonic.stop)

    @staticmethod
    def _attached():
        return {
            'AttachedPolicies': [
                {'PolicyArn': 'arn:aws:iam::aws:policy/PowerUserAccess'},
            ],
        }

    @staticmethod
    def _not_attached():
        return {'AttachedPolicies': []}

    def _create(self, probes, ticking):
        session, iam = _make_session()
        iam.list_attached_role_policies.side_effect = probes
        with (
            patch.object(
                self.iam_mod,
                'progress_enabled',
                return_value=ticking,
            ),
            patch('sys.stdout', new_callable=io.StringIO) as out,
        ):
            create_iam_roles(session, 'proj')
        return out.getvalue()

    def test_off_a_terminal_the_static_line_is_still_printed(self):
        # A pipe or a CI log gets no redraw, so it needs the plain line to
        # say what is being waited on.
        written = self._create(
            [
                self._not_attached(),
                self._not_attached(),
                self._attached(),
                self._attached(),
            ],
            ticking=False,
        )
        self.assertIn('Waiting for IAM role to become available...', written)

    def test_on_a_terminal_the_line_is_animated_and_then_resolved(self):
        written = self._create(
            [
                self._not_attached(),
                self._not_attached(),
                self._attached(),
                self._attached(),
            ],
            ticking=True,
        )
        # The animated frames carry the same words, redrawn in place, so the
        # static newline-terminated line is not printed twice.
        self.assertNotIn(
            'Waiting for IAM role to become available...\n',
            written,
        )
        self.assertIn('Waiting for IAM role to become available', written)
        # The clock keeps a tenth under ten seconds, so this reads "1.0s".
        self.assertRegex(written, r'IAM role available in [\d.]+s')

    def test_a_role_visible_on_the_first_probe_reports_nothing(self):
        # Nothing was waited for, so there is no pause to explain.
        written = self._create(
            [self._attached(), self._attached()],
            ticking=True,
        )
        self.assertNotIn('IAM role available in', written)
        self.assertNotIn('Waiting for IAM role', written)

    def test_an_error_mid_wait_clears_the_line_before_it_propagates(self):
        # The probe re-raises anything but NoSuchEntity. The error message
        # must not print over a half-drawn spinner frame.
        session, iam = _make_session()
        denied = botocore_exceptions.ClientError(
            {'Error': {'Code': 'AccessDenied', 'Message': 'no'}},
            'ListAttachedRolePolicies',
        )
        iam.list_attached_role_policies.side_effect = [
            self._not_attached(),
            self._not_attached(),
            denied,
        ]
        with (
            patch.object(
                self.iam_mod,
                'progress_enabled',
                return_value=True,
            ),
            patch('sys.stdout', new_callable=io.StringIO) as out,
        ):
            with self.assertRaises(botocore_exceptions.ClientError):
                create_iam_roles(session, 'proj')
        written = out.getvalue()
        self.assertIn('Waiting for IAM role to become available', written)
        # The last thing written is the erase: blanks, then column one.
        self.assertTrue(written.endswith('\r'))
        self.assertEqual(written.rsplit('\r', 2)[-2].strip(), '')

    def test_a_budget_that_runs_out_says_so_on_a_terminal(self):
        # The ticker replaced the static line, so without this the spinner
        # would vanish with no word on why the next call may fail.
        written = self._create(
            [self._not_attached()]
            * 2
            * (len(self.iam_mod._INTER_PROBE_SLEEPS_SECONDS) + 1),
            ticking=True,
        )
        self.assertRegex(
            written,
            r'IAM role not visible yet after [\d.ms ]+; continuing',
        )
        self.assertNotIn('IAM role available in', written)


class TestOnlyAwsErrorsAreWrapped(unittest.TestCase):
    """The IAM helpers wrap AWS errors into ``AmplifyError``, so telemetry
    attributes them by the wire error behind them. Anything else is a CLI
    defect and must escape unwrapped, or it would read as the customer's."""

    def setUp(self):
        self._patch = patch(
            'awscli.customizations.amplifygen3.iam._build_role_name',
            side_effect=_proj_role_names(),
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def test_an_access_denied_is_wrapped_and_keeps_its_cause(self):
        denied = _client_error('AccessDenied')
        session, _ = _make_session(get_role_side_effect=[denied])
        with self.assertRaises(AmplifyError) as ctx:
            create_iam_roles(session, 'proj')
        self.assertIs(ctx.exception.__cause__, denied)

    def test_a_cli_bug_inside_the_call_escapes_unwrapped(self):
        bug = TypeError('unexpected keyword argument')
        session, _ = _make_session(get_role_side_effect=[bug])
        with self.assertRaises(TypeError) as ctx:
            create_iam_roles(session, 'proj')
        self.assertIs(ctx.exception, bug)
