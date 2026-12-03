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
"""Unit tests for ``NetworkGetCommand`` (``aws amplifygen3 network get``).

Coverage:

* Text render -- ``get_network_connector`` is called with the connector
  name and the human-readable block carries name, status, subnets,
  security groups, and operator role, in that order, RC 0. No VPC line: ``VpcId`` is being removed from the model.
* JSON render -- ``--output json`` emits the full response with botocore
  transport metadata (``ResponseMetadata``) stripped.
* ``StatusReason`` present vs absent -- a FAILED connector carrying a
  reason renders a status-reason line; a response without one renders no
  such line and does not crash.
* Not found -- ``AmplifyResourceNotFoundError`` propagates to the base
  command envelope: message on stderr, nothing on stdout, RC 1.
* "Attached to" section --
  ``get_environments_for_network_connector`` is called with the connector
  name and each attachment renders its environment, app, and the
  stage(s) it covers; no attachments renders an explicit "not attached"
  line; the attachments appear in ``--output json``.
* Stage vocabulary -- the service's ``ConnectionTypes``
  values are reported as the ``--stage`` tokens ``build`` / ``runtime``,
  ``build`` first, in the text block and under ``--output json``, so no
  raw wire spelling (``BUILD`` / ``COMPUTE``) reaches either form.
* Arg-table structure -- ``-n``/``--name`` only.
"""

import contextlib
import io
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.customizations.amplifygen3.network.get import NetworkGetCommand
from awscli.customizations.amplifygen3.network.utils import Stage

_MODULE = 'awscli.customizations.amplifygen3.network.get'

# The user-facing stage tokens the attachment section speaks. Read off the
# ``Stage`` enum rather than re-hardcoded so a token spelling change fails
# here instead of passing silently.
_BUILD = Stage.BUILD.value
_RUNTIME = Stage.RUNTIME.value

_ACCOUNT = '123456789012'
_CONNECTOR_ARN = (
    f'arn:aws:amplifygen3:us-west-2:{_ACCOUNT}:network-connector/my-connector'
)
_ROLE_ARN = f'arn:aws:iam::{_ACCOUNT}:role/MyOperatorRole'

# Sentinel to distinguish "use the default" from "pass this value".
_DEFAULT = object()


def _make_command():
    return NetworkGetCommand(MagicMock())


def _make_parsed_args(name='my-connector', include_tags=False):
    args = MagicMock()
    args.name = name
    args.include_tags = include_tags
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
    """A representative ACTIVE ``GetNetworkConnector`` response.

    Includes the botocore ``ResponseMetadata`` envelope a real call carries
    so the ``--output json`` tests can assert it is stripped.
    Two subnets / two security groups so the list joining is exercised.
    """
    response = {
        'NetworkConnectorName': 'my-connector',
        'NetworkConnectorArn': _CONNECTOR_ARN,
        'SubnetIds': ['subnet-0abc1234', 'subnet-0def5678'],
        'SecurityGroupIds': ['sg-0abc1234', 'sg-0def5678'],
        'NetworkConnectorRoleArn': _ROLE_ARN,
        'Status': 'ACTIVE',
        'CreatedAt': '2025-01-01T00:00:00Z',
        'ResponseMetadata': {
            'RequestId': 'abcd-1234',
            'HTTPStatusCode': 200,
            'RetryAttempts': 0,
        },
    }
    response.update(overrides)
    return response


def _reference(env='prod', app='my-app', types=('BUILD', 'COMPUTE')):
    """A ``ConnectorReferenceSummary`` as the reverse lookup returns it."""
    return {
        'EnvironmentName': env,
        'EnvironmentArn': (
            f'arn:aws:amplifygen3:us-west-2:{_ACCOUNT}:'
            f'app/{app}/environment/{env}'
        ),
        'AppName': app,
        'AppArn': f'arn:aws:amplifygen3:us-west-2:{_ACCOUNT}:app/{app}',
        'ConnectionTypes': list(types),
    }


