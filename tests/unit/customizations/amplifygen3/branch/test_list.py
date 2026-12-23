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
"""Unit tests for ``BranchListCommand`` (``aws amplifygen3 branch list``).

Coverage:
* Happy path -- one API call with ``(app, env)``, the NAME / GIT BRANCH /
  CREATED AT table, RC 0.
* A branch with no originating git branch (``production``,
  ``source-upload``) renders ``-`` rather than an empty cell, so the
  column never collapses.
* Column padding widens to the longest value and the header is the
  floor, checked on a single short row and on mixed widths.
* Empty list -- a sentence naming the app and environment instead of a
  bare header row, still RC 0.
* ``--output json`` wraps under ``branches`` and suppresses the table.
* ``--env`` is forwarded and defaults to ``preview``.
* Failure paths each return their own RC and make no API call where the
  rejection is local: invalid ``--env`` (252), unresolvable app (253),
  bad credentials (253). A service error surfaces at 255.
* ``KeyboardInterrupt`` returns 130 and writes ``Cancelled.``.
* The renderer is exercised directly against fixture dicts, including
  the timestamp passthrough, so the table's shape is pinned without
  going through the command envelope.
"""

import io
import json
import unittest
from unittest.mock import MagicMock, patch

import jmespath

from awscli.customizations.amplifygen3.branch.list import (
    BranchListCommand,
    _print_account_branch_table,
    _print_branch_table,
    collect_account_branches,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    AuthError,
    ConfigError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.utils import json_encoder

_MODULE = 'awscli.customizations.amplifygen3.branch.list'

# ---------------------------------------------------------------------------
# Fixture data
# ---------------------------------------------------------------------------

BRANCH_PRODUCTION = {
    'BranchName': 'production',
    'BranchArn': 'arn:aws:amplifygen3:us-east-2:111122223333:'
    'app/demo/environment/production/branch/production',
    'CreatedAt': '2026-10-01T12:00:00Z',
}

BRANCH_SOURCE_UPLOAD = {
    'BranchName': 'source-upload',
    'BranchArn': 'arn:aws:amplifygen3:us-east-2:111122223333:'
    'app/demo/environment/preview/branch/source-upload',
    'CreatedAt': '2026-10-02T12:00:00Z',
}

BRANCH_GIT = {
    'BranchName': 'feature-login',
    'BranchArn': 'arn:aws:amplifygen3:us-east-2:111122223333:'
    'app/demo/environment/preview/branch/feature-login',
    'GitBranchName': 'feature/login',
    'CreatedAt': '2026-10-03T12:00:00Z',
}


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


def _make_session():
    """Return a minimal botocore session mock.

    ``get_config_variable`` answers from a real-looking map rather than
    returning a Mock: the structured formatter falls back to the
    ``output`` config variable when ``--output`` is absent, and a Mock
    there fails format resolution instead of defaulting to JSON.
    """
    session = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {'Account': '123456789012'}
    session.create_client.return_value = sts
    session.get_config_variable.side_effect = lambda name: {
        'output': 'json',
        'region': 'us-east-1',
    }.get(name)
    return session


def _make_command(session=None):
    return BranchListCommand(session or _make_session())


def _make_parsed_args(env='preview', app=None, config=None, list_all=False):
    args = MagicMock()
    args.env = env
    args.app = app
    args.config = config
    # ``--all`` is a store_true, so the real parsed_args always carries a
    # bool. Pinned for the same reason as ``query`` below: left to a bare
    # MagicMock it is truthy and flips every test onto the account-wide
    # path, where --app/--env are rejected.
    args.all = list_all
    return args


def _make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    pg.output = output
    # Real parsed_globals always carry these; a bare MagicMock would make
    # `query` a truthy Mock and flip every test into structured output.
    pg.query = None
    pg.color = 'off'
    return pg


def _run(
    cmd,
    parsed_args=None,
    parsed_globals=None,
    *,
    branches=None,
    list_side_effect=None,
    resolve_app_return='demo',
    resolve_app_side_effect=None,
    creds_side_effect=None,
):
    """Drive ``cmd._run_main`` with patched collaborators.

    Returns ``(rc, stdout_str, stderr_str, mock_api_cls, mock_creds)``.
    ``_run_main`` rather than ``_execute`` so the telemetry and error
    envelope -- and therefore the real exit codes -- are under test.
    """
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with (
        patch(f'{_MODULE}.AmplifyApiClient') as mock_api_cls,
        patch(f'{_MODULE}.validate_aws_credentials') as mock_creds,
        patch(f'{_MODULE}._resolve_app_or_exit') as mock_resolve,
    ):
        api = mock_api_cls.return_value
        if list_side_effect is not None:
            api.list_branches.side_effect = list_side_effect
        else:
            api.list_branches.return_value = (
                [] if branches is None else branches
            )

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
# Happy path
# ---------------------------------------------------------------------------


class TestHappyPath(unittest.TestCase):
    def test_rc_0_on_success(self):
        rc, _, _, _, _ = _run(_make_command(), branches=[BRANCH_GIT])
        self.assertEqual(rc, 0)

    def test_single_api_call_with_app_and_env(self):
        rc, _, _, mock_api_cls, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(env='preview'),
            resolve_app_return='demo',
            branches=[BRANCH_GIT],
        )
        self.assertEqual(rc, 0)
        mock_api_cls.return_value.list_branches.assert_called_once_with(
            'demo', 'preview'
        )

    def test_env_flag_is_forwarded(self):
        _, _, _, mock_api_cls, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(env='production'),
            branches=[BRANCH_PRODUCTION],
        )
        mock_api_cls.return_value.list_branches.assert_called_once_with(
            'demo', 'production'
        )

    def test_table_headers_present(self):
        _, stdout, _, _, _ = _run(_make_command(), branches=[BRANCH_GIT])
        self.assertIn('NAME', stdout)
        self.assertIn('GIT BRANCH', stdout)
        self.assertEqual(
            stdout.splitlines()[0].split()[-2:], ['CREATED', 'AT']
        )

    def test_branch_name_rendered(self):
        _, stdout, _, _, _ = _run(_make_command(), branches=[BRANCH_GIT])
        self.assertIn('feature-login', stdout)

    def test_git_branch_rendered(self):
        _, stdout, _, _, _ = _run(_make_command(), branches=[BRANCH_GIT])
        self.assertIn('feature/login', stdout)

    def test_every_branch_rendered(self):
        _, stdout, _, _, _ = _run(
            _make_command(),
            branches=[BRANCH_PRODUCTION, BRANCH_SOURCE_UPLOAD, BRANCH_GIT],
        )
        for name in ('production', 'source-upload', 'feature-login'):
            self.assertIn(name, stdout)

    def test_one_row_per_branch_plus_header(self):
        _, stdout, _, _, _ = _run(
            _make_command(),
            branches=[BRANCH_PRODUCTION, BRANCH_SOURCE_UPLOAD, BRANCH_GIT],
        )
        self.assertEqual(len(stdout.strip().splitlines()), 4)

    def test_arn_is_not_in_the_table(self):
        # The ARN is long enough to wreck the layout and is available
        # from `branch get`; the table deliberately omits it.
        _, stdout, _, _, _ = _run(_make_command(), branches=[BRANCH_GIT])
        self.assertNotIn('arn:aws:amplifygen3', stdout)


