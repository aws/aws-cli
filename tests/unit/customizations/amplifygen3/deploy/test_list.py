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
"""End-to-end tests for ``aws amplifygen3 deployment list``.

Mocks ``AmplifyApiClient`` and ``resolve_app_name`` at the module
import site so the command's ``_run_main`` exercises the full code
path (app resolution → API call → table or JSON rendering)
without touching disk or the network.
"""

import contextlib
import io
import json
import os
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.deploy.list import (
    DeploymentListCommand,
    _format_created_at,
)
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)


@contextlib.contextmanager
def _utc_local_tz():
    """Temporarily pin the process's local timezone to UTC.

    Several tests rely on a deterministic value for
    ``datetime.astimezone()`` (called with no argument inside
    :func:`_format_created_at`) which honors the system TZ
    database. Setting ``TZ=UTC`` and calling :func:`time.tzset`
    guarantees the rendered timestamp is identical across
    runners regardless of the host timezone. Windows lacks
    ``time.tzset``; the contextmanager degrades to a no-op
    there since CI for this codebase runs on POSIX.
    """
    if not hasattr(time, 'tzset'):
        yield
        return
    previous = os.environ.get('TZ')
    os.environ['TZ'] = 'UTC'
    time.tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = previous
        time.tzset()


def _make_parsed_args(
    app=None, env=None, config='amplify.jsonc', max_results=None
):
    args = MagicMock()
    args.app = app
    args.env = env
    args.max_results = max_results
    args.config = config
    return args


def _make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    g = MagicMock()
    g.region = region
    g.endpoint_url = endpoint_url
    g.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    g.query = None
    g.color = 'off'
    return g


def _run(
    deployments=None,
    side_effect=None,
    parsed_args=None,
    parsed_globals=None,
    resolved_app='my-app',
    aliases=None,
):
    """``aliases`` maps an environment to its leader alias (a dict), to
    ``None`` (no leader alias yet) or to an exception to raise."""
    aliases = aliases or {}
    cmd = DeploymentListCommand(MagicMock())
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with (
        patch(
            'awscli.customizations.amplifygen3.deploy.list.AmplifyApiClient'
        ) as mock_client_cls,
        patch(
            'awscli.customizations.amplifygen3.deploy.list.resolve_app_name',
            return_value=resolved_app,
        ) as mock_resolve,
    ):
        api = mock_client_cls.return_value

        def _alias(app_name, environment):
            result = aliases.get(environment)
            if isinstance(result, Exception):
                raise result
            return result

        api.get_environment_alias.side_effect = _alias
        if side_effect is not None:
            api.list_deployments.side_effect = side_effect
        else:
            api.list_deployments.return_value = deployments or []
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)
    return (
        rc,
        stdout.getvalue(),
        stderr.getvalue(),
        mock_client_cls,
        mock_resolve,
    )


_DEPLOYMENT = {
    'DeploymentId': 'dep-123',
    'DeploymentArn': (
        'arn:aws:amplifygen3:us-east-1:123:app/my-app/deployment/dep-123'
    ),
    'EnvironmentName': 'preview',
    'Status': 'SUCCEEDED',
    'CreatedAt': '2026-04-27T12:34:56Z',
}
_DEPLOYMENT_2 = {
    'DeploymentId': 'dep-456',
    'DeploymentArn': (
        'arn:aws:amplifygen3:us-east-1:123:app/my-app/deployment/dep-456'
    ),
    'EnvironmentName': 'production',
    'Status': 'IN_PROGRESS',
    'CreatedAt': '2026-04-28T08:00:00Z',
}