def _run(
    cmd,
    parsed_args=None,
    parsed_globals=None,
    *,
    get_result=_DEFAULT,
    get_side_effect=None,
    attachments=_DEFAULT,
    attachments_side_effect=None,
):
    """Drive ``cmd._run_main`` with patched collaborators.

    Returns ``(rc, stdout_str, stderr_str, mock_api_cls)``.

    Patches applied (in the get module namespace):
    * ``AmplifyApiClient`` -- the service client
      (``get_network_connector`` + ``get_environments_for_network_connector``).
    * ``validate_aws_credentials`` -- no-op credential check.

    The real name validator and the shared rendering helpers run unpatched
    so the tests assert on the output a user actually sees. ``attachments``
    defaults to an empty reverse-lookup result so the tests that do not
    care about attachments still exercise a realistic call.
    """
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with contextlib.ExitStack() as stack:
        mock_api_cls = stack.enter_context(
            patch(f'{_MODULE}.AmplifyApiClient')
        )
        stack.enter_context(patch(f'{_MODULE}.validate_aws_credentials'))

        api = mock_api_cls.return_value
        if get_side_effect is not None:
            api.get_network_connector.side_effect = get_side_effect
        elif get_result is _DEFAULT:
            api.get_network_connector.return_value = _connector_response()
        else:
            api.get_network_connector.return_value = get_result

        lookup = api.get_environments_for_network_connector
        if attachments_side_effect is not None:
            lookup.side_effect = attachments_side_effect
        elif attachments is _DEFAULT:
            lookup.return_value = []
        else:
            lookup.return_value = attachments

        stdout, stderr = io.StringIO(), io.StringIO()
        stack.enter_context(patch('sys.stdout', stdout))
        stack.enter_context(patch('sys.stderr', stderr))

        rc = cmd._run_main(parsed_args, parsed_globals)

    return rc, stdout.getvalue(), stderr.getvalue(), mock_api_cls


# ---------------------------------------------------------------------------
# Text render
# ---------------------------------------------------------------------------


class TestTextRender(unittest.TestCase):
    """Name, status, subnets, SGs, operator role; RC 0."""

    def setUp(self):
        cmd = _make_command()
        self.rc, self.stdout, self.stderr, self.mock_api_cls = _run(cmd)

    def test_get_called_once_with_connector_name(self):
        self.assertEqual(self.rc, 0)
        self.assertEqual(self.stderr, '')
        self.mock_api_cls.return_value.get_network_connector.assert_called_once_with(
            'my-connector'
        )

    def test_renders_connector_name(self):
        self.assertIn('Connector: my-connector', self.stdout)

    def test_renders_status(self):
        self.assertIn('ACTIVE', self.stdout)

    def test_does_not_render_a_vpc_line(self):
        self.assertNotIn('VPC', self.stdout)

    def test_renders_every_subnet(self):
        self.assertIn('subnet-0abc1234', self.stdout)
        self.assertIn('subnet-0def5678', self.stdout)

    def test_renders_every_security_group(self):
        self.assertIn('sg-0abc1234', self.stdout)
        self.assertIn('sg-0def5678', self.stdout)

    def test_renders_operator_role(self):
        self.assertIn(_ROLE_ARN, self.stdout)

    def test_field_order_matches_requirement(self):
        # The display order is fixed: name, status, subnets, security
        # groups, operator role.
        labels = [
            'Connector:',
            'Status:',
            'Subnets:',
            'Security groups:',
            'Operator role:',
        ]
        positions = [self.stdout.index(label) for label in labels]
        self.assertEqual(positions, sorted(positions))

    def test_text_output_is_not_json(self):
        with self.assertRaises(ValueError):
            json.loads(self.stdout)

    def test_renders_the_attached_to_section(self):
        # The section is always rendered; with nothing attached it says
        # so explicitly.
        self.assertIn('Attached to:', self.stdout)
        self.assertIn('(not attached to any environment)', self.stdout)

    def test_empty_lists_render_placeholder_not_a_crash(self):
        # Defensive: a partial payload must still render.
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            get_result=_connector_response(SubnetIds=[], SecurityGroupIds=[]),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertIn('  Subnets:         -', stdout.splitlines())


# ---------------------------------------------------------------------------
# JSON render
# ---------------------------------------------------------------------------


class TestJsonRender(unittest.TestCase):
    """Full response, botocore transport metadata stripped."""

    def setUp(self):
        cmd = _make_command()
        self.rc, self.stdout, self.stderr, _ = _run(
            cmd, parsed_globals=_make_parsed_globals(output='json')
        )
        self.payload = json.loads(self.stdout)

    def test_exits_zero_with_clean_stderr(self):
        self.assertEqual(self.rc, 0)
        self.assertEqual(self.stderr, '')

    def test_transport_metadata_stripped(self):
        self.assertNotIn('ResponseMetadata', self.payload)

    def test_payload_carries_every_connector_field(self):
        expected = _connector_response()
        expected.pop('ResponseMetadata')
        expected['AttachedEnvironments'] = []
        self.assertEqual(self.payload, expected)

    def test_lists_stay_lists(self):
        self.assertEqual(
            self.payload['SubnetIds'],
            ['subnet-0abc1234', 'subnet-0def5678'],
        )
        self.assertEqual(
            self.payload['SecurityGroupIds'], ['sg-0abc1234', 'sg-0def5678']
        )

    def test_json_output_omits_the_text_block(self):
        self.assertNotIn('Connector: my-connector', self.stdout)

    def test_status_reason_included_when_present(self):
        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd,
            parsed_globals=_make_parsed_globals(output='json'),
            get_result=_connector_response(
                Status='FAILED', StatusReason='Subnet has no route to NAT.'
            ),
        )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload['Status'], 'FAILED')
        self.assertEqual(
            payload['StatusReason'], 'Subnet has no route to NAT.'
        )


