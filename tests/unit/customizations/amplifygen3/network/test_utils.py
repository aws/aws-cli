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
"""Tests for the ``aws amplifygen3 network`` client-side shape validators.

Covers the shape validators: valid values pass and return the normalized
value, invalid formats fail with a clear :class:`AmplifyError`, and
boundary counts/lengths are enforced exactly.

Also covers the connector text renderer (field order; ``StatusReason``
present vs absent) and the ``--output json`` passthrough (transport
metadata stripped).

Also covers the "Attached to" section fed by
``GetEnvironmentsForNetworkConnector`` -- ``BUILD``-only,
``COMPUTE``-only, both, attachments spanning several apps, the
explicit "not attached" line, and the ``--output json`` shape.

Also covers the ``--stage`` vocabulary -- whitespace stripping,
case-sensitive token matching, the absent/empty default of both stages,
set semantics (duplicates collapse, supply order irrelevant), the
enumerated rejection message, and the deterministic
``build``-before-``runtime`` output order plus wire-param mapping.

Also covers the ``--watch`` pollers for ``create`` / ``edit`` -- each terminal status path (create ->
``ACTIVE``/``FAILED``, edit -> ``ACTIVE``/``UPDATE_FAILED``), the
max-attempts/timeout bound, and the ``KeyboardInterrupt`` behavior
(propagates without cancelling provisioning).

Also covers the operator-role preflight: ARN parsing, the three-way
trust-policy verdict (allows / plainly does not / unreadable), and
:func:`precheck_operator_role` -- which fails only on a positive
finding and skips on anything it cannot establish.
"""

import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    OperationFailedError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import GENERAL_ERROR_RC
from awscli.customizations.amplifygen3.network import utils


def _json_globals():
    """``parsed_globals`` as the CLI builds it for ``--output json``."""
    return SimpleNamespace(output='json', query=None, color='off')


def _session(output=None):
    """Session whose ``output`` config variable resolves to ``output``.

    ``render_connector_json`` requires a session so that the ``output``
    config variable participates in format resolution; ``None`` here
    stands for "nothing configured".
    """
    session = MagicMock()
    session.get_config_variable.return_value = output
    return session


class TestValidateConnectorName(unittest.TestCase):
    def test_accepts_single_alphanumeric_char(self):
        self.assertEqual(utils.validate_connector_name('a'), 'a')
        self.assertEqual(utils.validate_connector_name('7'), '7')

    def test_accepts_interior_underscore_and_hyphen(self):
        self.assertEqual(
            utils.validate_connector_name('my_connector-1'),
            'my_connector-1',
        )

    def test_strips_surrounding_whitespace(self):
        self.assertEqual(utils.validate_connector_name('  abc  '), 'abc')

    def test_accepts_max_length_64(self):
        name = 'a' * 64
        self.assertEqual(utils.validate_connector_name(name), name)

    def test_rejects_length_65(self):
        with self.assertRaises(AmplifyError) as ctx:
            utils.validate_connector_name('a' * 65)
        self.assertIn('64-character limit', str(ctx.exception))

    def test_rejects_empty(self):
        with self.assertRaises(AmplifyError):
            utils.validate_connector_name('')
        with self.assertRaises(AmplifyError):
            utils.validate_connector_name('   ')
        with self.assertRaises(AmplifyError):
            utils.validate_connector_name(None)

    def test_rejects_leading_or_trailing_special_char(self):
        for bad in ('-abc', 'abc-', '_abc', 'abc_'):
            with self.assertRaises(AmplifyError):
                utils.validate_connector_name(bad)

    def test_rejects_invalid_characters(self):
        for bad in ('my connector', 'my.connector', 'café', 'a/b'):
            with self.assertRaises(AmplifyError):
                utils.validate_connector_name(bad)


class TestValidateSubnetId(unittest.TestCase):
    def test_accepts_valid(self):
        self.assertEqual(
            utils.validate_subnet_id('subnet-0abc1234'),
            'subnet-0abc1234',
        )

    def test_rejects_wrong_prefix(self):
        with self.assertRaises(AmplifyError):
            utils.validate_subnet_id('vpc-0abc12345678')

    def test_rejects_too_short(self):
        with self.assertRaises(AmplifyError):
            utils.validate_subnet_id('subnet-1')

    def test_rejects_uppercase(self):
        with self.assertRaises(AmplifyError):
            utils.validate_subnet_id('subnet-0ABC1234')


class TestValidateSecurityGroupId(unittest.TestCase):
    def test_accepts_valid(self):
        self.assertEqual(
            utils.validate_security_group_id('sg-0abc1234'),
            'sg-0abc1234',
        )

    def test_rejects_wrong_prefix(self):
        with self.assertRaises(AmplifyError):
            utils.validate_security_group_id('subnet-0abc1234')

    def test_rejects_too_short(self):
        with self.assertRaises(AmplifyError):
            utils.validate_security_group_id('sg-1')

    def test_rejects_uppercase(self):
        with self.assertRaises(AmplifyError):
            utils.validate_security_group_id('sg-0ABC1234')


class TestValidateSubnetIds(unittest.TestCase):
    def _valid(self, n):
        return [f'subnet-{i:08d}' for i in range(n)]

    def test_accepts_one(self):
        self.assertEqual(
            utils.validate_subnet_ids(self._valid(1)), self._valid(1)
        )

    def test_accepts_sixteen(self):
        self.assertEqual(len(utils.validate_subnet_ids(self._valid(16))), 16)

    def test_rejects_zero(self):
        with self.assertRaises(AmplifyError) as ctx:
            utils.validate_subnet_ids([])
        self.assertIn('between 1 and 16', str(ctx.exception))

    def test_rejects_none(self):
        with self.assertRaises(AmplifyError):
            utils.validate_subnet_ids(None)

    def test_rejects_seventeen(self):
        with self.assertRaises(AmplifyError) as ctx:
            utils.validate_subnet_ids(self._valid(17))
        self.assertIn('between 1 and 16', str(ctx.exception))

    def test_rejects_malformed_member(self):
        with self.assertRaises(AmplifyError):
            utils.validate_subnet_ids(['subnet-0abc1234', 'bad-id'])


class TestValidateSecurityGroupIds(unittest.TestCase):
    def _valid(self, n):
        return [f'sg-{i:08d}' for i in range(n)]

    def test_accepts_one(self):
        self.assertEqual(
            utils.validate_security_group_ids(self._valid(1)),
            self._valid(1),
        )

    def test_accepts_five(self):
        self.assertEqual(
            len(utils.validate_security_group_ids(self._valid(5))), 5
        )

    def test_rejects_zero(self):
        with self.assertRaises(AmplifyError) as ctx:
            utils.validate_security_group_ids([])
        self.assertIn('between 1 and 5', str(ctx.exception))

    def test_rejects_six(self):
        with self.assertRaises(AmplifyError) as ctx:
            utils.validate_security_group_ids(self._valid(6))
        self.assertIn('between 1 and 5', str(ctx.exception))

    def test_rejects_malformed_member(self):
        with self.assertRaises(AmplifyError):
            utils.validate_security_group_ids(['sg-0abc1234', 'nope'])


