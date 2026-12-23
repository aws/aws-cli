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
"""Unit tests for ``NetworkListCommand`` (``aws amplifygen3 network list``).

Coverage:

* Multi-page aggregation -- with the real ``AmplifyApiClient`` over a
  stubbed botocore client, the command follows ``NextToken`` to
  completion and renders every connector from every page in one table.
* Row rendering -- one NAME / STATUS row per connector, in that
  column order, header included, RC 0. No VPC column.
* ``--output json`` -- the aggregated summaries under the
  ``NetworkConnectors`` key, no table text.
* Empty state -- a short message and RC 0 when the account/region has no
  connectors; ``--output json`` still emits an empty list.
* ``--show-attachments`` -- the opt-in attached-environment count column:
  one reverse-lookup call per connector, the count rendered as an extra
  column (including a zero
  count across multiple connectors) and carried in ``--output json``.
* The flag's default -- absent, the listing makes **no**
  ``get_environments_for_network_connector`` calls and its text / JSON
  output is unchanged, which is the whole point of making the N+1 count
  opt-in.
"""

import contextlib
import io
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
)
from awscli.customizations.amplifygen3.network.list import NetworkListCommand

_MODULE = 'awscli.customizations.amplifygen3.network.list'

# Sentinel to distinguish "use the default" from "pass this value".
_DEFAULT = object()


def _make_command():
    return NetworkListCommand(MagicMock())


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


def _make_parsed_args(show_attachments=False):
    """Parsed args with the ``--show-attachments`` flag set explicitly.

    A bare ``MagicMock`` would make the flag look truthy, so every test
    goes through here to state the flag's value outright -- ``False`` being
    the default the command must honor.
    """
    args = MagicMock()
    args.show_attachments = show_attachments
    return args


def _summary(name, status='ACTIVE'):
    """A representative ``NetworkConnectorSummary`` item."""
    return {
        'NetworkConnectorName': name,
        'NetworkConnectorArn': (
            f'arn:aws:amplifygen3:us-west-2:123456789012:network-connector/{name}'
        ),
        'Status': status,
        'CreatedAt': '2025-01-01T00:00:00Z',
    }


_CONNECTORS = [
    _summary('alpha', status='ACTIVE'),
    _summary('beta', status='CREATING'),
    _summary('gamma-longer-name', status='FAILED'),
]


def _run(
    cmd,
    parsed_globals=None,
    *,
    connectors=_DEFAULT,
    side_effect=None,
    show_attachments=False,
    attachments=None,
    attachments_side_effect=None,
):
    """Drive ``cmd._run_main`` with a mocked ``AmplifyApiClient``.

    Returns ``(rc, stdout_str, stderr_str, mock_api_cls)``.

    Patches applied (in the list module namespace):
    * ``AmplifyApiClient`` -- the service client (``list_network_connectors`` and,
      for ``--show-attachments``, ``get_environments_for_network_connector``).
    * ``validate_aws_credentials`` -- no-op credential check.

    ``attachments`` maps a connector name to the reverse-lookup result the
    stub returns for it (default: no attachments), and
    ``attachments_side_effect`` replaces the stub outright so error paths
    can be exercised.

    The rendering helpers run unpatched so the tests assert on the output
    a user actually sees.
    """
    parsed_globals = parsed_globals or _make_parsed_globals()

    with contextlib.ExitStack() as stack:
        mock_api_cls = stack.enter_context(
            patch(f'{_MODULE}.AmplifyApiClient')
        )
        stack.enter_context(patch(f'{_MODULE}.validate_aws_credentials'))

        api = mock_api_cls.return_value
        if side_effect is not None:
            api.list_network_connectors.side_effect = side_effect
        elif connectors is _DEFAULT:
            api.list_network_connectors.return_value = list(_CONNECTORS)
        else:
            api.list_network_connectors.return_value = connectors

        if attachments_side_effect is not None:
            api.get_environments_for_network_connector.side_effect = (
                attachments_side_effect
            )
        else:
            lookup = dict(attachments or {})
            api.get_environments_for_network_connector.side_effect = (
                lambda name: list(lookup.get(name, []))
            )

        stdout, stderr = io.StringIO(), io.StringIO()
        stack.enter_context(patch('sys.stdout', stdout))
        stack.enter_context(patch('sys.stderr', stderr))

        rc = cmd._run_main(
            _make_parsed_args(show_attachments=show_attachments),
            parsed_globals,
        )

    return rc, stdout.getvalue(), stderr.getvalue(), mock_api_cls


