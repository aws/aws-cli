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
"""Unit tests for ``NetworkEditCommand`` (``aws amplifygen3 network edit``).

Coverage:

* >=1-field enforcement in a headless (``CI`` set) session -- editing with
  none of ``--subnet`` / ``--security-group`` / ``--operator-role-arn``
  fails with a specific message and RC 1, before any request is sent.
* The operator role is editable: a role-only edit is valid and sends
  ``role_arn`` alone, a role alongside the lists sends all three, a
  malformed ARN fails before any call, and the interactive picker offers
  the role as a free-text row rather than a list.
* Interactive field picker -- with neither flag supplied and not headless,
  the shared cursor-select menu (``prompts.select``) lets the user pick
  which field(s) to change and prompts for each one's replacement list,
  rejoining the same validate -> ``UpdateNetworkConnector`` -> report/watch
  path the flag-driven case uses.
* Request bodies (whole-set replace / omit = unchanged):
    - subnet-only -> ``update_network_connector`` gets ``subnet_ids`` only
      (``security_group_ids`` omitted / ``None``);
    - SG-only -> ``security_group_ids`` only (``subnet_ids`` omitted);
    - both -> both lists;
    - an omitted field is passed as ``None`` so the API client leaves it
      unchanged (never sent as an empty list).
* Repeatable flags aggregate into the complete replacement lists.
* ``--watch`` paths: poll to ACTIVE -> render resolved config,
  RC 0; poll to UPDATE_FAILED -> AmplifyError, RC 1 (prior config retained);
  KeyboardInterrupt during polling -> standard interrupt RC (130) without
  cancelling the in-flight update.
* Service-error surfacing: ``ResourceNotFoundException``
  and ``ResourceConflictException`` "not in an updatable state"
  reach stderr with RC 1 and nothing on stdout.
"""

import contextlib
import io
import os
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    SelectionCancelled,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.customizations.amplifygen3.network.edit import NetworkEditCommand
from awscli.customizations.amplifygen3.network.utils import (
    CONNECTOR_SERVICE_PRINCIPAL,
)

_MODULE = 'awscli.customizations.amplifygen3.network.edit'

_ACCOUNT = '123456789012'
_CONNECTOR_ARN = (
    f'arn:aws:amplifygen3:us-west-2:{_ACCOUNT}:network-connector/my-connector'
)

# Sentinel to distinguish "use the default" from "pass this value".
_DEFAULT = object()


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
    document=_TRUSTED_POLICY,
    get_role_error=None,
    account=_ACCOUNT,
    caller_error=None,
):
    """Session whose STS and IAM stubs the operator-role pre-check reads.

    The pre-check builds an STS client (account match) and an IAM client
    (``GetRole``), dispatched on the service name. Returns
    ``(session, iam, clients)`` so a test can assert on the ``GetRole``
    call, including that it never happened.
    """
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
    return session, iam, clients


def _make_command(session=None):
    # The default session reports the caller's own account and a role
    # that trusts the connector service, so a command given a role passes
    # the operator-role pre-check unless a test says otherwise.
    return NetworkEditCommand(session or _make_session_with_iam()[0])


def _make_parsed_args(
    name='my-connector',
    subnet=_DEFAULT,
    security_group=None,
    operator_role_arn=None,
    watch=False,
    timeout=None,
):
    """Build a parsed-args stub.

    ``subnet`` defaults to a single valid subnet id (a subnet-only edit,
    the common case). Pass ``subnet=None`` to model an omitted flag and
    ``security_group=[...]`` to supply security groups. ``argparse``'s
    ``append`` action yields ``None`` for an omitted repeatable flag, which
    is exactly what the omit-unchanged semantics rely on.

    ``operator_role_arn`` defaults to ``None`` (omitted) and must be set
    explicitly rather than left to ``MagicMock``: an auto-created
    attribute is truthy, which would make every test look like a
    role-bearing edit and fail shape validation.
    """
    args = MagicMock()
    args.name = name
    args.subnet = ['subnet-0abc1234'] if subnet is _DEFAULT else subnet
    args.security_group = security_group
    args.operator_role_arn = operator_role_arn
    args.watch = watch
    args.timeout = timeout
    return args