class TestValidateOperatorRoleArn(unittest.TestCase):
    def test_accepts_standard_role_arn(self):
        arn = 'arn:aws:iam::123456789012:role/MyRole'
        self.assertEqual(utils.validate_operator_role_arn(arn), arn)

    def test_accepts_role_with_path(self):
        arn = 'arn:aws:iam::123456789012:role/service-role/MyRole'
        self.assertEqual(utils.validate_operator_role_arn(arn), arn)

    def test_accepts_gov_and_cn_partitions(self):
        for arn in (
            'arn:aws-us-gov:iam::123456789012:role/MyRole',
            'arn:aws-cn:iam::123456789012:role/MyRole',
        ):
            self.assertEqual(utils.validate_operator_role_arn(arn), arn)

    def test_rejects_non_iam_arn(self):
        with self.assertRaises(AmplifyError):
            utils.validate_operator_role_arn('arn:aws:s3:::my-bucket')

    def test_rejects_user_arn(self):
        with self.assertRaises(AmplifyError):
            utils.validate_operator_role_arn(
                'arn:aws:iam::123456789012:user/Bob'
            )

    def test_rejects_bad_account_id(self):
        with self.assertRaises(AmplifyError):
            utils.validate_operator_role_arn('arn:aws:iam::12345:role/MyRole')

    def test_rejects_empty(self):
        with self.assertRaises(AmplifyError):
            utils.validate_operator_role_arn('')

    def test_rejects_too_short(self):
        with self.assertRaises(AmplifyError):
            utils.validate_operator_role_arn('arn:aws:iam:')


class TestValidateCreateInputs(unittest.TestCase):
    def _args(self):
        return {
            'name': 'my-connector',
            'subnet_ids': ['subnet-0abc1234', 'subnet-0def5678'],
            'security_group_ids': ['sg-0abc1234'],
            'role_arn': 'arn:aws:iam::123456789012:role/MyRole',
        }

    def test_returns_normalized_values(self):
        result = utils.validate_create_inputs(**self._args())
        self.assertEqual(result, self._args())

    def test_strips_whitespace(self):
        args = self._args()
        args['name'] = '  my-connector  '
        result = utils.validate_create_inputs(**args)
        self.assertEqual(result['name'], 'my-connector')

    def test_raises_on_bad_name(self):
        args = self._args()
        args['name'] = '-bad-'
        with self.assertRaises(AmplifyError):
            utils.validate_create_inputs(**args)

    def test_raises_on_too_many_subnets(self):
        args = self._args()
        args['subnet_ids'] = [f'subnet-{i:08d}' for i in range(17)]
        with self.assertRaises(AmplifyError):
            utils.validate_create_inputs(**args)

    def test_raises_on_bad_role_arn(self):
        args = self._args()
        args['role_arn'] = 'not-an-arn'
        with self.assertRaises(AmplifyError):
            utils.validate_create_inputs(**args)


class TestValidateEditInputs(unittest.TestCase):
    def test_validates_only_supplied_subnets(self):
        result = utils.validate_edit_inputs(subnet_ids=['subnet-0abc1234'])
        self.assertEqual(result, {'subnet_ids': ['subnet-0abc1234']})

    def test_validates_only_supplied_security_groups(self):
        result = utils.validate_edit_inputs(security_group_ids=['sg-0abc1234'])
        self.assertEqual(result, {'security_group_ids': ['sg-0abc1234']})

    def test_validates_both_when_supplied(self):
        result = utils.validate_edit_inputs(
            subnet_ids=['subnet-0abc1234'],
            security_group_ids=['sg-0abc1234'],
        )
        self.assertEqual(
            result,
            {
                'subnet_ids': ['subnet-0abc1234'],
                'security_group_ids': ['sg-0abc1234'],
            },
        )

    def test_omitted_fields_are_absent_from_result(self):
        # Neither supplied: nothing validated (command layer enforces >=1).
        self.assertEqual(utils.validate_edit_inputs(), {})

    def test_rejects_too_many_subnets(self):
        with self.assertRaises(AmplifyError):
            utils.validate_edit_inputs(
                subnet_ids=[f'subnet-{i:08d}' for i in range(17)]
            )

    def test_rejects_too_many_security_groups(self):
        with self.assertRaises(AmplifyError):
            utils.validate_edit_inputs(
                security_group_ids=[f'sg-{i:08d}' for i in range(6)]
            )

    def test_rejects_malformed_supplied_subnet(self):
        with self.assertRaises(AmplifyError):
            utils.validate_edit_inputs(subnet_ids=['bad'])

    def test_validates_only_the_supplied_role(self):
        role = 'arn:aws:iam::123456789012:role/MyOperatorRole'
        self.assertEqual(
            utils.validate_edit_inputs(role_arn=role), {'role_arn': role}
        )

    def test_strips_the_supplied_role(self):
        role = 'arn:aws:iam::123456789012:role/MyOperatorRole'
        self.assertEqual(
            utils.validate_edit_inputs(role_arn=f'  {role}  '),
            {'role_arn': role},
        )

    def test_validates_the_role_alongside_the_lists(self):
        role = 'arn:aws:iam::123456789012:role/MyOperatorRole'
        self.assertEqual(
            utils.validate_edit_inputs(
                subnet_ids=['subnet-0abc1234'],
                security_group_ids=['sg-0abc1234'],
                role_arn=role,
            ),
            {
                'subnet_ids': ['subnet-0abc1234'],
                'security_group_ids': ['sg-0abc1234'],
                'role_arn': role,
            },
        )

    def test_rejects_a_malformed_supplied_role(self):
        for bad in ('', 'not-an-arn', 'arn:aws:iam::123456789012:user/Bob'):
            with self.subTest(role=bad):
                with self.assertRaises(ValidationError):
                    utils.validate_edit_inputs(role_arn=bad)


def _connector_response(**overrides):
    """Build a representative ``GetNetworkConnector`` response dict."""
    response = {
        'NetworkConnectorName': 'my-connector',
        'NetworkConnectorArn': (
            'arn:aws:amplifygen3:us-west-2:123456789012:'
            'network-connector/my-connector'
        ),
        'SubnetIds': ['subnet-0abc1234', 'subnet-0def5678'],
        'SecurityGroupIds': ['sg-0abc1234'],
        'NetworkConnectorRoleArn': ('arn:aws:iam::123456789012:role/MyRole'),
        'Status': 'ACTIVE',
        'CreatedAt': '2025-01-01T00:00:00Z',
    }
    response.update(overrides)
    return response


class TestRenderConnectorDetail(unittest.TestCase):
    def _render(self, response):
        stream = io.StringIO()
        utils.render_connector_detail(response, stream=stream)
        return stream.getvalue()

    def test_renders_all_fields_in_order(self):
        out = self._render(_connector_response())
        # The name header comes first, then the fixed field order.
        labels = [line.strip().split(':', 1)[0] for line in out.splitlines()]
        self.assertEqual(
            labels,
            [
                'Connector',
                'Status',
                'Subnets',
                'Security groups',
                'Operator role',
            ],
        )

    def test_does_not_render_a_vpc_line(self):
        # VpcId is not shown (the subnets identify the VPC), even when the
        # response carries it.
        out = self._render(_connector_response(VpcId='vpc-0abc1234'))
        self.assertNotIn('VPC', out)
        self.assertNotIn('vpc-0abc1234', out)

    def test_renders_name_and_values(self):
        out = self._render(_connector_response())
        self.assertIn('Connector: my-connector', out)
        self.assertIn('Status:', out)
        self.assertIn('ACTIVE', out)
        # List fields are comma-joined.
        self.assertIn('subnet-0abc1234, subnet-0def5678', out)
        self.assertIn('sg-0abc1234', out)
        self.assertIn('arn:aws:iam::123456789012:role/MyRole', out)

    def test_omits_status_reason_when_absent(self):
        out = self._render(_connector_response())
        self.assertNotIn('Status reason', out)

    def test_renders_status_reason_when_present(self):
        response = _connector_response(
            Status='CREATE_FAILED',
            StatusReason='Subnet has no available IP addresses.',
        )
        out = self._render(response)
        self.assertIn('Status reason:', out)
        self.assertIn('Subnet has no available IP addresses.', out)
        # StatusReason is rendered immediately after the Status line.
        lines = [line.strip() for line in out.splitlines()]
        status_idx = next(
            i for i, line in enumerate(lines) if line.startswith('Status:')
        )
        self.assertTrue(lines[status_idx + 1].startswith('Status reason:'))

    def test_empty_list_fields_render_placeholder(self):
        out = self._render(
            _connector_response(SubnetIds=[], SecurityGroupIds=[])
        )
        self.assertIn('  Subnets:         -', out.splitlines())
        self.assertIn('  Security groups: -', out.splitlines())

    def test_missing_scalar_renders_dash(self):
        response = _connector_response()
        del response['NetworkConnectorRoleArn']
        out = self._render(response)
        self.assertIn('Operator role:   -', out)