def _run_with_real_client(cmd, pages, parsed_globals=None):
    """Drive ``cmd._run_main`` with a real ``AmplifyApiClient``.

    ``pages`` are the successive ``ListNetworkConnectors`` responses the
    stubbed botocore client returns, so the client's own ``NextToken``
    pagination loop runs for real.

    Returns ``(rc, stdout_str, stderr_str, botocore_client)`` so callers
    can assert on the per-page request kwargs.
    """
    parsed_globals = parsed_globals or _make_parsed_globals()

    botocore_client = MagicMock()
    botocore_client.list_network_connectors.side_effect = list(pages)
    session = MagicMock()
    session.create_client.return_value = botocore_client

    def _factory(
        _session, region_name=None, endpoint_url=None, parsed_globals=None
    ):
        return AmplifyApiClient(
            session,
            region_name=region_name,
            endpoint_url=endpoint_url or 'https://amplify.example.com',
            parsed_globals=parsed_globals,
        )

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch(f'{_MODULE}.AmplifyApiClient', _factory))
        stack.enter_context(patch(f'{_MODULE}.validate_aws_credentials'))

        stdout, stderr = io.StringIO(), io.StringIO()
        stack.enter_context(patch('sys.stdout', stdout))
        stack.enter_context(patch('sys.stderr', stderr))

        rc = cmd._run_main(_make_parsed_args(), parsed_globals)

    return rc, stdout.getvalue(), stderr.getvalue(), botocore_client


def _data_rows(stdout):
    """The table's data lines (header and blank lines dropped)."""
    lines = [line for line in stdout.splitlines() if line.strip()]
    return lines[1:]


# ---------------------------------------------------------------------------
# Multi-page aggregation
# ---------------------------------------------------------------------------