# ---------------------------------------------------------------------------
# Renderer
# ---------------------------------------------------------------------------


class TestRenderer(unittest.TestCase):
    """``_print_branch_table`` against fixture dicts, no command envelope."""

    def _render(self, branches, app='demo', env='preview'):
        stream = io.StringIO()
        _print_branch_table(branches, app, env, stream=stream)
        return stream.getvalue()

    def test_missing_git_branch_renders_placeholder(self):
        out = self._render([BRANCH_PRODUCTION])
        self.assertIn('-', out.splitlines()[1])

    def test_explicit_none_git_branch_renders_placeholder(self):
        branch = dict(BRANCH_GIT, GitBranchName=None)
        row = self._render([branch]).splitlines()[1]
        self.assertIn('-', row)
        self.assertNotIn('feature/login', row)

    def test_columns_pad_to_longest_value(self):
        out = self._render([BRANCH_SOURCE_UPLOAD, BRANCH_GIT])
        header, *rows = out.splitlines()
        # Every row starts its second column at the same offset.
        offsets = {
            len(line) - len(line.lstrip()) or line.index('  ') for line in rows
        }
        self.assertEqual(len(offsets), 1)

    def test_header_is_the_minimum_width(self):
        # A name shorter than its header must not shrink the column.
        short = dict(BRANCH_GIT, BranchName='a', GitBranchName=None)
        out = self._render([short])
        header, row = out.splitlines()
        self.assertTrue(header.startswith('NAME'))
        self.assertTrue(row.startswith('a '))

    def test_no_trailing_whitespace_on_any_line(self):
        out = self._render([BRANCH_PRODUCTION, BRANCH_GIT])
        for line in out.splitlines():
            self.assertEqual(line, line.rstrip())

    def test_empty_list_names_app_and_environment(self):
        out = self._render([], app='my-app', env='staging')
        self.assertIn('my-app', out)
        self.assertIn('staging', out)
        self.assertNotIn('NAME', out)

    def test_unparseable_timestamp_passes_through(self):
        # format_timestamp returns str(value) rather than raising, so a
        # surprising CreatedAt still renders a row.
        branch = dict(BRANCH_GIT, CreatedAt='not-a-date')
        self.assertIn('not-a-date', self._render([branch]))

    def test_absent_timestamp_renders_empty(self):
        branch = {k: v for k, v in BRANCH_GIT.items() if k != 'CreatedAt'}
        out = self._render([branch])
        self.assertIn('feature-login', out)