# ---------------------------------------------------------------------------
# StatusReason present vs absent
# ---------------------------------------------------------------------------


class TestStatusReason(unittest.TestCase):
    """Render a reason only when the response has one."""

    def test_failed_with_reason_renders_status_reason_line(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            get_result=_connector_response(
                Status='FAILED', StatusReason='Subnet has no route to NAT.'
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertIn('FAILED', stdout)
        self.assertIn('Status reason:', stdout)
        self.assertIn('Subnet has no route to NAT.', stdout)

    def test_status_reason_follows_the_status_line(self):
        cmd = _make_command()
        _, stdout, _, _ = _run(
            cmd,
            get_result=_connector_response(
                Status='UPDATE_FAILED', StatusReason='Security group gone.'
            ),
        )
        lines = stdout.splitlines()
        status_idx = next(
            i for i, line in enumerate(lines) if 'Status:' in line
        )
        self.assertIn('Status reason:', lines[status_idx + 1])

    def test_absent_status_reason_renders_no_reason_line(self):
        # No read API populates StatusReason today, so the common
        # case is a response without one -- no empty label, no crash.
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd, get_result=_connector_response(Status='FAILED')
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertIn('FAILED', stdout)
        self.assertNotIn('Status reason', stdout)

    def test_empty_status_reason_renders_no_reason_line(self):
        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd,
            get_result=_connector_response(Status='FAILED', StatusReason=''),
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('Status reason', stdout)


# ---------------------------------------------------------------------------
# "Attached to" section
# ---------------------------------------------------------------------------


class TestAttachedTo(unittest.TestCase):
    """Which environments use this connector, and how."""

    def _run_with(self, attachments, **kwargs):
        cmd = _make_command()
        return _run(cmd, attachments=attachments, **kwargs)

    def test_reverse_lookup_called_once_with_connector_name(self):
        _, _, _, mock_api_cls = self._run_with([_reference()])
        mock_api_cls.return_value.get_environments_for_network_connector.assert_called_once_with(
            'my-connector'
        )

    def test_build_only(self):
        rc, stdout, stderr, _ = self._run_with(
            [_reference('prod', 'my-app', ['BUILD'])]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertIn('Attached to:', stdout)
        self.assertIn(f'my-app (env prod) -- {_BUILD}', stdout)
        self.assertNotIn(_RUNTIME, stdout)

    def test_compute_renders_as_the_runtime_stage_token(self):
        # COMPUTE is reported in the --stage vocabulary.
        rc, stdout, _, _ = self._run_with(
            [_reference('prod', 'my-app', ['COMPUTE'])]
        )
        self.assertEqual(rc, 0)
        self.assertIn(f'my-app (env prod) -- {_RUNTIME}', stdout)
        self.assertNotIn(_BUILD, stdout)

    def test_both_connection_types_ordered_build_first(self):
        rc, stdout, _, _ = self._run_with(
            [_reference('prod', 'my-app', ['COMPUTE', 'BUILD'])]
        )
        self.assertEqual(rc, 0)
        self.assertIn(f'my-app (env prod) -- {_BUILD}, {_RUNTIME}', stdout)

    def test_no_raw_wire_spelling_reaches_the_text_output(self):
        # Every stage token shown can be passed to --stage.
        rc, stdout, _, _ = self._run_with(
            [_reference('prod', 'my-app', ['BUILD', 'COMPUTE'])]
        )
        self.assertEqual(rc, 0)
        for stage in Stage:
            self.assertNotIn(stage.connection_type, stdout)

    def test_attachments_spanning_multiple_apps(self):
        rc, stdout, _, _ = self._run_with(
            [
                _reference('dev', 'other-app', ['COMPUTE']),
                _reference('prod', 'my-app', ['BUILD', 'COMPUTE']),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertIn(f'my-app (env prod) -- {_BUILD}, {_RUNTIME}', stdout)
        self.assertIn(f'other-app (env dev) -- {_RUNTIME}', stdout)

    def test_no_attachments_says_so_explicitly(self):
        rc, stdout, stderr, _ = self._run_with([])
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertIn('Attached to:', stdout)
        self.assertIn('(not attached to any environment)', stdout)

    def test_json_shape_includes_attachments(self):
        reference = _reference('prod', 'my-app', ['BUILD', 'COMPUTE'])
        rc, stdout, _, _ = self._run_with(
            [reference],
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        # Summary fields pass through; the stage(s) are restated in the
        # --stage vocabulary, build first.
        self.assertEqual(
            payload['AttachedEnvironments'],
            [dict(reference, ConnectionTypes=[_BUILD, _RUNTIME])],
        )
        self.assertNotIn('ResponseMetadata', payload)

    def test_json_carries_no_raw_wire_spelling(self):
        rc, stdout, _, _ = self._run_with(
            [_reference('prod', 'my-app', ['COMPUTE'])],
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        for stage in Stage:
            self.assertNotIn(stage.connection_type, stdout)

    def test_json_shape_with_no_attachments(self):
        rc, stdout, _, _ = self._run_with(
            [], parsed_globals=_make_parsed_globals(output='json')
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout)['AttachedEnvironments'], [])

    def test_reverse_lookup_failure_surfaces_rc1(self):
        # The attachment list is the point of this command, so a failed
        # lookup is an error rather than a silently incomplete view.
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            attachments_side_effect=AmplifyError('Throttled: slow down'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Throttled', stderr)
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# Connector not found
# ---------------------------------------------------------------------------


class TestNotFound(unittest.TestCase):
    """ResourceNotFoundException -> stderr + RC 1."""

    def test_not_found_returns_rc1_with_message_on_stderr(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            get_side_effect=AmplifyResourceNotFoundError(
                "Network connector 'my-connector' not found."
            ),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('my-connector', stderr)
        self.assertIn('not found', stderr)
        self.assertEqual(stdout, '')
        mock_api_cls.return_value.get_network_connector.assert_called_once_with(
            'my-connector'
        )

    def test_not_found_is_not_swallowed_as_a_no_op(self):
        # Unlike delete, get has no idempotent no-op semantics: a missing
        # connector is a genuine failure.
        self.assertTrue(issubclass(AmplifyResourceNotFoundError, AmplifyError))
        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd,
            get_side_effect=AmplifyResourceNotFoundError('not found'),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertEqual(stdout, '')

    def test_other_service_errors_also_surface_rc1(self):
        # Every other modeled service error takes the same path.
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            get_side_effect=AmplifyError('Authentication failed: expired'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Authentication failed', stderr)
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# Arg-table structure
# ---------------------------------------------------------------------------


class TestArgTable(unittest.TestCase):
    """The only option is -n/--name."""

    def setUp(self):
        self.arg_table = _make_command().arg_table

    def test_name_and_include_tags_are_the_only_options(self):
        self.assertEqual(list(self.arg_table), ['name', 'include-tags'])

    def test_name_has_short_alias(self):
        self.assertEqual(self.arg_table['name']._short_name, '-n')

    def test_name_not_required_at_argparse_layer(self):
        # Resolved in _execute (prompt / headless fail-fast), so argparse
        # must not abort first.
        self.assertFalse(self.arg_table['name'].required)


class TestIncludeTags(unittest.TestCase):
    """``--include-tags`` adds the connector's tags; without it they are not
    read."""

    def _run(self, include_tags, output=None, tags=None):
        with patch(
            f'{_MODULE}.read_tags', return_value=tags or {}
        ) as read_tags:
            rc, out, _, api_cls = _run(
                _make_command(),
                parsed_args=_make_parsed_args(include_tags=include_tags),
                parsed_globals=_make_parsed_globals(output=output),
            )
        return rc, out, read_tags, api_cls.return_value

    def test_no_tags_read_without_the_flag(self):
        rc, out, read_tags, _ = self._run(include_tags=False)
        self.assertEqual(rc, 0)
        read_tags.assert_not_called()
        self.assertNotIn('Tags:', out)

    def test_tags_are_read_for_the_connector_arn(self):
        _, _, read_tags, api = self._run(include_tags=True)
        read_tags.assert_called_once_with(
            api, _CONNECTOR_ARN, "network connector 'my-connector'"
        )

    def test_json_has_the_tags_beside_the_arn(self):
        rc, out, _, _ = self._run(True, output='json', tags={'team': 'net'})
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)['Tags'], {'team': 'net'})

    def test_text_ends_with_the_tags(self):
        rc, out, _, _ = self._run(True, tags={'team': 'net'})
        self.assertEqual(rc, 0)
        self.assertTrue(out.endswith('\n\nTags:\n  team:  net\n'), out)


if __name__ == '__main__':
    unittest.main()