class TestMultiPageAggregation(unittest.TestCase):
    """Follow ``NextToken`` to completion, render every page."""

    def setUp(self):
        self.pages = [
            {
                'NetworkConnectors': [_summary('alpha'), _summary('beta')],
                'NextToken': 'token-page-2',
            },
            {
                'NetworkConnectors': [_summary('gamma')],
                'NextToken': 'token-page-3',
            },
            {'NetworkConnectors': [_summary('delta')]},
        ]
        cmd = _make_command()
        self.rc, self.stdout, self.stderr, self.client = _run_with_real_client(
            cmd, self.pages
        )

    def test_exits_zero_with_clean_stderr(self):
        self.assertEqual(self.rc, 0)
        self.assertEqual(self.stderr, '')

    def test_every_page_is_requested(self):
        self.assertEqual(
            self.client.list_network_connectors.call_count, len(self.pages)
        )

    def test_first_request_carries_no_next_token(self):
        first = self.client.list_network_connectors.call_args_list[0]
        self.assertNotIn('NextToken', first.kwargs)

    def test_subsequent_requests_carry_the_previous_next_token(self):
        calls = self.client.list_network_connectors.call_args_list
        self.assertEqual(calls[1].kwargs['NextToken'], 'token-page-2')
        self.assertEqual(calls[2].kwargs['NextToken'], 'token-page-3')

    def test_renders_one_row_per_connector_across_all_pages(self):
        self.assertEqual(len(_data_rows(self.stdout)), 4)

    def test_renders_every_connector_name(self):
        for name in ('alpha', 'beta', 'gamma', 'delta'):
            self.assertIn(name, self.stdout)

    def test_json_output_aggregates_every_page(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run_with_real_client(
            cmd,
            self.pages,
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        payload = json.loads(stdout)
        self.assertEqual(
            [
                item['NetworkConnectorName']
                for item in payload['NetworkConnectors']
            ],
            ['alpha', 'beta', 'gamma', 'delta'],
        )

    def test_single_page_response_makes_exactly_one_call(self):
        cmd = _make_command()
        rc, stdout, _, client = _run_with_real_client(
            cmd, [{'NetworkConnectors': [_summary('solo')]}]
        )
        self.assertEqual(rc, 0)
        client.list_network_connectors.assert_called_once()
        self.assertEqual(len(_data_rows(stdout)), 1)


# ---------------------------------------------------------------------------
# Row rendering
# ---------------------------------------------------------------------------


class TestRowRendering(unittest.TestCase):
    """NAME / STATUS header plus one row per connector."""

    def setUp(self):
        cmd = _make_command()
        self.rc, self.stdout, self.stderr, self.mock_api_cls = _run(cmd)
        self.lines = [
            line for line in self.stdout.splitlines() if line.strip()
        ]

    def test_list_called_once_without_arguments(self):
        self.assertEqual(self.rc, 0)
        self.assertEqual(self.stderr, '')
        self.mock_api_cls.return_value.list_network_connectors.assert_called_once_with()

    def test_header_row_lists_the_two_columns_in_order(self):
        header = self.lines[0].split()
        self.assertEqual(header, ['NAME', 'STATUS'])

    def test_one_row_per_connector(self):
        self.assertEqual(len(_data_rows(self.stdout)), len(_CONNECTORS))

    def test_each_row_carries_name_and_status_in_order(self):
        for row, connector in zip(_data_rows(self.stdout), _CONNECTORS):
            self.assertEqual(
                row.split(),
                [
                    connector['NetworkConnectorName'],
                    connector['Status'],
                ],
            )

    def test_columns_are_aligned_across_rows(self):
        # Padded to the widest value, so every row's STATUS starts at the
        # same offset as the header's.
        status_offset = self.lines[0].index('STATUS')
        for row, connector in zip(_data_rows(self.stdout), _CONNECTORS):
            self.assertEqual(row.index(connector['Status']), status_offset)

    def test_a_summary_carrying_vpc_id_does_not_add_a_column(self):
        # VpcId is being removed from the model; a response that still
        # carries it must not bring the column back.
        cmd = _make_command()
        connectors = [
            dict(_summary('alpha'), VpcId='vpc-0aaa1111'),
        ]
        rc, stdout, _, _ = _run(cmd, connectors=connectors)
        self.assertEqual(rc, 0)
        self.assertNotIn('VPC', stdout)
        self.assertNotIn('vpc-0aaa1111', stdout)

    def test_text_output_is_not_json(self):
        with self.assertRaises(ValueError):
            json.loads(self.stdout)

    def test_no_attached_environment_count_column_by_default(self):
        # The count column is opt-in behind --show-attachments, so the
        # plain listing must not render it.
        self.assertNotIn('ATTACH', self.stdout.upper())
        self.assertNotIn('ENVIRONMENT', self.stdout.upper())

    def test_no_reverse_lookup_calls_by_default(self):
        # The whole point of the opt-in: the base listing costs exactly
        # one API call, never 1 + N.
        api = self.mock_api_cls.return_value
        api.get_environments_for_network_connector.assert_not_called()

    def test_missing_fields_render_as_empty_cells_not_a_crash(self):
        # Defensive: every field is @required on the summary, so this
        # only surfaces on a partial payload.
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd, connectors=[{'NetworkConnectorName': 'partial'}]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertEqual(_data_rows(stdout), ['partial'])

    def test_service_errors_surface_rc1_with_message_on_stderr(self):
        # Modeled service errors take the base command envelope.
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd, side_effect=AmplifyError('Throttled: slow')
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Throttled', stderr)
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# JSON render
# ---------------------------------------------------------------------------


class TestJsonRender(unittest.TestCase):
    """Aggregated summaries under ``NetworkConnectors``."""

    def setUp(self):
        cmd = _make_command()
        self.rc, self.stdout, self.stderr, _ = _run(
            cmd, parsed_globals=_make_parsed_globals(output='json')
        )
        self.payload = json.loads(self.stdout)

    def test_exits_zero_with_clean_stderr(self):
        self.assertEqual(self.rc, 0)
        self.assertEqual(self.stderr, '')

    def test_payload_is_wrapped_under_network_connectors(self):
        self.assertEqual(list(self.payload), ['NetworkConnectors'])

    def test_payload_carries_every_summary_verbatim(self):
        self.assertEqual(self.payload['NetworkConnectors'], _CONNECTORS)

    def test_json_output_omits_the_table_header(self):
        self.assertNotIn('NAME', self.stdout)
        self.assertNotIn('STATUS', self.stdout)


# ---------------------------------------------------------------------------
# Empty state
# ---------------------------------------------------------------------------


class TestEmptyState(unittest.TestCase):
    """empty-state message, RC 0, not an error."""

    def setUp(self):
        cmd = _make_command()
        self.rc, self.stdout, self.stderr, _ = _run(cmd, connectors=[])

    def test_exits_zero_with_clean_stderr(self):
        self.assertEqual(self.rc, 0)
        self.assertEqual(self.stderr, '')

    def test_message_says_no_connectors_were_found(self):
        self.assertIn('No network connectors found', self.stdout)

    def test_message_points_at_the_create_command(self):
        self.assertIn('aws amplifygen3 network create', self.stdout)

    def test_no_table_is_rendered(self):
        self.assertNotIn('NAME', self.stdout)
        self.assertNotIn('STATUS', self.stdout)

    def test_json_output_emits_an_empty_list_not_the_message(self):
        # Scripted callers get a stable shape rather than
        # human-readable prose.
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            parsed_globals=_make_parsed_globals(output='json'),
            connectors=[],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertEqual(json.loads(stdout), {'NetworkConnectors': []})
        self.assertNotIn('No network connectors found', stdout)

    def test_empty_page_from_the_service_is_an_empty_state(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run_with_real_client(
            cmd, [{'NetworkConnectors': []}]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertIn('No network connectors found', stdout)


# ---------------------------------------------------------------------------
# Arg-table structure
# ---------------------------------------------------------------------------


class TestArgTable(unittest.TestCase):
    """No scoping arguments; only the opt-in attachment flag."""

    def setUp(self):
        self.arg_table = _make_command().arg_table

    def test_show_attachments_is_the_only_argument(self):
        self.assertEqual(list(self.arg_table), ['show-attachments'])

    def test_show_attachments_is_an_optional_boolean_flag(self):
        arg = self.arg_table['show-attachments']
        self.assertEqual(arg.cli_type_name, 'boolean')
        self.assertFalse(arg.required)

    def test_show_attachments_defaults_to_off(self):
        entry = [
            item
            for item in NetworkListCommand.ARG_TABLE
            if item['name'] == 'show-attachments'
        ][0]
        self.assertFalse(entry['default'])

    def test_show_attachments_help_explains_the_extra_calls(self):
        help_text = self.arg_table['show-attachments'].documentation
        self.assertIn('per connector', help_text)

    def test_command_name_is_list(self):
        self.assertEqual(NetworkListCommand.NAME, 'list')


# ---------------------------------------------------------------------------
# Opt-in attachment count
# ---------------------------------------------------------------------------


def _reference(env_name, app_name='my-app', connection_types=('BUILD',)):
    """A representative ``ConnectorReferenceSummary`` item."""
    return {
        'EnvironmentName': env_name,
        'EnvironmentArn': (
            f'arn:aws:amplifygen3:us-west-2:123456789012:environment/{env_name}'
        ),
        'AppName': app_name,
        'AppArn': (
            f'arn:aws:amplifygen3:us-west-2:123456789012:app/{app_name}'
        ),
        'ConnectionTypes': list(connection_types),
    }


# alpha has two attachments, beta one, gamma-longer-name none -- so a
# single run covers "several", "one", and the zero case together.
_ATTACHMENTS = {
    'alpha': [
        _reference('prod', connection_types=('BUILD', 'COMPUTE')),
        _reference('dev', connection_types=('COMPUTE',)),
    ],
    'beta': [_reference('staging', app_name='other-app')],
}

_EXPECTED_COUNTS = {'alpha': '2', 'beta': '1', 'gamma-longer-name': '0'}


class TestAttachmentCountColumn(unittest.TestCase):
    """``--show-attachments`` renders the count for every connector."""

    def setUp(self):
        cmd = _make_command()
        self.rc, self.stdout, self.stderr, self.mock_api_cls = _run(
            cmd,
            show_attachments=True,
            attachments=_ATTACHMENTS,
        )
        self.lines = [
            line for line in self.stdout.splitlines() if line.strip()
        ]

    def test_exits_zero_with_clean_stderr(self):
        self.assertEqual(self.rc, 0)
        self.assertEqual(self.stderr, '')

    def test_count_column_is_appended_after_the_base_columns(self):
        self.assertEqual(
            self.lines[0].split(),
            ['NAME', 'STATUS', 'ENVIRONMENTS'],
        )

    def test_each_row_carries_its_connector_count(self):
        for row in _data_rows(self.stdout):
            name, _status, count = row.split()
            with self.subTest(connector=name):
                self.assertEqual(count, _EXPECTED_COUNTS[name])

    def test_a_connector_with_no_attachments_renders_zero(self):
        # Not a blank cell: "0 environments" is a real answer.
        row = [
            line
            for line in _data_rows(self.stdout)
            if line.startswith('gamma-longer-name')
        ][0]
        self.assertEqual(row.split()[-1], '0')

    def test_one_reverse_lookup_call_per_connector(self):
        api = self.mock_api_cls.return_value
        self.assertEqual(
            [
                call.args[0]
                for call in api.get_environments_for_network_connector.call_args_list
            ],
            [item['NetworkConnectorName'] for item in _CONNECTORS],
        )

    def test_base_columns_are_unchanged(self):
        for row, connector in zip(_data_rows(self.stdout), _CONNECTORS):
            self.assertEqual(
                row.split()[:2],
                [
                    connector['NetworkConnectorName'],
                    connector['Status'],
                ],
            )

    def test_columns_stay_aligned_with_the_new_column(self):
        count_offset = self.lines[0].index('ENVIRONMENTS')
        for row in _data_rows(self.stdout):
            self.assertEqual(len(row.rstrip()), count_offset + 1)

    def test_empty_account_still_renders_the_empty_state(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            connectors=[],
            show_attachments=True,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertIn('No network connectors found', stdout)
        mock_api_cls.return_value.get_environments_for_network_connector.assert_not_called()

    def test_reverse_lookup_failure_surfaces_rc1(self):
        # The user explicitly asked for the counts, so a partially filled
        # column would be worse than an error (same rationale as ``get``).
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            show_attachments=True,
            attachments_side_effect=AmplifyError('Throttled: slow'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Throttled', stderr)
        self.assertEqual(stdout, '')


class TestAttachmentCountJson(unittest.TestCase):
    """``--show-attachments --output json`` carries the count."""

    def setUp(self):
        cmd = _make_command()
        self.rc, self.stdout, self.stderr, _ = _run(
            cmd,
            parsed_globals=_make_parsed_globals(output='json'),
            show_attachments=True,
            attachments=_ATTACHMENTS,
        )
        self.payload = json.loads(self.stdout)

    def test_exits_zero_with_clean_stderr(self):
        self.assertEqual(self.rc, 0)
        self.assertEqual(self.stderr, '')

    def test_payload_is_still_wrapped_under_network_connectors(self):
        self.assertEqual(list(self.payload), ['NetworkConnectors'])

    def test_each_summary_carries_its_attached_environment_count(self):
        self.assertEqual(
            {
                item['NetworkConnectorName']: item['AttachedEnvironmentCount']
                for item in self.payload['NetworkConnectors']
            },
            {'alpha': 2, 'beta': 1, 'gamma-longer-name': 0},
        )

    def test_count_is_a_number_not_a_string(self):
        for item in self.payload['NetworkConnectors']:
            with self.subTest(connector=item['NetworkConnectorName']):
                self.assertIsInstance(item['AttachedEnvironmentCount'], int)

    def test_every_base_summary_field_is_preserved(self):
        for item, connector in zip(
            self.payload['NetworkConnectors'], _CONNECTORS
        ):
            with self.subTest(connector=connector['NetworkConnectorName']):
                self.assertEqual(
                    {
                        k: v
                        for k, v in item.items()
                        if k != 'AttachedEnvironmentCount'
                    },
                    connector,
                )


class TestAttachmentFlagDefaultBehavior(unittest.TestCase):
    """Without the flag: no extra calls, output byte-for-byte unchanged."""

    def test_no_reverse_lookup_calls(self):
        cmd = _make_command()
        _, _, _, mock_api_cls = _run(cmd, attachments=_ATTACHMENTS)
        mock_api_cls.return_value.get_environments_for_network_connector.assert_not_called()

    def test_no_reverse_lookup_calls_for_json_output(self):
        cmd = _make_command()
        _, _, _, mock_api_cls = _run(
            cmd,
            parsed_globals=_make_parsed_globals(output='json'),
            attachments=_ATTACHMENTS,
        )
        mock_api_cls.return_value.get_environments_for_network_connector.assert_not_called()

    def test_table_output_is_identical_with_and_without_the_stub_data(self):
        # The reverse-lookup data is available but unused, so the table is
        # exactly the base listing.
        with_data = _run(_make_command(), attachments=_ATTACHMENTS)[1]
        without_data = _run(_make_command())[1]
        self.assertEqual(with_data, without_data)
        self.assertNotIn('ENVIRONMENTS', with_data)

    def test_json_output_carries_no_count_key(self):
        cmd = _make_command()
        _, stdout, _, _ = _run(
            cmd,
            parsed_globals=_make_parsed_globals(output='json'),
            attachments=_ATTACHMENTS,
        )
        payload = json.loads(stdout)
        self.assertEqual(payload['NetworkConnectors'], _CONNECTORS)
        self.assertNotIn('AttachedEnvironmentCount', stdout)

    def test_the_original_summaries_are_never_mutated(self):
        # The annotated copies must not leak the count back into the
        # caller's summaries (which the flag-off JSON view emits verbatim).
        cmd = _make_command()
        _run(cmd, show_attachments=True, attachments=_ATTACHMENTS)
        for connector in _CONNECTORS:
            self.assertNotIn('AttachedEnvironmentCount', connector)


if __name__ == '__main__':
    unittest.main()
