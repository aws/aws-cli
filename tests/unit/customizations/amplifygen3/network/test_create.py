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
"""Unit tests for ``NetworkCreateCommand`` (``aws amplifygen3 network create``).

Coverage:

* Request body -- ``create_network_connector`` is called with the
  correct name / subnet_ids / security_group_ids / role_arn, and no
  VPC id.
* Repeatable flags aggregate into lists -- ``--subnet`` /
  ``--security-group`` values reach ``SubnetIds`` / ``SecurityGroupIds``.
* Validation failures (bad name, malformed subnet/sg, too many
  subnets/sgs, bad operator-role ARN) -> RC 1, no API call.
* ``--watch`` success (poll to ACTIVE -> render resolved config, RC 0)
  and failure (poll to FAILED -> AmplifyError, RC 1).
* ``--watch`` interrupt (KeyboardInterrupt during polling -> RC 130,
  provisioning not cancelled).
* Each service error mapping (ResourceConflictException /
  ServiceQuotaExceededException / BadRequestException /
  AccessDeniedException) surfaced via AmplifyError -> RC 1 with the reason
  on stderr.
* CI vs interactive -- a missing required option is prompted for when
  interactive and proceeds; a headless (``CI`` set) session fails fast
  RC 1 without prompting.
* Operator-role pre-checks -- an ARN in another account, a role that
  does not exist, and a role whose trust policy excludes Amplify each
  fail before ``CreateNetworkConnector``; anything the client cannot
  establish (no STS or ``iam:GetRole`` permission) lets the create
  proceed.
"""

import contextlib
import io
import os
import unittest
from unittest.mock import patch

from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.customizations.amplifygen3.network.create import (
    NetworkCreateCommand,
)
from awscli.customizations.amplifygen3.network.utils import (
    CONNECTOR_SERVICE_PRINCIPAL,
)

# ---------------------------------------------------------------------------
# Constants / fixtures
# ---------------------------------------------------------------------------

_ACCOUNT = '123456789012'
_ROLE_ARN = f'arn:aws:iam::{_ACCOUNT}:role/MyOperatorRole'
_CONNECTOR_ARN = (
    f'arn:aws:amplifygen3:us-west-2:{_ACCOUNT}:network-connector/my-connector'
)

_MODULE = 'awscli.customizations.amplifygen3.network.create'


def _make_session(account=_ACCOUNT):
    """Return a minimal botocore session mock.

    ``create_client('sts')`` yields an STS stub whose
    ``get_caller_identity`` reports *account* so the operator-role
    account-match pre-check passes when the role ARN targets the same
    account.
    """
    from unittest.mock import MagicMock

    session = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {'Account': account}
    session.create_client.return_value = sts
    return session


def _make_command(session=None):
    return NetworkCreateCommand(session or _make_session())


def _make_parsed_args(
    name='my-connector',
    subnet=None,
    security_group=None,
    operator_role_arn=_ROLE_ARN,
    watch=False,
    timeout=None,
    tags=None,
):
    from unittest.mock import MagicMock

    args = MagicMock()
    args.name = name
    # There is no --vpc. Deleting the attribute makes any leftover
    # ``parsed_args.vpc`` read raise AttributeError, as the real argparse
    # Namespace would, instead of returning an auto-created Mock.
    del args.vpc
    args.subnet = ['subnet-0abc1234'] if subnet is None else subnet
    args.security_group = (
        ['sg-0abc1234'] if security_group is None else security_group
    )
    args.operator_role_arn = operator_role_arn
    args.watch = watch
    args.timeout = timeout
    # The map the CLI parsed from --tags, or None when it is absent.
    args.tags = tags
    return args


def _make_parsed_globals(region='us-west-2', endpoint_url=None, output=None):
    from unittest.mock import MagicMock

    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    pg.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    pg.query = None
    pg.color = 'off'
    return pg


def _connector_response(**overrides):
    """A representative ``GetNetworkConnector`` (ACTIVE) response."""
    response = {
        'NetworkConnectorName': 'my-connector',
        'NetworkConnectorArn': _CONNECTOR_ARN,
        'SubnetIds': ['subnet-0abc1234'],
        'SecurityGroupIds': ['sg-0abc1234'],
        'NetworkConnectorRoleArn': _ROLE_ARN,
        'Status': 'ACTIVE',
        'CreatedAt': '2025-01-01T00:00:00Z',
    }
    response.update(overrides)
    return response