# ---------------------------------------------------------------------------
# Empty result
# ---------------------------------------------------------------------------


class TestEmptyList(unittest.TestCase):
    def test_rc_0_when_no_branches(self):
        rc, _, _, _, _ = _run(_make_command(), branches=[])
        self.assertEqual(rc, 0)

    def test_message_instead_of_table(self):
        _, stdout, _, _, _ = _run(_make_command(), branches=[])
        self.assertIn('No branches', stdout)
        self.assertNotIn('GIT BRANCH', stdout)

    def test_message_names_app_and_env(self):
        _, stdout, _, _, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(env='staging'),
            resolve_app_return='my-app',
            branches=[],
        )
        self.assertIn('my-app', stdout)
        self.assertIn('staging', stdout)


# ---------------------------------------------------------------------------
# Structured output
# ---------------------------------------------------------------------------


class TestStructuredOutput(unittest.TestCase):
    def _json(self, branches, output='json'):
        rc, stdout, _, _, _ = _run(
            _make_command(),
            parsed_globals=_make_parsed_globals(output=output),
            branches=branches,
        )
        return rc, json.loads(stdout)

    def test_wraps_under_branches_key(self):
        rc, doc = self._json([BRANCH_GIT])
        self.assertEqual(rc, 0)
        self.assertEqual(list(doc), ['branches'])

    def test_every_branch_present(self):
        _, doc = self._json([BRANCH_PRODUCTION, BRANCH_GIT])
        self.assertEqual(len(doc['branches']), 2)

    def test_payload_is_the_service_response_verbatim(self):
        _, doc = self._json([BRANCH_GIT])
        self.assertEqual(
            doc['branches'][0],
            json.loads(json.dumps(BRANCH_GIT, default=json_encoder)),
        )

    def test_table_is_not_emitted(self):
        _, stdout, _, _, _ = _run(
            _make_command(),
            parsed_globals=_make_parsed_globals(output='json'),
            branches=[BRANCH_GIT],
        )
        self.assertNotIn('GIT BRANCH', stdout)

    def test_empty_list_still_emits_one_document(self):
        rc, doc = self._json([])
        self.assertEqual(rc, 0)
        self.assertEqual(doc, {'branches': []})

    def test_query_alone_selects_structured_output(self):
        # wants_structured_output keys off --query too, not just
        # --output. The real parsed_globals carry a compiled JMESPath,
        # which the formatter applies itself.
        pg = _make_parsed_globals()
        pg.query = jmespath.compile('branches[].BranchName')
        _, stdout, _, _, _ = _run(
            _make_command(), parsed_globals=pg, branches=[BRANCH_GIT]
        )
        self.assertNotIn('GIT BRANCH', stdout)
        self.assertEqual(json.loads(stdout), ['feature-login'])


# ---------------------------------------------------------------------------
# Failure paths
# ---------------------------------------------------------------------------