class TestStripTransportMetadata(unittest.TestCase):
    def test_removes_response_metadata(self):
        response = _connector_response(
            ResponseMetadata={'RequestId': 'abc', 'HTTPStatusCode': 200}
        )
        payload = utils.strip_transport_metadata(response)
        self.assertNotIn('ResponseMetadata', payload)
        self.assertEqual(payload['NetworkConnectorName'], 'my-connector')

    def test_does_not_mutate_input(self):
        response = _connector_response(ResponseMetadata={'RequestId': 'abc'})
        utils.strip_transport_metadata(response)
        self.assertIn('ResponseMetadata', response)

    def test_tolerates_none(self):
        self.assertEqual(utils.strip_transport_metadata(None), {})

    def test_passthrough_when_no_metadata(self):
        response = _connector_response()
        self.assertEqual(utils.strip_transport_metadata(response), response)


class TestRenderConnectorJson(unittest.TestCase):
    def _render(self, response):
        stream = io.StringIO()
        payload = utils.render_connector_json(
            response, _json_globals(), _session(), stream=stream
        )
        return stream.getvalue(), payload

    def test_emits_valid_json_without_metadata(self):
        response = _connector_response(
            ResponseMetadata={'RequestId': 'abc', 'HTTPStatusCode': 200}
        )
        out, payload = self._render(response)
        parsed = json.loads(out)
        self.assertNotIn('ResponseMetadata', parsed)
        self.assertEqual(parsed['NetworkConnectorName'], 'my-connector')
        self.assertEqual(parsed['SubnetIds'], response['SubnetIds'])

    def test_returns_stripped_payload(self):
        response = _connector_response(ResponseMetadata={'RequestId': 'abc'})
        _, payload = self._render(response)
        self.assertNotIn('ResponseMetadata', payload)

    def test_output_ends_with_newline(self):
        out, _ = self._render(_connector_response())
        self.assertTrue(out.endswith('\n'))

    def test_serializes_non_json_native_values(self):
        import datetime

        response = _connector_response(
            CreatedAt=datetime.datetime(2025, 1, 1, 0, 0, 0)
        )
        out, _ = self._render(response)
        # default=str keeps the datetime from blowing up json.dumps.
        parsed = json.loads(out)
        self.assertIn('2025-01-01', parsed['CreatedAt'])


# ---------------------------------------------------------------------------
# "Attached to" section
# ---------------------------------------------------------------------------


# The user-facing stage tokens the attachment renderers speak. Taken from the ``Stage`` enum, never re-hardcoded, so a token
# spelling change fails these tests instead of silently passing them.
_BUILD = utils.Stage.BUILD.value
_RUNTIME = utils.Stage.RUNTIME.value


def _reference(env='prod', app='my-app', types=('BUILD', 'COMPUTE')):
    """Build a ``ConnectorReferenceSummary`` as the reverse lookup returns."""
    return {
        'EnvironmentName': env,
        'EnvironmentArn': (
            f'arn:aws:amplifygen3:us-west-2:123456789012:'
            f'app/{app}/environment/{env}'
        ),
        'AppName': app,
        'AppArn': (f'arn:aws:amplifygen3:us-west-2:123456789012:app/{app}'),
        'ConnectionTypes': list(types),
    }


class TestFormatConnectionTypes(unittest.TestCase):
    """``ConnectionTypes`` in ``--stage`` tokens.

    ``BUILD`` renders ``build`` and ``COMPUTE`` renders ``runtime``, so
    every stage token a reader sees can be passed straight back to
    ``--stage``; the expected values come from the ``Stage`` enum rather
    than re-hardcoded literals so a token spelling change cannot pass.
    """

    def test_build_only(self):
        self.assertEqual(
            utils.format_connection_types(['BUILD']), utils.Stage.BUILD.value
        )

    def test_compute_renders_as_the_runtime_token(self):
        self.assertEqual(
            utils.format_connection_types(['COMPUTE']),
            utils.Stage.RUNTIME.value,
        )

    def test_both_ordered_build_before_runtime(self):
        self.assertEqual(
            utils.format_connection_types(['COMPUTE', 'BUILD']),
            f'{utils.Stage.BUILD.value}, {utils.Stage.RUNTIME.value}',
        )

    def test_normalizes_case_of_the_wire_value(self):
        # Service output, not user input: matching is case-insensitive.
        self.assertEqual(
            utils.format_connection_types(['build']), utils.Stage.BUILD.value
        )

    def test_deduplicates(self):
        self.assertEqual(
            utils.format_connection_types(['BUILD', 'BUILD']),
            utils.Stage.BUILD.value,
        )

    def test_no_raw_wire_spelling_reaches_output(self):
        rendered = utils.format_connection_types(['BUILD', 'COMPUTE'])
        for stage in utils.Stage:
            self.assertNotIn(stage.connection_type, rendered)

    def test_unknown_value_is_kept_not_dropped(self):
        # A future ConnectionType has no stage token, so it is kept as-is
        # (upper case) rather than dressed up as one -- dropping it would
        # hide an attachment this CLI is too old to name.
        self.assertEqual(
            utils.format_connection_types(['DEPLOY', 'BUILD']),
            f'{utils.Stage.BUILD.value}, DEPLOY',
        )

    def test_empty_renders_placeholder(self):
        self.assertEqual(utils.format_connection_types([]), '-')
        self.assertEqual(utils.format_connection_types(None), '-')


class TestStageTokensForConnectionTypes(unittest.TestCase):
    """The Stage-backed translation the renderers share."""

    def test_returns_enum_token_values(self):
        self.assertEqual(
            utils.stage_tokens_for_connection_types(['COMPUTE', 'BUILD']),
            (utils.Stage.BUILD.value, utils.Stage.RUNTIME.value),
        )

    def test_tokens_are_accepted_by_parse_stages(self):
        # A token shown in output is a token --stage takes.
        tokens = utils.stage_tokens_for_connection_types(['COMPUTE', 'BUILD'])
        self.assertEqual(
            utils.parse_stages(list(tokens)),
            (utils.Stage.BUILD, utils.Stage.RUNTIME),
        )

    def test_blank_and_missing_values_are_ignored(self):
        self.assertEqual(utils.stage_tokens_for_connection_types(None), ())
        self.assertEqual(
            utils.stage_tokens_for_connection_types(['', '  ']), ()
        )

    def test_whitespace_is_tolerated(self):
        self.assertEqual(
            utils.stage_tokens_for_connection_types([' COMPUTE ']),
            (utils.Stage.RUNTIME.value,),
        )