# Sentinel to distinguish "omit result" from "pass None explicitly".
_DEFAULT = object()


def _run(
    cmd,
    parsed_args=None,
    parsed_globals=None,
    *,
    create_result=_DEFAULT,
    create_side_effect=None,
    watch_result=_DEFAULT,
    watch_side_effect=None,
    environ=None,
    input_values=None,
):
    """Drive ``cmd._run_main`` with patched collaborators.

    Returns ``(rc, stdout_str, stderr_str, mock_api_cls)``.

    Patches applied (all in the create module namespace):
    * ``AmplifyApiClient`` -- the service client (``create_network_connector``).
    * ``validate_aws_credentials`` -- no-op credential check.
    * ``wait_for_network_connector_create`` -- the ``--watch`` poller.

    The real shape validators, prompting helper, and renderers run
    unpatched so the tests exercise the actual create-path integration.
    ``environ`` defaults to ``{'CI': ''}`` (interactive) so tests are
    deterministic regardless of the ambient environment; pass
    ``{'CI': 'true'}`` to simulate a headless session. ``input_values``
    feeds ``builtins.input`` for interactive-prompt tests.
    """
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with contextlib.ExitStack() as stack:
        mock_api_cls = stack.enter_context(
            patch(f'{_MODULE}.AmplifyApiClient')
        )
        stack.enter_context(patch(f'{_MODULE}.validate_aws_credentials'))
        mock_wait = stack.enter_context(
            patch(f'{_MODULE}.wait_for_network_connector_create')
        )

        api = mock_api_cls.return_value

        if create_side_effect is not None:
            api.create_network_connector.side_effect = create_side_effect
        elif create_result is _DEFAULT:
            api.create_network_connector.return_value = {
                'NetworkConnectorArn': _CONNECTOR_ARN,
                'Status': 'CREATING',
                'CreatedAt': '2025-01-01T00:00:00Z',
            }
        else:
            api.create_network_connector.return_value = create_result

        if watch_side_effect is not None:
            mock_wait.side_effect = watch_side_effect
        elif watch_result is _DEFAULT:
            mock_wait.return_value = _connector_response()
        else:
            mock_wait.return_value = watch_result

        stack.enter_context(
            patch.dict(
                os.environ,
                environ if environ is not None else {'CI': ''},
                clear=False,
            )
        )
        if input_values is not None:
            replies = iter(input_values)
            stack.enter_context(
                patch('builtins.input', lambda *a, **k: next(replies))
            )

        stdout = io.StringIO()
        stderr = io.StringIO()
        stack.enter_context(patch('sys.stdout', stdout))
        stack.enter_context(patch('sys.stderr', stderr))

        rc = cmd._run_main(parsed_args, parsed_globals)

    return rc, stdout.getvalue(), stderr.getvalue(), mock_api_cls


# ---------------------------------------------------------------------------
# Request body
# ---------------------------------------------------------------------------


class TestRequestBody(unittest.TestCase):
    """CreateNetworkConnector receives the parsed inputs."""

    def test_rc_0_on_success_without_watch(self):
        cmd = _make_command()
        rc, _, stderr, _ = _run(cmd)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')

    def test_create_called_once_with_correct_body(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(cmd)
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.create_network_connector.assert_called_once_with(
            name='my-connector',
            subnet_ids=['subnet-0abc1234'],
            security_group_ids=['sg-0abc1234'],
            role_arn=_ROLE_ARN,
            tags=None,
        )

    def test_does_not_read_a_vpc_flag(self):
        # _make_parsed_args deletes ``vpc``, so a leftover
        # ``parsed_args.vpc`` read would surface here as a non-zero RC.
        args = _make_parsed_args()
        self.assertFalse(hasattr(args, 'vpc'))
        cmd = _make_command()
        rc, _, stderr, _ = _run(cmd, parsed_args=args)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')

    def test_success_summary_reports_creating(self):
        """Without --watch, print name / creating.

        The ARN is not printed here: CreateNetworkConnector returns only
        Status. ``network get`` and ``create --watch`` show it from
        GetNetworkConnector.
        """
        cmd = _make_command()
        rc, stdout, _, _ = _run(cmd)
        self.assertEqual(rc, 0)
        self.assertIn('my-connector', stdout)
        self.assertIn('creating', stdout)

    def test_no_watch_does_not_poll(self):
        """Without --watch the poller is never invoked."""
        cmd = _make_command()
        with (
            patch(f'{_MODULE}.AmplifyApiClient'),
            patch(f'{_MODULE}.validate_aws_credentials'),
            patch(f'{_MODULE}.wait_for_network_connector_create') as mock_wait,
            patch.dict(os.environ, {'CI': ''}, clear=False),
        ):
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(_make_parsed_args(), _make_parsed_globals())
            self.assertEqual(rc, 0)
            mock_wait.assert_not_called()

    def test_json_output_passthrough_includes_name(self):
        """--output json emits the connector name."""
        import json

        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd,
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload['NetworkConnectorName'], 'my-connector')
        self.assertEqual(payload['NetworkConnectorArn'], _CONNECTOR_ARN)