class TestLocalRejections(unittest.TestCase):
    """A locally-rejectable input must cost no wire call."""

    def test_invalid_env_returns_252(self):
        rc, _, stderr, mock_api_cls, mock_creds = _run(
            _make_command(), parsed_args=_make_parsed_args(env='Bad!Env')
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--env', stderr)
        mock_api_cls.return_value.list_branches.assert_not_called()
        mock_creds.assert_not_called()

    def test_empty_env_returns_252(self):
        rc, _, _, mock_api_cls, _ = _run(
            _make_command(), parsed_args=_make_parsed_args(env='')
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        mock_api_cls.return_value.list_branches.assert_not_called()

    def test_unresolvable_app_returns_253(self):
        rc, _, stderr, mock_api_cls, _ = _run(
            _make_command(),
            resolve_app_side_effect=ConfigError('No app name found'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('No app name found', stderr)
        mock_api_cls.return_value.list_branches.assert_not_called()


class TestFailurePaths(unittest.TestCase):
    def test_auth_error_returns_253_and_makes_no_api_call(self):
        rc, _, stderr, mock_api_cls, _ = _run(
            _make_command(),
            creds_side_effect=AuthError('Invalid credentials'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('Invalid credentials', stderr)
        mock_api_cls.return_value.list_branches.assert_not_called()

    def test_service_error_returns_255(self):
        rc, stdout, stderr, _, _ = _run(
            _make_command(),
            list_side_effect=AmplifyError('Failed to list branches: boom'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Failed to list branches', stderr)
        self.assertNotIn('GIT BRANCH', stdout)

    def test_keyboard_interrupt_returns_130(self):
        rc, _, stderr, _, _ = _run(
            _make_command(), list_side_effect=KeyboardInterrupt()
        )
        self.assertEqual(rc, 130)
        self.assertIn('Cancelled.', stderr)


# ---------------------------------------------------------------------------
# Arg table
# ---------------------------------------------------------------------------


class TestArgTable(unittest.TestCase):
    def setUp(self):
        self.table = _make_command()._build_arg_table()

    def test_exposes_all_env_app_and_config(self):
        self.assertEqual(list(self.table), ['all', 'env', 'app', 'config'])

    def test_env_has_no_default_so_all_can_detect_it(self):
        """``--env`` falls back to preview in ``_execute``, not here.

        A default on the argument would make an explicit ``--env
        preview`` indistinguishable from an absent flag, and ``--all``
        has to reject the former while accepting the latter.
        """
        self.assertIsNone(self.table['env']._default)

    def test_has_no_name_arg(self):
        # Listing targets an environment, not one branch.
        self.assertNotIn('name', self.table)

    def test_has_no_yes_arg(self):
        self.assertNotIn('yes', self.table)


# ---------------------------------------------------------------------------
# --all: every branch in the account
# ---------------------------------------------------------------------------


def _account_api(
    tree=None, environments_side_effect=None, branches_side_effect=None
):
    """A fake API client over a ``{app: {env: [branch, ...]}}`` tree."""
    tree = {} if tree is None else tree
    api = MagicMock()
    api.list_apps.return_value = [{'AppName': name} for name in tree]

    def list_environments(app_name, **kwargs):
        if environments_side_effect is not None:
            raised = environments_side_effect(app_name)
            if raised is not None:
                raise raised
        return [{'EnvironmentName': env} for env in tree.get(app_name, {})]

    def list_branches(app_name, env_name, **kwargs):
        if branches_side_effect is not None:
            raised = branches_side_effect(app_name, env_name)
            if raised is not None:
                raise raised
        return list(tree.get(app_name, {}).get(env_name, []))

    api.list_environments.side_effect = list_environments
    api.list_branches.side_effect = list_branches
    return api


_TREE = {
    'zeta-app': {
        'production': [
            {'BranchName': 'production', 'CreatedAt': '2026-11-10T22:18:21Z'}
        ],
    },
    'alpha-app': {
        'preview': [
            {
                'BranchName': 'source-upload',
                'CreatedAt': '2026-11-10T22:13:33Z',
            },
            {
                'BranchName': 'feature-login',
                'GitBranchName': 'feature/login',
                'CreatedAt': '2026-11-09T10:00:00Z',
            },
        ],
        'production': [
            {'BranchName': 'production', 'CreatedAt': '2026-11-01T00:00:00Z'}
        ],
    },
}


def _run_all(parsed_args=None, parsed_globals=None, api=None):
    """Drive ``_run_main`` down the ``--all`` path. Returns (rc, stdout)."""
    cmd = _make_command()
    parsed_args = parsed_args or _make_parsed_args(
        env=None,
        app=None,
        list_all=True,
    )
    parsed_globals = parsed_globals or _make_parsed_globals()
    with (
        patch(f'{_MODULE}.AmplifyApiClient') as mock_api_cls,
        patch(f'{_MODULE}.validate_aws_credentials'),
    ):
        mock_api_cls.return_value = api if api is not None else _account_api()
        stdout = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', io.StringIO()):
            rc = cmd._run_main(parsed_args, parsed_globals)
    return rc, stdout.getvalue()


class TestCollectAccountBranches(unittest.TestCase):
    def test_walks_every_app_and_environment(self):
        found = collect_account_branches(_account_api(_TREE))
        self.assertEqual(len(found), 4)

    def test_annotates_app_and_environment(self):
        found = collect_account_branches(_account_api(_TREE))
        first = found[0]
        self.assertEqual(first['AppName'], 'alpha-app')
        self.assertEqual(first['EnvironmentName'], 'preview')

    def test_sorted_by_app_then_env_then_branch(self):
        """ListApps promises no order, so the listing imposes one."""
        found = collect_account_branches(_account_api(_TREE))
        self.assertEqual(
            [
                (b['AppName'], b['EnvironmentName'], b['BranchName'])
                for b in found
            ],
            [
                ('alpha-app', 'preview', 'feature-login'),
                ('alpha-app', 'preview', 'source-upload'),
                ('alpha-app', 'production', 'production'),
                ('zeta-app', 'production', 'production'),
            ],
        )

    def test_empty_account_returns_empty_list(self):
        self.assertEqual(collect_account_branches(_account_api({})), [])

    def test_app_with_no_environments_contributes_nothing(self):
        found = collect_account_branches(_account_api({'bare': {}}))
        self.assertEqual(found, [])

    def test_environment_with_no_branches_contributes_nothing(self):
        found = collect_account_branches(
            _account_api({'bare': {'preview': []}})
        )
        self.assertEqual(found, [])

    def test_does_not_mutate_the_clients_dicts(self):
        tree = {'a': {'preview': [{'BranchName': 'b'}]}}
        source = tree['a']['preview'][0]
        collect_account_branches(_account_api(tree))
        self.assertNotIn('AppName', source)
        self.assertNotIn('EnvironmentName', source)

    def test_app_without_a_name_is_skipped(self):
        api = _account_api({'ok': {'preview': [{'BranchName': 'b'}]}})
        api.list_apps.return_value = [{}, {'AppName': 'ok'}]
        found = collect_account_branches(api)
        self.assertEqual([b['AppName'] for b in found], ['ok'])

    def test_environment_without_a_name_is_skipped(self):
        api = _account_api({'ok': {'preview': [{'BranchName': 'b'}]}})
        api.list_environments.side_effect = None
        api.list_environments.return_value = [
            {},
            {'EnvironmentName': 'preview'},
        ]
        found = collect_account_branches(api)
        self.assertEqual([b['EnvironmentName'] for b in found], ['preview'])

    def test_app_deleted_mid_walk_is_skipped_not_fatal(self):
        """A delete racing the enumeration is expected, not an error."""
        api = _account_api(
            _TREE,
            environments_side_effect=lambda app: (
                AmplifyResourceNotFoundError('gone')
                if app == 'zeta-app'
                else None
            ),
        )
        found = collect_account_branches(api)
        self.assertEqual({b['AppName'] for b in found}, {'alpha-app'})

    def test_environment_deleted_mid_walk_is_skipped_not_fatal(self):
        api = _account_api(
            _TREE,
            branches_side_effect=lambda app, env: (
                AmplifyResourceNotFoundError('gone')
                if env == 'production'
                else None
            ),
        )
        found = collect_account_branches(api)
        self.assertEqual({b['EnvironmentName'] for b in found}, {'preview'})

    def test_other_errors_propagate(self):
        """A short list would read as "this account has fewer branches"."""
        api = _account_api(
            _TREE,
            branches_side_effect=lambda app, env: AuthError('denied'),
        )
        with self.assertRaises(AuthError):
            collect_account_branches(api)


class TestAccountBranchTable(unittest.TestCase):
    def _render(self, branches):
        out = io.StringIO()
        _print_account_branch_table(branches, stream=out)
        return out.getvalue()

    def test_headers_lead_with_app_and_environment(self):
        text = self._render(collect_account_branches(_account_api(_TREE)))
        self.assertTrue(text.startswith('APP'))
        header = text.splitlines()[0].split()
        self.assertEqual(header[:3], ['APP', 'ENVIRONMENT', 'NAME'])
        self.assertIn('GIT BRANCH', text)
        self.assertEqual(header[-2:], ['CREATED', 'AT'])

    def test_every_branch_has_a_row(self):
        text = self._render(collect_account_branches(_account_api(_TREE)))
        self.assertEqual(len(text.strip().splitlines()), 5)

    def test_app_and_environment_appear_on_the_row(self):
        text = self._render(collect_account_branches(_account_api(_TREE)))
        rows = [r for r in text.splitlines() if 'feature-login' in r]
        self.assertEqual(len(rows), 1)
        self.assertIn('alpha-app', rows[0])
        self.assertIn('preview', rows[0])
        self.assertIn('feature/login', rows[0])

    def test_branch_with_no_git_branch_shows_a_dash(self):
        text = self._render(
            [
                {
                    'AppName': 'a',
                    'EnvironmentName': 'production',
                    'BranchName': 'production',
                },
            ]
        )
        self.assertIn('-', text.splitlines()[1])

    def test_empty_listing_says_so_instead_of_a_bare_header(self):
        self.assertEqual(
            self._render([]),
            'No branches in any app in this account.\n',
        )

    def test_columns_pad_to_the_widest_value(self):
        text = self._render(
            [
                {
                    'AppName': 'a',
                    'EnvironmentName': 'preview',
                    'BranchName': 'short',
                },
                {
                    'AppName': 'a-much-longer-app-name',
                    'EnvironmentName': 'preview',
                    'BranchName': 'b',
                },
            ]
        )
        lines = text.splitlines()
        starts = [line.index('preview') for line in lines[1:]]
        self.assertEqual(len(set(starts)), 1)


class TestAllFlagConflicts(unittest.TestCase):
    """--all and --app/--env ask for opposite things."""

    def test_app_with_all_is_rejected(self):
        rc, out = _run_all(
            parsed_args=_make_parsed_args(env=None, app='demo', list_all=True),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(out, '')

    def test_env_with_all_is_rejected(self):
        rc, _ = _run_all(
            parsed_args=_make_parsed_args(
                env='production',
                app=None,
                list_all=True,
            ),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_explicit_preview_with_all_is_still_rejected(self):
        """The default is None, so an explicit --env preview is visible."""
        rc, _ = _run_all(
            parsed_args=_make_parsed_args(
                env='preview',
                app=None,
                list_all=True,
            ),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_rejection_makes_no_api_call(self):
        api = _account_api(_TREE)
        _run_all(
            parsed_args=_make_parsed_args(env=None, app='demo', list_all=True),
            api=api,
        )
        api.list_apps.assert_not_called()

    def test_both_flags_are_named_in_the_error(self):
        cmd = _make_command()
        with (
            patch(f'{_MODULE}.AmplifyApiClient'),
            patch(f'{_MODULE}.validate_aws_credentials'),
        ):
            with self.assertRaises(Exception) as ctx:
                cmd._execute(
                    _make_parsed_args(
                        env='production',
                        app='demo',
                        list_all=True,
                    ),
                    _make_parsed_globals(),
                )
        message = str(ctx.exception)
        self.assertIn('--app', message)
        self.assertIn('--env', message)


class TestAllFlagExecution(unittest.TestCase):
    def test_renders_the_account_table(self):
        rc, out = _run_all(api=_account_api(_TREE))
        self.assertEqual(rc, 0)
        self.assertIn('APP', out)
        self.assertIn('alpha-app', out)
        self.assertIn('zeta-app', out)

    def test_empty_account_returns_zero(self):
        rc, out = _run_all(api=_account_api({}))
        self.assertEqual(rc, 0)
        self.assertIn('No branches in any app in this account.', out)

    def test_structured_output_carries_app_and_environment(self):
        rc, out = _run_all(
            parsed_globals=_make_parsed_globals(output='json'),
            api=_account_api(_TREE),
        )
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(len(payload['branches']), 4)
        self.assertEqual(payload['branches'][0]['AppName'], 'alpha-app')
        self.assertEqual(
            payload['branches'][0]['EnvironmentName'],
            'preview',
        )

    def test_structured_output_suppresses_the_table(self):
        _, out = _run_all(
            parsed_globals=_make_parsed_globals(output='json'),
            api=_account_api(_TREE),
        )
        self.assertNotIn('ENVIRONMENT', out)

    def test_one_list_branches_call_per_environment(self):
        api = _account_api(_TREE)
        _run_all(api=api)
        self.assertEqual(api.list_branches.call_count, 3)
        self.assertEqual(api.list_environments.call_count, 2)
        api.list_apps.assert_called_once_with()


class TestDefaultPathStillDefaultsToPreview(unittest.TestCase):
    """--env has no argument default now, so the fallback is in _execute."""

    def test_omitted_env_lists_preview(self):
        _, _, _, mock_api_cls, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(env=None),
            branches=[BRANCH_PRODUCTION],
        )
        mock_api_cls.return_value.list_branches.assert_called_once_with(
            'demo',
            'preview',
        )