class TestDeploymentListHappyPath(unittest.TestCase):
    def test_returns_rc_0(self):
        rc, _, stderr, _, _ = _run(deployments=[_DEPLOYMENT, _DEPLOYMENT_2])
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')

    def test_table_includes_all_deployment_ids(self):
        _, stdout, _, _, _ = _run(deployments=[_DEPLOYMENT, _DEPLOYMENT_2])
        self.assertIn('dep-123', stdout)
        self.assertIn('dep-456', stdout)

    def test_table_includes_environments_and_states(self):
        _, stdout, _, _, _ = _run(deployments=[_DEPLOYMENT, _DEPLOYMENT_2])
        self.assertIn('preview', stdout)
        self.assertIn('production', stdout)
        self.assertIn('SUCCEEDED', stdout)
        self.assertIn('IN_PROGRESS', stdout)

    def test_table_renders_created_at_as_human_readable_datetime(self):
        # CREATED AT column uses ``YYYY-MM-DD HH:MM`` (local TZ) per
        # ``_format_created_at``. Pin TZ=UTC for the duration of
        # the test so the rendered minute value is deterministic
        # across runners.
        with _utc_local_tz():
            _, stdout, _, _, _ = _run(deployments=[_DEPLOYMENT])
        # Date portion still shows up.
        self.assertIn('2026-04-27', stdout)
        # The raw wire form should NOT appear -- the new format
        # drops the literal ``T`` and the ``Z`` suffix.
        self.assertNotIn('T12:34:56Z', stdout)
        # Time portion (minute precision) shows up.
        self.assertIn('12:34', stdout)
        # And the seconds component is dropped, since the column
        # is meant to be at-a-glance.
        self.assertNotIn(':56', stdout)

    def test_table_renders_headers(self):
        _, stdout, _, _, _ = _run(deployments=[_DEPLOYMENT])
        self.assertIn('DEPLOYMENT ID', stdout)
        self.assertIn('ENVIRONMENT', stdout)
        self.assertIn('STATUS', stdout)
        self.assertNotIn('STATE', stdout)
        self.assertIn('CREATED AT', stdout)