class TestFormatAttachment(unittest.TestCase):
    def test_renders_env_app_and_usage(self):
        self.assertEqual(
            utils.format_attachment(_reference('prod', 'my-app', ['BUILD'])),
            f'my-app (env prod) -- {utils.Stage.BUILD.value}',
        )

    def test_missing_names_degrade_to_placeholder(self):
        self.assertEqual(
            utils.format_attachment({'ConnectionTypes': ['COMPUTE']}),
            f'- (env -) -- {utils.Stage.RUNTIME.value}',
        )


class TestRenderAttachedToSection(unittest.TestCase):
    """Environment, app, and how the connector is used."""

    def _render(self, attachments):
        stream = io.StringIO()
        utils.render_connector_detail(
            _connector_response(), stream=stream, attachments=attachments
        )
        return stream.getvalue()

    def test_build_only_attachment(self):
        out = self._render([_reference('prod', 'my-app', ['BUILD'])])
        self.assertIn('Attached to:', out)
        self.assertIn(f'my-app (env prod) -- {_BUILD}', out)
        self.assertNotIn(_RUNTIME, out)

    def test_compute_only_attachment_renders_the_runtime_token(self):
        out = self._render([_reference('prod', 'my-app', ['COMPUTE'])])
        self.assertIn(f'my-app (env prod) -- {_RUNTIME}', out)
        self.assertNotIn(_BUILD, out)

    def test_both_connection_types(self):
        out = self._render(
            [_reference('prod', 'my-app', ['COMPUTE', 'BUILD'])]
        )
        self.assertIn(f'my-app (env prod) -- {_BUILD}, {_RUNTIME}', out)

    def test_no_raw_connection_type_reaches_the_section(self):
        # The wire spellings never surface in output.
        out = self._render(
            [_reference('prod', 'my-app', ['BUILD', 'COMPUTE'])]
        )
        for stage in utils.Stage:
            self.assertNotIn(stage.connection_type, out)

    def test_attachments_across_multiple_apps(self):
        out = self._render(
            [
                _reference('dev', 'other-app', ['COMPUTE']),
                _reference('prod', 'my-app', ['BUILD', 'COMPUTE']),
                _reference('beta', 'my-app', ['BUILD']),
            ]
        )
        self.assertIn(f'my-app (env prod) -- {_BUILD}, {_RUNTIME}', out)
        self.assertIn(f'my-app (env beta) -- {_BUILD}', out)
        self.assertIn(f'other-app (env dev) -- {_RUNTIME}', out)
        # Ordered by app then environment so the apps group, the
        # first beside the label and the rest below it in the value column.
        rows = [line for line in out.splitlines() if '(env ' in line]
        self.assertEqual(
            rows,
            [
                f'  Attached to:     my-app (env beta) -- {_BUILD}',
                f'                   my-app (env prod) -- {_BUILD}, {_RUNTIME}',
                f'                   other-app (env dev) -- {_RUNTIME}',
            ],
        )

    def test_no_attachments_renders_explicit_not_attached_line(self):
        out = self._render([])
        self.assertIn(
            '  Attached to:     (not attached to any environment)',
            out.splitlines(),
        )

    def test_section_follows_the_connector_fields(self):
        out = self._render([_reference()])
        self.assertLess(out.index('Operator role:'), out.index('Attached to:'))

    def test_omitted_when_attachments_is_none(self):
        # create / edit --watch / connect render a connector they just
        # wrote without doing the reverse lookup: no section at all, which
        # is distinct from "attached to nothing".
        stream = io.StringIO()
        utils.render_connector_detail(_connector_response(), stream=stream)
        self.assertNotIn('Attached to', stream.getvalue())

    def test_connector_fields_still_render_with_attachments(self):
        out = self._render([_reference()])
        self.assertIn('Connector: my-connector', out)
        self.assertIn('subnet-0abc1234, subnet-0def5678', out)


class TestRenderConnectorJsonAttachments(unittest.TestCase):
    """Attachments ride along in ``--output json``."""

    def _render(self, attachments):
        stream = io.StringIO()
        utils.render_connector_json(
            _connector_response(ResponseMetadata={'RequestId': 'abc'}),
            _json_globals(),
            _session(),
            stream=stream,
            attachments=attachments,
        )
        return json.loads(stream.getvalue())

    def test_attachments_included_under_attached_environments(self):
        reference = _reference('prod', 'my-app', ['BUILD', 'COMPUTE'])
        payload = self._render([reference])
        # Every summary field passes through; ConnectionTypes is restated
        # in the --stage vocabulary, build first.
        expected = dict(reference, ConnectionTypes=[_BUILD, _RUNTIME])
        self.assertEqual(payload['AttachedEnvironments'], [expected])
        # Connector passthrough is untouched, metadata still stripped.
        self.assertEqual(payload['NetworkConnectorName'], 'my-connector')
        self.assertNotIn('ResponseMetadata', payload)

    def test_connection_types_use_the_stage_vocabulary(self):
        payload = self._render(
            [
                _reference('prod', 'my-app', ['COMPUTE']),
            ]
        )
        self.assertEqual(
            payload['AttachedEnvironments'][0]['ConnectionTypes'], [_RUNTIME]
        )

    def test_no_raw_connection_type_reaches_the_json(self):
        stream = io.StringIO()
        utils.render_connector_json(
            _connector_response(),
            _json_globals(),
            _session(),
            stream=stream,
            attachments=[_reference('prod', 'my-app', ['BUILD', 'COMPUTE'])],
        )
        emitted = stream.getvalue()
        for stage in utils.Stage:
            self.assertNotIn(stage.connection_type, emitted)

    def test_attachment_dicts_are_not_mutated(self):
        reference = _reference('prod', 'my-app', ['COMPUTE', 'BUILD'])
        self._render([reference])
        self.assertEqual(reference['ConnectionTypes'], ['COMPUTE', 'BUILD'])

    def test_empty_attachments_render_as_empty_list(self):
        payload = self._render([])
        self.assertEqual(payload['AttachedEnvironments'], [])

    def test_key_absent_when_attachments_is_none(self):
        stream = io.StringIO()
        utils.render_connector_json(
            _connector_response(), _json_globals(), _session(), stream=stream
        )
        self.assertNotIn('AttachedEnvironments', json.loads(stream.getvalue()))

    def test_attachments_sorted_like_the_text_view(self):
        payload = self._render(
            [
                _reference('dev', 'other-app', ['COMPUTE']),
                _reference('prod', 'my-app', ['BUILD']),
            ]
        )
        self.assertEqual(
            [
                ref['EnvironmentName']
                for ref in payload['AttachedEnvironments']
            ],
            ['prod', 'dev'],
        )

    def test_does_not_mutate_the_connector_response(self):
        response = _connector_response()
        utils.render_connector_json(
            response,
            _json_globals(),
            _session(),
            stream=io.StringIO(),
            attachments=[_reference()],
        )
        self.assertNotIn('AttachedEnvironments', response)


# ---------------------------------------------------------------------------
# ``--watch`` poller tests
# ---------------------------------------------------------------------------


class _FakeClock:
    """Deterministic monotonic clock; ``sleep`` advances time.

    Lets the poller tests exercise the timeout bound without real waits
    (mirrors the ``FakeClock`` used in ``test_waiter.py``).
    """

    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class _FakeConnectorApi:
    """Minimal ``AmplifyApiClient`` stand-in for the pollers.

    ``get_network_connector`` returns the next status from ``statuses``
    (the final entry repeats so a non-terminal sequence polls forever /
    until timeout) and records every call so tests can assert the poller
    hits ``GetNetworkConnector`` with the connector name.
    """

    def __init__(self, statuses, reason=None):
        self._statuses = list(statuses)
        self._reason = reason
        self.calls = []

    def get_network_connector(self, name):
        self.calls.append(name)
        if len(self._statuses) > 1:
            status = self._statuses.pop(0)
        else:
            status = self._statuses[0]
        response = {'NetworkConnectorName': name, 'Status': status}
        if self._reason is not None:
            response['StatusReason'] = self._reason
        return response