# ---------------------------------------------------------------------------
# Repeatable flags aggregate into lists
# ---------------------------------------------------------------------------


class TestRepeatableFlags(unittest.TestCase):
    """Repeated --subnet / --security-group become lists."""

    def test_multiple_subnets_and_security_groups_forwarded(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(
                subnet=['subnet-0abc1234', 'subnet-0def5678'],
                security_group=['sg-0abc1234', 'sg-0def5678'],
            ),
        )
        self.assertEqual(rc, 0)
        _, kwargs = (
            mock_api_cls.return_value.create_network_connector.call_args
        )
        self.assertEqual(
            kwargs['subnet_ids'], ['subnet-0abc1234', 'subnet-0def5678']
        )
        self.assertEqual(
            kwargs['security_group_ids'], ['sg-0abc1234', 'sg-0def5678']
        )

    def test_max_subnets_and_security_groups_accepted(self):
        cmd = _make_command()
        subnets = [f'subnet-{i:08d}' for i in range(16)]
        sgs = [f'sg-{i:08d}' for i in range(5)]
        rc, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(subnet=subnets, security_group=sgs),
        )
        self.assertEqual(rc, 0)
        _, kwargs = (
            mock_api_cls.return_value.create_network_connector.call_args
        )
        self.assertEqual(len(kwargs['subnet_ids']), 16)
        self.assertEqual(len(kwargs['security_group_ids']), 5)


# ---------------------------------------------------------------------------
# Validation failures -> RC 1, no API call
# ---------------------------------------------------------------------------


class TestValidationFailures(unittest.TestCase):
    """client-side shape checks fail before any request is sent."""

    def _assert_rejected(self, parsed_args):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(cmd, parsed_args=parsed_args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertNotEqual(stderr, '')
        api = mock_api_cls.return_value
        self.assertEqual(api.create_network_connector.call_count, 0)
        return stderr

    def test_bad_name_rejected(self):
        self._assert_rejected(_make_parsed_args(name='-bad-'))

    def test_malformed_subnet_rejected(self):
        self._assert_rejected(
            _make_parsed_args(subnet=['subnet-0abc1234', 'not-a-subnet'])
        )

    def test_malformed_security_group_rejected(self):
        self._assert_rejected(
            _make_parsed_args(security_group=['sg-0abc1234', 'nope'])
        )

    def test_too_many_subnets_rejected(self):
        stderr = self._assert_rejected(
            _make_parsed_args(subnet=[f'subnet-{i:08d}' for i in range(17)])
        )
        self.assertIn('16', stderr)

    def test_too_many_security_groups_rejected(self):
        stderr = self._assert_rejected(
            _make_parsed_args(security_group=[f'sg-{i:08d}' for i in range(6)])
        )
        self.assertIn('5', stderr)

    def test_bad_operator_role_arn_rejected(self):
        stderr = self._assert_rejected(
            _make_parsed_args(operator_role_arn='not-an-arn')
        )
        self.assertIn('--operator-role-arn', stderr)

    def test_stdout_empty_on_validation_failure(self):
        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd, parsed_args=_make_parsed_args(name='-bad-')
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# --watch success / failure / interrupt
# ---------------------------------------------------------------------------


class TestWatchSuccess(unittest.TestCase):
    """Poll to ACTIVE, render resolved config, RC 0."""

    def test_rc_0_and_renders_active_config(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(watch=True),
            watch_result=_connector_response(),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        # The resolved-config view (network get renderer) is emitted.
        self.assertIn('my-connector', stdout)
        self.assertIn('ACTIVE', stdout)
        self.assertIn('subnet-0abc1234', stdout)
        self.assertNotIn('VPC:', stdout)

    def test_watch_polls_after_create(self):
        cmd = _make_command()
        with (
            patch(f'{_MODULE}.AmplifyApiClient') as mock_api_cls,
            patch(f'{_MODULE}.validate_aws_credentials'),
            patch(f'{_MODULE}.wait_for_network_connector_create') as mock_wait,
            patch.dict(os.environ, {'CI': ''}, clear=False),
        ):
            mock_wait.return_value = _connector_response()
            mock_api_cls.return_value.create_network_connector.return_value = {
                'NetworkConnectorArn': _CONNECTOR_ARN,
                'Status': 'CREATING',
            }
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(
                    _make_parsed_args(watch=True), _make_parsed_globals()
                )
            self.assertEqual(rc, 0)
            mock_api_cls.return_value.create_network_connector.assert_called_once()
            mock_wait.assert_called_once()

    def test_watch_json_output_renders_json(self):
        import json

        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(watch=True),
            parsed_globals=_make_parsed_globals(output='json'),
            watch_result=_connector_response(),
        )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload['Status'], 'ACTIVE')