class TestDeploymentListUrlColumn(unittest.TestCase):
    """The table's last column is each deployment's own URL, the
    ``DomainName`` the list API returns."""

    _URL_1 = 'https://dep-123.my-app.amplify.app'
    _URL_2 = 'https://dep-456.my-app.amplify.app'

    def _lines(self, deployments):
        with _utc_local_tz():
            _, stdout, _, _, _ = _run(deployments=deployments)
        return stdout.splitlines()

    def test_header_ends_with_url(self):
        header = self._lines([_DEPLOYMENT])[0]
        self.assertEqual(
            header.split(),
            [
                'DEPLOYMENT',
                'ID',
                'ENVIRONMENT',
                'STATUS',
                'CREATED',
                'AT',
                'URL',
            ],
        )

    def test_each_row_ends_with_its_own_url(self):
        lines = self._lines(
            [
                dict(_DEPLOYMENT, DomainName=self._URL_1),
                dict(_DEPLOYMENT_2, DomainName=self._URL_2),
            ]
        )
        self.assertTrue(lines[1].startswith('dep-123'))
        self.assertTrue(lines[1].endswith(self._URL_1))
        self.assertTrue(lines[2].startswith('dep-456'))
        self.assertTrue(lines[2].endswith(self._URL_2))

    def test_url_column_is_aligned_under_its_header(self):
        lines = self._lines(
            [
                dict(_DEPLOYMENT, DomainName=self._URL_1),
                dict(_DEPLOYMENT_2, DomainName=self._URL_2),
            ]
        )
        column = lines[0].index('URL')
        self.assertEqual(lines[1].index(self._URL_1), column)
        self.assertEqual(lines[2].index(self._URL_2), column)

    def test_a_deployment_without_a_url_leaves_the_cell_blank(self):
        # Missing, null and empty all render as nothing, not "None".
        lines = self._lines(
            [
                dict(_DEPLOYMENT, DomainName=self._URL_1),
                _DEPLOYMENT_2,
                dict(_DEPLOYMENT_2, DeploymentId='dep-789', DomainName=None),
                dict(_DEPLOYMENT_2, DeploymentId='dep-000', DomainName=''),
            ]
        )
        for line in lines[2:]:
            with self.subTest(line=line):
                self.assertNotIn('None', line)
                self.assertFalse(line.endswith(' '))
                self.assertNotIn('https://', line)

    def test_json_output_carries_domain_name_as_the_service_returns_it(self):
        # The JSON already carries DomainName as the service returns it;
        # ``Live`` is the one field the list adds (TestDeploymentListLive).
        deployment = dict(_DEPLOYMENT, DomainName=self._URL_1)
        _, stdout, _, _, _ = _run(
            deployments=[deployment],
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(
            json.loads(stdout),
            {'deployments': [dict(deployment, Active=False)]},
        )


def _alias(deployment_id):
    """An environment's leader alias routing all traffic to ``deployment_id``."""
    return {
        'Type': 'ENVIRONMENT',
        'AliasName': 'production',
        'RoutingConfig': [{'DeploymentId': deployment_id, 'Weight': 100}],
    }


_PROD_OLD = dict(
    _DEPLOYMENT_2,
    DeploymentId='3a1lzb4c2x',
    Status='SUCCEEDED',
    CreatedAt='2026-04-27T08:00:00Z',
)
_PROD_NEW = dict(
    _DEPLOYMENT_2,
    DeploymentId='9k2mq7w1ab',
    Status='SUCCEEDED',
    CreatedAt='2026-04-28T08:00:00Z',
)


class TestDeploymentListLive(unittest.TestCase):
    """The deployment an environment is serving reads ``<id> (ACTIVE)``, so a
    rollback shows in the list as the mark moving to another row."""

    def _table(self, deployments, aliases, **kwargs):
        with _utc_local_tz():
            _, stdout, stderr, _, _ = _run(
                deployments=deployments,
                aliases=aliases,
                **kwargs,
            )
        return stdout.splitlines(), stderr

    def test_the_serving_deployment_is_marked_after_its_id(self):
        lines, _ = self._table(
            [_PROD_NEW, _PROD_OLD],
            {'production': _alias('9k2mq7w1ab')},
        )
        self.assertTrue(lines[1].startswith('9k2mq7w1ab (ACTIVE)'), lines[1])
        self.assertTrue(lines[2].startswith('3a1lzb4c2x '), lines[2])
        self.assertNotIn('(ACTIVE)', lines[2])

    def test_a_rollback_moves_the_mark(self):
        # The same two deployments; only the alias differs, as after
        # `rollback --env production`.
        deployments = [_PROD_NEW, _PROD_OLD]
        before, _ = self._table(
            deployments, {'production': _alias('9k2mq7w1ab')}
        )
        after, _ = self._table(
            deployments, {'production': _alias('3a1lzb4c2x')}
        )
        self.assertNotEqual(before, after)
        self.assertIn('9k2mq7w1ab (ACTIVE)', before[1])
        self.assertIn('3a1lzb4c2x (ACTIVE)', after[2])
        self.assertNotIn('(ACTIVE)', after[1])

    def test_the_columns_stay_aligned_under_their_headers(self):
        lines, _ = self._table(
            [_PROD_NEW, _PROD_OLD],
            {'production': _alias('9k2mq7w1ab')},
        )
        status = lines[0].index('STATUS')
        for line in lines[1:]:
            self.assertEqual(line[status : status + 9], 'SUCCEEDED', line)

    def test_each_environment_marks_its_own_deployment(self):
        lines, _ = self._table(
            [_DEPLOYMENT, _PROD_NEW],
            {'preview': _alias('dep-123'), 'production': _alias('9k2mq7w1ab')},
        )
        self.assertIn('dep-123 (ACTIVE)', lines[1])
        self.assertIn('9k2mq7w1ab (ACTIVE)', lines[2])

    def test_a_deployment_id_shared_across_environments_is_marked_only_in_its_own(
        self,
    ):
        preview = dict(_DEPLOYMENT, DeploymentId='same')
        production = dict(_PROD_NEW, DeploymentId='same')
        lines, _ = self._table(
            [preview, production],
            {'production': _alias('same'), 'preview': None},
        )
        self.assertNotIn('(ACTIVE)', lines[1])
        self.assertIn('same (ACTIVE)', lines[2])

    def test_an_environment_serving_nothing_marks_nothing(self):
        for alias in (None, {'Type': 'ENVIRONMENT', 'RoutingConfig': []}):
            with self.subTest(alias=alias):
                lines, stderr = self._table([_PROD_NEW], {'production': alias})
                self.assertNotIn('(ACTIVE)', '\n'.join(lines))
                self.assertEqual(stderr, '')

    def test_it_asks_once_per_environment_shown(self):
        _, _, _, client_cls, _ = _run(
            deployments=[_DEPLOYMENT, _PROD_NEW, _PROD_OLD],
            aliases={'preview': None, 'production': None},
        )
        api = client_cls.return_value
        asked = sorted(
            c.args[1] for c in api.get_environment_alias.call_args_list
        )
        self.assertEqual(asked, ['preview', 'production'])

    def test_an_environment_filter_asks_only_about_that_environment(self):
        _, _, _, client_cls, _ = _run(
            deployments=[_PROD_NEW, _PROD_OLD],
            parsed_args=_make_parsed_args(env='production'),
            aliases={'production': _alias('9k2mq7w1ab')},
        )
        api = client_cls.return_value
        self.assertEqual(
            [c.args for c in api.get_environment_alias.call_args_list],
            [('my-app', 'production')],
        )

    def test_an_empty_list_asks_about_nothing(self):
        _, _, _, client_cls, _ = _run(deployments=[])
        client_cls.return_value.get_environment_alias.assert_not_called()

    def test_an_unreadable_alias_warns_and_still_lists_without_a_mark(self):
        lines, stderr = self._table(
            [_DEPLOYMENT, _PROD_NEW],
            {
                'preview': AmplifyError('Failed to list aliases: denied'),
                'production': _alias('9k2mq7w1ab'),
            },
        )
        self.assertIn("environment 'preview' is active", stderr)
        self.assertIn('Failed to list aliases: denied', stderr)
        self.assertNotIn('(ACTIVE)', lines[1])  # preview: unknown
        # production still marked
        self.assertIn('9k2mq7w1ab (ACTIVE)', lines[2])

    def test_the_list_still_succeeds_when_an_alias_cannot_be_read(self):
        rc, _, _, _, _ = _run(
            deployments=[_PROD_NEW],
            aliases={'production': AmplifyError('denied')},
        )
        self.assertEqual(rc, 0)

    def test_json_output_says_which_deployment_is_live(self):
        _, stdout, _, _, _ = _run(
            deployments=[_PROD_NEW, _PROD_OLD],
            aliases={'production': _alias('3a1lzb4c2x')},
            parsed_globals=_make_parsed_globals(output='json'),
        )
        live = {
            d['DeploymentId']: d['Active']
            for d in json.loads(stdout)['deployments']
        }
        self.assertEqual(live, {'9k2mq7w1ab': False, '3a1lzb4c2x': True})

    def test_json_output_omits_live_where_it_could_not_be_read(self):
        _, stdout, _, _, _ = _run(
            deployments=[_DEPLOYMENT, _PROD_NEW],
            aliases={
                'preview': AmplifyError('denied'),
                'production': _alias('9k2mq7w1ab'),
            },
            parsed_globals=_make_parsed_globals(output='json'),
        )
        by_id = {
            d['DeploymentId']: d for d in json.loads(stdout)['deployments']
        }
        self.assertNotIn('Active', by_id['dep-123'])
        self.assertTrue(by_id['9k2mq7w1ab']['Active'])

    def test_the_help_names_the_mark(self):
        self.assertIn('(ACTIVE)', DeploymentListCommand.DESCRIPTION)


class TestDeploymentListAppResolution(unittest.TestCase):
    def test_resolve_called_with_app_arg_and_config(self):
        args = _make_parsed_args(app='explicit', config='custom.jsonc')
        _, _, _, _, mock_resolve = _run(parsed_args=args)
        mock_resolve.assert_called_once_with('explicit', 'custom.jsonc')

    def test_resolved_app_passed_to_list_deployments(self):
        _, _, _, mock_client_cls, _ = _run(resolved_app='resolved-app')
        api = mock_client_cls.return_value
        api.list_deployments.assert_called_once_with(
            'resolved-app',
            environment=None,
            max_results=None,
        )

    def test_env_filter_passed_to_list_deployments(self):
        args = _make_parsed_args(env='production')
        _, _, _, mock_client_cls, _ = _run(parsed_args=args)
        api = mock_client_cls.return_value
        api.list_deployments.assert_called_once_with(
            'my-app',
            environment='production',
            max_results=None,
        )


class TestDeploymentListClientWiring(unittest.TestCase):
    def test_passes_region_and_endpoint_to_api_client(self):
        globals_ = _make_parsed_globals(
            region='us-west-2',
            endpoint_url='https://example.invalid',
        )
        _, _, _, mock_client_cls, _ = _run(parsed_globals=globals_)
        _, kwargs = mock_client_cls.call_args
        self.assertEqual(kwargs.get('region_name'), 'us-west-2')
        self.assertEqual(
            kwargs.get('endpoint_url'),
            'https://example.invalid',
        )


class TestDeploymentListJsonOutput(unittest.TestCase):
    def test_emits_deployments_wrapper(self):
        rc, stdout, _, _, _ = _run(
            deployments=[_DEPLOYMENT],
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout)
        self.assertEqual(list(parsed.keys()), ['deployments'])
        # Each deployment as the service returned it, plus ``Live``.
        self.assertEqual(
            parsed['deployments'],
            [dict(_DEPLOYMENT, Active=False)],
        )

    def test_emits_empty_wrapper_for_empty_list(self):
        rc, stdout, _, _, _ = _run(
            deployments=[],
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout), {'deployments': []})