class TestWaitForNetworkConnectorCreate(unittest.TestCase):
    def test_returns_final_response_when_active(self):
        clock = _FakeClock()
        api = _FakeConnectorApi(['CREATING', 'CREATING', 'ACTIVE'])
        result = utils.wait_for_network_connector_create(
            api, 'my-connector', _sleep=clock.sleep, _now=clock.now
        )
        self.assertEqual(result['Status'], 'ACTIVE')
        # Polled GetNetworkConnector with the connector name each attempt.
        self.assertEqual(api.calls, ['my-connector'] * 3)

    def test_raises_on_failed_terminal(self):
        clock = _FakeClock()
        api = _FakeConnectorApi(['CREATING', 'CREATE_FAILED'])
        with self.assertRaises(AmplifyError) as ctx:
            utils.wait_for_network_connector_create(
                api, 'my-connector', _sleep=clock.sleep, _now=clock.now
            )
        self.assertIn('CREATE_FAILED', str(ctx.exception))

    def test_failed_surfaces_status_reason_when_present(self):
        clock = _FakeClock()
        api = _FakeConnectorApi(['CREATE_FAILED'], reason='ENI limit exceeded')
        with self.assertRaises(AmplifyError) as ctx:
            utils.wait_for_network_connector_create(
                api, 'c', _sleep=clock.sleep, _now=clock.now
            )
        self.assertIn('ENI limit exceeded', str(ctx.exception))

    def test_failed_without_reason_uses_fallback(self):
        # No read API populates StatusReason, so the poller must
        # degrade to a generic message rather than raise a KeyError.
        clock = _FakeClock()
        api = _FakeConnectorApi(['CREATE_FAILED'])
        with self.assertRaises(AmplifyError) as ctx:
            utils.wait_for_network_connector_create(
                api, 'c', _sleep=clock.sleep, _now=clock.now
            )
        self.assertIn('no reason provided', str(ctx.exception))

    def test_times_out_when_never_terminal(self):
        clock = _FakeClock()
        api = _FakeConnectorApi(['CREATING'])
        with self.assertRaises(AmplifyError) as ctx:
            utils.wait_for_network_connector_create(
                api,
                'c',
                interval=5,
                timeout=10,
                _sleep=clock.sleep,
                _now=clock.now,
            )
        self.assertIn('Timed out', str(ctx.exception))

    def test_timeout_stays_unclassified(self):
        # The network family rides the shared poller, so it inherits
        # whatever a poll deadline is classified as. Not 243: the
        # CreateNetworkConnector call at create.py:261 returned 2xx
        # before this loop, so delivery is known. Pinned so the network
        # family moves visibly when the contract decides.
        clock = _FakeClock()
        api = _FakeConnectorApi(['CREATING'])
        with self.assertRaises(AmplifyError) as ctx:
            utils.wait_for_network_connector_create(
                api,
                'c',
                interval=5,
                timeout=10,
                _sleep=clock.sleep,
                _now=clock.now,
            )
        # ``WaitTimeout`` is a subclass added so the CI/agent cap can
        # tell "we stopped watching" from a real failure. It deliberately
        # does not define its own ``exit_code``, so the unclassified pin
        # still holds -- asserted structurally, which also catches a
        # subclass that tried to carry its own code.
        self.assertIsInstance(ctx.exception, AmplifyError)
        self.assertNotIn('exit_code', type(ctx.exception).__dict__)
        self.assertEqual(ctx.exception.exit_code, GENERAL_ERROR_RC)

    def test_failed_terminal_stays_unclassified(self):
        # FAILED carries no reason code on the wire for connectors, so
        # the fault is unattributable and the code stays unclassified.
        clock = _FakeClock()
        api = _FakeConnectorApi(['CREATE_FAILED'])
        with self.assertRaises(AmplifyError) as ctx:
            utils.wait_for_network_connector_create(
                api, 'c', _sleep=clock.sleep, _now=clock.now
            )
        self.assertIs(type(ctx.exception), OperationFailedError)
        self.assertEqual(ctx.exception.exit_code, GENERAL_ERROR_RC)

    def test_timeout_message_includes_operation_label(self):
        clock = _FakeClock()
        api = _FakeConnectorApi(['CREATING'])
        with self.assertRaises(AmplifyError) as ctx:
            utils.wait_for_network_connector_create(
                api,
                'c',
                interval=5,
                timeout=5,
                _sleep=clock.sleep,
                _now=clock.now,
            )
        self.assertIn('network connector creation', str(ctx.exception))

    def test_keyboard_interrupt_propagates(self):
        # Ctrl+C during the blocking sleep must propagate (not be caught)
        # so the base command envelope returns the interrupt RC without
        # cancelling the in-flight provisioning.
        def interrupt(_seconds):
            raise KeyboardInterrupt

        api = _FakeConnectorApi(['CREATING'])
        with self.assertRaises(KeyboardInterrupt):
            utils.wait_for_network_connector_create(
                api, 'c', _sleep=interrupt, _now=lambda: 0.0
            )
        # It polled once before sleeping/interrupting, and never cancelled.
        self.assertEqual(api.calls, ['c'])


class TestWaitForNetworkConnectorEdit(unittest.TestCase):
    def test_returns_final_response_when_active(self):
        clock = _FakeClock()
        api = _FakeConnectorApi(['UPDATING', 'ACTIVE'])
        result = utils.wait_for_network_connector_edit(
            api, 'my-connector', _sleep=clock.sleep, _now=clock.now
        )
        self.assertEqual(result['Status'], 'ACTIVE')
        self.assertEqual(api.calls, ['my-connector', 'my-connector'])

    def test_raises_on_update_failed_terminal(self):
        clock = _FakeClock()
        api = _FakeConnectorApi(['UPDATING', 'UPDATE_FAILED'])
        with self.assertRaises(AmplifyError) as ctx:
            utils.wait_for_network_connector_edit(
                api, 'my-connector', _sleep=clock.sleep, _now=clock.now
            )
        self.assertIn('UPDATE_FAILED', str(ctx.exception))

    def test_create_failed_status_is_not_terminal_for_edit(self):
        # ``FAILED`` is a create-only terminal state; for edit it is
        # transient, so the poller keeps going and eventually times out
        # rather than treating it as a settled failure.
        clock = _FakeClock()
        api = _FakeConnectorApi(['CREATE_FAILED'])
        with self.assertRaises(AmplifyError) as ctx:
            utils.wait_for_network_connector_edit(
                api,
                'c',
                interval=5,
                timeout=10,
                _sleep=clock.sleep,
                _now=clock.now,
            )
        self.assertIn('Timed out', str(ctx.exception))

    def test_timeout_stays_unclassified(self):
        # As with create: UpdateNetworkConnector returned 2xx at
        # edit.py:264 before this loop, so a deadline is neither 243 nor
        # a failure of the service.
        clock = _FakeClock()
        api = _FakeConnectorApi(['UPDATING'])
        with self.assertRaises(AmplifyError) as ctx:
            utils.wait_for_network_connector_edit(
                api,
                'c',
                interval=5,
                timeout=10,
                _sleep=clock.sleep,
                _now=clock.now,
            )
        # ``WaitTimeout`` is a subclass added so the CI/agent cap can
        # tell "we stopped watching" from a real failure. It deliberately
        # does not define its own ``exit_code``, so the unclassified pin
        # still holds -- asserted structurally, which also catches a
        # subclass that tried to carry its own code.
        self.assertIsInstance(ctx.exception, AmplifyError)
        self.assertNotIn('exit_code', type(ctx.exception).__dict__)
        self.assertEqual(ctx.exception.exit_code, GENERAL_ERROR_RC)

    def test_timeout_message_includes_operation_label(self):
        clock = _FakeClock()
        api = _FakeConnectorApi(['UPDATING'])
        with self.assertRaises(AmplifyError) as ctx:
            utils.wait_for_network_connector_edit(
                api,
                'c',
                interval=5,
                timeout=5,
                _sleep=clock.sleep,
                _now=clock.now,
            )
        self.assertIn('network connector update', str(ctx.exception))

    def test_keyboard_interrupt_propagates(self):
        def interrupt(_seconds):
            raise KeyboardInterrupt

        api = _FakeConnectorApi(['UPDATING'])
        with self.assertRaises(KeyboardInterrupt):
            utils.wait_for_network_connector_edit(
                api, 'c', _sleep=interrupt, _now=lambda: 0.0
            )
        self.assertEqual(api.calls, ['c'])