def _make_parsed_globals(region='us-west-2', endpoint_url=None, output=None):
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
        'NetworkConnectorRoleArn': (
            f'arn:aws:iam::{_ACCOUNT}:role/MyOperatorRole'
        ),
        'Status': 'ACTIVE',
        'CreatedAt': '2025-01-01T00:00:00Z',
    }
    response.update(overrides)
    return response


def _run(
    cmd,
    parsed_args=None,
    parsed_globals=None,
    *,
    update_result=_DEFAULT,
    update_side_effect=None,
    watch_result=_DEFAULT,
    watch_side_effect=None,
    environ=None,
    input_values=None,
):
    """Drive ``cmd._run_main`` with patched collaborators.

    Returns ``(rc, stdout_str, stderr_str, mock_api_cls)``.

    Patches applied (all in the edit module namespace):
    * ``AmplifyApiClient`` -- the service client (``update_network_connector``).
    * ``validate_aws_credentials`` -- no-op credential check.
    * ``wait_for_network_connector_edit`` -- the ``--watch`` poller.

    The real shape validators, the >=1-field enforcement, the prompting
    helper, and the renderers run unpatched so the tests exercise the
    actual edit-path integration. ``environ`` defaults to ``{'CI': ''}``
    (interactive) for determinism regardless of the ambient environment.
    """
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with contextlib.ExitStack() as stack:
        mock_api_cls = stack.enter_context(
            patch(f'{_MODULE}.AmplifyApiClient')
        )
        stack.enter_context(patch(f'{_MODULE}.validate_aws_credentials'))
        mock_wait = stack.enter_context(
            patch(f'{_MODULE}.wait_for_network_connector_edit')
        )

        api = mock_api_cls.return_value

        if update_side_effect is not None:
            api.update_network_connector.side_effect = update_side_effect
        elif update_result is _DEFAULT:
            api.update_network_connector.return_value = {'Status': 'UPDATING'}
        else:
            api.update_network_connector.return_value = update_result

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

        stdout, stderr = io.StringIO(), io.StringIO()
        stack.enter_context(patch('sys.stdout', stdout))
        stack.enter_context(patch('sys.stderr', stderr))

        rc = cmd._run_main(parsed_args, parsed_globals)

    return rc, stdout.getvalue(), stderr.getvalue(), mock_api_cls


# ---------------------------------------------------------------------------
# >=1-field enforcement, headless only
# ---------------------------------------------------------------------------


class TestAtLeastOneFieldEnforcement(unittest.TestCase):
    """Neither --subnet nor --security-group, headless (CI set)
    -> RC 1, no call. Outside a headless session the same no-flag
    invocation opens the interactive picker instead (see
    ``TestInteractiveFlow`` below)."""

    def test_neither_field_fails_rc1_when_headless(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(subnet=None, security_group=None),
            environ={'CI': 'true'},
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            'At least one of --subnet, --security-group or '
            '--operator-role-arn',
            stderr,
        )
        self.assertEqual(stdout, '')
        api = mock_api_cls.return_value
        self.assertEqual(api.update_network_connector.call_count, 0)

    def test_empty_lists_treated_as_absent_when_headless(self):
        # argparse yields None for an omitted append flag, but guard against
        # empty lists too: both falsy -> the >=1-field check must trip.
        cmd = _make_command()
        rc, _, stderr, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(subnet=[], security_group=[]),
            environ={'CI': 'true'},
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('At least one of', stderr)
        self.assertEqual(
            mock_api_cls.return_value.update_network_connector.call_count, 0
        )


# ---------------------------------------------------------------------------
# Interactive field picker, no flags supplied, not headless
# ---------------------------------------------------------------------------