class TestDeploymentListEmpty(unittest.TestCase):
    def test_empty_list_returns_rc_0(self):
        rc, _, stderr, _, _ = _run(deployments=[])
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')

    def test_empty_list_says_the_app_has_no_deployments(self):
        _, stdout, _, _, _ = _run(deployments=[])
        self.assertEqual(
            stdout,
            "No deployments in app 'my-app'.\n"
            "Deploy with 'aws amplifygen3 deploy'.\n",
        )

    def test_empty_list_for_one_environment_names_it(self):
        _, stdout, _, _, _ = _run(
            deployments=[],
            parsed_args=_make_parsed_args(env='preview'),
        )
        self.assertTrue(
            stdout.startswith(
                "No deployments in environment 'preview' of app 'my-app'.\n"
            )
        )


class TestDeploymentListErrors(unittest.TestCase):
    def test_amplify_error_returns_rc_1(self):
        rc, _, _, _, _ = _run(
            side_effect=AmplifyError('Authentication failed'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)

    def test_amplify_error_written_to_stderr(self):
        rc, stdout, stderr, _, _ = _run(
            side_effect=AmplifyError('Authentication failed'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Authentication failed', stderr)
        self.assertEqual(stdout, '')


class TestMaxResults(unittest.TestCase):
    """``--max-results`` caps how many deployments are listed."""

    def _list(self, value, **kwargs):
        return _run(parsed_args=_make_parsed_args(max_results=value), **kwargs)

    def test_the_number_is_passed_to_the_client_as_an_int(self):
        # An integer argument arrives as the text the user typed.
        _, _, _, mock_client_cls, _ = self._list('10')
        api = mock_client_cls.return_value
        api.list_deployments.assert_called_once_with(
            'my-app', environment=None, max_results=10
        )

    def test_it_combines_with_env(self):
        _, _, _, mock_client_cls, _ = _run(
            parsed_args=_make_parsed_args(env='preview', max_results='3')
        )
        mock_client_cls.return_value.list_deployments.assert_called_once_with(
            'my-app', environment='preview', max_results=3
        )

    def test_left_out_it_is_no_cap(self):
        _, _, _, mock_client_cls, _ = self._list(None)
        _, kwargs = mock_client_cls.return_value.list_deployments.call_args
        self.assertIsNone(kwargs['max_results'])

    def test_what_the_client_returns_is_what_prints(self):
        rc, stdout, _, _, _ = self._list(
            '2', deployments=[_DEPLOYMENT, _DEPLOYMENT_2]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(stdout.splitlines()), 3)  # header + 2 rows
        self.assertIn('dep-123', stdout)
        self.assertIn('dep-456', stdout)

    def test_json_output_carries_the_capped_list(self):
        rc, stdout, _, _, _ = _run(
            deployments=[_DEPLOYMENT],
            parsed_args=_make_parsed_args(max_results='1'),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            [d['DeploymentId'] for d in json.loads(stdout)['deployments']],
            ['dep-123'],
        )

    def test_a_bad_value_is_refused_before_anything_is_called(self):
        for value, message in (
            ('0', '--max-results must be 1 or more.'),
            ('-3', '--max-results must be 1 or more.'),
            ('ten', '--max-results must be an integer.'),
            ('2.5', '--max-results must be an integer.'),
            ('', '--max-results must be an integer.'),
        ):
            with self.subTest(value):
                rc, stdout, stderr, mock_client_cls, mock_resolve = self._list(
                    value
                )
                self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                self.assertIn(message, stderr)
                self.assertEqual(stdout, '')
                mock_resolve.assert_not_called()
                mock_client_cls.assert_not_called()

    def test_the_help_describes_the_option(self):
        entry = next(
            e
            for e in DeploymentListCommand.ARG_TABLE
            if e['name'] == 'max-results'
        )
        self.assertFalse(entry['required'])
        self.assertIsNone(entry['default'])
        # Not 'integer': the CLI would turn a non-number into a Python error
        # and exit 255 before _parse_max_results could name the option.
        self.assertEqual(entry['cli_type_name'], 'string')
        self.assertIn('newest first', entry['help_text'])
        self.assertIn('--max-results', DeploymentListCommand.DESCRIPTION)


class TestFlagShortForms(unittest.TestCase):
    """Mirrors the short-form pattern used elsewhere in amplify: -p, -e, -c
    must work in addition to the long --app/--env/--config flags.
    """

    def _parse(self, *argv):
        import argparse

        cmd = DeploymentListCommand(MagicMock())
        parser = argparse.ArgumentParser()
        for arg in cmd.arg_table.values():
            arg.add_to_parser(parser)
        return parser.parse_args(list(argv))

    def test_long_form(self):
        ns = self._parse(
            '--app',
            'my-app',
            '--env',
            'preview',
            '--config',
            'custom/amplify.jsonc',
        )
        self.assertEqual(ns.app, 'my-app')
        self.assertEqual(ns.env, 'preview')
        self.assertEqual(ns.config, 'custom/amplify.jsonc')

    def test_short_form(self):
        ns = self._parse(
            '-a',
            'my-app',
            '-e',
            'preview',
            '-c',
            'custom/amplify.jsonc',
        )
        self.assertEqual(ns.app, 'my-app')
        self.assertEqual(ns.env, 'preview')
        self.assertEqual(ns.config, 'custom/amplify.jsonc')

    def test_no_args_keeps_defaults(self):
        ns = self._parse()
        self.assertIsNone(ns.app)
        self.assertIsNone(ns.env)
        self.assertEqual(ns.config, 'amplify.jsonc')


class TestFormatCreatedAt(unittest.TestCase):
    """Pin :func:`_format_created_at` directly so the rendering
    contract is documented independently of the table layout.

    Output shape (TZ=UTC for determinism): ``YYYY-MM-DD HH:MM TZ``.
    Seconds are dropped on purpose -- minute precision is enough
    at-a-glance and keeps the column narrow.
    """

    def test_iso_utc_z_suffix_renders_as_local_minute_precision(self):
        with _utc_local_tz():
            self.assertEqual(
                _format_created_at('2026-04-27T12:34:56Z'),
                '2026-04-27 12:34 UTC',
            )

    def test_iso_offset_form_is_normalised_to_local(self):
        # Same instant expressed with an explicit ``+00:00`` offset
        # round-trips identically.
        with _utc_local_tz():
            self.assertEqual(
                _format_created_at('2026-04-27T12:34:56+00:00'),
                '2026-04-27 12:34 UTC',
            )

    def test_naive_iso_string_is_treated_as_utc(self):
        # The wire is UTC by contract; assuming local would
        # silently shift the rendered value when stamps come back
        # without an explicit offset.
        with _utc_local_tz():
            self.assertEqual(
                _format_created_at('2026-04-27T12:34:56'),
                '2026-04-27 12:34 UTC',
            )

    def test_datetime_input_is_accepted_directly(self):
        # Some downstream layers eagerly deserialise the wire
        # value into a ``datetime``. Accept that shape too.
        dt = datetime(2026, 4, 27, 12, 34, 56, tzinfo=timezone.utc)
        with _utc_local_tz():
            self.assertEqual(
                _format_created_at(dt),
                '2026-04-27 12:34 UTC',
            )

    def test_none_renders_as_empty_string(self):
        self.assertEqual(_format_created_at(None), '')

    def test_empty_string_renders_as_empty_string(self):
        self.assertEqual(_format_created_at(''), '')

    def test_unparseable_string_falls_back_to_raw_value(self):
        # Defensive: anything we cannot parse should still render
        # *something* so the column doesn't blank out.
        self.assertEqual(
            _format_created_at('not-a-real-timestamp'),
            'not-a-real-timestamp',
        )

    def test_epoch_seconds_float_is_rendered_as_local_datetime(self):
        # The wire sometimes returns ``CreatedAt`` as numeric epoch
        # seconds (``epochSeconds`` Smithy timestamp protocol).
        # ``1779408158.666`` is 2026-05-22 00:02:38.666 UTC.
        with _utc_local_tz():
            self.assertEqual(
                _format_created_at(1779408158.666),
                '2026-05-22 00:02 UTC',
            )

    def test_epoch_seconds_int_is_rendered_as_local_datetime(self):
        # Integer epoch seconds round-trip the same way.
        with _utc_local_tz():
            self.assertEqual(
                _format_created_at(1779408158),
                '2026-05-22 00:02 UTC',
            )

    def test_epoch_seconds_as_string_is_rendered_as_local_datetime(self):
        # Some serialisers stringify the numeric value before it
        # reaches the CLI -- accept that shape too.
        with _utc_local_tz():
            self.assertEqual(
                _format_created_at('1779408158.666'),
                '2026-05-22 00:02 UTC',
            )

    def test_zero_epoch_seconds_renders_as_unix_origin(self):
        # ``0`` is a legitimate epoch value (1970-01-01 00:00 UTC),
        # not "no value". Sanity-check that the formatter doesn't
        # treat it as falsy and blank out the column.
        with _utc_local_tz():
            self.assertEqual(
                _format_created_at(0),
                '1970-01-01 00:00 UTC',
            )

    def test_boolean_falls_back_to_raw_value(self):
        # ``bool`` is an ``int`` subclass; the formatter MUST not
        # silently render ``True`` as ``1970-01-01 00:00:01``. Both
        # ``True`` and ``False`` therefore round-trip via
        # ``str(value)``.
        self.assertEqual(_format_created_at(True), 'True')
        self.assertEqual(_format_created_at(False), 'False')

    def test_local_tz_conversion_uses_system_offset(self):
        # When the local TZ is UTC+05:00 (no DST), the rendered
        # hour shifts forward by 5 from the UTC wire value. This
        # pins the "local timezone" half of the contract without
        # depending on which TZ the runner is actually in.
        previous = os.environ.get('TZ')
        try:
            # Etc/GMT-5 is UTC+5 (POSIX inverts the sign).
            os.environ['TZ'] = 'Etc/GMT-5'
            if hasattr(time, 'tzset'):
                time.tzset()
            else:
                self.skipTest('time.tzset() unavailable on this platform')
            rendered = _format_created_at('2026-04-27T12:34:56Z')
        finally:
            if previous is None:
                os.environ.pop('TZ', None)
            else:
                os.environ['TZ'] = previous
            if hasattr(time, 'tzset'):
                time.tzset()
        # 12:34 UTC -> 17:34 local (UTC+5).
        self.assertTrue(
            rendered.startswith('2026-04-27 17:34'),
            f'expected local hour 17:34 in {rendered!r}',
        )


if __name__ == '__main__':
    unittest.main()