if __name__ == '__main__':
    unittest.main()


class TestIsHeadless(unittest.TestCase):
    """``is_headless`` reads the ``CI`` env var."""

    def test_absent_ci_is_interactive(self):
        self.assertFalse(utils.is_headless(environ={}))

    def test_ci_true_is_headless(self):
        self.assertTrue(utils.is_headless(environ={'CI': 'true'}))

    def test_ci_arbitrary_value_is_headless(self):
        self.assertTrue(utils.is_headless(environ={'CI': '1'}))

    def test_ci_explicitly_false_is_interactive(self):
        for value in ('', '0', 'false', 'False', 'NO', 'no'):
            self.assertFalse(
                utils.is_headless(environ={'CI': value}),
                f'CI={value!r} should be treated as interactive',
            )


class TestPromptForRequiredOption(unittest.TestCase):
    """``prompt_for_required_option`` prompting vs headless."""

    def test_headless_raises_without_prompting(self):
        err = io.StringIO()
        prompted = []
        with self.assertRaises(AmplifyError) as ctx:
            utils.prompt_for_required_option(
                '--name',
                'the connector name',
                environ={'CI': 'true'},
                input_fn=lambda: prompted.append(True) or 'x',
                err_stream=err,
            )
        self.assertIn('--name', str(ctx.exception))
        self.assertIn('CI', str(ctx.exception))
        # No prompt written and input never read in a headless env.
        self.assertEqual(err.getvalue(), '')
        self.assertEqual(prompted, [])

    def test_interactive_prompts_and_returns_scalar(self):
        err = io.StringIO()
        value = utils.prompt_for_required_option(
            '--name',
            'the connector name',
            example='my-connector',
            environ={},
            input_fn=lambda: 'my-conn',
            err_stream=err,
        )
        self.assertEqual(value, 'my-conn')
        self.assertIn('the connector name', err.getvalue())
        self.assertIn('my-connector', err.getvalue())

    def test_interactive_strips_scalar_reply(self):
        value = utils.prompt_for_required_option(
            '--operator-role-arn',
            'the operator role ARN',
            environ={},
            input_fn=lambda: '  arn:aws:iam::123456789012:role/R  ',
            err_stream=io.StringIO(),
        )
        self.assertEqual(value, 'arn:aws:iam::123456789012:role/R')

    def test_list_reply_split_on_commas_and_whitespace(self):
        for reply in (
            'subnet-1,subnet-2',
            'subnet-1 subnet-2',
            ' subnet-1 , subnet-2 ',
        ):
            value = utils.prompt_for_required_option(
                '--subnet',
                'the subnet id(s)',
                is_list=True,
                environ={},
                input_fn=lambda r=reply: r,
                err_stream=io.StringIO(),
            )
            self.assertEqual(value, ['subnet-1', 'subnet-2'])

    def test_empty_reply_raises(self):
        with self.assertRaises(AmplifyError) as ctx:
            utils.prompt_for_required_option(
                '--name',
                'the connector name',
                environ={},
                input_fn=lambda: '   ',
                err_stream=io.StringIO(),
            )
        self.assertIn('--name', str(ctx.exception))

    def test_eof_reply_raises(self):
        def _raise_eof():
            raise EOFError()

        with self.assertRaises(AmplifyError) as ctx:
            utils.prompt_for_required_option(
                '--name',
                'the connector name',
                environ={},
                input_fn=_raise_eof,
                err_stream=io.StringIO(),
            )
        self.assertIn('--name', str(ctx.exception))


class TestStageEnum(unittest.TestCase):
    """The ``Stage`` enum is the single source of truth."""

    def test_declaration_order_is_build_then_runtime(self):
        self.assertEqual(
            tuple(utils.Stage), (utils.Stage.BUILD, utils.Stage.RUNTIME)
        )

    def test_member_value_is_the_user_facing_token(self):
        self.assertEqual(str(utils.Stage.BUILD), utils.Stage.BUILD.value)
        self.assertEqual(str(utils.Stage.RUNTIME), utils.Stage.RUNTIME.value)

    def test_stage_tokens_mirror_the_enum(self):
        self.assertEqual(
            utils.STAGE_TOKENS,
            tuple(stage.value for stage in utils.Stage),
        )

    def test_wire_param_mapping(self):
        self.assertEqual(
            utils.Stage.BUILD.wire_param, 'build_network_connector_name'
        )
        self.assertEqual(
            utils.Stage.RUNTIME.wire_param, 'compute_network_connector_name'
        )