class TestInteractiveFlow(unittest.TestCase):
    """Neither --subnet nor --security-group, outside a headless session:
    the shared cursor-select menu lets the user pick which field(s) to
    change, then prompts per chosen field, then rejoins the flag-driven
    update path."""

    def _run_interactive(
        self,
        select_fn,
        *,
        input_values=None,
        connector=_DEFAULT,
        parsed_args=None,
    ):
        """Drive the interactive flow with ``select`` / ``get_network_
        connector`` / ``input`` patched.

        ``select_fn(prompt, items, multi=False, **kw)`` stands in for the
        shared selector, mirroring ``env/test_edit.py``'s convention: the
        ``multi=True`` call is the field picker. Returns
        ``(rc, stdout, stderr, api_mock)``.
        """
        cmd = _make_command()
        args = parsed_args or _make_parsed_args(
            subnet=None, security_group=None
        )
        pg = _make_parsed_globals()
        conn = _connector_response() if connector is _DEFAULT else connector
        replies = iter(input_values or [])
        with (
            patch(f'{_MODULE}.AmplifyApiClient') as mock_api_cls,
            patch(f'{_MODULE}.validate_aws_credentials'),
            patch(
                f'{_MODULE}.select',
                side_effect=select_fn,
            ),
            patch(
                'builtins.input',
                lambda *a, **k: next(replies),
            ),
            patch.dict(os.environ, {'CI': ''}, clear=False),
        ):
            api = mock_api_cls.return_value
            api.get_network_connector.return_value = conn
            api.update_network_connector.return_value = {'Status': 'UPDATING'}
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(args, pg)
        return rc, stdout.getvalue(), stderr.getvalue(), mock_api_cls

    def test_empty_selection_makes_no_changes(self):
        def fake_select(prompt, items, multi=False, **kw):
            return set()

        rc, stdout, _, mock_api_cls = self._run_interactive(fake_select)
        self.assertEqual(rc, 0)
        self.assertIn('No changes.', stdout)
        mock_api_cls.return_value.update_network_connector.assert_not_called()

    def test_cancelling_the_picker_makes_no_changes(self):
        # Cancelling (q/esc/ctrl+c) is the other way to select nothing;
        # select() raises SelectionCancelled on cancel, which must land on the
        # same "No changes." result as an empty selection rather than
        # propagating as an uncaught error.
        def fake_select(prompt, items, multi=False, **kw):
            raise SelectionCancelled('Selection cancelled.')

        rc, stdout, stderr, mock_api_cls = self._run_interactive(fake_select)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertIn('No changes.', stdout)
        mock_api_cls.return_value.update_network_connector.assert_not_called()

    def test_selecting_subnet_prompts_and_sends_new_list(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {r for r in items if r.startswith('--subnet')}
            return set()

        rc, _, _, mock_api_cls = self._run_interactive(
            fake_select,
            input_values=['subnet-0new11111'],
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.update_network_connector.assert_called_once_with(
            name='my-connector',
            subnet_ids=['subnet-0new11111'],
            security_group_ids=None,
            role_arn=None,
        )

    def test_selecting_security_group_prompts_and_sends_new_list(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {r for r in items if r.startswith('--security-group')}
            return set()

        rc, _, _, mock_api_cls = self._run_interactive(
            fake_select,
            input_values=['sg-0new11111'],
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.update_network_connector.assert_called_once_with(
            name='my-connector',
            subnet_ids=None,
            security_group_ids=['sg-0new11111'],
            role_arn=None,
        )

    def test_comma_separated_reply_splits_into_list(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {r for r in items if r.startswith('--subnet')}
            return set()

        rc, _, _, mock_api_cls = self._run_interactive(
            fake_select,
            input_values=['subnet-0aaa1111, subnet-0bbb2222'],
        )
        self.assertEqual(rc, 0)
        _, kwargs = (
            mock_api_cls.return_value.update_network_connector.call_args
        )
        self.assertEqual(
            kwargs['subnet_ids'],
            ['subnet-0aaa1111', 'subnet-0bbb2222'],
        )

    def test_selecting_both_list_fields_sends_both_lists(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {
                    r
                    for r in items
                    if r.startswith(('--subnet', '--security-group'))
                }
            return set()

        rc, _, _, mock_api_cls = self._run_interactive(
            fake_select,
            input_values=['subnet-0new11111', 'sg-0new11111'],
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.update_network_connector.assert_called_once_with(
            name='my-connector',
            subnet_ids=['subnet-0new11111'],
            security_group_ids=['sg-0new11111'],
            role_arn=None,
        )

    def test_selecting_every_field_sends_all_three(self):
        # Selecting the whole picker now covers three fields; the role is
        # prompted for last, in row order.
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return set(items)
            return set()

        rc, _, _, mock_api_cls = self._run_interactive(
            fake_select,
            input_values=[
                'subnet-0new11111',
                'sg-0new11111',
                f'arn:aws:iam::{_ACCOUNT}:role/NewOperatorRole',
            ],
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.update_network_connector.assert_called_once_with(
            name='my-connector',
            subnet_ids=['subnet-0new11111'],
            security_group_ids=['sg-0new11111'],
            role_arn=f'arn:aws:iam::{_ACCOUNT}:role/NewOperatorRole',
        )

    def test_picker_rows_show_current_values(self):
        captured = {}

        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                captured['items'] = list(items)
            return set()

        self._run_interactive(
            fake_select,
            connector=_connector_response(
                SubnetIds=['subnet-0abc1234'],
                SecurityGroupIds=['sg-0abc1234', 'sg-0def5678'],
            ),
        )
        rows = '\n'.join(captured['items'])
        self.assertIn('--subnet: subnet-0abc1234', rows)
        self.assertIn('--security-group: sg-0abc1234, sg-0def5678', rows)

    def test_picker_rows_show_none_when_empty(self):
        captured = {}

        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                captured['items'] = list(items)
            return set()

        self._run_interactive(
            fake_select,
            connector=_connector_response(
                SubnetIds=[],
                SecurityGroupIds=[],
            ),
        )
        rows = '\n'.join(captured['items'])
        self.assertIn('--subnet: -', rows)
        self.assertIn('--security-group: -', rows)

    def test_selecting_the_role_prompts_free_text_and_sends_it(self):
        # The role is one ARN, not a list: the reply is taken whole
        # rather than split on commas / whitespace.
        new_role = f'arn:aws:iam::{_ACCOUNT}:role/NewOperatorRole'

        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {
                    r for r in items if r.startswith('--operator-role-arn')
                }
            return set()

        rc, _, _, mock_api_cls = self._run_interactive(
            fake_select,
            input_values=[new_role],
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.update_network_connector.assert_called_once_with(
            name='my-connector',
            subnet_ids=None,
            security_group_ids=None,
            role_arn=new_role,
        )

    def test_picker_row_shows_the_current_role(self):
        captured = {}

        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                captured['items'] = list(items)
            return set()

        self._run_interactive(
            fake_select,
            connector=_connector_response(
                NetworkConnectorRoleArn=(
                    f'arn:aws:iam::{_ACCOUNT}:role/CurrentRole'
                ),
            ),
        )
        rows = '\n'.join(captured['items'])
        self.assertIn(
            f'--operator-role-arn: arn:aws:iam::{_ACCOUNT}:role/CurrentRole',
            rows,
        )

    def test_typed_role_is_validated_like_the_flag(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {
                    r for r in items if r.startswith('--operator-role-arn')
                }
            return set()

        rc, _, stderr, mock_api_cls = self._run_interactive(
            fake_select,
            input_values=['not-a-role-arn'],
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--operator-role-arn', stderr)
        mock_api_cls.return_value.update_network_connector.assert_not_called()

    def test_new_value_validated_same_as_flag_path(self):
        # An invalid subnet id typed interactively hits the same
        # validate_edit_inputs the flag-driven path uses.
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {r for r in items if r.startswith('--subnet')}
            return set()

        rc, stdout, stderr, mock_api_cls = self._run_interactive(
            fake_select,
            input_values=['not-a-subnet-id'],
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--subnet', stderr)
        mock_api_cls.return_value.update_network_connector.assert_not_called()

    def test_watch_flag_still_honored_after_interactive_selection(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {r for r in items if r.startswith('--subnet')}
            return set()

        with (
            patch(f'{_MODULE}.AmplifyApiClient') as mock_api_cls,
            patch(f'{_MODULE}.validate_aws_credentials'),
            patch(f'{_MODULE}.select', side_effect=fake_select),
            patch(
                f'{_MODULE}.wait_for_network_connector_edit',
            ) as mock_wait,
            patch(
                'builtins.input',
                lambda *a, **k: 'subnet-0new11111',
            ),
            patch.dict(os.environ, {'CI': ''}, clear=False),
        ):
            api = mock_api_cls.return_value
            api.get_network_connector.return_value = _connector_response()
            api.update_network_connector.return_value = {'Status': 'UPDATING'}
            mock_wait.return_value = _connector_response()
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd_rc = NetworkEditCommand(MagicMock())._run_main(
                    _make_parsed_args(
                        subnet=None,
                        security_group=None,
                        watch=True,
                    ),
                    _make_parsed_globals(),
                )
            self.assertEqual(rc, 0)
            mock_wait.assert_called_once()


# ---------------------------------------------------------------------------
# Request bodies -- whole-set replace / omit = unchanged
# ---------------------------------------------------------------------------


class TestRequestBody(unittest.TestCase):
    """Only supplied fields are sent; omitted fields are None."""

    def test_subnet_only_sends_subnet_ids_only(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(
                subnet=['subnet-0abc1234'], security_group=None
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api = mock_api_cls.return_value
        api.update_network_connector.assert_called_once_with(
            name='my-connector',
            subnet_ids=['subnet-0abc1234'],
            security_group_ids=None,
            role_arn=None,
        )

    def test_security_group_only_sends_sg_ids_only(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(
                subnet=None, security_group=['sg-0abc1234']
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api = mock_api_cls.return_value
        api.update_network_connector.assert_called_once_with(
            name='my-connector',
            subnet_ids=None,
            security_group_ids=['sg-0abc1234'],
            role_arn=None,
        )

    def test_both_fields_sends_both_lists(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(
                subnet=['subnet-0abc1234'],
                security_group=['sg-0abc1234'],
            ),
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.update_network_connector.assert_called_once_with(
            name='my-connector',
            subnet_ids=['subnet-0abc1234'],
            security_group_ids=['sg-0abc1234'],
            role_arn=None,
        )

    def test_role_only_edit_is_valid_and_sends_role_only(self):
        # A role-only edit needs no list alongside it.
        role = f'arn:aws:iam::{_ACCOUNT}:role/NewOperatorRole'
        cmd = _make_command()
        rc, _, stderr, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(
                subnet=None,
                security_group=None,
                operator_role_arn=role,
            ),
            environ={'CI': 'true'},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api = mock_api_cls.return_value
        api.update_network_connector.assert_called_once_with(
            name='my-connector',
            subnet_ids=None,
            security_group_ids=None,
            role_arn=role,
        )

    def test_role_and_lists_together_send_all_three(self):
        role = f'arn:aws:iam::{_ACCOUNT}:role/NewOperatorRole'
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(
                subnet=['subnet-0abc1234'],
                security_group=['sg-0abc1234'],
                operator_role_arn=role,
            ),
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.update_network_connector.assert_called_once_with(
            name='my-connector',
            subnet_ids=['subnet-0abc1234'],
            security_group_ids=['sg-0abc1234'],
            role_arn=role,
        )

    def test_malformed_role_fails_before_any_call(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(
                subnet=None,
                security_group=None,
                operator_role_arn='arn:aws:iam::123:not-a-role/Nope',
            ),
            environ={'CI': 'true'},
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--operator-role-arn', stderr)
        self.assertEqual(stdout, '')
        self.assertEqual(
            mock_api_cls.return_value.update_network_connector.call_count, 0
        )

    def test_omitted_subnet_passed_as_none(self):
        # SG-only edit: the omitted --subnet must reach the client as None
        # (not [] ), so the API client leaves SubnetIds unchanged.
        cmd = _make_command()
        _, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(
                subnet=None, security_group=['sg-0abc1234']
            ),
        )
        _, kwargs = (
            mock_api_cls.return_value.update_network_connector.call_args
        )
        self.assertIsNone(kwargs['subnet_ids'])

    def test_omitted_security_group_passed_as_none(self):
        cmd = _make_command()
        _, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(
                subnet=['subnet-0abc1234'], security_group=None
            ),
        )
        _, kwargs = (
            mock_api_cls.return_value.update_network_connector.call_args
        )
        self.assertIsNone(kwargs['security_group_ids'])

    def test_repeatable_flags_aggregate_into_replacement_lists(self):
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
            mock_api_cls.return_value.update_network_connector.call_args
        )
        self.assertEqual(
            kwargs['subnet_ids'], ['subnet-0abc1234', 'subnet-0def5678']
        )
        self.assertEqual(
            kwargs['security_group_ids'], ['sg-0abc1234', 'sg-0def5678']
        )

    def test_success_summary_reports_updating(self):
        """Without --watch, print name and status updating."""
        cmd = _make_command()
        rc, stdout, _, _ = _run(cmd)
        self.assertEqual(rc, 0)
        self.assertIn('my-connector', stdout)
        self.assertIn('updating', stdout)

    def test_no_watch_does_not_poll(self):
        """Without --watch the poller is never invoked."""
        cmd = _make_command()
        with (
            patch(f'{_MODULE}.AmplifyApiClient'),
            patch(f'{_MODULE}.validate_aws_credentials'),
            patch(f'{_MODULE}.wait_for_network_connector_edit') as mock_wait,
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
            update_result={'Status': 'UPDATING'},
        )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload['NetworkConnectorName'], 'my-connector')


# ---------------------------------------------------------------------------
# --watch paths
# ---------------------------------------------------------------------------


class TestWatchSuccess(unittest.TestCase):
    """Poll to ACTIVE, render resolved config, RC 0."""

    def test_rc_0_and_renders_active_config(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(watch=True),
            watch_result=_connector_response(),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertIn('my-connector', stdout)
        self.assertIn('ACTIVE', stdout)
        self.assertIn('subnet-0abc1234', stdout)

    def test_watch_polls_after_update(self):
        cmd = _make_command()
        with (
            patch(f'{_MODULE}.AmplifyApiClient') as mock_api_cls,
            patch(f'{_MODULE}.validate_aws_credentials'),
            patch(f'{_MODULE}.wait_for_network_connector_edit') as mock_wait,
            patch.dict(os.environ, {'CI': ''}, clear=False),
        ):
            mock_wait.return_value = _connector_response()
            mock_api_cls.return_value.update_network_connector.return_value = {
                'Status': 'UPDATING',
            }
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(
                    _make_parsed_args(watch=True), _make_parsed_globals()
                )
            self.assertEqual(rc, 0)
            mock_api_cls.return_value.update_network_connector.assert_called_once()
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
    """Poll to UPDATE_FAILED -> AmplifyError, RC 1."""

    def test_update_failed_returns_rc1_with_reason(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(watch=True),
            watch_side_effect=AmplifyError(
                'Network connector update failed with status UPDATE_FAILED.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('UPDATE_FAILED', stderr)
        self.assertEqual(stdout, '')

    def test_prior_config_retained_no_compensating_call(self):
        # On UPDATE_FAILED the connector keeps serving its prior config;
        # the command issues no compensating rollback call.
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(watch=True),
            watch_side_effect=AmplifyError('failed with status UPDATE_FAILED'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        api = mock_api_cls.return_value
        api.update_network_connector.assert_called_once()


class TestWatchInterrupt(unittest.TestCase):
    """Ctrl+C during polling -> RC 130, update not cancelled."""

    def test_keyboard_interrupt_returns_rc_130(self):
        cmd = _make_command()
        rc, _, stderr, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(watch=True),
            watch_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(rc, 130)
        self.assertEqual(stderr, 'Cancelled.\n')

    def test_update_not_cancelled_on_interrupt(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(watch=True),
            watch_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(rc, 130)
        api = mock_api_cls.return_value
        # The update was accepted (in-flight) and nothing compensating ran.
        api.update_network_connector.assert_called_once()


# ---------------------------------------------------------------------------
# Service-error surfacing
# ---------------------------------------------------------------------------


class TestResourceNotFoundSurfacing(unittest.TestCase):
    """Unknown connector -> reason on stderr, RC 1."""

    def test_not_found_returns_rc1_with_reason(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            update_side_effect=AmplifyResourceNotFoundError(
                "Network connector 'my-connector' not found."
            ),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn("Network connector 'my-connector' not found.", stderr)
        self.assertEqual(stdout, '')
        mock_api_cls.return_value.update_network_connector.assert_called_once()

    def test_not_found_is_amplify_error_subclass(self):
        # The envelope catches AmplifyResourceNotFoundError via its AmplifyError
        # base, so RC is the AmplifyError default (1), not an uncaught crash.
        self.assertTrue(issubclass(AmplifyResourceNotFoundError, AmplifyError))


class TestResourceConflictSurfacing(unittest.TestCase):
    """Not in an updatable state -> reason, RC 1."""

    def test_conflict_returns_rc1_with_reason(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            update_side_effect=AmplifyError(
                "Network connector 'my-connector' cannot be updated in its "
                "current state: connector is still CREATING."
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('cannot be updated in its current state', stderr)
        self.assertIn('still CREATING', stderr)
        self.assertEqual(stdout, '')
        mock_api_cls.return_value.update_network_connector.assert_called_once()

    def test_conflict_stdout_empty(self):
        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd,
            update_side_effect=AmplifyError(
                'cannot be updated in its current state'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# Arg-table structure
# ---------------------------------------------------------------------------


class TestArgTable(unittest.TestCase):
    """arg-table declares name/subnet/security-group/
    operator-role-arn/watch and deliberately omits --vpc."""

    def setUp(self):
        self.arg_table = _make_command().arg_table

    def test_expected_options_present(self):
        for opt in (
            'name',
            'subnet',
            'security-group',
            'operator-role-arn',
            'watch',
        ):
            self.assertIn(opt, self.arg_table)

    def test_vpc_flag_absent(self):
        # The VPC is immutable: changing it needs delete + create.
        self.assertNotIn('vpc', self.arg_table)

    def test_operator_role_is_a_single_value_not_repeatable(self):
        # A connector has one role, so unlike --subnet / --security-group
        # the flag takes a scalar and keeps its argument_model.
        role = self.arg_table['operator-role-arn']
        self.assertNotEqual(getattr(role, '_action', None), 'append')
        self.assertIsNotNone(role.argument_model)

    def test_operator_role_not_required_at_argparse_layer(self):
        # Every updatable field is optional on its own; _execute enforces
        # that at least one was supplied.
        self.assertFalse(self.arg_table['operator-role-arn'].required)

    def test_repeatable_flags_use_append_action(self):
        self.assertEqual(self.arg_table['subnet']._action, 'append')
        self.assertEqual(self.arg_table['security-group']._action, 'append')

    def test_watch_is_store_true(self):
        self.assertEqual(self.arg_table['watch']._action, 'store_true')


# ---------------------------------------------------------------------------
# Operator-role pre-checks -- the same ones ``network create`` runs
# ---------------------------------------------------------------------------

_NEW_ROLE = f'arn:aws:iam::{_ACCOUNT}:role/NewOperatorRole'


def _role_args(**overrides):
    return _make_parsed_args(
        subnet=None,
        security_group=None,
        operator_role_arn=_NEW_ROLE,
        **overrides,
    )


class TestOperatorRolePrechecks(unittest.TestCase):
    """A role that cannot work is rejected before UpdateNetworkConnector.

    The service accepts a role in another account's name, a role
    that does not exist, and one that does not trust the connector
    service; the connector then fails later. ``create`` catches all of
    that client-side, and ``edit --operator-role-arn`` must too, with the
    same refusals.
    """

    def _update_calls(self, mock_api_cls):
        return mock_api_cls.return_value.update_network_connector.call_count

    def test_trusted_role_reaches_the_update(self):
        session, iam, _ = _make_session_with_iam(document=_TRUSTED_POLICY)
        rc, _, stderr, mock_api_cls = _run(
            _make_command(session),
            parsed_args=_role_args(),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        iam.get_role.assert_called_once_with(RoleName='NewOperatorRole')
        self.assertEqual(self._update_calls(mock_api_cls), 1)

    def test_nonexistent_role_fails_before_the_update(self):
        session, _, _ = _make_session_with_iam(
            get_role_error=_AwsError('NoSuchEntity')
        )
        rc, stdout, stderr, mock_api_cls = _run(
            _make_command(session),
            parsed_args=_role_args(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('does not exist', stderr)
        self.assertIn('NewOperatorRole', stderr)
        self.assertEqual(stdout, '')
        self.assertEqual(self._update_calls(mock_api_cls), 0)

    def test_untrusted_role_fails_before_the_update(self):
        session, _, _ = _make_session_with_iam(document=_UNTRUSTED_POLICY)
        rc, stdout, stderr, mock_api_cls = _run(
            _make_command(session),
            parsed_args=_role_args(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('cannot assume', stderr)
        self.assertIn(CONNECTOR_SERVICE_PRINCIPAL, stderr)
        self.assertEqual(stdout, '')
        self.assertEqual(self._update_calls(mock_api_cls), 0)

    def test_role_in_another_account_fails_without_reading_the_role(self):
        session, iam, _ = _make_session_with_iam(
            document=_TRUSTED_POLICY,
            account='999999999999',
        )
        rc, _, stderr, mock_api_cls = _run(
            _make_command(session),
            parsed_args=_role_args(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('own AWS account', stderr)
        self.assertIn('999999999999', stderr)
        self.assertEqual(iam.get_role.call_count, 0)
        self.assertEqual(self._update_calls(mock_api_cls), 0)

    def test_unreadable_role_does_not_block_the_update(self):
        # No iam:GetRole permission is the common case for a restricted
        # caller, and the service validates the role anyway.
        session, _, _ = _make_session_with_iam(
            get_role_error=_AwsError('AccessDenied')
        )
        rc, _, stderr, mock_api_cls = _run(
            _make_command(session),
            parsed_args=_role_args(),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertEqual(self._update_calls(mock_api_cls), 1)

    def test_unreachable_sts_does_not_block_the_update(self):
        session, _, _ = _make_session_with_iam(
            document=_TRUSTED_POLICY,
            caller_error=_AwsError('AccessDenied'),
        )
        rc, _, stderr, mock_api_cls = _run(
            _make_command(session),
            parsed_args=_role_args(),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertEqual(self._update_calls(mock_api_cls), 1)

    def test_editing_only_the_lists_makes_no_sts_or_iam_call(self):
        # The role is not being changed, so there is nothing to check
        # (and a caller without STS/IAM access is not slowed or warned).
        session, iam, clients = _make_session_with_iam()
        rc, _, _, mock_api_cls = _run(
            _make_command(session),
            parsed_args=_make_parsed_args(
                subnet=['subnet-0abc1234'],
                security_group=None,
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(session.create_client.call_count, 0)
        self.assertEqual(self._update_calls(mock_api_cls), 1)

    def test_role_with_lists_is_checked_before_anything_is_sent(self):
        session, _, _ = _make_session_with_iam(document=_UNTRUSTED_POLICY)
        rc, _, stderr, mock_api_cls = _run(
            _make_command(session),
            parsed_args=_make_parsed_args(
                subnet=['subnet-0abc1234'],
                security_group=['sg-0abc1234'],
                operator_role_arn=_NEW_ROLE,
            ),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('cannot assume', stderr)
        self.assertEqual(self._update_calls(mock_api_cls), 0)

    def test_role_typed_into_the_interactive_picker_is_checked_too(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {
                    r for r in items if r.startswith('--operator-role-arn')
                }
            return set()

        session, _, _ = _make_session_with_iam(document=_UNTRUSTED_POLICY)
        cmd = _make_command(session)
        with (
            patch(f'{_MODULE}.AmplifyApiClient') as mock_api_cls,
            patch(f'{_MODULE}.validate_aws_credentials'),
            patch(f'{_MODULE}.select', side_effect=fake_select),
            patch(
                'builtins.input',
                lambda *a, **k: _NEW_ROLE,
            ),
            patch.dict(os.environ, {'CI': ''}, clear=False),
        ):
            api = mock_api_cls.return_value
            api.get_network_connector.return_value = _connector_response()
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(
                    _make_parsed_args(subnet=None, security_group=None),
                    _make_parsed_globals(),
                )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('cannot assume', stderr.getvalue())
        self.assertEqual(api.update_network_connector.call_count, 0)


class TestHumanLayout(unittest.TestCase):
    """The watch ends with a timed success line and the connector as a
    section of its own, as create --watch does (fnf 11/16: "Line break
    after waiting")."""

    def test_watch_ends_with_a_timed_success_line(self):
        # The module's own clock only: other code shares the time module.
        with patch(f'{_MODULE}.time') as clock:
            clock.monotonic.side_effect = [10.0, 13.4]
            rc, stdout, _, _ = _run(
                _make_command(),
                parsed_args=_make_parsed_args(watch=True),
                watch_result=_connector_response(),
            )
        self.assertEqual(rc, 0)
        lines = stdout.splitlines()
        self.assertEqual(
            lines[0],
            "✓ Network connector 'my-connector' updated in 3.4s",
        )
        self.assertEqual(lines[1], '')
        self.assertEqual(lines[2], 'Connector: my-connector')


if __name__ == '__main__':
    unittest.main()