class TestWatchFailure(unittest.TestCase):
    """Poll to FAILED -> AmplifyError, RC 1."""

    def test_failed_returns_rc1_with_reason(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(watch=True),
            watch_side_effect=AmplifyError(
                'Network connector creation failed with status '
                'CREATE_FAILED: ENI limit exceeded.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('CREATE_FAILED', stderr)
        self.assertIn('ENI limit exceeded', stderr)

    def test_failed_stdout_empty(self):
        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(watch=True),
            watch_side_effect=AmplifyError('failed with status FAILED'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')


class TestWatchInterrupt(unittest.TestCase):
    """Ctrl+C during polling -> RC 130, no cancellation."""

    def test_keyboard_interrupt_returns_rc_130(self):
        cmd = _make_command()
        rc, _, stderr, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(watch=True),
            watch_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(rc, 130)
        self.assertEqual(stderr, 'Cancelled.\n')

    def test_provisioning_not_cancelled_on_interrupt(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(watch=True),
            watch_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(rc, 130)
        api = mock_api_cls.return_value
        # The create was accepted (provisioning started) and no
        # compensating delete/cancel was issued.
        api.create_network_connector.assert_called_once()
        self.assertEqual(api.delete_network_connector.call_count, 0)


# ---------------------------------------------------------------------------
# Service error mappings -> RC 1 with reason on stderr
# ---------------------------------------------------------------------------


class TestCPErrorMappings(unittest.TestCase):
    """Each modeled service error (already surfaced as AmplifyError by
    the API client) yields RC 1 with the reason on stderr and no stdout."""

    def _assert_surfaced(self, message, needle):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd, create_side_effect=AmplifyError(message)
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn(needle, stderr)
        self.assertEqual(stdout, '')
        # The create was attempted (the error came back from the call).
        mock_api_cls.return_value.create_network_connector.assert_called_once()

    def test_resource_conflict_exception(self):
        self._assert_surfaced(
            "A network connector named 'my-connector' already exists.",
            'already exists',
        )

    def test_service_quota_exceeded_exception(self):
        self._assert_surfaced(
            'Per-account network connector quota exceeded.',
            'quota exceeded',
        )

    def test_bad_request_exception(self):
        self._assert_surfaced(
            'Invalid operator-role ARN or hosting-service validation failure.',
            'Invalid operator-role ARN',
        )

    def test_access_denied_exception(self):
        self._assert_surfaced(
            'Authorization failure.',
            'Authorization failure',
        )


# ---------------------------------------------------------------------------
# CI vs interactive
# ---------------------------------------------------------------------------


class TestInteractivePrompting(unittest.TestCase):
    """A missing required option is prompted for and proceeds."""

    def test_missing_name_prompted_and_forwarded(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(name=None),
            environ={'CI': ''},
            input_values=['prompted-connector'],
        )
        self.assertEqual(rc, 0)
        _, kwargs = (
            mock_api_cls.return_value.create_network_connector.call_args
        )
        self.assertEqual(kwargs['name'], 'prompted-connector')


class TestHeadlessFailFast(unittest.TestCase):
    """A headless session fails fast RC 1 without prompting."""

    def test_missing_name_headless_fails_fast(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(name=None),
            environ={'CI': 'true'},
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--name', stderr)
        api = mock_api_cls.return_value
        self.assertEqual(api.create_network_connector.call_count, 0)

    def test_headless_does_not_read_stdin(self):
        cmd = _make_command()
        prompted = []

        with (
            patch(f'{_MODULE}.AmplifyApiClient'),
            patch(f'{_MODULE}.validate_aws_credentials'),
            patch(f'{_MODULE}.wait_for_network_connector_create'),
            patch.dict(os.environ, {'CI': 'true'}, clear=False),
            patch(
                'builtins.input',
                lambda *a, **k: prompted.append(True) or 'x',
            ),
        ):
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(
                    _make_parsed_args(name=None), _make_parsed_globals()
                )
            self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
            self.assertEqual(prompted, [])


# ---------------------------------------------------------------------------
# Operator-role pre-checks (account match, existence, trust policy)
# ---------------------------------------------------------------------------

_TRUST_STATEMENT = {
    'Effect': 'Allow',
    'Principal': {'Service': CONNECTOR_SERVICE_PRINCIPAL},
    'Action': 'sts:AssumeRole',
}
_TRUSTED_POLICY = {'Version': '2012-10-17', 'Statement': [_TRUST_STATEMENT]}
_UNTRUSTED_POLICY = {
    'Version': '2012-10-17',
    'Statement': [
        dict(_TRUST_STATEMENT, Principal={'Service': 'ec2.amazonaws.com'}),
    ],
}


class _AwsError(Exception):
    """``ClientError``-shaped failure, which the pre-check duck-types on."""

    def __init__(self, code):
        super().__init__(code)
        self.response = {'Error': {'Code': code}}


def _make_session_with_iam(
    document=None, get_role_error=None, account=_ACCOUNT, caller_error=None
):
    """Session with a controllable IAM stub alongside the STS one.

    ``create_client`` dispatches on service name because the pre-checks
    build both clients: STS for the account match, IAM to read the role.
    Returns ``(session, iam)`` so a test can assert on the ``GetRole``
    call -- including that it never happened.
    """
    from unittest.mock import MagicMock

    sts = MagicMock()
    if caller_error is not None:
        sts.get_caller_identity.side_effect = caller_error
    else:
        sts.get_caller_identity.return_value = {'Account': account}
    iam = MagicMock()
    if get_role_error is not None:
        iam.get_role.side_effect = get_role_error
    else:
        iam.get_role.return_value = {
            'Role': {'AssumeRolePolicyDocument': document}
        }
    clients = {'sts': sts, 'iam': iam}
    session = MagicMock()
    session.create_client.side_effect = lambda service_name, **kwargs: clients[
        service_name
    ]
    return session, iam


class TestOperatorRolePrechecks(unittest.TestCase):
    """A role that cannot work is rejected before CreateNetworkConnector.

    The service accepts a nonexistent or untrusted operator role
    and only fails the provisioning asynchronously, so both are caught
    here with one ``iam:GetRole`` call.
    """

    def test_trusted_role_reaches_the_create(self):
        session, iam = _make_session_with_iam(document=_TRUSTED_POLICY)
        rc, _, stderr, mock_api_cls = _run(_make_command(session))
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        iam.get_role.assert_called_once_with(RoleName='MyOperatorRole')
        self.assertEqual(
            mock_api_cls.return_value.create_network_connector.call_count, 1
        )

    def test_nonexistent_role_fails_before_the_create(self):
        session, _ = _make_session_with_iam(
            get_role_error=_AwsError('NoSuchEntity')
        )
        rc, _, stderr, mock_api_cls = _run(_make_command(session))
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('does not exist', stderr)
        self.assertIn('MyOperatorRole', stderr)
        self.assertEqual(
            mock_api_cls.return_value.create_network_connector.call_count, 0
        )

    def test_untrusted_role_fails_before_the_create(self):
        session, _ = _make_session_with_iam(document=_UNTRUSTED_POLICY)
        rc, _, stderr, mock_api_cls = _run(_make_command(session))
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('cannot assume', stderr)
        self.assertIn(CONNECTOR_SERVICE_PRINCIPAL, stderr)
        self.assertEqual(
            mock_api_cls.return_value.create_network_connector.call_count, 0
        )

    def test_unreadable_role_does_not_block_the_create(self):
        # No iam:GetRole permission is the common case for a restricted
        # caller, and the service validates the role anyway.
        session, _ = _make_session_with_iam(
            get_role_error=_AwsError('AccessDenied')
        )
        rc, _, stderr, mock_api_cls = _run(_make_command(session))
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertEqual(
            mock_api_cls.return_value.create_network_connector.call_count, 1
        )

    def test_role_in_another_account_fails_without_reading_the_role(self):
        session, iam = _make_session_with_iam(
            document=_TRUSTED_POLICY, account='999999999999'
        )
        rc, _, stderr, mock_api_cls = _run(_make_command(session))
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('own AWS account', stderr)
        self.assertEqual(iam.get_role.call_count, 0)
        self.assertEqual(
            mock_api_cls.return_value.create_network_connector.call_count, 0
        )

    def test_unreachable_sts_does_not_block_the_create(self):
        session, _ = _make_session_with_iam(
            document=_TRUSTED_POLICY,
            caller_error=_AwsError('AccessDenied'),
        )
        rc, _, stderr, mock_api_cls = _run(_make_command(session))
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertEqual(
            mock_api_cls.return_value.create_network_connector.call_count, 1
        )


# ---------------------------------------------------------------------------
# Arg-table structure
# ---------------------------------------------------------------------------


class TestArgTable(unittest.TestCase):
    """arg-table declares the five options with the right shape."""

    def setUp(self):
        self.arg_table = _make_command().arg_table

    def test_all_options_present(self):
        for opt in (
            'name',
            'subnet',
            'security-group',
            'operator-role-arn',
            'watch',
        ):
            self.assertIn(opt, self.arg_table)

    def test_no_vpc_option(self):
        # The subnets identify the VPC; VpcId is being removed from the
        # CreateNetworkConnector API.
        self.assertNotIn('vpc', self.arg_table)

    def test_repeatable_flags_use_append_action(self):
        self.assertEqual(self.arg_table['subnet']._action, 'append')
        self.assertEqual(self.arg_table['security-group']._action, 'append')

    def test_watch_is_store_true(self):
        self.assertEqual(self.arg_table['watch']._action, 'store_true')

    def test_options_not_required_at_argparse_layer(self):
        # Logically required options are resolved in _execute (prompt /
        # headless), so argparse must not abort first.
        for opt in ('name', 'subnet', 'security-group', 'operator-role-arn'):
            self.assertFalse(self.arg_table[opt].required)


class TestHumanLayout(unittest.TestCase):
    """The watch ends with a timed success line and the connector as a
    section of its own (fnf 11/16: "Line break after waiting")."""

    def test_watch_ends_with_a_timed_success_line(self):
        # The module's own clock only: other code shares the time module.
        with patch(f'{_MODULE}.time') as clock:
            clock.monotonic.side_effect = [100.0, 232.0]
            rc, stdout, _, _ = _run(
                _make_command(),
                parsed_args=_make_parsed_args(watch=True),
                watch_result=_connector_response(),
            )
        self.assertEqual(rc, 0)
        lines = stdout.splitlines()
        self.assertEqual(
            lines[0],
            "✓ Network connector 'my-connector' created in 2m 12s",
        )
        self.assertEqual(lines[1], '')
        self.assertEqual(lines[2], 'Connector: my-connector')

    def test_the_success_line_names_the_connector_it_was_given(self):
        # The final GetNetworkConnector response may lack the name; the line
        # still says which connector, the one the command created.
        response = _connector_response()
        response.pop('NetworkConnectorName', None)
        rc, stdout, _, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(watch=True),
            watch_result=response,
        )
        self.assertEqual(rc, 0)
        self.assertTrue(
            stdout.startswith(
                "✓ Network connector 'my-connector' created in "
            ),
            stdout,
        )


class TestTagFlag(unittest.TestCase):
    """``--tags`` reaches ``CreateNetworkConnector`` as ``Tags``."""

    def test_tags_reach_create_network_connector(self):
        rc, _, _, mock_api_cls = _run(
            _make_command(),
            parsed_args=_make_parsed_args(tags={'team': 'net'}),
        )
        self.assertEqual(rc, 0)
        create = mock_api_cls.return_value.create_network_connector
        self.assertEqual(create.call_args.kwargs['tags'], {'team': 'net'})

    def test_bad_tag_fails_before_any_prompt(self):
        # --name is missing, so an interactive run would prompt for it.
        with patch('builtins.input') as prompt:
            rc, _, stderr, mock_api_cls = _run(
                _make_command(),
                parsed_args=_make_parsed_args(name=None, tags={'': 'net'}),
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('A tag key is empty', stderr)
        prompt.assert_not_called()
        mock_api_cls.return_value.create_network_connector.assert_not_called()


if __name__ == '__main__':
    unittest.main()