class TestParseStages(unittest.TestCase):
    """``parse_stages`` token validation and set semantics."""

    BOTH = (utils.Stage.BUILD, utils.Stage.RUNTIME)

    def test_absent_flag_resolves_to_both_stages(self):
        self.assertEqual(utils.parse_stages(None), self.BOTH)

    def test_empty_list_resolves_to_both_stages(self):
        self.assertEqual(utils.parse_stages([]), self.BOTH)

    def test_single_build(self):
        self.assertEqual(utils.parse_stages(['build']), (utils.Stage.BUILD,))

    def test_single_runtime(self):
        self.assertEqual(
            utils.parse_stages(['runtime']), (utils.Stage.RUNTIME,)
        )

    def test_strips_surrounding_whitespace(self):
        self.assertEqual(utils.parse_stages([' build ']), (utils.Stage.BUILD,))
        self.assertEqual(
            utils.parse_stages(['\truntime\n']), (utils.Stage.RUNTIME,)
        )

    def test_duplicates_collapse(self):
        self.assertEqual(
            utils.parse_stages(['build', 'build']), (utils.Stage.BUILD,)
        )
        self.assertEqual(
            utils.parse_stages(['runtime', ' runtime ']),
            (utils.Stage.RUNTIME,),
        )

    def test_supply_order_is_irrelevant(self):
        for supplied in (
            ['build', 'runtime'],
            ['runtime', 'build'],
            ['runtime', 'build', 'runtime'],
        ):
            self.assertEqual(
                utils.parse_stages(supplied),
                self.BOTH,
                f'{supplied!r} should resolve to build then runtime',
            )

    def test_rejects_case_only_variants_with_lowercase_hint(self):
        for value in ('BUILD', 'Build', 'Runtime', 'RUNTIME'):
            with self.assertRaises(AmplifyError) as ctx:
                utils.parse_stages([value])
            message = str(ctx.exception)
            self.assertIn('--stage', message)
            self.assertIn(f"'{value}'", message)
            self.assertIn('lowercase', message)

    def test_rejects_unknown_token_without_lowercase_hint(self):
        with self.assertRaises(AmplifyError) as ctx:
            utils.parse_stages(['deploy'])
        message = str(ctx.exception)
        self.assertIn("'deploy'", message)
        self.assertNotIn('lowercase', message)

    def test_rejection_message_names_both_accepted_tokens(self):
        with self.assertRaises(AmplifyError) as ctx:
            utils.parse_stages(['deploy'])
        message = str(ctx.exception)
        for token in utils.STAGE_TOKENS:
            self.assertIn(f"'{token}'", message)

    def test_lists_every_rejected_value_in_supply_order(self):
        with self.assertRaises(AmplifyError) as ctx:
            utils.parse_stages(['zzz', 'build', 'Runtime', 'aaa'])
        message = str(ctx.exception)
        positions = [
            message.index(f"'{value}'") for value in ('zzz', 'Runtime', 'aaa')
        ]
        self.assertEqual(positions, sorted(positions))
        # A case-only variant anywhere in the list earns the hint.
        self.assertIn('lowercase', message)

    def test_rejects_when_only_one_of_several_values_is_invalid(self):
        with self.assertRaises(AmplifyError) as ctx:
            utils.parse_stages(['build', 'runtime', 'staging'])
        self.assertIn("'staging'", str(ctx.exception))

    def test_empty_string_value_is_rejected(self):
        with self.assertRaises(AmplifyError) as ctx:
            utils.parse_stages(['   '])
        self.assertIn('--stage', str(ctx.exception))


class TestOrderStages(unittest.TestCase):
    """``order_stages`` renders declaration order, de-duplicated."""

    def test_orders_build_before_runtime(self):
        self.assertEqual(
            utils.order_stages([utils.Stage.RUNTIME, utils.Stage.BUILD]),
            (utils.Stage.BUILD, utils.Stage.RUNTIME),
        )

    def test_collapses_duplicates(self):
        self.assertEqual(
            utils.order_stages([utils.Stage.BUILD, utils.Stage.BUILD]),
            (utils.Stage.BUILD,),
        )

    def test_empty_and_none_yield_no_stages(self):
        self.assertEqual(utils.order_stages([]), ())
        self.assertEqual(utils.order_stages(None), ())


class TestStageWireParams(unittest.TestCase):
    """``stage_wire_params`` maps stages to ``update_environment`` kwargs."""

    def test_single_stage_yields_only_that_field(self):
        self.assertEqual(
            utils.stage_wire_params([utils.Stage.BUILD], 'arn'),
            {utils.Stage.BUILD.wire_param: 'arn'},
        )
        self.assertEqual(
            utils.stage_wire_params([utils.Stage.RUNTIME], 'arn'),
            {utils.Stage.RUNTIME.wire_param: 'arn'},
        )

    def test_both_stages_yield_both_fields_in_output_order(self):
        params = utils.stage_wire_params(
            [utils.Stage.RUNTIME, utils.Stage.BUILD], 'arn'
        )
        self.assertEqual(
            list(params),
            [utils.Stage.BUILD.wire_param, utils.Stage.RUNTIME.wire_param],
        )
        self.assertEqual(set(params.values()), {'arn'})

    def test_no_stages_yields_no_fields(self):
        self.assertEqual(utils.stage_wire_params([], 'arn'), {})


# ---------------------------------------------------------------------------
# Operator-role preflight: ARN parsing
# ---------------------------------------------------------------------------


class TestParseRoleArn(unittest.TestCase):
    def test_returns_account_and_role_name(self):
        self.assertEqual(
            utils.parse_role_arn(
                'arn:aws:iam::123456789012:role/MyOperatorRole'
            ),
            ('123456789012', 'MyOperatorRole'),
        )

    def test_drops_the_path_because_get_role_takes_the_leaf_name(self):
        self.assertEqual(
            utils.parse_role_arn(
                'arn:aws:iam::123456789012:role/team/net/MyRole'
            ),
            ('123456789012', 'MyRole'),
        )

    def test_reads_a_non_default_partition(self):
        self.assertEqual(
            utils.parse_role_arn(
                'arn:aws-us-gov:iam::123456789012:role/MyRole'
            ),
            ('123456789012', 'MyRole'),
        )

    def test_rejects_a_non_role_iam_arn(self):
        self.assertEqual(
            utils.parse_role_arn('arn:aws:iam::123456789012:user/Bob'),
            (None, None),
        )

    def test_rejects_another_services_arn(self):
        self.assertEqual(
            utils.parse_role_arn('arn:aws:s3:::my-bucket'), (None, None)
        )

    def test_rejects_empty_input(self):
        self.assertEqual(utils.parse_role_arn(''), (None, None))
        self.assertEqual(utils.parse_role_arn(None), (None, None))


# ---------------------------------------------------------------------------
# Operator-role preflight: trust-policy verdict
# ---------------------------------------------------------------------------


def _trust_statement(
    principal=None,
    effect='Allow',
    action='sts:AssumeRole',
    **extra,
):
    """One trust-policy statement, defaulting to the shape the service
    documents for a customer's operator role."""
    if principal is None:
        principal = {'Service': utils.CONNECTOR_SERVICE_PRINCIPAL}
    statement = {'Effect': effect, 'Principal': principal, 'Action': action}
    statement.update(extra)
    return statement


def _trust_policy(*statements):
    return {'Version': '2012-10-17', 'Statement': list(statements)}


class TestTrustPolicyAllowsConnectorService(unittest.TestCase):
    """Three-way verdict: allows / plainly does not / unreadable."""

    def test_allows_the_documented_customer_principal(self):
        self.assertIs(
            utils.trust_policy_allows_connector_service(
                _trust_policy(_trust_statement())
            ),
            True,
        )

    def test_allows_an_internal_service_principal(self):
        policy = _trust_policy(
            _trust_statement(
                principal={
                    'Service': 'prod.hostingdataplane.amplifygen3.aws.internal'
                }
            )
        )
        self.assertIs(
            utils.trust_policy_allows_connector_service(policy), True
        )

    def test_allows_a_principal_listed_among_others(self):
        policy = _trust_policy(
            _trust_statement(
                principal={
                    'Service': [
                        'ec2.amazonaws.com',
                        utils.CONNECTOR_SERVICE_PRINCIPAL,
                    ]
                }
            )
        )
        self.assertIs(
            utils.trust_policy_allows_connector_service(policy), True
        )

    def test_allows_a_wildcard_principal(self):
        for principal in ('*', {'AWS': '*'}, {'Service': '*'}):
            with self.subTest(principal=principal):
                self.assertIs(
                    utils.trust_policy_allows_connector_service(
                        _trust_policy(_trust_statement(principal=principal))
                    ),
                    True,
                )

    def test_allows_a_globbed_action(self):
        for action in ('*', 'sts:*', 'sts:Assume*'):
            with self.subTest(action=action):
                self.assertIs(
                    utils.trust_policy_allows_connector_service(
                        _trust_policy(_trust_statement(action=action))
                    ),
                    True,
                )

    def test_matching_is_case_insensitive(self):
        policy = _trust_policy(
            _trust_statement(
                principal={
                    'Service': utils.CONNECTOR_SERVICE_PRINCIPAL.upper()
                },
                effect='ALLOW',
                action='STS:ASSUMEROLE',
            )
        )
        self.assertIs(
            utils.trust_policy_allows_connector_service(policy), True
        )

    def test_reads_a_single_statement_object(self):
        policy = {
            'Version': '2012-10-17',
            'Statement': _trust_statement(),
        }
        self.assertIs(
            utils.trust_policy_allows_connector_service(policy), True
        )

    def test_reads_a_url_encoded_document(self):
        from urllib.parse import quote

        document = quote(json.dumps(_trust_policy(_trust_statement())))
        self.assertIs(
            utils.trust_policy_allows_connector_service(document), True
        )

    def test_rejects_another_services_principal(self):
        policy = _trust_policy(
            _trust_statement(principal={'Service': 'ec2.amazonaws.com'})
        )
        self.assertIs(
            utils.trust_policy_allows_connector_service(policy), False
        )

    def test_rejects_the_amplify_app_role_principal(self):
        # An Amplify *app* role trusts the bare service principal, not
        # the network-connector one, so it cannot stand in as the
        # operator role.
        policy = _trust_policy(
            _trust_statement(
                principal={'Service': 'amplifygen3.amazonaws.com'}
            )
        )
        self.assertIs(
            utils.trust_policy_allows_connector_service(policy), False
        )

    def test_rejects_a_lookalike_principal_without_a_dot_boundary(self):
        policy = _trust_policy(
            _trust_statement(
                principal={
                    'Service': 'evil-' + utils.CONNECTOR_SERVICE_PRINCIPAL
                }
            )
        )
        self.assertIs(
            utils.trust_policy_allows_connector_service(policy), False
        )

    def test_rejects_an_account_only_principal(self):
        policy = _trust_policy(
            _trust_statement(
                principal={'AWS': 'arn:aws:iam::123456789012:root'}
            )
        )
        self.assertIs(
            utils.trust_policy_allows_connector_service(policy), False
        )

    def test_rejects_an_unrelated_action(self):
        policy = _trust_policy(_trust_statement(action='s3:GetObject'))
        self.assertIs(
            utils.trust_policy_allows_connector_service(policy), False
        )

    def test_rejects_a_deny_only_document(self):
        policy = _trust_policy(_trust_statement(effect='Deny'))
        self.assertIs(
            utils.trust_policy_allows_connector_service(policy), False
        )

    def test_a_matching_statement_outweighs_an_unreadable_one(self):
        policy = _trust_policy(
            _trust_statement(
                principal={'Service': 'ec2.amazonaws.com'},
                NotPrincipal={'Service': 'ec2.amazonaws.com'},
            ),
            _trust_statement(),
        )
        self.assertIs(
            utils.trust_policy_allows_connector_service(policy), True
        )

    def test_an_unreadable_statement_makes_the_whole_document_unreadable(
        self,
    ):
        policy = _trust_policy(
            _trust_statement(principal={'Service': 'ec2.amazonaws.com'}),
            _trust_statement(NotAction='sts:AssumeRole'),
        )
        self.assertIsNone(utils.trust_policy_allows_connector_service(policy))

    def test_unreadable_shapes_yield_no_verdict(self):
        unreadable = (
            None,
            MagicMock(),
            'not json at all {',
            {},
            {'Statement': []},
            {'Statement': 'a string'},
            _trust_policy('a string'),
            _trust_policy(_trust_statement(principal={'Federated': 'x'})),
            _trust_policy(_trust_statement(principal=7)),
            _trust_policy(_trust_statement(effect=None)),
            _trust_policy({'Effect': 'Allow', 'Principal': {'AWS': '*'}}),
        )
        for document in unreadable:
            with self.subTest(document=document):
                self.assertIsNone(
                    utils.trust_policy_allows_connector_service(document)
                )


# ---------------------------------------------------------------------------
# Operator-role preflight: the check itself
# ---------------------------------------------------------------------------

_PREFLIGHT_ROLE_ARN = 'arn:aws:iam::123456789012:role/MyOperatorRole'


class _AwsError(Exception):
    """``ClientError``-shaped failure, which the check duck-types on."""

    def __init__(self, code):
        super().__init__(code)
        self.response = {'Error': {'Code': code}}


class _FakeIam:
    """IAM stub recording the ``GetRole`` calls made against it."""

    def __init__(self, document=None, error=None, response=None):
        self._response = (
            response
            if response is not None
            else {'Role': {'AssumeRolePolicyDocument': document}}
        )
        self._error = error
        self.calls = []

    def get_role(self, **kwargs):
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._response


class TestPrecheckOperatorRole(unittest.TestCase):
    def test_passes_a_role_that_trusts_amplify(self):
        iam = _FakeIam(document=_trust_policy(_trust_statement()))
        utils.precheck_operator_role(iam, _PREFLIGHT_ROLE_ARN)
        self.assertEqual(iam.calls, [{'RoleName': 'MyOperatorRole'}])

    def test_fails_a_role_that_does_not_exist(self):
        for code in ('NoSuchEntity', 'NoSuchEntityException'):
            with self.subTest(code=code):
                iam = _FakeIam(error=_AwsError(code))
                with self.assertRaises(ValidationError) as caught:
                    utils.precheck_operator_role(iam, _PREFLIGHT_ROLE_ARN)
                message = str(caught.exception)
                self.assertIn('does not exist', message)
                self.assertIn('MyOperatorRole', message)
                self.assertIn('123456789012', message)

    def test_fails_a_role_that_does_not_trust_amplify(self):
        iam = _FakeIam(
            document=_trust_policy(
                _trust_statement(principal={'Service': 'ec2.amazonaws.com'})
            )
        )
        with self.assertRaises(ValidationError) as caught:
            utils.precheck_operator_role(iam, _PREFLIGHT_ROLE_ARN)
        message = str(caught.exception)
        self.assertIn('cannot assume', message)
        self.assertIn('MyOperatorRole', message)
        self.assertIn(utils.CONNECTOR_SERVICE_PRINCIPAL, message)

    def test_skips_when_the_caller_cannot_read_the_role(self):
        for code in ('AccessDenied', 'AccessDeniedException', 'Throttling'):
            with self.subTest(code=code):
                iam = _FakeIam(error=_AwsError(code))
                utils.precheck_operator_role(iam, _PREFLIGHT_ROLE_ARN)

    def test_skips_when_get_role_fails_without_an_error_code(self):
        iam = _FakeIam(error=RuntimeError('socket closed'))
        utils.precheck_operator_role(iam, _PREFLIGHT_ROLE_ARN)

    def test_skips_an_unreadable_trust_policy(self):
        iam = _FakeIam(document=MagicMock())
        utils.precheck_operator_role(iam, _PREFLIGHT_ROLE_ARN)

    def test_skips_a_response_without_a_role(self):
        for response in ({}, {'Role': None}, {'Role': 'a string'}):
            with self.subTest(response=response):
                iam = _FakeIam(response=response)
                utils.precheck_operator_role(iam, _PREFLIGHT_ROLE_ARN)

    def test_does_not_call_iam_for_an_unparseable_arn(self):
        iam = _FakeIam(document=_trust_policy(_trust_statement()))
        utils.precheck_operator_role(iam, 'arn:aws:s3:::my-bucket')
        self.assertEqual(iam.calls, [])

    def test_asks_iam_for_the_leaf_name_of_a_role_with_a_path(self):
        iam = _FakeIam(document=_trust_policy(_trust_statement()))
        utils.precheck_operator_role(
            iam, 'arn:aws:iam::123456789012:role/team/net/MyRole'
        )
        self.assertEqual(iam.calls, [{'RoleName': 'MyRole'}])
