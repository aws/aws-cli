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
"""Argument-parsing, help-text, and app-name resolution tests for
``aws amplifygen3 app edit``.

* All five settable flags accept their nominal value types and round-trip
  into ``parsed_args`` correctly.
* ``--name`` and ``--config`` round-trip into ``parsed_args`` correctly
  with their declared defaults (``name: None``, ``config: 'amplify.jsonc'``).
* The four build-setting flags accept the empty string ``""`` without
  local rejection.
* Zero flags supplied selects the no-flag path (interactive flow,
  or a usage error when CI mode is active); one or more flags selects
  the update path.
* App-name resolution mirrors ``amplifygen3 app create`` exactly via
  the four-source chain: ``--name`` → ``amplify.jsonc`` (or ``--config``)
  ``name`` field → ``package.json`` ``name`` (with leading ``@scope/``
  stripped) → ``os.path.basename(os.getcwd())``. Only when every source
  produces an empty string does the command raise ``AmplifyError`` and
  exit RC 1.
* ``amplify.jsonc`` absent / missing ``name`` field / empty ``name`` field
  is NOT an error — resolution falls through to subsequent sources.
* ``amplify.jsonc`` containing JSONC comments and a ``name`` field
  resolves the name correctly and forwards it verbatim.
* ``validate_aws_credentials`` raising ``AuthError`` short-circuits both
  paths before any service call.
* Help-text contract: rendered help output includes the documented
  behaviors plus the ``--name`` / ``--config``
  resolution flags.
"""

import io
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from awscli.argparser import ArgParseException

from awscli.customizations.amplifygen3.app.edit import (
    _BRANCH_FROM_DEFAULT,
    _BRANCH_FROM_FALLBACK,
    _BRANCH_SOURCE,
    _SETTABLE_FLAGS,
    EditCommand,
    _collect_update_fields,
    _resolve_git_settings,
)
from awscli.customizations.amplifygen3.config import (
    AMPLIFY_BUILD_OUTPUT_DIRECTORY,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AuthError,
    GitConnectionError,
    SelectionCancelled,
    ValidationError,
)
from awscli.customizations.amplifygen3.git import (
    _github_repository,
    is_github_url,
    is_gitlab_url,
    normalize_git_url,
)

# Documented error message produced by ``EditCommand`` when the
# app-name lookup produces an empty string from every source.
_RESOLUTION_FAILURE_MARKER = "Could not resolve an app name. Pass --app"


def _make_session():
    """Build a session mock the BasicCommand.__call__ dispatcher can drive.

    Returning ``None`` from ``emit_first_non_none_response`` opts each arg
    out of the plugin-override hook so argparse handles parsing directly.
    """
    session = MagicMock()
    session.emit_first_non_none_response.return_value = None
    session.user_agent_extra = ''
    return session


def _make_parsed_globals(region=None, endpoint_url=None, output=None):
    # No --region, as on a real invocation: several tests drive the real
    # AmplifyApiClient, which refuses a region its endpoint does not serve.
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    # Real parsed_globals always carry these; a bare MagicMock would make
    # `output` and `query` truthy Mocks and select structured output.
    pg.output = output
    pg.query = None
    pg.color = 'off'
    return pg


def _make_parsed_args(**overrides):
    """Build a parsed_args namespace with every attribute the command reads.

    All settable-flag attributes default to ``None`` (the argparse
    "omitted" sentinel for store-action flags). ``app`` defaults to
    ``None`` (the documented argparse default for ``--app``);
    ``config`` defaults to ``'amplify.jsonc'`` (the documented argparse
    default for ``--config``). Use kwargs to set specific values for
    individual tests.

    Every attribute is set explicitly because an unset attribute on a
    ``MagicMock`` returns a new ``MagicMock`` (truthy) rather than
    ``None``, which would short-circuit the app-name resolver into
    the source-1 branch and silently turn every test into a "user
    supplied --app" test.
    """
    args = MagicMock()
    args.app = overrides.get('app')
    args.install_command = overrides.get('install_command')
    args.build_command = overrides.get('build_command')
    args.output_dir = overrides.get('output_dir')
    args.root_dir = overrides.get('root_dir')
    args.firewall_web_acl = overrides.get('firewall_web_acl')
    args.git = overrides.get('git')
    args.git_branch = overrides.get('git_branch')
    args.git_owner = overrides.get('git_owner')
    args.backend = overrides.get('backend')
    args.allow_destroy = overrides.get('allow_destroy', False)
    args.config = overrides.get('config', 'amplify.jsonc')
    return args


class _EditFsTestCase(unittest.TestCase):
    """Base TestCase that gives each test a fresh temp cwd.

    Mirrors the ``tempfile.mkdtemp() + os.chdir`` setUp/tearDown pattern
    from ``test_create.py`` so the CLI's relative ``amplify.jsonc`` lookup
    is fully isolated from the developer's real working tree.
    """

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._orig_cwd = os.getcwd()
        os.chdir(self._tmpdir)
        self._config_path = os.path.join(self._tmpdir, 'amplify.jsonc')

    def tearDown(self):
        os.chdir(self._orig_cwd)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write_config(self, text):
        with open(self._config_path, 'w', encoding='utf-8') as f:
            f.write(text)


# ----------------------------------------------------------------------
# Argument-parsing round-trip
# ----------------------------------------------------------------------


class TestArgTableRoundTrip(_EditFsTestCase):
    """All five flags accept their nominal value types and round-trip
    into ``parsed_args`` correctly.

    Drives :class:`EditCommand` through ``__call__`` so argparse owns
    parsing end-to-end. The patches short-circuit credential validation
    and the API client so the test only asserts on the values argparse
    placed on ``parsed_args`` before they reached
    ``_collect_update_fields``.
    """

    def _drive_with_argv(self, argv):
        """Invoke ``EditCommand`` via its argparse entry point.

        Returns the ``parsed_args`` namespace argparse produced and the
        update-path kwargs the command forwarded to
        ``AmplifyApiClient.update_app``.
        """
        # An amplify.jsonc with a name is required so the resolver step
        # does not short-circuit before _run_main reaches the branch.
        self._write_config('{"name": "my-app"}')

        captured = {}

        def _capture_run_main(self_cmd, parsed_args, parsed_globals):
            captured['parsed_args'] = parsed_args
            captured['parsed_globals'] = parsed_globals
            return 0

        cmd = EditCommand(_make_session())
        with (
            patch.object(EditCommand, '_run_main', _capture_run_main),
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            rc = cmd(argv, _make_parsed_globals())

        return rc, captured.get('parsed_args')

    def test_no_flags_round_trips_all_attributes_as_none(self):
        rc, parsed_args = self._drive_with_argv([])
        self.assertEqual(rc, 0)
        self.assertIsNone(parsed_args.install_command)
        self.assertIsNone(parsed_args.build_command)
        self.assertIsNone(parsed_args.output_dir)
        self.assertIsNone(parsed_args.root_dir)

    def test_install_command_round_trips(self):
        _, parsed_args = self._drive_with_argv(
            ['--install-command', 'pnpm install'],
        )
        self.assertEqual(parsed_args.install_command, 'pnpm install')

    def test_build_command_round_trips(self):
        _, parsed_args = self._drive_with_argv(
            ['--build-command', 'npm run build'],
        )
        self.assertEqual(parsed_args.build_command, 'npm run build')

    def test_output_dir_round_trips(self):
        _, parsed_args = self._drive_with_argv(
            ['--output-dir', '.next'],
        )
        self.assertEqual(parsed_args.output_dir, '.next')

    def test_root_dir_round_trips(self):
        _, parsed_args = self._drive_with_argv(
            ['--root-dir', 'apps/web'],
        )
        self.assertEqual(parsed_args.root_dir, 'apps/web')

    def test_all_four_build_flags_round_trip_in_one_invocation(self):
        _, parsed_args = self._drive_with_argv(
            [
                '--install-command',
                'npm ci',
                '--build-command',
                'npm run build',
                '--output-dir',
                'build',
                '--root-dir',
                'apps/web',
            ]
        )
        self.assertEqual(parsed_args.install_command, 'npm ci')
        self.assertEqual(parsed_args.build_command, 'npm run build')
        self.assertEqual(parsed_args.output_dir, 'build')
        self.assertEqual(parsed_args.root_dir, 'apps/web')

    # ------------------------------------------------------------------
    # --app / --config round-trip with declared defaults
    # ------------------------------------------------------------------

    def test_app_default_is_none(self):
        _, parsed_args = self._drive_with_argv([])
        self.assertIsNone(parsed_args.app)

    def test_config_default_is_amplify_jsonc(self):
        _, parsed_args = self._drive_with_argv([])
        self.assertEqual(parsed_args.config, 'amplify.jsonc')

    def test_app_round_trips(self):
        _, parsed_args = self._drive_with_argv(['--app', 'foo'])
        self.assertEqual(parsed_args.app, 'foo')

    def test_app_short_form_round_trips(self):
        # -p is an alias bound to the same dest as --app.
        _, parsed_args = self._drive_with_argv(['-a', 'foo'])
        self.assertEqual(parsed_args.app, 'foo')

    def test_config_round_trips(self):
        _, parsed_args = self._drive_with_argv(
            ['--config', '/tmp/custom.jsonc'],
        )
        self.assertEqual(parsed_args.config, '/tmp/custom.jsonc')

    def test_app_and_config_round_trip_together(self):
        _, parsed_args = self._drive_with_argv(
            [
                '--app',
                'foo',
                '--config',
                '/tmp/custom.jsonc',
            ]
        )
        self.assertEqual(parsed_args.app, 'foo')
        self.assertEqual(parsed_args.config, '/tmp/custom.jsonc')

    def test_six_flags_round_trip_in_one_invocation(self):
        _, parsed_args = self._drive_with_argv(
            [
                '--app',
                'foo',
                '--config',
                'custom.jsonc',
                '--install-command',
                'npm ci',
                '--build-command',
                'npm run build',
                '--output-dir',
                'build',
                '--root-dir',
                'apps/web',
            ]
        )
        self.assertEqual(parsed_args.app, 'foo')
        self.assertEqual(parsed_args.config, 'custom.jsonc')
        self.assertEqual(parsed_args.install_command, 'npm ci')
        self.assertEqual(parsed_args.build_command, 'npm run build')
        self.assertEqual(parsed_args.output_dir, 'build')
        self.assertEqual(parsed_args.root_dir, 'apps/web')


# ----------------------------------------------------------------------
# Build-setting flags accept the empty string without local rejection
# ----------------------------------------------------------------------


class TestEmptyBuildValues(_EditFsTestCase):
    """``--root-dir ""`` clears the root directory and reaches
    ``update_app`` as ``""``. ``--install-command``, ``--build-command``
    and ``--output-dir`` cannot be cleared: UpdateApp refuses an empty or
    blank value for each, so the CLI refuses one before any call.
    """

    def _run(self, argv):
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())
        stderr = io.StringIO()
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials'
            ) as validate,
            patch('sys.stdout'),
            patch('sys.stderr', stderr),
        ):
            api = mock_client_cls.return_value
            api.update_app.return_value = {}
            rc = cmd(argv, _make_parsed_globals())
        return rc, api, validate, stderr.getvalue()

    def test_a_required_build_flag_cannot_be_empty(self):
        for flag in ('--install-command', '--build-command', '--output-dir'):
            for value in ('', '   '):
                with self.subTest(flag=flag, value=value):
                    rc, api, validate, stderr = self._run([flag, value])
                    self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                    self.assertIn(f'{flag} cannot be empty.', stderr)
                    self.assertIn('No settings were changed.', stderr)
                    api.update_app.assert_not_called()
                    # Refused before credentials, as a usage error.
                    validate.assert_not_called()

    def test_the_refusal_names_a_value_to_pass(self):
        _, _, _, stderr = self._run(['--install-command', ''])
        self.assertIn("--install-command 'npm ci'", stderr)

    def test_an_empty_value_refuses_the_whole_edit(self):
        rc, api, _, _ = self._run(
            ['--build-command', 'npm run build', '--output-dir', ''],
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        api.update_app.assert_not_called()

    def test_root_dir_empty_string_clears(self):
        rc, api, _, _ = self._run(['--root-dir', ''])
        self.assertEqual(rc, 0)
        api.update_app.assert_called_once()
        self.assertEqual(api.update_app.call_args.kwargs.get('root_dir'), '')

    def test_root_dir_of_only_spaces_is_refused(self):
        rc, api, _, stderr = self._run(['--root-dir', '   '])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--root-dir cannot be only spaces.', stderr)
        api.update_app.assert_not_called()


class TestPathSelection(_EditFsTestCase):
    """Zero flags → no-flag path; ≥1 flag → update path.

    The branch is determined by ``_collect_update_fields(parsed_args)``:
    any non-empty result picks ``update_app``. An empty result picks
    the interactive flow, or the CI mode usage error when ``CI`` is
    set — neither of which sends ``UpdateApp``. These cases all
    supply a flag, so they pin the update side of that branch.
    """

    def _run_with_args(self, parsed_args, get_app_return=None):
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials'
            ),
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            api = mock_client_cls.return_value
            api.get_app.return_value = (
                get_app_return
                if get_app_return is not None
                else {'AppName': 'my-app'}
            )
            api.update_app.return_value = {}
            rc = cmd._run_main(parsed_args, _make_parsed_globals())
        return rc, api

    def test_only_install_command_selects_update_path(self):
        args = _make_parsed_args(install_command='npm ci')
        rc, api = self._run_with_args(args)
        self.assertEqual(rc, 0)
        api.update_app.assert_called_once()
        api.get_app.assert_not_called()

    def test_only_build_command_selects_update_path(self):
        args = _make_parsed_args(build_command='npm run build')
        rc, api = self._run_with_args(args)
        self.assertEqual(rc, 0)
        api.update_app.assert_called_once()
        api.get_app.assert_not_called()

    def test_only_output_dir_selects_update_path(self):
        args = _make_parsed_args(output_dir='dist')
        rc, api = self._run_with_args(args)
        self.assertEqual(rc, 0)
        api.update_app.assert_called_once()
        api.get_app.assert_not_called()

    def test_only_root_dir_selects_update_path(self):
        args = _make_parsed_args(root_dir='apps/web')
        rc, api = self._run_with_args(args)
        self.assertEqual(rc, 0)
        api.update_app.assert_called_once()
        api.get_app.assert_not_called()

    def test_multiple_flags_selects_update_path(self):
        args = _make_parsed_args(
            install_command='npm ci',
            build_command='npm run build',
            output_dir='build',
        )
        rc, api = self._run_with_args(args)
        self.assertEqual(rc, 0)
        api.update_app.assert_called_once()
        api.get_app.assert_not_called()


# ----------------------------------------------------------------------
# amplify.jsonc resolution — absent / missing-name / present
# ----------------------------------------------------------------------


class TestAmplifyJsoncResolution(_EditFsTestCase):
    """App-name resolution via the four-source chain.

    The chain is delegated to
    ``awscli.customizations.amplifygen3.create.resolve_app_name``, so the
    observable behavior is identical to ``amplifygen3 app create``.
    These tests drive the chain end-to-end through
    ``EditCommand._run_main`` so the integration with
    ``AmplifyApiClient.{get_app, update_app}`` is also covered.
    """

    def _write_package_json(self, data):
        """Write ``data`` (a dict) as JSON into ``$cwd/package.json``."""
        import json

        path = os.path.join(self._tmpdir, 'package.json')
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f)

    def _run_capturing_stderr(self, parsed_args):
        """Drive a no-flag invocation down the interactive flow.

        ``CI`` is scoped *unset* so the no-flag branch selects the
        interactive flow rather than the CI mode usage
        error. That matters here because these tests assert on
        the name forwarded to ``GetApp``, and the CI mode branch
        deliberately makes no ``GetApp`` call — it rejects the
        invocation client-side before reaching the service.

        The shared cursor-select field picker (``prompts.select``) is
        faked to select zero fields, which lands the orchestrator on
        its ``"No changes."`` exit: ``GetApp`` has been called with
        the resolved name, no ``UpdateApp`` is sent, and RC is 0.
        The resolution chain runs identically on both no-flag branches,
        so this is a faithful vehicle for the assertions below.
        """
        cmd = EditCommand(_make_session())
        stderr = io.StringIO()

        def select_fn(prompt, items, multi=False, **kw):
            return set()

        with (
            patch.dict(os.environ, clear=False),
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.app.edit.select',
                side_effect=select_fn,
            ),
            patch(
                'builtins.input',
                side_effect=_StubInputFn([]),
            ),
            patch('sys.stdout'),
            patch('sys.stderr', stderr),
        ):
            os.environ.pop('CI', None)
            api = mock_client_cls.return_value
            api.get_app.return_value = {'AppName': 'fixture'}
            api.update_app.return_value = {}
            rc = cmd._run_main(parsed_args, _make_parsed_globals())
        return rc, api, stderr.getvalue()

    # ------------------------------------------------------------------
    # amplify.jsonc absent → fall through (NOT an error)
    # ------------------------------------------------------------------

    def test_amplify_jsonc_absent_falls_through_on_no_flag_path(self):
        # No amplify.jsonc, no package.json — resolver falls through to
        # source 4 (cwd basename). The no-flag path runs without error.
        args = _make_parsed_args()
        rc, api, stderr = self._run_capturing_stderr(args)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        # Source 4 wins — cwd basename is the app name.
        api.get_app.assert_called_once_with(
            os.path.basename(self._tmpdir),
        )
        api.update_app.assert_not_called()

    def test_amplify_jsonc_absent_falls_through_on_update_path(self):
        # ``--install-command npm ci`` selects the update path. The
        # missing amplify.jsonc is NOT an error — the resolver falls
        # through to source 4 (cwd basename).
        args = _make_parsed_args(install_command='npm ci')
        rc, api, stderr = self._run_capturing_stderr(args)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api.update_app.assert_called_once()
        self.assertEqual(
            api.update_app.call_args.args[0],
            os.path.basename(self._tmpdir),
        )
        api.get_app.assert_not_called()

    # ------------------------------------------------------------------
    # amplify.jsonc present but ``name`` missing / empty → fall through
    # ------------------------------------------------------------------

    def test_amplify_jsonc_missing_name_falls_through(self):
        self._write_config('{"deploy": {"installCommand": "npm ci"}}')
        args = _make_parsed_args()
        rc, api, stderr = self._run_capturing_stderr(args)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api.get_app.assert_called_once_with(
            os.path.basename(self._tmpdir),
        )
        api.update_app.assert_not_called()

    def test_amplify_jsonc_empty_name_falls_through(self):
        self._write_config('{"name": ""}')
        args = _make_parsed_args()
        rc, api, stderr = self._run_capturing_stderr(args)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api.get_app.assert_called_once_with(
            os.path.basename(self._tmpdir),
        )

    def test_amplify_jsonc_missing_name_falls_through_to_package_json(self):
        # Source 2 has no name → resolver consults source 3.
        self._write_config('{"deploy": {"installCommand": "npm ci"}}')
        self._write_package_json({'name': 'pkg-name'})
        args = _make_parsed_args()
        rc, api, _ = self._run_capturing_stderr(args)
        self.assertEqual(rc, 0)
        api.get_app.assert_called_once_with('pkg-name')

    # ------------------------------------------------------------------
    # --app short-circuits to source 1
    # ------------------------------------------------------------------

    def test_app_flag_wins_over_amplify_jsonc(self):
        self._write_config('{"name": "from-config"}')
        args = _make_parsed_args(app='foo')
        rc, api, _ = self._run_capturing_stderr(args)
        self.assertEqual(rc, 0)
        api.get_app.assert_called_once_with('foo')

    def test_app_flag_wins_over_package_json_and_basename(self):
        self._write_package_json({'name': 'pkg-name'})
        args = _make_parsed_args(app='foo')
        rc, api, _ = self._run_capturing_stderr(args)
        self.assertEqual(rc, 0)
        api.get_app.assert_called_once_with('foo')

    def test_app_flag_does_not_read_amplify_jsonc(self):
        # Verify ``AmplifyConfigWriter.read()`` is NEVER called when
        # ``--app`` is supplied — source-1 short-circuit.
        self._write_config('{"name": "from-config"}')
        args = _make_parsed_args(app='foo')
        cmd = EditCommand(_make_session())
        with (
            patch.dict(os.environ, {'CI': 'true'}, clear=False),
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.app.create.AmplifyConfigWriter'
            ) as mock_config_cls,
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            mock_client_cls.return_value.get_app.return_value = {
                'AppName': 'foo',
            }
            cmd._run_main(args, _make_parsed_globals())
        mock_config_cls.assert_not_called()
        mock_config_cls.return_value.read.assert_not_called()

    # ------------------------------------------------------------------
    # --config /tmp/custom.jsonc
    # ------------------------------------------------------------------

    def test_config_flag_reads_from_supplied_path(self):
        # Custom config path under the tmpdir so cleanup is automatic.
        custom_path = os.path.join(self._tmpdir, 'custom.jsonc')
        with open(custom_path, 'w', encoding='utf-8') as f:
            f.write('{"name": "bar"}')
        # Default amplify.jsonc has a different name — verify the resolver
        # ignores the default and reads from the supplied path.
        self._write_config('{"name": "default-name"}')
        args = _make_parsed_args(config=custom_path)
        rc, api, _ = self._run_capturing_stderr(args)
        self.assertEqual(rc, 0)
        api.get_app.assert_called_once_with('bar')

    def test_config_flag_with_missing_file_falls_through(self):
        # Missing custom config is NOT an error; the
        # resolver falls through to source 3 / 4. With no
        # ``amplify.jsonc``, no ``package.json``, the cwd basename wins.
        missing_path = os.path.join(self._tmpdir, 'does-not-exist.jsonc')
        args = _make_parsed_args(config=missing_path)
        rc, api, stderr = self._run_capturing_stderr(args)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api.get_app.assert_called_once_with(
            os.path.basename(self._tmpdir),
        )

    def test_config_flag_with_missing_file_falls_through_to_package_json(self):
        missing_path = os.path.join(self._tmpdir, 'does-not-exist.jsonc')
        self._write_package_json({'name': 'pkg-name'})
        args = _make_parsed_args(config=missing_path)
        rc, api, _ = self._run_capturing_stderr(args)
        self.assertEqual(rc, 0)
        api.get_app.assert_called_once_with('pkg-name')

    # ------------------------------------------------------------------
    # package.json source 3
    # ------------------------------------------------------------------

    def test_package_json_with_scope_strips_at_org_prefix(self):
        # No amplify.jsonc; ``@org/foo`` → ``foo``.
        self._write_package_json({'name': '@org/foo'})
        args = _make_parsed_args()
        rc, api, _ = self._run_capturing_stderr(args)
        self.assertEqual(rc, 0)
        api.get_app.assert_called_once_with('foo')

    def test_package_json_invalid_json_silently_falls_through(self):
        # Decode error in package.json is silently swallowed; resolver
        # falls through to source 4 (cwd basename).
        path = os.path.join(self._tmpdir, 'package.json')
        with open(path, 'w', encoding='utf-8') as f:
            f.write('not valid json {{{')
        args = _make_parsed_args()
        rc, api, stderr = self._run_capturing_stderr(args)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api.get_app.assert_called_once_with(
            os.path.basename(self._tmpdir),
        )

    def test_package_json_without_name_field_falls_through(self):
        self._write_package_json({'version': '1.0.0'})
        args = _make_parsed_args()
        rc, api, _ = self._run_capturing_stderr(args)
        self.assertEqual(rc, 0)
        api.get_app.assert_called_once_with(
            os.path.basename(self._tmpdir),
        )

    # ------------------------------------------------------------------
    # cwd basename source 4
    # ------------------------------------------------------------------

    def test_cwd_basename_source_4_used_when_all_else_empty(self):
        # No config, no package.json — cwd basename is the app
        # name. Drive a fresh subdirectory with a known basename so
        # the assertion is deterministic across hosts.
        sub_path = os.path.join(self._tmpdir, 'my-app')
        os.makedirs(sub_path)
        os.chdir(sub_path)
        args = _make_parsed_args()
        rc, api, _ = self._run_capturing_stderr(args)
        self.assertEqual(rc, 0)
        api.get_app.assert_called_once_with('my-app')

    # ------------------------------------------------------------------
    # All sources empty → ValidationError, RC 252, no service call
    # ------------------------------------------------------------------

    def test_all_sources_empty_raises_with_documented_message(self):
        # Force the directory-name fallback (source 4) to be empty so all
        # sources fail. The resolver returns
        # ``os.path.basename(os.path.abspath(project_dir))``; the only path
        # whose basename is empty is the filesystem root, so patch
        # ``os.getcwd`` (project_dir defaults to it) to '/'.
        args = _make_parsed_args()
        with patch(
            'awscli.customizations.amplifygen3.app.utils.os.getcwd',
            return_value='/',
        ):
            rc, api, stderr = self._run_capturing_stderr(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(_RESOLUTION_FAILURE_MARKER, stderr)
        # No service call short-circuited.
        api.get_app.assert_not_called()
        api.update_app.assert_not_called()

    def test_all_sources_empty_blocks_update_path_too(self):
        args = _make_parsed_args(install_command='npm ci')
        # '/' is the only cwd whose basename is empty (see the note above).
        with patch(
            'awscli.customizations.amplifygen3.app.utils.os.getcwd',
            return_value='/',
        ):
            rc, api, stderr = self._run_capturing_stderr(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(_RESOLUTION_FAILURE_MARKER, stderr)
        api.get_app.assert_not_called()
        api.update_app.assert_not_called()

    # ------------------------------------------------------------------
    # Name forwarded verbatim through update_app
    # ------------------------------------------------------------------

    def test_amplify_jsonc_with_comments_forwarded_to_update_verbatim(self):
        """JSONC comments are stripped by the
        resolver; the ``name`` field is forwarded verbatim into
        ``update_app``'s first positional arg."""
        self._write_config(
            '// header comment\n'
            '{\n'
            '  "name": "scoped-name",\n'
            '  "deploy": {}\n'
            '}\n'
        )
        args = _make_parsed_args(install_command='npm ci')
        rc, api, _ = self._run_capturing_stderr(args)
        self.assertEqual(rc, 0)
        api.update_app.assert_called_once()
        self.assertEqual(
            api.update_app.call_args.args[0],
            'scoped-name',
        )

    def test_amplify_jsonc_with_comments_forwarded_to_get_app_verbatim(self):
        # The display path uses the same resolver and
        # therefore the same JSONC handling.
        self._write_config(
            '/* block */\n{\n  // line\n  "name": "scoped-name"\n}\n'
        )
        args = _make_parsed_args()
        rc, api, _ = self._run_capturing_stderr(args)
        self.assertEqual(rc, 0)
        api.get_app.assert_called_once_with('scoped-name')


# ----------------------------------------------------------------------
# AuthError short-circuits before any service call
# ----------------------------------------------------------------------


class TestAuthErrorShortCircuits(_EditFsTestCase):
    """``validate_aws_credentials`` raising ``AuthError`` short-circuits
    both paths before any service call.

    ``AuthError`` is a subclass of ``AmplifyError``, so ``_run_main``
    catches it at the top, writes the message to ``sys.stderr``, and
    returns RC 1. The API client is never instantiated, so neither
    ``get_app`` nor ``update_app`` is invoked.
    """

    def _run_with_auth_failure(self, parsed_args):
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())
        stderr = io.StringIO()
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials',
                side_effect=AuthError('credentials missing'),
            ),
            patch('sys.stdout'),
            patch('sys.stderr', stderr),
        ):
            rc = cmd._run_main(parsed_args, _make_parsed_globals())
        return rc, mock_client_cls, stderr.getvalue()

    def test_auth_error_on_display_path_returns_rc_1(self):
        rc, mock_client_cls, stderr = self._run_with_auth_failure(
            _make_parsed_args(),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('credentials missing', stderr)
        mock_client_cls.assert_not_called()

    def test_auth_error_on_update_path_returns_rc_1(self):
        rc, mock_client_cls, stderr = self._run_with_auth_failure(
            _make_parsed_args(install_command='npm ci'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('credentials missing', stderr)
        mock_client_cls.assert_not_called()

    def test_auth_error_blocks_get_app(self):
        rc, mock_client_cls, _ = self._run_with_auth_failure(
            _make_parsed_args(),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        # The API client constructor was never called — therefore
        # neither operation can have been invoked.
        api = mock_client_cls.return_value
        api.get_app.assert_not_called()
        api.update_app.assert_not_called()

    def test_auth_error_blocks_update_app(self):
        rc, mock_client_cls, _ = self._run_with_auth_failure(
            _make_parsed_args(install_command='npm ci'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        api = mock_client_cls.return_value
        api.get_app.assert_not_called()
        api.update_app.assert_not_called()


# ----------------------------------------------------------------------
# _collect_update_fields helper — where an empty string clears a field
# ----------------------------------------------------------------------


class TestCollectUpdateFields(unittest.TestCase):
    """``_collect_update_fields`` is the single chokepoint for
    passing on an empty string that clears a field.

    A flag the user did not supply is absent from the returned dict; a
    flag supplied with ``""`` is present with the value ``""``.
    """

    def test_no_flags_returns_empty_dict(self):
        args = _make_parsed_args()
        self.assertEqual(_collect_update_fields(args), {})

    def test_only_supplied_flags_appear(self):
        args = _make_parsed_args(install_command='npm ci')
        self.assertEqual(
            _collect_update_fields(args),
            {'install_command': 'npm ci'},
        )

    def test_empty_string_is_preserved(self):
        args = _make_parsed_args(install_command='')
        self.assertEqual(
            _collect_update_fields(args),
            {'install_command': ''},
        )

    def test_all_four_flags_map_to_correct_kwarg_names(self):
        args = _make_parsed_args(
            install_command='npm ci',
            build_command='npm run build',
            output_dir='build',
            root_dir='apps/web',
        )
        self.assertEqual(
            _collect_update_fields(args),
            {
                'install_command': 'npm ci',
                'build_command': 'npm run build',
                'output_dir': 'build',
                'root_dir': 'apps/web',
            },
        )

    def test_mixed_supplied_and_omitted(self):
        args = _make_parsed_args(
            install_command='npm ci',
            output_dir='',
        )
        self.assertEqual(
            _collect_update_fields(args),
            {'install_command': 'npm ci', 'output_dir': ''},
        )


# ----------------------------------------------------------------------
# Help-text contract — the override and clearing rules surfaced in help output
# ----------------------------------------------------------------------


class TestHelpTextContract(unittest.TestCase):
    """Rendered help output includes the documented behaviors:

    * ``amplify.jsonc`` overrides the service's setting at deploy time.
    * ``""`` clears the service's stored override.
    """

    def _full_help_text(self):
        """Concatenate the DESCRIPTION and every ARG_TABLE help_text.

        The rendered ``aws ... --help`` output is built from these
        strings by ``BasicDocHandler``; asserting on the source strings
        directly is equivalent to asserting on the rendered output for
        the substrings tested here, and avoids the heavyweight render
        path (which depends on session emitter wiring and event
        registrations not relevant to the help-text contract).
        """
        chunks = [EditCommand.DESCRIPTION]
        for entry in EditCommand.ARG_TABLE:
            help_text = entry.get('help_text', '')
            if help_text:
                chunks.append(help_text)
        return '\n'.join(chunks)

    def _flag_help(self):
        """Each ARG_TABLE flag's help_text, by flag name."""
        return {
            entry['name']: entry.get('help_text', '')
            for entry in EditCommand.ARG_TABLE
        }

    def test_help_documents_amplify_jsonc_override_at_deploy_time(self):
        # amplify.jsonc overrides the service's setting at deploy time.
        text = self._full_help_text()
        self.assertIn('amplify.jsonc', text)
        self.assertIn('override', text)
        self.assertIn('deploy time', text)

    def test_help_documents_empty_string_clears_override(self):
        # Passing "" clears the service's stored override and
        # falls back to the framework default.
        text = self._full_help_text()
        # ``""`` and the "clear" verb must both surface so the user
        # sees the contract on a single read of the help page.
        self.assertIn('""', text)
        self.assertIn('clear', text.lower())
        self.assertIn('framework default', text)

    def test_help_documents_empty_string_only_where_it_clears(self):
        # Only --root-dir documents "" as clearing its setting. The service
        # rejects an empty install/build command and output directory
        # (UpdateApp Web.BuildConfig members have length min 1; the
        # request fails with a ValidationException), so their help must
        # not offer it. RootDirectory is min 0, and "" clears it.
        flag_help = self._flag_help()
        self.assertIn('""', flag_help['root-dir'])
        self.assertIn('clear', flag_help['root-dir'].lower())
        for flag in ('install-command', 'build-command', 'output-dir'):
            with self.subTest(flag=flag):
                self.assertNotIn('""', flag_help[flag])
                self.assertNotIn('clear', flag_help[flag].lower())

    # ------------------------------------------------------------------
    # --app / --config help text
    # ------------------------------------------------------------------

    def test_app_help_text_documents_precedence(self):
        # ``--app`` is spliced in by _build_arg_table (it carries a
        # ``-a`` short alias), so the built table is the one to read.
        arg_table = EditCommand(_make_session())._build_arg_table()
        self.assertIn('app', arg_table)
        # The --app help text should say what is used when the flag is
        # omitted, in resolution order: config file, then package.json,
        # then the current directory name.
        help_app = arg_table['app'].documentation
        self.assertIn('if omitted', help_app.lower())
        i_config = help_app.index('amplify.jsonc')
        i_pkg = help_app.index('package.json')
        i_dirname = help_app.index('current directory name')
        self.assertLess(i_config, i_pkg)
        self.assertLess(i_pkg, i_dirname)

    def test_config_help_text_documents_default(self):
        flag_help = self._flag_help()
        self.assertIn('config', flag_help)
        # The --config help text should mention the default file name
        # so the user knows what's read when they omit the flag.
        self.assertIn('amplify.jsonc', flag_help['config'])

    def test_output_dir_example_is_what_the_adapters_write(self):
        flag_help = self._flag_help()
        text = ' '.join(flag_help['output-dir'].split())
        self.assertNotIn(
            '.next',
            text,
            "--output-dir help gives '.next' as the example; the Amplify "
            "Gen 3 Next.js adapter writes "
            f"'{AMPLIFY_BUILD_OUTPUT_DIRECTORY}'",
        )
        self.assertIn(f'e.g., {AMPLIFY_BUILD_OUTPUT_DIRECTORY}', text)

    def test_config_help_text_documents_when_it_is_read(self):
        # --config only feeds app-name resolution, so
        # its help text must say it is read only when --app is not
        # passed. What happens when the file is absent is covered by
        # the --app help text's fallback order (see above).
        flag_help = self._flag_help()
        self.assertIn('--app is not passed', flag_help['config'])


# ----------------------------------------------------------------------
# Display path — rendered block covers all service-returned fields
# ----------------------------------------------------------------------


# The five documented flag-name labels rendered by ``_print_app`` in
# the display block. Used by the display-block tests to assert the block
# contains exactly one line per label, regardless of which of the
# corresponding nested fields the service populated.
_DISPLAY_LABELS = (
    'install-command',
    'build-command',
    'output-dir',
    'root-dir',
)

_NOT_SET_RENDERED = '(not set)'


def _full_app_fixture():
    """A fully-populated nested ``GetApp`` response fixture.

    Mirrors the service model: every build-related field, ``RootDirectory``
    included, lives under ``BuildConfig``. ``BuildConfig`` declares
    ``RootDirectory``; the git source has only ``RepositoryUrl`` (and
    ``Owner`` for GitLab), so a root directory nested under
    ``SourceConfig`` is not a shape the service can return.
    """
    return {
        'AppName': 'my-app',
        'AppArn': 'arn:aws:amplifygen3:us-east-1:123:app/my-app',
        'SourceConfig': {
            'GitHubSource': {
                'RepositoryUrl': 'https://github.com/acme/my-app',
            },
        },
        'Web': {
            'BuildConfig': {
                'InstallCommand': 'npm ci',
                'BuildCommand': 'npm run build',
                'OutputDirectory': '.next',
                'RootDirectory': 'apps/web',
            },
        },
        'CreatedAt': '2025-01-01T00:00:00Z',
        'UpdatedAt': '2025-01-02T00:00:00Z',
    }


def _capture_print_app(app_dict):
    """Render ``app_dict`` through ``_print_app`` and return stdout."""
    from awscli.customizations.amplifygen3.app.edit import _print_app

    buf = io.StringIO()
    with patch('sys.stdout', buf):
        _print_app(app_dict)
    return buf.getvalue()


def _line_for_label(rendered, label):
    """Return the rendered line whose label column equals ``label``.

    The display block uses an aligned ``<label>:<padding><value>``
    layout, so a single ``<label>:`` substring search is unambiguous —
    no other line starts with the same labeled prefix.
    """
    needle = f'  {label}:'
    for line in rendered.splitlines():
        if line.startswith(needle):
            return line
    raise AssertionError(f'no line starting with {needle!r} in:\n{rendered}')


class TestDisplayPathFullPopulated(unittest.TestCase):
    """Full case.

    A populated nested ``GetApp`` response causes the rendered
    display block to contain one labeled line per documented
    flag-name label, with the corresponding nested-field value rendered
    verbatim.
    """

    def test_block_starts_with_app_name_header(self):
        rendered = _capture_print_app(_full_app_fixture())
        self.assertTrue(rendered.startswith('App: my-app\n'))

    def test_block_contains_one_line_per_documented_label(self):
        rendered = _capture_print_app(_full_app_fixture())
        for label in _DISPLAY_LABELS:
            with self.subTest(label=label):
                # Exactly one rendered line for each documented label.
                lines = [
                    line
                    for line in rendered.splitlines()
                    if line.startswith(f'  {label}:')
                ]
                self.assertEqual(len(lines), 1)

    def test_install_command_renders_value_verbatim(self):
        rendered = _capture_print_app(_full_app_fixture())
        line = _line_for_label(rendered, 'install-command')
        self.assertIn('npm ci', line)
        self.assertNotIn(_NOT_SET_RENDERED, line)

    def test_build_command_renders_value_verbatim(self):
        rendered = _capture_print_app(_full_app_fixture())
        line = _line_for_label(rendered, 'build-command')
        self.assertIn('npm run build', line)
        self.assertNotIn(_NOT_SET_RENDERED, line)

    def test_output_dir_renders_value_verbatim(self):
        rendered = _capture_print_app(_full_app_fixture())
        line = _line_for_label(rendered, 'output-dir')
        self.assertIn('.next', line)
        self.assertNotIn(_NOT_SET_RENDERED, line)

    def test_root_dir_renders_value_verbatim(self):
        rendered = _capture_print_app(_full_app_fixture())
        line = _line_for_label(rendered, 'root-dir')
        self.assertIn('apps/web', line)
        self.assertNotIn(_NOT_SET_RENDERED, line)

    def test_unknown_extra_keys_are_tolerated(self):
        # ``_print_app`` ignores extra top-level keys returned by
        # the service — the rendered block is unchanged.
        fixture = _full_app_fixture()
        fixture['UnknownTopLevel'] = {'arbitrary': 'data'}
        fixture['Web']['BuildConfig']['UnknownChild'] = 'ignored'
        rendered = _capture_print_app(fixture)
        # Same value coverage as the no-extras case.
        for label, value in (
            ('install-command', 'npm ci'),
            ('build-command', 'npm run build'),
            ('output-dir', '.next'),
            ('root-dir', 'apps/web'),
        ):
            with self.subTest(label=label):
                self.assertIn(value, _line_for_label(rendered, label))


class TestDisplayPathEmptyAndMissingParents(unittest.TestCase):
    """Empty and missing-parent cases.

    The display helper renders ``(not set)`` for every documented label
    when the corresponding parent sub-object is missing or ``None`` in
    the ``GetApp`` response.
    """

    def test_empty_dict_renders_every_label_as_not_set(self):
        rendered = _capture_print_app({})
        for label in _DISPLAY_LABELS:
            with self.subTest(label=label):
                line = _line_for_label(rendered, label)
                self.assertIn(_NOT_SET_RENDERED, line)

    def test_source_config_none_does_not_affect_any_label(self):
        # No displayed label is downstream of SourceConfig: all four,
        # root-dir included, come from BuildConfig.
        fixture = _full_app_fixture()
        fixture['SourceConfig'] = None
        rendered = _capture_print_app(fixture)
        self.assertIn(
            'apps/web',
            _line_for_label(rendered, 'root-dir'),
        )
        self.assertIn(
            'npm ci',
            _line_for_label(rendered, 'install-command'),
        )

    def test_source_config_missing_key_does_not_affect_root_dir(self):
        fixture = _full_app_fixture()
        del fixture['SourceConfig']
        rendered = _capture_print_app(fixture)
        self.assertIn(
            'apps/web',
            _line_for_label(rendered, 'root-dir'),
        )

    def test_build_config_none_renders_all_four_build_lines_not_set(self):
        # BuildConfig=None — every displayed label lives under
        # BuildConfig, so all four render as (not set).
        fixture = _full_app_fixture()
        fixture['Web']['BuildConfig'] = None
        rendered = _capture_print_app(fixture)
        for label in (
            'install-command',
            'build-command',
            'output-dir',
            'root-dir',
        ):
            with self.subTest(label=label):
                self.assertIn(
                    _NOT_SET_RENDERED,
                    _line_for_label(rendered, label),
                )

    def test_build_config_missing_key_renders_all_three_not_set(self):
        fixture = _full_app_fixture()
        del fixture['Web']['BuildConfig']
        rendered = _capture_print_app(fixture)
        for label in ('install-command', 'build-command', 'output-dir'):
            with self.subTest(label=label):
                self.assertIn(
                    _NOT_SET_RENDERED,
                    _line_for_label(rendered, label),
                )

    def test_no_source_git_source_still_shows_root_dir(self):
        # SourceConfig present but GitSource arm absent (the union's
        # NoSource arm is selected). root-dir is unaffected because
        # it is a BuildConfig member -- an app with no git source can
        # still have a root directory.
        fixture = _full_app_fixture()
        fixture['SourceConfig'] = {'NoSource': {}}
        rendered = _capture_print_app(fixture)
        self.assertIn(
            'apps/web',
            _line_for_label(rendered, 'root-dir'),
        )


class TestDisplayPathMissingAndNullLeaves(unittest.TestCase):
    """Present-parent / missing-or-null-leaf cases.

    With the parent sub-object present, a missing or ``null`` leaf
    value also renders as ``(not set)``. An empty-string leaf likewise
    renders as ``(not set)``.
    """

    def test_null_install_command_in_present_build_config(self):
        fixture = _full_app_fixture()
        fixture['Web']['BuildConfig']['InstallCommand'] = None
        rendered = _capture_print_app(fixture)
        self.assertIn(
            _NOT_SET_RENDERED,
            _line_for_label(rendered, 'install-command'),
        )
        # Other build leaves are unaffected.
        self.assertIn(
            'npm run build',
            _line_for_label(rendered, 'build-command'),
        )

    def test_missing_build_command_key_in_present_build_config(self):
        fixture = _full_app_fixture()
        del fixture['Web']['BuildConfig']['BuildCommand']
        rendered = _capture_print_app(fixture)
        self.assertIn(
            _NOT_SET_RENDERED,
            _line_for_label(rendered, 'build-command'),
        )

    def test_empty_string_output_directory_renders_not_set(self):
        # Empty leaf value also renders as (not set) on the display path.
        fixture = _full_app_fixture()
        fixture['Web']['BuildConfig']['OutputDirectory'] = ''
        rendered = _capture_print_app(fixture)
        self.assertIn(
            _NOT_SET_RENDERED,
            _line_for_label(rendered, 'output-dir'),
        )

    def test_null_root_directory_in_present_build_config(self):
        fixture = _full_app_fixture()
        fixture['Web']['BuildConfig']['RootDirectory'] = None
        rendered = _capture_print_app(fixture)
        self.assertIn(
            _NOT_SET_RENDERED,
            _line_for_label(rendered, 'root-dir'),
        )

    def test_missing_root_directory_key_in_present_build_config(self):
        fixture = _full_app_fixture()
        del fixture['Web']['BuildConfig']['RootDirectory']
        rendered = _capture_print_app(fixture)
        self.assertIn(
            _NOT_SET_RENDERED,
            _line_for_label(rendered, 'root-dir'),
        )

    def test_partial_build_config_renders_mix_of_value_and_not_set(self):
        # Partial population — present leaves render verbatim, absent
        # ones render as (not set). Cross-checks that the helper does
        # not blanket-fallback when any sibling is missing.
        fixture = _full_app_fixture()
        fixture['Web']['BuildConfig'] = {'InstallCommand': 'npm ci'}
        rendered = _capture_print_app(fixture)
        self.assertIn(
            'npm ci',
            _line_for_label(rendered, 'install-command'),
        )
        self.assertIn(
            _NOT_SET_RENDERED,
            _line_for_label(rendered, 'build-command'),
        )
        self.assertIn(
            _NOT_SET_RENDERED,
            _line_for_label(rendered, 'output-dir'),
        )


# ----------------------------------------------------------------------
# Display path never invokes update_app
# ----------------------------------------------------------------------


class TestDisplayPathNeverInvokesUpdate(_EditFsTestCase):
    """For any mocked ``GetApp`` response (success or
    error) on a no-flag invocation, ``AmplifyApiClient.update_app`` is
    never called.
    """

    def _run_no_flag_invocation(
        self, get_app_return=None, get_app_side_effect=None
    ):
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials'
            ),
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            api = mock_client_cls.return_value
            if get_app_side_effect is not None:
                api.get_app.side_effect = get_app_side_effect
            else:
                api.get_app.return_value = get_app_return
            rc = cmd._run_main(_make_parsed_args(), _make_parsed_globals())
        return rc, api

    def test_404_response_does_not_invoke_update_app(self):
        # get_app returns None → _run_main raises
        # AmplifyResourceNotFoundError → RC 249.
        # The update path is unreachable on a no-flag invocation.
        rc, api = self._run_no_flag_invocation(get_app_return=None)
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        api.get_app.assert_called_once_with('my-app')
        api.update_app.assert_not_called()

    def test_generic_error_does_not_invoke_update_app(self):
        rc, api = self._run_no_flag_invocation(
            get_app_side_effect=AmplifyError('service went sideways'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        api.get_app.assert_called_once_with('my-app')
        api.update_app.assert_not_called()


# ----------------------------------------------------------------------
# Display path — error mapping (404 and generic AmplifyError)
# ----------------------------------------------------------------------


class TestDisplayPathErrors(_EditFsTestCase):
    """``GetApp`` error handling on the display path.

    * ``GetApp`` returns ``None`` (404) → ``AmplifyError`` whose
      message names the app; RC 1.
    * ``GetApp`` raises ``AmplifyError`` on a generic failure → the
      message surfaces verbatim on stderr; RC 1.
    """

    def _run_display_path(self, get_app_return=None, get_app_side_effect=None):
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials'
            ),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            api = mock_client_cls.return_value
            if get_app_side_effect is not None:
                api.get_app.side_effect = get_app_side_effect
            else:
                api.get_app.return_value = get_app_return
            rc = cmd._run_main(_make_parsed_args(), _make_parsed_globals())
        return rc, api, stdout.getvalue(), stderr.getvalue()

    def test_404_returns_rc_1_with_documented_message(self):
        # The message must name the app and say it does
        # not exist.
        rc, api, stdout, stderr = self._run_display_path(
            get_app_return=None,
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn("App 'my-app'", stderr)
        self.assertIn('does not exist', stderr)
        # The display block is never written on the error path.
        self.assertEqual(stdout, '')
        api.update_app.assert_not_called()

    def test_404_error_goes_to_stderr_not_stdout(self):
        rc, _api, stdout, stderr = self._run_display_path(
            get_app_return=None,
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertNotIn('App: my-app', stdout)
        self.assertIn("App 'my-app'", stderr)

    def test_generic_amplify_error_surfaces_message_verbatim(self):
        # The service's error message surfaces
        # verbatim with no rewrapping.
        rc, api, stdout, stderr = self._run_display_path(
            get_app_side_effect=AmplifyError(
                'Internal server failure: gateway timeout',
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn(
            'Internal server failure: gateway timeout',
            stderr,
        )
        self.assertEqual(stdout, '')
        api.update_app.assert_not_called()

    def test_generic_amplify_error_goes_to_stderr_not_stdout(self):
        rc, _api, stdout, stderr = self._run_display_path(
            get_app_side_effect=AmplifyError('boom'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')
        self.assertIn('boom', stderr)


# ----------------------------------------------------------------------
# Update path tests
# ----------------------------------------------------------------------
#
# Nested body shape, confirmation output, amplify.jsonc deploy block
# not leaking onto the wire, app_name forwarded verbatim, and atomicity
# (single update_app call per invocation).
#
# The wire-body assertions go through the real
# ``AmplifyApiClient.update_app`` body-building code with the
# botocore client patched, so the kwargs threaded into the botocore
# client are what is actually being asserted. The confirmation,
# deploy-block, app_name and atomicity tests drive the update path through the simpler ``patch the
# AmplifyApiClient class`` pattern used by the earlier tests.

from botocore.exceptions import ClientError

from awscli.customizations.amplifygen3.api import (
    AmplifyApiClient,
    git_connect_url,
)


def _captured_wire_body(mock_update_app):
    """Return the body (kwargs minus AppName) captured by a
    patched botocore client ``update_app``.

    ``AmplifyApiClient.update_app`` invokes
    ``self._client.update_app(**kwargs)`` where kwargs includes
    AppName plus the nested body fields. We return just the
    body-relevant fields (everything except AppName).
    """
    kwargs = mock_update_app.call_args.kwargs
    return {k: v for k, v in kwargs.items() if k != 'AppName'}


class TestUpdatePathWireBody(_EditFsTestCase):
    """Nested wire-body shape through ``EditCommand``.

    The real ``AmplifyApiClient.update_app`` builds the body. Only
    ``AmplifyApiClient._send`` is patched, so the assertions here are on
    the actual JSON dispatched to the wire — no body building is
    short-circuited by the test setup. Empty sub-objects
    (``BuildConfig: {}`` / ``SourceConfig: {}``) are never sent;
    ``None`` kwargs drop their slot; ``""`` survives verbatim in its
    nested slot (an empty string clears the setting).
    """

    def _drive(self, parsed_args):
        """Run ``EditCommand._run_main`` end-to-end with the botocore
        client's ``update_app`` mocked.

        Returns ``(rc, mock_update_app)`` so callers can assert on
        both the return code and the kwargs captured at the botocore
        client boundary. ``validate_aws_credentials`` is patched out so
        the test does not depend on the developer's local AWS config.
        """
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials',
            ),
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            # Patch the botocore client's update_app on the
            # AmplifyApiClient instance after it's created. We do this
            # by patching AmplifyApiClient to capture its instance.
            original_init = AmplifyApiClient.__init__

            mock_update_app = MagicMock(return_value={})

            def _patched_init(self_inner, *args, **kwargs):
                original_init(self_inner, *args, **kwargs)
                self_inner._client.update_app = mock_update_app

            with patch.object(
                AmplifyApiClient,
                '__init__',
                _patched_init,
            ):
                rc = cmd._run_main(parsed_args, _make_parsed_globals())
        return rc, mock_update_app

    # ----- single-flag cases ---------------------------------------

    def test_only_install_command_body_has_install_command_only(self):
        rc, mock_send = self._drive(
            _make_parsed_args(install_command='npm ci'),
        )
        self.assertEqual(rc, 0)
        body = _captured_wire_body(mock_send)
        # Single key inside BuildConfig, no other BuildConfig
        # children, no SourceConfig key.
        self.assertEqual(
            body,
            {
                'Web': {
                    'BuildConfig': {'InstallCommand': 'npm ci'},
                }
            },
        )

    def test_only_build_command_body_has_build_command_only(self):
        rc, mock_send = self._drive(
            _make_parsed_args(build_command='npm run build'),
        )
        self.assertEqual(rc, 0)
        body = _captured_wire_body(mock_send)
        self.assertEqual(
            body,
            {
                'Web': {
                    'BuildConfig': {'BuildCommand': 'npm run build'},
                }
            },
        )

    def test_only_output_dir_body_has_output_directory_only(self):
        rc, mock_send = self._drive(
            _make_parsed_args(output_dir='dist'),
        )
        self.assertEqual(rc, 0)
        body = _captured_wire_body(mock_send)
        self.assertEqual(
            body,
            {
                'Web': {
                    'BuildConfig': {'OutputDirectory': 'dist'},
                }
            },
        )

    def test_only_root_dir_body_has_build_config_only(self):
        # --root-dir alone → BuildConfig.RootDirectory only, no
        # SourceConfig key. RootDirectory is a BuildConfig member in the
        # service model, not a GitSource one.
        rc, mock_send = self._drive(
            _make_parsed_args(root_dir='apps/web'),
        )
        self.assertEqual(rc, 0)
        body = _captured_wire_body(mock_send)
        self.assertEqual(
            body,
            {
                'Web': {
                    'BuildConfig': {'RootDirectory': 'apps/web'},
                }
            },
        )
        self.assertNotIn('SourceConfig', body)

    # ----- exclusion guarantees ------------------------------------

    def test_only_build_flags_no_source_config_key(self):
        rc, mock_send = self._drive(
            _make_parsed_args(install_command='npm ci'),
        )
        self.assertEqual(rc, 0)
        body = _captured_wire_body(mock_send)
        # Critical: no empty SourceConfig: {} sent.
        self.assertNotIn('SourceConfig', body)

    def test_only_root_dir_no_source_config_key(self):
        rc, mock_send = self._drive(
            _make_parsed_args(root_dir='apps/web'),
        )
        self.assertEqual(rc, 0)
        body = _captured_wire_body(mock_send)
        # Critical: no empty SourceConfig: {} sent. --root-dir is a
        # BuildConfig-only edit.
        self.assertNotIn('SourceConfig', body)

    def test_no_empty_source_config_sub_object_when_only_root_dir(self):
        rc, mock_send = self._drive(
            _make_parsed_args(root_dir='apps/web'),
        )
        self.assertEqual(rc, 0)
        body = _captured_wire_body(mock_send)
        # Spot-check the SourceConfig key never appears at any nesting
        # depth of the body when only --root-dir is supplied.
        flat = json_dumps_keys(body)
        self.assertNotIn('SourceConfig', flat)

    def test_no_empty_source_config_sub_object_when_only_build_flags(self):
        rc, mock_send = self._drive(
            _make_parsed_args(
                install_command='npm ci',
                build_command='npm run build',
                output_dir='dist',
            ),
        )
        self.assertEqual(rc, 0)
        body = _captured_wire_body(mock_send)
        flat = json_dumps_keys(body)
        self.assertNotIn('SourceConfig', flat)

    # ----- all four flags ------------------------------------------

    def test_all_four_build_and_source_flags_body_has_both(self):
        rc, mock_send = self._drive(
            _make_parsed_args(
                install_command='npm ci',
                build_command='npm run build',
                output_dir='dist',
                root_dir='apps/web',
            )
        )
        self.assertEqual(rc, 0)
        body = _captured_wire_body(mock_send)
        self.assertEqual(
            body,
            {
                'Web': {
                    'BuildConfig': {
                        'InstallCommand': 'npm ci',
                        'BuildCommand': 'npm run build',
                        'OutputDirectory': 'dist',
                        'RootDirectory': 'apps/web',
                    },
                },
            },
        )

    def test_all_four_flags_body_has_four_build_children(self):
        # Cross-check against the previous test: BuildConfig has
        # exactly the four documented children, in any order.
        rc, mock_send = self._drive(
            _make_parsed_args(
                install_command='npm ci',
                build_command='npm run build',
                output_dir='dist',
                root_dir='apps/web',
            )
        )
        self.assertEqual(rc, 0)
        body = _captured_wire_body(mock_send)
        self.assertEqual(
            set(body['Web']['BuildConfig'].keys()),
            {
                'InstallCommand',
                'BuildCommand',
                'OutputDirectory',
                'RootDirectory',
            },
        )

    # ----- An empty string clears the field ----------------

    def test_empty_install_command_sends_nothing(self):
        rc, mock_send = self._drive(
            _make_parsed_args(install_command=''),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        mock_send.assert_not_called()

    def test_empty_build_command_sends_nothing(self):
        rc, mock_send = self._drive(
            _make_parsed_args(build_command=''),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        mock_send.assert_not_called()

    def test_empty_output_dir_sends_nothing(self):
        rc, mock_send = self._drive(
            _make_parsed_args(output_dir=''),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        mock_send.assert_not_called()

    def test_empty_root_dir_survives_verbatim_in_build_config(self):
        rc, mock_send = self._drive(
            _make_parsed_args(root_dir=''),
        )
        self.assertEqual(rc, 0)
        body = _captured_wire_body(mock_send)
        self.assertEqual(
            body,
            {
                'Web': {
                    'BuildConfig': {'RootDirectory': ''},
                }
            },
        )

    def test_all_four_flags_empty_sends_nothing(self):
        # Only RootDirectory can be cleared, so an edit that empties the
        # required settings too is refused whole, with nothing sent.
        rc, mock_send = self._drive(
            _make_parsed_args(
                install_command='',
                build_command='',
                output_dir='',
                root_dir='',
            )
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        mock_send.assert_not_called()

    def test_mixed_empty_and_non_empty_values_propagate_correctly(self):
        # Empty strings and non-empty strings interleave correctly in
        # the same body — independent verification that the body
        # builder has no per-flag short-circuit that depends on a
        # particular sibling's value.
        rc, mock_send = self._drive(
            _make_parsed_args(
                install_command='npm ci',
                root_dir='',
                output_dir='dist',
            )
        )
        self.assertEqual(rc, 0)
        body = _captured_wire_body(mock_send)
        self.assertEqual(
            body,
            {
                'Web': {
                    'BuildConfig': {
                        'InstallCommand': 'npm ci',
                        'OutputDirectory': 'dist',
                        'RootDirectory': '',
                    },
                },
            },
        )


def json_dumps_keys(body):
    """Return a string containing every key name in a nested dict.

    Used as a coarse search target for "this key never appears
    anywhere in the body, at any nesting depth", which is stricter
    than ``assertNotIn(key, body)`` against a top-level dict.
    """
    import json

    return json.dumps(body)


# ----------------------------------------------------------------------
# Confirmation output names every supplied field
# ----------------------------------------------------------------------


class TestUpdatePathConfirmationOutput(_EditFsTestCase):
    """For any non-empty subset of supplied flags that
    produces a successful ``update_app`` call, the stdout
    confirmation output contains a token identifying every supplied
    flag; flags supplied with ``""`` render with the documented
    cleared annotation.
    """

    _CLEARED_ANNOTATION = '(cleared — falls back to framework default)'

    def _run_update_path(self, parsed_args):
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials'
            ),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            api = mock_client_cls.return_value
            api.update_app.return_value = {}
            rc = cmd._run_main(parsed_args, _make_parsed_globals())
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_single_flag_confirmation_names_the_flag(self):
        rc, stdout, _ = self._run_update_path(
            _make_parsed_args(install_command='pnpm install'),
        )
        self.assertEqual(rc, 0)
        # The bullet line for the supplied flag identifies the flag
        # name and renders the value verbatim.
        self.assertIn('install-command', stdout)
        self.assertIn('pnpm install', stdout)
        # Other flag tokens do not appear in the bullet list — only
        # supplied flags are confirmed.
        for not_supplied in (
            'build-command',
            'output-dir',
            'root-dir',
        ):
            with self.subTest(flag=not_supplied):
                self.assertNotIn(f'- {not_supplied}', stdout)

    def test_root_dir_confirmation_names_the_flag(self):
        rc, stdout, _ = self._run_update_path(
            _make_parsed_args(root_dir='apps/web'),
        )
        self.assertEqual(rc, 0)
        self.assertIn('root-dir', stdout)
        self.assertIn('apps/web', stdout)

    def test_all_four_build_flags_confirmation_names_each(self):
        rc, stdout, _ = self._run_update_path(
            _make_parsed_args(
                install_command='npm ci',
                build_command='npm run build',
                output_dir='dist',
                root_dir='apps/web',
            )
        )
        self.assertEqual(rc, 0)
        # Every supplied flag is identified by name.
        for flag, value in (
            ('install-command', 'npm ci'),
            ('build-command', 'npm run build'),
            ('output-dir', 'dist'),
            ('root-dir', 'apps/web'),
        ):
            with self.subTest(flag=flag):
                self.assertIn(flag, stdout)
                self.assertIn(value, stdout)

    def test_empty_string_renders_cleared_annotation(self):
        rc, stdout, _ = self._run_update_path(
            _make_parsed_args(root_dir=''),
        )
        self.assertEqual(rc, 0)
        self.assertIn('root-dir', stdout)
        # The cleared annotation is the documented rendering for
        # a flag cleared with an empty string.
        self.assertIn(self._CLEARED_ANNOTATION, stdout)

    def test_only_root_dir_renders_cleared_annotation(self):
        # --root-dir "" is the one build setting that clears; the
        # required ones are refused before any confirmation prints.
        rc, stdout, _ = self._run_update_path(
            _make_parsed_args(root_dir=''),
        )
        self.assertEqual(rc, 0)
        self.assertIn('root-dir', stdout)
        self.assertIn(self._CLEARED_ANNOTATION, stdout)
        for kwarg in ('install_command', 'build_command', 'output_dir'):
            with self.subTest(kwarg=kwarg):
                rc, stdout, _ = self._run_update_path(
                    _make_parsed_args(**{kwarg: ''}),
                )
                self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                self.assertNotIn(self._CLEARED_ANNOTATION, stdout)

    def test_mixed_empty_and_non_empty_render_per_value(self):
        # Bullet rendering is per-flag — empty values get the
        # annotation, non-empty values render verbatim, both in the
        # same confirmation block.
        rc, stdout, _ = self._run_update_path(
            _make_parsed_args(
                install_command='npm ci',
                root_dir='',
                output_dir='dist',
            )
        )
        self.assertEqual(rc, 0)
        # Verbatim values remain present.
        self.assertIn('npm ci', stdout)
        self.assertIn('dist', stdout)
        # The cleared annotation is rendered exactly once (only
        # root-dir was empty).
        self.assertEqual(stdout.count(self._CLEARED_ANNOTATION), 1)
        # The bullet for the cleared flag is present.
        self.assertIn('root-dir', stdout)

    def test_confirmation_goes_to_stdout_not_stderr(self):
        rc, stdout, stderr = self._run_update_path(
            _make_parsed_args(install_command='npm ci'),
        )
        self.assertEqual(rc, 0)
        # Confirmation lives on stdout. stderr stays empty on success.
        self.assertIn('install-command', stdout)
        self.assertEqual(stderr, '')


# ----------------------------------------------------------------------
# Wire body independent of amplify.jsonc deploy block
# ----------------------------------------------------------------------


class TestUpdatePathAmplifyJsoncIndependence(_EditFsTestCase):
    """The body of the ``update_app`` call is
    determined exclusively by the supplied CLI flag values. No value
    from a populated ``deploy`` (or other non-``name``) section of
    ``amplify.jsonc`` appears in the wire body unless it was also
    independently supplied as a CLI flag.
    """

    _DEPLOY_SECTION = {
        'installCommand': 'CONFIG_INSTALL_FROM_DEPLOY',
        'buildCommand': 'CONFIG_BUILD_FROM_DEPLOY',
        'outputDir': 'CONFIG_OUTPUT_FROM_DEPLOY',
        'rootDir': 'CONFIG_ROOTDIR_FROM_DEPLOY',
    }

    def _write_populated_config(self):
        # JSON literal in the cwd with both a `name` and a populated
        # `deploy` section. The `name` is the only field
        # ``EditCommand`` is supposed to read from this file.
        self._write_config(
            '{\n'
            '  "name": "my-app",\n'
            '  "deploy": {\n'
            '    "installCommand": "CONFIG_INSTALL_FROM_DEPLOY",\n'
            '    "buildCommand":   "CONFIG_BUILD_FROM_DEPLOY",\n'
            '    "outputDir":      "CONFIG_OUTPUT_FROM_DEPLOY",\n'
            '    "rootDir":        "CONFIG_ROOTDIR_FROM_DEPLOY"\n'
            '  },\n'
            '  "env": {"prod": {"installCommand": "FROM_ENV"}}\n'
            '}\n'
        )

    def _drive_real_api_client(self, parsed_args):
        self._write_populated_config()
        cmd = EditCommand(_make_session())

        mock_update_app = MagicMock(return_value={})
        original_init = AmplifyApiClient.__init__

        def _patched_init(self_inner, *args, **kwargs):
            original_init(self_inner, *args, **kwargs)
            self_inner._client.update_app = mock_update_app

        with (
            patch.object(
                AmplifyApiClient,
                '__init__',
                _patched_init,
            ),
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials',
            ),
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            rc = cmd._run_main(parsed_args, _make_parsed_globals())
        return rc, mock_update_app

    def test_one_flag_supplied_wire_body_has_only_that_flag(self):
        # Only --install-command was supplied. Even though the local
        # amplify.jsonc has buildCommand/outputDir/rootDir under
        # `deploy`, none of those values appear in the wire body.
        rc, mock_send = self._drive_real_api_client(
            _make_parsed_args(install_command='CLI_INSTALL'),
        )
        self.assertEqual(rc, 0)
        body = _captured_wire_body(mock_send)
        self.assertEqual(
            body,
            {
                'Web': {
                    'BuildConfig': {'InstallCommand': 'CLI_INSTALL'},
                }
            },
        )

    def test_no_deploy_value_leaks_into_body(self):
        # A direct cross-check: the `deploy` section's literal
        # values are never present anywhere in the wire body.
        rc, mock_send = self._drive_real_api_client(
            _make_parsed_args(install_command='CLI_INSTALL'),
        )
        self.assertEqual(rc, 0)
        flat = json_dumps_keys(_captured_wire_body(mock_send))
        for marker in self._DEPLOY_SECTION.values():
            with self.subTest(marker=marker):
                self.assertNotIn(marker, flat)

    def test_populated_deploy_does_not_change_kwarg_set(self):
        # Cross-check at the API-wrapper boundary: the kwargs threaded
        # into update_app are exactly the supplied flag set, no
        # more, no less, regardless of the local file's deploy block.
        self._write_populated_config()
        cmd = EditCommand(_make_session())
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials'
            ),
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            api = mock_client_cls.return_value
            api.update_app.return_value = {}
            rc = cmd._run_main(
                _make_parsed_args(build_command='CLI_BUILD'),
                _make_parsed_globals(),
            )
        self.assertEqual(rc, 0)
        api.update_app.assert_called_once()
        kwargs = api.update_app.call_args.kwargs
        # Only the one supplied kwarg is present.
        self.assertEqual(kwargs, {'build_command': 'CLI_BUILD'})


# ----------------------------------------------------------------------
# app_name forwarded verbatim from amplify.jsonc
# ----------------------------------------------------------------------


class TestUpdatePathAppNameForwarding(_EditFsTestCase):
    """The ``app_name`` argument forwarded to
    ``update_app`` exactly equals the ``name`` field read from
    ``amplify.jsonc``. No transformation, no normalization, no fallback.
    """

    def _drive_capture_call(self, name_in_config, parsed_args):
        # Write a config with the given ``name``, run the update
        # path, and return the positional/kwarg breakdown the API
        # wrapper observed.
        self._write_config(f'{{"name": "{name_in_config}"}}')
        cmd = EditCommand(_make_session())
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials'
            ),
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            api = mock_client_cls.return_value
            api.update_app.return_value = {}
            rc = cmd._run_main(parsed_args, _make_parsed_globals())
        return rc, api

    def test_simple_name_forwarded_verbatim(self):
        rc, api = self._drive_capture_call(
            'my-app',
            _make_parsed_args(install_command='npm ci'),
        )
        self.assertEqual(rc, 0)
        api.update_app.assert_called_once()
        # The first positional argument of update_app is the
        # app name — equal to the file's `name` field, unchanged.
        self.assertEqual(
            api.update_app.call_args.args[0],
            'my-app',
        )

    def test_dotted_name_forwarded_verbatim(self):
        rc, api = self._drive_capture_call(
            'team.app.web',
            _make_parsed_args(install_command='npm ci'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            api.update_app.call_args.args[0],
            'team.app.web',
        )

    def test_underscore_name_forwarded_verbatim(self):
        rc, api = self._drive_capture_call(
            'my_app_name',
            _make_parsed_args(root_dir='apps/web'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            api.update_app.call_args.args[0],
            'my_app_name',
        )

    def test_uppercase_name_forwarded_verbatim(self):
        # No case folding — the wire call uses the file's exact
        # casing.
        rc, api = self._drive_capture_call(
            'MyApp',
            _make_parsed_args(build_command='npm run build'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            api.update_app.call_args.args[0],
            'MyApp',
        )

    def test_name_with_jsonc_comments_forwarded_verbatim(self):
        # JSONC comments around the `name` field are stripped
        # transparently by ``AmplifyConfigWriter.read``; the resolved
        # name is forwarded verbatim through to update_app.
        self._write_config(
            '// header\n'
            '{\n'
            '  "name": "scoped-name", // trailing comment\n'
            '  "deploy": {/* inline */}\n'
            '}\n'
        )
        cmd = EditCommand(_make_session())
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials'
            ),
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            api = mock_client_cls.return_value
            api.update_app.return_value = {}
            rc = cmd._run_main(
                _make_parsed_args(install_command='npm ci'),
                _make_parsed_globals(),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(
            api.update_app.call_args.args[0],
            'scoped-name',
        )

    def test_name_in_url_path_when_real_api_client_runs(self):
        # End-to-end through the real API wrapper: the app name
        # is passed as the AppName kwarg to the botocore client's
        # update_app, derived from the file's `name` field.
        self._write_config('{"name": "monorepo-app"}')
        cmd = EditCommand(_make_session())

        mock_update_app = MagicMock(return_value={})
        original_init = AmplifyApiClient.__init__

        def _patched_init(self_inner, *args, **kwargs):
            original_init(self_inner, *args, **kwargs)
            self_inner._client.update_app = mock_update_app

        with (
            patch.object(
                AmplifyApiClient,
                '__init__',
                _patched_init,
            ),
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials',
            ),
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            rc = cmd._run_main(
                _make_parsed_args(install_command='npm ci'),
                _make_parsed_globals(),
            )
        self.assertEqual(rc, 0)
        # The botocore client received the app name as a kwarg.
        kwargs = mock_update_app.call_args.kwargs
        self.assertEqual(kwargs['AppName'], 'monorepo-app')


# ----------------------------------------------------------------------
# Atomicity — single update_app call per invocation
# ----------------------------------------------------------------------


class TestUpdatePathAtomicity(_EditFsTestCase):
    """A single invocation supplying multiple build/source flags
    results in exactly one ``update_app`` call.
    The wire boundary is single-shot atomic — no per-flag fan-out.
    """

    def _drive(self, parsed_args):
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials'
            ),
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            api = mock_client_cls.return_value
            api.update_app.return_value = {}
            rc = cmd._run_main(parsed_args, _make_parsed_globals())
        return rc, api

    def test_single_flag_one_update_app_call(self):
        rc, api = self._drive(
            _make_parsed_args(install_command='npm ci'),
        )
        self.assertEqual(rc, 0)
        # Exactly one wire call.
        self.assertEqual(api.update_app.call_count, 1)

    def test_two_flags_one_update_app_call(self):
        rc, api = self._drive(
            _make_parsed_args(
                install_command='npm ci',
                build_command='npm run build',
            )
        )
        self.assertEqual(rc, 0)
        self.assertEqual(api.update_app.call_count, 1)

    def test_three_build_flags_one_update_app_call(self):
        rc, api = self._drive(
            _make_parsed_args(
                install_command='npm ci',
                build_command='npm run build',
                output_dir='dist',
            )
        )
        self.assertEqual(rc, 0)
        self.assertEqual(api.update_app.call_count, 1)

    def test_all_four_build_and_source_flags_one_update_app_call(self):
        rc, api = self._drive(
            _make_parsed_args(
                install_command='npm ci',
                build_command='npm run build',
                output_dir='dist',
                root_dir='apps/web',
            )
        )
        self.assertEqual(rc, 0)
        # Critical: a single PATCH carries every supplied value,
        # rather than one PATCH per flag.
        self.assertEqual(api.update_app.call_count, 1)

    def test_atomicity_preserved_at_wire_layer(self):
        # Independent verification at the botocore client boundary:
        # only one update_app call is invoked per command
        # invocation, regardless of how many flags the user supplied.
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())

        mock_update_app = MagicMock(return_value={})
        original_init = AmplifyApiClient.__init__

        def _patched_init(self_inner, *args, **kwargs):
            original_init(self_inner, *args, **kwargs)
            self_inner._client.update_app = mock_update_app

        with (
            patch.object(
                AmplifyApiClient,
                '__init__',
                _patched_init,
            ),
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials',
            ),
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            rc = cmd._run_main(
                _make_parsed_args(
                    install_command='npm ci',
                    build_command='npm run build',
                    output_dir='dist',
                    root_dir='apps/web',
                ),
                _make_parsed_globals(),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(mock_update_app.call_count, 1)

    def test_atomicity_kwargs_carry_all_supplied_flags_together(self):
        # The single update_app call carries every supplied
        # build/source kwarg together — no flag is dropped during the
        # collapse from per-flag CLI surface to single API call.
        rc, api = self._drive(
            _make_parsed_args(
                install_command='npm ci',
                build_command='npm run build',
                output_dir='dist',
                root_dir='apps/web',
            )
        )
        self.assertEqual(rc, 0)
        kwargs = api.update_app.call_args.kwargs
        self.assertEqual(
            kwargs,
            {
                'install_command': 'npm ci',
                'build_command': 'npm run build',
                'output_dir': 'dist',
                'root_dir': 'apps/web',
            },
        )


# ----------------------------------------------------------------------
# Error mapping and no local config writes
# ----------------------------------------------------------------------
#
# For any combination of supplied flags and any mocked
# service response (success, BadRequestException,
# ResourceNotFoundException, AccessDeniedException,
# TooManyRequestsException, InternalFailureException), EditCommand
# performs no calls to AmplifyConfigWriter.{write, update_name,
# update_build, update_env} and the on-disk amplify.jsonc byte content
# is unchanged across the call.
#
# Error message-shape contract:
#   * BadRequestException        -> service message verbatim
#   * ResourceNotFoundException  -> service message verbatim
#   * AccessDeniedException      -> service message + operation prefix
#   * TooManyRequestsException   -> service message + back-off hint
#   * InternalFailureException   -> service message + transient-retry note
#
# Error rendering goes to sys.stderr (not stdout); confirmation and
# display rendering go to sys.stdout.

from botocore.exceptions import ClientError as BotocoreClientError

from awscli.customizations.amplifygen3.config import AmplifyConfigWriter


def _service_error(code, message, status=400):
    """Build a botocore ``ClientError`` for the botocore client to raise.

    Keeps the construction inline so each error-type case in the
    table-driven tests below reads as a single line.
    """
    return BotocoreClientError(
        {
            'Error': {'Code': code, 'Message': message},
            'ResponseMetadata': {'HTTPStatusCode': status},
        },
        'UpdateApp',
    )


# Original byte content of the on-disk ``amplify.jsonc`` for every
# no-write test case. The ``deploy`` block is intentionally populated
# so any accidental write-through (e.g. an over-eager ``update_build``
# pre-flight) would change the bytes, which these tests
# forbid. Using bytes (not text) for the comparison so trailing-newline
# and line-ending changes are caught.
_CONFIG_BYTES = (
    b'{\n'
    b'  "name": "my-app",\n'
    b'  "deploy": {\n'
    b'    "installCommand": "FROM_DEPLOY"\n'
    b'  }\n'
    b'}\n'
)


# Representative flag combinations. The cartesian product with the six
# service responses below covers the "for each combination of
# supplied flags and each mocked service response" contract
# without exploding into a hundreds-of-cases matrix. Each entry is
# (label, parsed-args kwargs).
_FLAG_COMBOS = [
    ('only_install_command', {'install_command': 'npm ci'}),
    ('only_root_dir', {'root_dir': 'apps/web'}),
    (
        'two_build_flags',
        {
            'install_command': 'npm ci',
            'build_command': 'npm run build',
        },
    ),
    (
        'all_four_flags',
        {
            'install_command': 'npm ci',
            'build_command': 'npm run build',
            'output_dir': 'dist',
            'root_dir': 'apps/web',
        },
    ),
    ('empty_string_install', {'install_command': ''}),
]


# Mocked service responses on the update path. ``side_effect`` is
# the value passed to ``AmplifyApiClient._send`` -- ``None`` lets _send's
# patched ``return_value`` (``{}``) flow through unmolested for the
# success case.
_SERVICE_RESPONSES = [
    ('success', None),
    (
        'bad_request',
        _service_error('BadRequestException', 'Invalid build command'),
    ),
    (
        'not_found',
        _service_error(
            'ResourceNotFoundException',
            'app missing',
            status=404,
        ),
    ),
    (
        'access_denied',
        _service_error(
            'AccessDeniedException',
            'caller does not have permission',
            status=403,
        ),
    ),
    (
        'throttled',
        _service_error(
            'TooManyRequestsException',
            'rate exceeded',
            status=429,
        ),
    ),
    (
        'internal_failure',
        _service_error(
            'InternalFailureException',
            'unexpected backend failure',
            status=500,
        ),
    ),
]


class _EditFsConfigBytesTestCase(_EditFsTestCase):
    """Variant of the FS test case that pre-populates a known
    ``amplify.jsonc`` byte content.

    Subclasses can read ``self._config_path`` byte-for-byte after each
    ``EditCommand`` invocation to verify the no-write
    guarantee.
    """

    def setUp(self):
        super().setUp()
        with open(self._config_path, 'wb') as f:
            f.write(_CONFIG_BYTES)

    def _read_config_bytes(self):
        with open(self._config_path, 'rb') as f:
            return f.read()


class TestNoConfigWritesProperty3(_EditFsConfigBytesTestCase):
    """For any combination of supplied flags and any
    mocked service response, ``EditCommand`` performs no calls
    to ``AmplifyConfigWriter.{write, update_name, update_build,
    update_env}`` and the on-disk ``amplify.jsonc`` byte content is
    unchanged across the call.


    The cartesian product is exercised through the real
    ``AmplifyApiClient.update_app`` -- only ``_send`` is patched, so
    the actual error-mapping branch in the API wrapper runs and the
    raised ``AmplifyError`` propagates exactly as it would in production.
    The on-disk byte comparison is a defense-in-depth check on top of
    the four ``assert_not_called`` assertions: even if a future writer
    method were added to ``AmplifyConfigWriter``, a stray rewrite of the
    file would still be caught.
    """

    def _drive(self, parsed_args, send_side_effect):
        """Run the update path with the four ``AmplifyConfigWriter``
        mutators patched out and the botocore client's
        ``update_app`` rigged to either succeed or raise the
        supplied service error. ``read()`` is left unpatched so the
        app-name resolution exercises the real JSONC parser.
        """
        cmd = EditCommand(_make_session())
        stdout = io.StringIO()
        stderr = io.StringIO()

        mock_update_app = MagicMock(
            return_value={},
            side_effect=send_side_effect,
        )
        original_init = AmplifyApiClient.__init__

        def _patched_init(self_inner, *args, **kwargs):
            original_init(self_inner, *args, **kwargs)
            self_inner._client.update_app = mock_update_app

        with (
            patch.object(AmplifyConfigWriter, 'write') as m_write,
            patch.object(
                AmplifyConfigWriter,
                'update_name',
            ) as m_update_name,
            patch.object(
                AmplifyConfigWriter,
                'update_build',
            ) as m_update_build,
            patch.object(
                AmplifyConfigWriter,
                'update_env',
            ) as m_update_env,
            patch.object(
                AmplifyApiClient,
                '__init__',
                _patched_init,
            ),
            patch(
                'awscli.customizations.amplifygen3.app.edit.'
                'validate_aws_credentials',
            ),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            rc = cmd._run_main(parsed_args, _make_parsed_globals())
        return (
            rc,
            (m_write, m_update_name, m_update_build, m_update_env),
            stdout.getvalue(),
            stderr.getvalue(),
        )

    def test_no_config_writer_method_called_across_combos_and_responses(
        self,
    ):
        # Cartesian product: every flag combination paired with every
        # mocked service response. The four mutator methods on
        # AmplifyConfigWriter must never fire, regardless of whether the
        # service returned success or any of the five Smithy errors.
        for flag_label, flag_kwargs in _FLAG_COMBOS:
            for resp_label, side_effect in _SERVICE_RESPONSES:
                with self.subTest(
                    flags=flag_label,
                    response=resp_label,
                ):
                    parsed_args = _make_parsed_args(**flag_kwargs)
                    _, mocks, _, _ = self._drive(
                        parsed_args,
                        side_effect,
                    )
                    m_write, m_update_name, m_update_build, m_update_env = (
                        mocks
                    )
                    m_write.assert_not_called()
                    m_update_name.assert_not_called()
                    m_update_build.assert_not_called()
                    m_update_env.assert_not_called()

    def test_on_disk_bytes_unchanged_across_combos_and_responses(self):
        # Independent verification of the same property at the file
        # system layer. If any write-through somehow bypassed the
        # patched mutators (e.g. via a direct open()), the byte
        # comparison would catch it.
        for flag_label, flag_kwargs in _FLAG_COMBOS:
            for resp_label, side_effect in _SERVICE_RESPONSES:
                with self.subTest(
                    flags=flag_label,
                    response=resp_label,
                ):
                    parsed_args = _make_parsed_args(**flag_kwargs)
                    self._drive(parsed_args, side_effect)
                    self.assertEqual(
                        self._read_config_bytes(),
                        _CONFIG_BYTES,
                    )

    def test_display_path_404_does_not_write_or_mutate_bytes(self):
        # Display path on a 404 takes the AmplifyError surface; the
        # no-write guarantee still holds.
        cmd = EditCommand(_make_session())
        with (
            patch.object(AmplifyConfigWriter, 'write') as m_write,
            patch.object(
                AmplifyConfigWriter,
                'update_name',
            ) as m_update_name,
            patch.object(
                AmplifyConfigWriter,
                'update_build',
            ) as m_update_build,
            patch.object(
                AmplifyConfigWriter,
                'update_env',
            ) as m_update_env,
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient',
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.'
                'validate_aws_credentials',
            ),
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            mock_client_cls.return_value.get_app.return_value = None
            cmd._run_main(_make_parsed_args(), _make_parsed_globals())
        m_write.assert_not_called()
        m_update_name.assert_not_called()
        m_update_build.assert_not_called()
        m_update_env.assert_not_called()
        self.assertEqual(self._read_config_bytes(), _CONFIG_BYTES)


# ----------------------------------------------------------------------
# Error message-shape contract
# ----------------------------------------------------------------------


class TestErrorMessageShapeContract(_EditFsConfigBytesTestCase):
    """The five Smithy errors declared on ``UpdateApp`` map to the
    documented ``AmplifyError`` message shapes, surfaced verbatim on
    ``sys.stderr`` with RC 1 and no partial-success messaging.

    Driven through the real ``AmplifyApiClient.update_app`` so the
    error mapping inside the API wrapper is the one being exercised
    (rather than a side_effect injected at the wrapper boundary). This
    keeps the test pinned to the documented contract: the rendered
    stderr text on a Smithy error is exactly the message the API
    wrapper produced from the wire response.
    """

    _SERVICE_MESSAGE = 'rejected by service validation'

    def _drive(self, parsed_args, send_side_effect):
        cmd = EditCommand(_make_session())
        stdout = io.StringIO()
        stderr = io.StringIO()

        mock_update_app = MagicMock(
            return_value={},
            side_effect=send_side_effect,
        )
        original_init = AmplifyApiClient.__init__

        def _patched_init(self_inner, *args, **kwargs):
            original_init(self_inner, *args, **kwargs)
            self_inner._client.update_app = mock_update_app

        with (
            patch.object(
                AmplifyApiClient,
                '__init__',
                _patched_init,
            ),
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials',
            ),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            rc = cmd._run_main(parsed_args, _make_parsed_globals())
        return rc, stdout.getvalue(), stderr.getvalue()

    # ----- BadRequestException → service message verbatim --------------

    def test_bad_request_message_surfaces_verbatim(self):
        rc, stdout, stderr = self._drive(
            _make_parsed_args(install_command='npm ci'),
            _service_error('BadRequestException', self._SERVICE_MESSAGE),
        )
        self.assertEqual(rc, SERVICE_VALIDATION_RC)
        # The service message reaches the user verbatim — no rewrapping,
        # prefixing, or templating.
        self.assertIn(self._SERVICE_MESSAGE, stderr)

    def test_bad_request_message_has_no_added_template_prefix(self):
        rc, _stdout, stderr = self._drive(
            _make_parsed_args(build_command='npm run build'),
            _service_error('BadRequestException', self._SERVICE_MESSAGE),
        )
        self.assertEqual(rc, SERVICE_VALIDATION_RC)
        # No CLI wording is added - proving the BadRequest mapping is
        # the verbatim path.
        for prefix in (
            'Failed to update app:',
            'Invalid request:',
        ):
            with self.subTest(prefix=prefix):
                self.assertNotIn(prefix, stderr)

    # ----- ResourceNotFoundException → templated -----------------

    def test_resource_not_found_renders_documented_template(self):
        rc, _stdout, stderr = self._drive(
            _make_parsed_args(install_command='npm ci'),
            _service_error(
                'ResourceNotFoundException',
                'no such app',
                status=404,
            ),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        # The service already
        # names the app, so its message reaches the user verbatim.
        self.assertIn('no such app', stderr)

    def test_resource_not_found_adds_no_cli_wording(self):
        # Not-found is a pass-through: neither the old template nor the
        # generic operation prefix is added.
        rc, _stdout, stderr = self._drive(
            _make_parsed_args(install_command='npm ci'),
            _service_error(
                'ResourceNotFoundException',
                'no such app',
                status=404,
            ),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertNotIn('does not exist.', stderr)
        self.assertNotIn('Failed to update app:', stderr)

    # ----- AccessDeniedException → 'Access denied: <message>' -----

    def test_access_denied_renders_documented_template(self):
        rc, _stdout, stderr = self._drive(
            _make_parsed_args(install_command='npm ci'),
            _service_error(
                'AccessDeniedException',
                'caller does not have permission',
                status=403,
            ),
        )
        self.assertEqual(rc, SERVICE_NOT_AUTHORIZED_RC)
        # Authorization failures take the same path as any other
        # operation failure: the service message, under the operation
        # prefix, with no separate 'Access denied:' label.
        self.assertIn('caller does not have permission', stderr)
        self.assertNotIn('Access denied:', stderr)

    # ----- TooManyRequestsException → service message + back-off hint ----

    def test_too_many_requests_renders_documented_template(self):
        rc, _stdout, stderr = self._drive(
            _make_parsed_args(install_command='npm ci'),
            _service_error(
                'TooManyRequestsException',
                'rate exceeded',
                status=429,
            ),
        )
        self.assertEqual(rc, SERVICE_THROTTLED_RC)
        self.assertIn('rate exceeded', stderr)
        self.assertIn('Wait a moment and retry the command.', stderr)

    # ----- InternalFailureException → service message + retry note ------

    def test_internal_failure_renders_documented_template(self):
        rc, _stdout, stderr = self._drive(
            _make_parsed_args(install_command='npm ci'),
            _service_error(
                'InternalFailureException',
                'backend timeout',
                status=500,
            ),
        )
        self.assertEqual(rc, SERVICE_FAILURE_RC)
        self.assertIn('backend timeout', stderr)
        self.assertIn('may be transient', stderr)

    # ----- Validation flag-source coverage ----

    def test_bad_request_surfaces_for_each_flag_kind(self):
        # Build-setting validation, root-dir validation and a cleared
        # root directory all map
        # the same service error type onto the same user-facing template.
        # Verify the per-flag-kind path through the error surface.
        for label, kwargs in (
            ('install_command', {'install_command': 'BAD'}),
            ('build_command', {'build_command': 'BAD'}),
            ('output_dir', {'output_dir': 'BAD'}),
            ('root_dir', {'root_dir': 'BAD'}),
            ('empty_root_dir', {'root_dir': ''}),
        ):
            with self.subTest(case=label):
                rc, _stdout, stderr = self._drive(
                    _make_parsed_args(**kwargs),
                    _service_error(
                        'BadRequestException',
                        self._SERVICE_MESSAGE,
                    ),
                )
                self.assertEqual(rc, SERVICE_VALIDATION_RC)
                self.assertIn(self._SERVICE_MESSAGE, stderr)


# ----------------------------------------------------------------------
# Error rendering destination — stderr vs stdout
# ----------------------------------------------------------------------


class TestErrorOutputDestination(_EditFsConfigBytesTestCase):
    """Error rendering goes to ``sys.stderr``; confirmation/display
    rendering goes to ``sys.stdout``. No partial-success messaging is
    rendered when the service returns an error.

    Driven through the real ``AmplifyApiClient.update_app`` so the
    error mapping in the API wrapper runs and the surfaced ``AmplifyError``
    is exactly what production callers would see.
    """

    def _drive(self, parsed_args, send_side_effect=None):
        cmd = EditCommand(_make_session())
        stdout = io.StringIO()
        stderr = io.StringIO()

        mock_update_app = MagicMock(
            return_value={},
            side_effect=send_side_effect,
        )
        original_init = AmplifyApiClient.__init__

        def _patched_init(self_inner, *args, **kwargs):
            original_init(self_inner, *args, **kwargs)
            self_inner._client.update_app = mock_update_app

        with (
            patch.object(
                AmplifyApiClient,
                '__init__',
                _patched_init,
            ),
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials',
            ),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            rc = cmd._run_main(parsed_args, _make_parsed_globals())
        return rc, stdout.getvalue(), stderr.getvalue()

    # ----- error → stderr only (stdout empty) ---------------------

    def test_bad_request_error_goes_to_stderr_not_stdout(self):
        rc, stdout, stderr = self._drive(
            _make_parsed_args(install_command='npm ci'),
            _service_error('BadRequestException', 'bad input'),
        )
        self.assertEqual(rc, SERVICE_VALIDATION_RC)
        # Error message lives on stderr.
        self.assertIn('bad input', stderr)
        # stdout is empty -- the confirmation block never fires when
        # update_app raises.
        self.assertEqual(stdout, '')

    def test_resource_not_found_error_goes_to_stderr_not_stdout(self):
        rc, stdout, stderr = self._drive(
            _make_parsed_args(install_command='npm ci'),
            _service_error(
                'ResourceNotFoundException',
                'no such app',
                status=404,
            ),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('no such app', stderr)
        self.assertEqual(stdout, '')

    def test_access_denied_error_goes_to_stderr_not_stdout(self):
        rc, stdout, stderr = self._drive(
            _make_parsed_args(install_command='npm ci'),
            _service_error(
                'AccessDeniedException',
                'no perm',
                status=403,
            ),
        )
        self.assertEqual(rc, SERVICE_NOT_AUTHORIZED_RC)
        self.assertIn('no perm', stderr)
        self.assertEqual(stdout, '')

    def test_throttled_error_goes_to_stderr_not_stdout(self):
        rc, stdout, stderr = self._drive(
            _make_parsed_args(install_command='npm ci'),
            _service_error(
                'TooManyRequestsException',
                'too fast',
                status=429,
            ),
        )
        self.assertEqual(rc, SERVICE_THROTTLED_RC)
        self.assertIn('too fast', stderr)
        self.assertIn('Wait a moment and retry the command.', stderr)
        self.assertEqual(stdout, '')

    def test_internal_failure_error_goes_to_stderr_not_stdout(self):
        rc, stdout, stderr = self._drive(
            _make_parsed_args(install_command='npm ci'),
            _service_error(
                'InternalFailureException',
                'kaboom',
                status=500,
            ),
        )
        self.assertEqual(rc, SERVICE_FAILURE_RC)
        self.assertIn('kaboom', stderr)
        self.assertIn('may be transient', stderr)
        self.assertEqual(stdout, '')

    # ----- success → stdout only (stderr empty) -------------------

    def test_success_confirmation_goes_to_stdout_not_stderr(self):
        rc, stdout, stderr = self._drive(
            _make_parsed_args(install_command='npm ci'),
            send_side_effect=None,
        )
        self.assertEqual(rc, 0)
        # Confirmation lives on stdout.
        self.assertIn('install-command', stdout)
        self.assertIn('npm ci', stdout)
        # stderr stays empty on success.
        self.assertEqual(stderr, '')

    # ----- no partial-success messaging on error --------

    def test_no_partial_success_messaging_on_bad_request(self):
        # When the service returns an error, no partial-success
        # messaging is rendered. The "updated" verb in the
        # confirmation block must not appear anywhere on stdout.
        rc, stdout, _stderr = self._drive(
            _make_parsed_args(
                install_command='npm ci',
                build_command='npm run build',
                output_dir='dist',
                root_dir='apps/web',
            ),
            _service_error('BadRequestException', 'bad input'),
        )
        self.assertEqual(rc, SERVICE_VALIDATION_RC)
        # The confirmation block (which reads "App updated:" and
        # the bullet list) never fires.
        self.assertEqual(stdout, '')

    def test_no_partial_success_messaging_on_throttled(self):
        rc, stdout, _stderr = self._drive(
            _make_parsed_args(
                install_command='npm ci',
                build_command='npm run build',
            ),
            _service_error(
                'TooManyRequestsException',
                'rate exceeded',
                status=429,
            ),
        )
        self.assertEqual(rc, SERVICE_THROTTLED_RC)
        self.assertEqual(stdout, '')
        # And specifically: the supplied flag values do not surface
        # in any output -- a partial confirmation would mention them.
        rc, stdout, _stderr = self._drive(
            _make_parsed_args(install_command='npm ci'),
            _service_error(
                'TooManyRequestsException',
                'rate exceeded',
                status=429,
            ),
        )
        self.assertEqual(rc, SERVICE_THROTTLED_RC)
        self.assertNotIn('npm ci', stdout)

    def test_no_partial_success_messaging_on_internal_failure(self):
        rc, stdout, _stderr = self._drive(
            _make_parsed_args(
                install_command='npm ci',
                root_dir='apps/web',
            ),
            _service_error(
                'InternalFailureException',
                'backend boom',
                status=500,
            ),
        )
        self.assertEqual(rc, SERVICE_FAILURE_RC)
        self.assertEqual(stdout, '')


# ======================================================================
# Pure-function unit tests for the new helpers
# ======================================================================
#
# Covers ``_is_ci_mode``, ``_generate_select_rows``, and
# ``_prompt_field_value``. These are the pure helpers that underpin
# the CI mode branch selector and the interactive flow. Each is
# exercised in isolation — no service mocks, no filesystem
# fixtures, no ``EditCommand._run_main`` plumbing — so a regression in
# any helper surfaces here before it can mask itself behind the
# orchestrator's three-path branch.
#
# The field picker itself is the shared cursor-select menu
# (``prompts.select``, the same one ``amplifygen3 env edit`` and
# ``amplifygen3 logs-config edit`` use), so it is exercised by patching
# ``app.edit.select`` with a fake rather
# than driving raw digit input — mirroring
# ``env/test_edit.py::TestInteractiveFlow``. ``_prompt_field_value``'s
# keep/set/clear action choice goes through the same patched
# ``select``; only its "Enter a new value" follow-up reads via
# ``input_fn``, so that step keeps the stub-based injection tests.


from awscli.customizations.amplifygen3.app.edit import (  # noqa: E402
    _generate_select_rows,
    _is_ci_mode,
    _prompt_field_value,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
    SERVICE_FAILURE_RC,
    SERVICE_NOT_AUTHORIZED_RC,
    SERVICE_NOT_FOUND_RC,
    SERVICE_THROTTLED_RC,
    SERVICE_VALIDATION_RC,
)


class _StubInputFn:
    """Deterministic stand-in for ``builtins.input``.

    Wraps an iterable of canned responses and tracks every call.
    Raises ``AssertionError`` if the helper drains it past the
    expected response count — that would indicate the helper
    re-prompted more times than its documented contract allows.
    """

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0

    def __call__(self, *args, **kwargs):
        if self.calls >= len(self._responses):
            raise AssertionError(
                'input_fn called more times than the helper '
                "contract allows; canned responses exhausted at "
                f'call #{self.calls + 1}'
            )
        value = self._responses[self.calls]
        self.calls += 1
        if isinstance(value, BaseException):
            raise value
        return value


# ----------------------------------------------------------------------
# _is_ci_mode — table-driven environment coverage
# ----------------------------------------------------------------------


class TestIsCiMode(unittest.TestCase):
    """``_is_ci_mode`` returns ``True`` if and only if
    ``os.environ.get('CI', '').lower() == 'true'``. The exact-match
    contract is what gates the no-flag CI display fallback against
    the interactive flow — any drift here changes which branch
    of ``_run_main`` runs in production CI pipelines.

    Tests scope ``os.environ`` with ``patch.dict(..., clear=False)``
    so the developer's real environment is restored verbatim on
    teardown. The "CI unset" case is established by popping ``CI``
    from the dict inside the scoped block.
    """

    # ----- explicit-true cases -------------------------------------

    def test_ci_lowercase_true_returns_true(self):
        with patch.dict(os.environ, {'CI': 'true'}, clear=False):
            self.assertTrue(_is_ci_mode())

    def test_ci_titlecase_True_returns_true(self):
        with patch.dict(os.environ, {'CI': 'True'}, clear=False):
            self.assertTrue(_is_ci_mode())

    def test_ci_uppercase_TRUE_returns_true(self):
        with patch.dict(os.environ, {'CI': 'TRUE'}, clear=False):
            self.assertTrue(_is_ci_mode())

    def test_ci_mixedcase_tRuE_returns_true(self):
        with patch.dict(os.environ, {'CI': 'tRuE'}, clear=False):
            self.assertTrue(_is_ci_mode())

    # ----- explicit-non-true cases (only literal "true" toggles) ---

    def test_ci_unset_returns_false(self):
        # patch.dict + pop establishes a scoped "CI is unset" state
        # without permanently mutating the developer's env.
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CI', None)
            self.assertFalse(_is_ci_mode())

    def test_ci_empty_string_returns_false(self):
        with patch.dict(os.environ, {'CI': ''}, clear=False):
            self.assertFalse(_is_ci_mode())

    def test_ci_false_returns_false(self):
        with patch.dict(os.environ, {'CI': 'false'}, clear=False):
            self.assertFalse(_is_ci_mode())

    def test_ci_zero_returns_false(self):
        with patch.dict(os.environ, {'CI': '0'}, clear=False):
            self.assertFalse(_is_ci_mode())

    def test_ci_one_returns_false(self):
        # The literal '1' is a common "boolean truthy" convention in
        # other tools; the contract intentionally does NOT honor it.
        with patch.dict(os.environ, {'CI': '1'}, clear=False):
            self.assertFalse(_is_ci_mode())

    def test_ci_yes_returns_false(self):
        with patch.dict(os.environ, {'CI': 'yes'}, clear=False):
            self.assertFalse(_is_ci_mode())

    def test_ci_on_returns_false(self):
        with patch.dict(os.environ, {'CI': 'on'}, clear=False):
            self.assertFalse(_is_ci_mode())

    def test_ci_truthy_substring_returns_false(self):
        # Defense-in-depth: a value that *contains* "true" but is not
        # equal to it after lowercasing must NOT toggle CI mode.
        with patch.dict(os.environ, {'CI': 'truely'}, clear=False):
            self.assertFalse(_is_ci_mode())

    def test_ci_with_leading_whitespace_returns_false(self):
        # The contract is exact-match-after-lowercase; no trimming.
        with patch.dict(os.environ, {'CI': ' true'}, clear=False):
            self.assertFalse(_is_ci_mode())


# ----------------------------------------------------------------------
# _generate_select_rows
# ----------------------------------------------------------------------


_FOUR_CHOICES = (
    '--install-command',
    '--build-command',
    '--output-dir',
    '--root-dir',
)


class TestGenerateSelectRows(unittest.TestCase):
    """``_generate_select_rows`` builds the ``row -> kwarg name`` mapping
    that ``_run_interactive_edit_flow`` hands to the shared
    ``prompts.select`` cursor menu — the field-selection step is
    now the same arrow-key picker ``amplifygen3 env edit`` /
    ``amplifygen3 logs-config edit`` use, so there is no local digit-parsing
    left to test here; these tests instead cover the row-building
    contract that feeds it.
    """

    def _app_with(self, **build_config):
        return {
            'AppName': 'my-app',
            'Web': {'BuildConfig': build_config},
        }

    def test_returns_one_row_per_selectable_field_in_order(self):
        rows = _generate_select_rows(self._app_with())
        self.assertEqual(len(rows), 6)
        self.assertEqual(
            [row.split(':')[0].strip() for row in rows],
            list(_FOUR_CHOICES) + ['--git', '--git-branch'],
        )

    def test_row_shows_current_value(self):
        rows = _generate_select_rows(
            self._app_with(InstallCommand='npm ci'),
        )
        install_row = next(
            row for row in rows if row.startswith('--install-command')
        )
        self.assertIn('npm ci', install_row)

    def test_row_shows_not_set_when_value_missing(self):
        rows = _generate_select_rows(self._app_with())
        install_row = next(
            row for row in rows if row.startswith('--install-command')
        )
        self.assertIn('(not set)', install_row)

    def test_row_shows_not_set_when_value_empty_string(self):
        rows = _generate_select_rows(
            self._app_with(InstallCommand=''),
        )
        install_row = next(
            row for row in rows if row.startswith('--install-command')
        )
        self.assertIn('(not set)', install_row)

    def test_rows_map_back_to_the_documented_kwarg_names(self):
        rows = _generate_select_rows(self._app_with())
        self.assertEqual(
            set(rows.values()),
            {
                'install_command',
                'build_command',
                'output_dir',
                'root_dir',
                'git',
                'git_branch',
            },
        )


# ----------------------------------------------------------------------
# _prompt_field_value
# ----------------------------------------------------------------------


class TestPromptFieldValue(unittest.TestCase):
    """``_prompt_field_value`` is the per-field three-way prompt. The
    keep/set/clear action choice now goes through the shared
    ``prompts.select`` cursor menu — the same one ``amplifygen3 env edit``
    / ``amplifygen3 logs-config edit`` use for their own per-field enum
    choices — so tests drive it by patching ``app.edit.select``
    with a fake returning the chosen action string, mirroring
    ``env/test_edit.py``'s ``fake_select`` pattern. Only the "Enter a
    new value" follow-up reads via ``input_fn``, and that step
    keeps the stub-based injection tests.
    """

    def _run_with_fake_select(
        self,
        action,
        responses=(),
        current_value='current-val',
        label='--install-command',
    ):
        """Invoke ``_prompt_field_value`` with ``select`` faked to return
        ``action`` and, when the "Enter a new value" step is reached,
        ``input_fn`` fed from ``responses``.
        """
        stub = _StubInputFn(responses)

        def fake_select(prompt, items, **kw):
            return {action}

        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.select',
                side_effect=fake_select,
            ) as mock_select,
            patch(
                'builtins.input',
            ) as real_input,
            patch(
                'sys.stdout',
                new_callable=io.StringIO,
            ) as out,
        ):
            outcome = _prompt_field_value(
                label,
                current_value,
                input_fn=stub,
            )
            real_input.assert_not_called()
        return outcome, stub, out.getvalue(), mock_select

    # ----- keep ----------------------------------------------------

    def test_keep_action_returns_keep_and_reads_no_input(self):
        outcome, stub, _, _select = self._run_with_fake_select(
            'Keep current value (current-val)',
        )
        self.assertEqual(outcome, ('keep', None))
        self.assertEqual(stub.calls, 0)

    # ----- set with non-empty value ---------------------------------

    def test_set_action_with_non_empty_value_returns_set(self):
        outcome, stub, _, _select = self._run_with_fake_select(
            'Enter a new value',
            responses=['npm ci'],
        )
        self.assertEqual(outcome, ('set', 'npm ci'))
        self.assertEqual(stub.calls, 1)

    # ----- set with empty string (forwarded as is) ------------------

    def test_set_action_with_empty_string_returns_set_empty(self):
        # The empty-string-as-set is forwarded verbatim. This is
        # distinct from "clear" so a future _run_interactive_edit_flow
        # change cannot accidentally collapse the two outcomes into
        # the same "clear" bucket.
        outcome, stub, _, _select = self._run_with_fake_select(
            'Enter a new value',
            responses=[''],
        )
        self.assertEqual(outcome, ('set', ''))
        self.assertEqual(stub.calls, 1)
        # Critical contract: ('set', '') is NOT equal to ('clear', '')
        # even though both carry an empty string. The first tag in
        # the tuple is the disambiguator.
        self.assertNotEqual(outcome, ('clear', ''))

    # ----- clear -----------------------------------------------------

    def test_clear_action_returns_clear_and_reads_no_input(self):
        outcome, stub, _, _select = self._run_with_fake_select(
            'Clear (reset to framework default)',
        )
        self.assertEqual(outcome, ('clear', ''))
        self.assertEqual(stub.calls, 0)

    # ----- select() is invoked with the three documented actions ---

    def test_select_offered_all_three_actions(self):
        _outcome, _stub, _out, mock_select = self._run_with_fake_select(
            'Keep current value (current-val)',
        )
        mock_select.assert_called_once()
        _prompt, items = mock_select.call_args.args[:2]
        self.assertEqual(
            items,
            [
                'Keep current value (current-val)',
                'Enter a new value',
                'Clear (reset to framework default)',
            ],
        )

    # ----- prompt rendering (the free-text follow-up only) ----------

    def test_field_label_appears_in_select_prompt(self):
        _outcome, _stub, _out, mock_select = self._run_with_fake_select(
            'Keep current value (current-val)',
            label='--install-command',
        )
        prompt = mock_select.call_args.args[0]
        self.assertIn('--install-command', prompt)

    def test_new_value_prompt_includes_field_label(self):
        _outcome, _stub, out, _select = self._run_with_fake_select(
            'Enter a new value',
            responses=['npm ci'],
            label='--install-command',
        )
        self.assertIn('--install-command', out)

    def test_select_offers_not_set_when_current_value_is_none(self):
        # If the service returns None for a leaf, the "keep"
        # action must read "(not set)" so the user is not confused
        # into thinking they would be keeping a missing default.
        _outcome, _stub, _out, mock_select = self._run_with_fake_select(
            'Keep current value ((not set))',
            current_value=None,
        )
        items = mock_select.call_args.args[1]
        self.assertIn('Keep current value ((not set))', items)

    def test_select_offers_not_set_when_current_value_is_empty(self):
        _outcome, _stub, _out, mock_select = self._run_with_fake_select(
            'Keep current value ((not set))',
            current_value='',
        )
        items = mock_select.call_args.args[1]
        self.assertIn('Keep current value ((not set))', items)


# ======================================================================
# Interactive flow end-to-end tests
# ======================================================================
#
# Covers the third control-flow path of ``EditCommand._run_main``:
# no flags supplied AND ``CI`` is not active. The orchestrator:
#
#   1. Calls ``api.get_app(app_name)``.
#   2. Renders the current settings via ``_print_app``.
#   3. Runs ``_run_interactive_edit_flow`` to collect the fields dict.
#   4. If empty, prints ``"No changes."`` and returns 0.
#   5. Otherwise, calls ``api.update_app(app_name, **fields)``
#      and prints the confirmation block.
#
# Cancellation at any prompt (``KeyboardInterrupt``) is caught by the
# top-level handler and renders ``"Cancelled."`` with RC 0.
#
# Every test scopes ``CI`` to a non-truthy value so the
# Interactive flow branch is selected (rather than the CI display
# fallback). The real ``_run_interactive_edit_flow`` reads from the
# default ``input`` builtin, so tests that drive it end-to-end patch
# ``builtins.input`` with a deterministic stub. The "happy-path
# orchestration" cases instead patch the helper itself to directly
# verify the call/return contract between ``_edit`` and the helper.


_INTERACTIVE_LABELS = (
    '--install-command',
    '--build-command',
    '--output-dir',
    '--root-dir',
)


def _full_interactive_app_fixture():
    """Nested ``GetApp`` response used by the Interactive flow tests.

    Mirrors the documented Smithy response shape (``BuildConfig`` and
    ``SourceConfig.GitSource``) so ``_print_app`` and
    ``_run_interactive_edit_flow`` see realistic current values for
    every selectable field. The header line on the rendered display
    block reads ``App: my-app`` so tests can pin on it.
    """
    return {
        'AppName': 'my-app',
        'SourceConfig': {
            'GitHubSource': {'RootDirectory': 'apps/web'},
        },
        'Web': {
            'BuildConfig': {
                'InstallCommand': 'npm ci',
                'BuildCommand': 'npm run build',
                'OutputDirectory': '.next',
            },
        },
    }


def _select_fields_and_actions(field_labels, actions):
    """Build a ``select`` fake for the full picker → per-field-action
    flow, mirroring ``env/test_edit.py``'s ``fake_select(prompt, items,
    multi=False, **kw)`` convention.

    The ``multi=True`` call is the field picker: it selects the rows
    whose label prefix is in ``field_labels`` (e.g.
    ``('--install-command',)``), regardless of order. Every subsequent
    single-choice call is a per-field keep/set/clear action prompt; each
    one consumes the next entry from ``actions`` in turn (one of
    ``'keep'``, ``'set'``, ``'clear'``) and resolves it to the matching
    action string ``_prompt_field_value`` offers.

    ``field_labels`` and ``actions`` must be given in
    ``_INTERACTIVE_FIELDS`` order (the order chosen fields are visited
    in when prompting), since ``actions`` is consumed positionally.
    """
    remaining_actions = list(actions)
    _ACTION_PREFIXES = {
        'keep': 'keep',
        'set': 'enter a new value',
        'clear': 'clear',
    }

    def fake_select(prompt, items, multi=False, **kw):
        if multi:
            return {
                row
                for row in items
                if any(row.startswith(label) for label in field_labels)
            }
        wanted = remaining_actions.pop(0)
        prefix = _ACTION_PREFIXES[wanted]
        for item in items:
            if item.lower().startswith(prefix):
                return {item}
        raise AssertionError(f'no {wanted!r} action offered among {items!r}')

    return fake_select


class _InteractiveEditFlowTestCase(_EditFsTestCase):
    """Base class for the interactive flow end-to-end tests.

    ``setUp`` writes a minimal ``amplify.jsonc`` with a ``name`` field so
    every test starts from a resolvable app, and forces ``CI`` to
    ``'false'`` (clear=False) so the interactive flow branch
    (rather than the CI display fallback) is selected on a no-flag
    invocation.
    """

    _APP_NAME = 'my-app'
    _UNSET = object()

    def setUp(self):
        super().setUp()
        self._write_config(f'{{"name": "{self._APP_NAME}"}}')
        # ``patch.dict`` with ``clear=False`` so the developer's
        # surrounding env survives on teardown; the patcher is
        # stopped automatically by ``unittest`` when the test exits.
        self._ci_patcher = patch.dict(
            os.environ,
            {'CI': 'false'},
            clear=False,
        )
        self._ci_patcher.start()
        self.addCleanup(self._ci_patcher.stop)

    def _drive_interactive(
        self,
        select_fn=None,
        input_responses=None,
        get_app_return=_UNSET,
        get_app_side_effect=None,
        update_app_return=None,
        configure_api=None,
    ):
        """Run ``EditCommand._run_main`` with no flags, the shared
        ``select`` cursor menu faked via ``select_fn``, and
        ``builtins.input`` stubbed for the free-text "new value" step.

        ``select_fn(prompt, items, multi=False, **kw)`` stands in for
        the field picker (``multi=True``) and every per-field action
        choice, mirroring ``env/test_edit.py``'s ``TestInteractiveFlow``
        convention. Defaults to selecting no fields, so a test that
        does not care about the picker still runs the "no changes"
        path rather than raising.

        Returns ``(rc, api_mock, stdout, stderr, real_input_mock)`` so
        callers can assert on every observable surface — return code,
        stdout / stderr text, the API client's calls, and (where
        relevant) the canned-input stub itself.
        """
        if select_fn is None:

            def select_fn(prompt, items, multi=False, **kw):
                return set()

        cmd = EditCommand(_make_session())
        stdout = io.StringIO()
        stderr = io.StringIO()
        stub = _StubInputFn(input_responses or [])
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient',
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials',
            ),
            patch(
                'awscli.customizations.amplifygen3.app.edit.select',
                side_effect=select_fn,
            ),
            patch(
                'builtins.input',
                side_effect=stub,
            ) as real_input,
            patch(
                'sys.stdout',
                stdout,
            ),
            patch('sys.stderr', stderr),
        ):
            api = mock_client_cls.return_value
            if get_app_side_effect is not None:
                api.get_app.side_effect = get_app_side_effect
            else:
                api.get_app.return_value = (
                    _full_interactive_app_fixture()
                    if get_app_return is self._UNSET
                    else get_app_return
                )
            api.update_app.return_value = (
                update_app_return if update_app_return is not None else {}
            )
            if configure_api is not None:
                configure_api(api)
            rc = cmd._run_main(_make_parsed_args(), _make_parsed_globals())
        return rc, api, stdout.getvalue(), stderr.getvalue(), real_input


# ----------------------------------------------------------------------
# Happy-path orchestration — _print_app and _run_interactive_edit_flow
# wired together by _edit drive a single update_app call.
# ----------------------------------------------------------------------


class TestInteractiveHappyPathOrchestration(_InteractiveEditFlowTestCase):
    """Patches ``_print_app`` and ``_run_interactive_edit_flow`` to
    isolate the orchestration contract from the helpers' internal
    rendering / prompting logic. The contract under test is:

      * ``api.get_app`` is called exactly once with the ``name``
        from ``amplify.jsonc``.
      * ``_print_app`` is invoked with the ``get_app``
        response.
      * ``_run_interactive_edit_flow`` is invoked with the same
        response, and its returned fields dict is forwarded as
        ``**kwargs`` to ``api.update_app``.
    """

    def _drive_with_helper_patches(
        self,
        flow_return,
        app=None,
    ):
        cmd = EditCommand(_make_session())
        stdout = io.StringIO()
        if app is None:
            app = _full_interactive_app_fixture()
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient',
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials',
            ),
            patch(
                'awscli.customizations.amplifygen3.app.edit._print_app',
            ) as mock_print,
            patch(
                'awscli.customizations.amplifygen3.app.edit._run_interactive_edit_flow',
                return_value=flow_return,
            ) as mock_flow,
            patch('sys.stdout', stdout),
            patch('sys.stderr'),
        ):
            api = mock_client_cls.return_value
            api.get_app.return_value = app
            api.update_app.return_value = {}
            rc = cmd._run_main(_make_parsed_args(), _make_parsed_globals())
        return rc, api, mock_print, mock_flow, stdout.getvalue()

    def test_get_app_called_once_with_name_from_amplify_jsonc(self):
        rc, api, _print, _flow, _ = self._drive_with_helper_patches(
            flow_return={'install_command': 'npm ci'},
        )
        self.assertEqual(rc, 0)
        api.get_app.assert_called_once_with(self._APP_NAME)

    def test_print_app_invoked_with_get_app_response(self):
        app = _full_interactive_app_fixture()
        rc, _api, mock_print, _flow, _ = self._drive_with_helper_patches(
            flow_return={'install_command': 'npm ci'},
            app=app,
        )
        self.assertEqual(rc, 0)
        mock_print.assert_called_once()
        self.assertEqual(mock_print.call_args.args[0], app)

    def test_run_interactive_edit_flow_invoked_with_response(self):
        app = _full_interactive_app_fixture()
        rc, _api, _print, mock_flow, _ = self._drive_with_helper_patches(
            flow_return={'install_command': 'npm ci'},
            app=app,
        )
        self.assertEqual(rc, 0)
        mock_flow.assert_called_once()
        # First positional arg is the GetApp response.
        self.assertEqual(mock_flow.call_args.args[0], app)

    def test_update_app_called_with_helper_returned_fields(self):
        rc, api, _print, _flow, _ = self._drive_with_helper_patches(
            flow_return={'install_command': 'npm ci'},
        )
        self.assertEqual(rc, 0)
        api.update_app.assert_called_once_with(
            self._APP_NAME,
            install_command='npm ci',
        )

    def test_update_app_called_with_exactly_one_kwarg_when_one_field(
        self,
    ):
        rc, api, _print, _flow, _ = self._drive_with_helper_patches(
            flow_return={'install_command': 'npm ci'},
        )
        self.assertEqual(rc, 0)
        kwargs = api.update_app.call_args.kwargs
        self.assertEqual(kwargs, {'install_command': 'npm ci'})

    def test_update_app_called_with_multiple_kwargs_when_multi_fields(
        self,
    ):
        # Every kwarg in the helper's returned
        # dict reaches update_app verbatim, no flag is dropped.
        rc, api, _print, _flow, _ = self._drive_with_helper_patches(
            flow_return={
                'install_command': 'npm ci',
                'build_command': 'npm run build',
                'output_dir': 'dist',
                'root_dir': 'apps/web',
            },
        )
        self.assertEqual(rc, 0)
        kwargs = api.update_app.call_args.kwargs
        self.assertEqual(
            kwargs,
            {
                'install_command': 'npm ci',
                'build_command': 'npm run build',
                'output_dir': 'dist',
                'root_dir': 'apps/web',
            },
        )

    def test_confirmation_block_rendered_after_successful_update(self):
        rc, _api, _print, _flow, stdout = self._drive_with_helper_patches(
            flow_return={'install_command': 'pnpm install'},
        )
        self.assertEqual(rc, 0)
        # Confirmation contains both the flag name and the new value.
        self.assertIn('install-command', stdout)
        self.assertIn('pnpm install', stdout)


# ----------------------------------------------------------------------
# Empty multi-select → no UpdateApp call, "No changes." on stdout
# ----------------------------------------------------------------------


class TestInteractiveEmptyMultiSelect(_InteractiveEditFlowTestCase):
    """The user presses Enter without selecting any field. The
    the interactive flow returns an empty fields dict, the
    orchestrator writes ``"No changes."`` to stdout, and
    ``api.update_app`` is never called.
    """

    def test_empty_input_skips_update_app(self):
        rc, api, _stdout, _stderr, _real_input = self._drive_interactive()
        self.assertEqual(rc, 0)
        api.update_app.assert_not_called()

    def test_empty_input_renders_no_changes_marker_on_stdout(self):
        rc, _api, stdout, _stderr, _real_input = self._drive_interactive()
        self.assertEqual(rc, 0)
        self.assertIn('No changes.', stdout)

    def test_empty_input_still_calls_get_app_once(self):
        # Display step still fires — the user saw the current values
        # before deciding not to change anything.
        rc, api, _stdout, _stderr, _real_input = self._drive_interactive()
        self.assertEqual(rc, 0)
        api.get_app.assert_called_once_with(self._APP_NAME)

    def test_cancelling_the_picker_makes_no_changes(self):
        # Cancelling (q/esc/ctrl+c) is the other way to select nothing;
        # select() raises SelectionCancelled on cancel, which must land on the
        # same "No changes." result as an empty selection rather than
        # propagating as an uncaught error.
        def select_fn(prompt, items, multi=False, **kw):
            raise SelectionCancelled('Selection cancelled.')

        rc, api, stdout, stderr, _real_input = self._drive_interactive(
            select_fn=select_fn,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertIn('No changes.', stdout)
        api.update_app.assert_not_called()


# ----------------------------------------------------------------------
# User selects fields but keeps current for all of them.
# ----------------------------------------------------------------------


class TestInteractiveSelectAndKeep(_InteractiveEditFlowTestCase):
    """The user selects one or more fields via the shared cursor-select
    picker and then chooses "Keep current value" at every per-field
    menu. The orchestrator returns an empty fields dict, prints
    ``"No changes."``, and never calls ``update_app``.
    """

    def test_select_two_keep_both_skips_update_app(self):
        select_fn = _select_fields_and_actions(
            ('--install-command', '--build-command'),
            ['keep', 'keep'],
        )
        rc, api, _stdout, _stderr, _real_input = self._drive_interactive(
            select_fn=select_fn,
        )
        self.assertEqual(rc, 0)
        api.update_app.assert_not_called()

    def test_select_two_keep_both_renders_no_changes(self):
        select_fn = _select_fields_and_actions(
            ('--install-command', '--build-command'),
            ['keep', 'keep'],
        )
        rc, _api, stdout, _stderr, _real_input = self._drive_interactive(
            select_fn=select_fn,
        )
        self.assertEqual(rc, 0)
        self.assertIn('No changes.', stdout)

    def test_select_all_four_keep_all_skips_update_app(self):
        select_fn = _select_fields_and_actions(
            _INTERACTIVE_LABELS,
            ['keep', 'keep', 'keep', 'keep'],
        )
        rc, api, _stdout, _stderr, _real_input = self._drive_interactive(
            select_fn=select_fn,
        )
        self.assertEqual(rc, 0)
        api.update_app.assert_not_called()


# ----------------------------------------------------------------------
# User selects a field and chooses "set" with a new value.
# ----------------------------------------------------------------------


class TestInteractiveSelectAndSet(_InteractiveEditFlowTestCase):
    """The user selects ``--install-command`` via the cursor-select
    picker, chooses "Enter a new value", and types ``"pnpm install"``.
    The orchestrator forwards the new value to ``api.update_app``
    and the stdout confirmation contains the verbatim value.
    """

    def _drive_set(self):
        select_fn = _select_fields_and_actions(
            ('--install-command',),
            ['set'],
        )
        return self._drive_interactive(
            select_fn=select_fn,
            input_responses=['pnpm install'],
        )

    def test_set_install_command_calls_update_app_once(self):
        rc, api, _stdout, _stderr, _real_input = self._drive_set()
        self.assertEqual(rc, 0)
        api.update_app.assert_called_once()

    def test_set_install_command_passes_value_as_kwarg(self):
        rc, api, _stdout, _stderr, _real_input = self._drive_set()
        self.assertEqual(rc, 0)
        kwargs = api.update_app.call_args.kwargs
        self.assertEqual(kwargs, {'install_command': 'pnpm install'})

    def test_set_install_command_positional_arg_is_app_name(self):
        rc, api, _stdout, _stderr, _real_input = self._drive_set()
        self.assertEqual(rc, 0)
        self.assertEqual(
            api.update_app.call_args.args[0],
            self._APP_NAME,
        )

    def test_set_install_command_confirmation_contains_new_value(self):
        rc, _api, stdout, _stderr, _real_input = self._drive_set()
        self.assertEqual(rc, 0)
        self.assertIn('install-command', stdout)
        self.assertIn('pnpm install', stdout)


# ----------------------------------------------------------------------
# User selects a field and chooses "clear".
# ----------------------------------------------------------------------


class TestInteractiveSelectAndClear(_InteractiveEditFlowTestCase):
    """The user selects ``--root-dir`` via the cursor-select picker and
    chooses "Clear (reset to framework default)". The orchestrator
    forwards ``root_dir=""`` (the empty string that clears it) and the
    confirmation block surfaces the documented cleared annotation for that
    field. The required build settings are not offered "Clear", and an
    empty new value for one is refused before any call.
    """

    _CLEARED_ANNOTATION = '(cleared — falls back to framework default)'

    def _drive_clear(self):
        select_fn = _select_fields_and_actions(
            ('--root-dir',),
            ['clear'],
        )
        return self._drive_interactive(select_fn=select_fn)

    def test_clear_root_dir_calls_update_app_with_empty(self):
        rc, api, _stdout, _stderr, _real_input = self._drive_clear()
        self.assertEqual(rc, 0)
        api.update_app.assert_called_once()
        kwargs = api.update_app.call_args.kwargs
        # The empty string that clears the field is
        # forwarded verbatim through the interactive path, not
        # collapsed into ``None`` or dropped from the kwargs.
        self.assertEqual(kwargs, {'root_dir': ''})

    def test_clear_root_dir_confirmation_renders_annotation(self):
        rc, _api, stdout, _stderr, _real_input = self._drive_clear()
        self.assertEqual(rc, 0)
        self.assertIn('root-dir', stdout)
        self.assertIn(self._CLEARED_ANNOTATION, stdout)

    def test_required_build_settings_are_not_offered_clear(self):
        offered = {}
        labels = (
            '--install-command',
            '--build-command',
            '--output-dir',
            '--root-dir',
        )

        def fake_select(prompt, items, multi=False, **_kwargs):
            if multi:
                return {
                    row
                    for row in items
                    if any(row.startswith(label) for label in labels)
                }
            offered[prompt] = list(items)
            return {items[0]}  # keep

        rc, api, _stdout, _stderr, _real_input = self._drive_interactive(
            select_fn=fake_select,
        )
        self.assertEqual(rc, 0)
        for label in labels[:3]:
            with self.subTest(label=label):
                self.assertFalse(
                    any(a.startswith('Clear') for a in offered[f'{label}:'])
                )
        self.assertTrue(
            any(a.startswith('Clear') for a in offered['--root-dir:'])
        )

    def test_an_empty_new_value_for_a_required_setting_is_refused(self):
        select_fn = _select_fields_and_actions(
            ('--build-command',),
            ['set'],
        )
        rc, api, _stdout, stderr, _real_input = self._drive_interactive(
            select_fn=select_fn,
            input_responses=[''],
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--build-command cannot be empty.', stderr)
        api.update_app.assert_not_called()


# ----------------------------------------------------------------------
# User selects multiple fields and mixes set / clear / keep.
# ----------------------------------------------------------------------


class TestInteractiveMixedSetClearKeep(_InteractiveEditFlowTestCase):
    """Exercises the per-field branching across a single invocation:
    one field set to a new value, one cleared, one kept. The kept
    field is omitted from the kwargs entirely (matching the
    flag-driven path's ``_collect_update_fields`` behavior), and
    only the supplied changes appear in the confirmation block.

    Selection (via the cursor-select picker): ``--install-command``,
    ``--build-command``, ``--root-dir``.

      * ``--install-command`` → "Keep current value".
      * ``--build-command``   → "Enter a new value", then
        ``"npm run build"``.
      * ``--root-dir``        → "Clear (reset to framework default)".
    """

    _CLEARED_ANNOTATION = '(cleared — falls back to framework default)'

    def _drive_mixed(self):
        select_fn = _select_fields_and_actions(
            ('--install-command', '--build-command', '--root-dir'),
            ['keep', 'set', 'clear'],
        )
        return self._drive_interactive(
            select_fn=select_fn,
            input_responses=['npm run build'],
        )

    def test_update_app_called_exactly_once(self):
        rc, api, _stdout, _stderr, _real_input = self._drive_mixed()
        self.assertEqual(rc, 0)
        self.assertEqual(api.update_app.call_count, 1)

    def test_kwargs_contain_only_changed_fields(self):
        rc, api, _stdout, _stderr, _real_input = self._drive_mixed()
        self.assertEqual(rc, 0)
        kwargs = api.update_app.call_args.kwargs
        # Exactly the two changed fields — install-command (kept) is
        # absent, mirroring the flag-path's ``_collect_update_fields``
        # contract.
        self.assertEqual(
            kwargs,
            {'build_command': 'npm run build', 'root_dir': ''},
        )

    def test_kept_field_omitted_from_kwargs(self):
        rc, api, _stdout, _stderr, _real_input = self._drive_mixed()
        self.assertEqual(rc, 0)
        kwargs = api.update_app.call_args.kwargs
        self.assertNotIn('install_command', kwargs)

    def test_confirmation_contains_changed_fields(self):
        rc, _api, stdout, _stderr, _real_input = self._drive_mixed()
        self.assertEqual(rc, 0)
        # The set field surfaces verbatim.
        self.assertIn('build-command', stdout)
        self.assertIn('npm run build', stdout)
        # The cleared field surfaces with the documented annotation.
        self.assertIn('root-dir', stdout)
        self.assertIn(self._CLEARED_ANNOTATION, stdout)

    def test_confirmation_does_not_contain_kept_field_bullet(self):
        rc, _api, stdout, _stderr, _real_input = self._drive_mixed()
        self.assertEqual(rc, 0)
        # The kept field is never in the confirmation bullet list —
        # ``_print_update_confirmation`` walks the kwargs dict, which
        # does not contain ``install_command`` here.
        self.assertNotIn('- install-command', stdout)


# ----------------------------------------------------------------------
# KeyboardInterrupt at any prompt → "Cancelled.", RC 0, no update.
# ----------------------------------------------------------------------


class TestInteractiveKeyboardInterrupt(_InteractiveEditFlowTestCase):
    """A ``KeyboardInterrupt`` raised at any prompt is caught by the
    top-level handler in ``_run_main``. The handler writes
    ``"Cancelled."`` to stdout and returns RC 0; ``api.update_app``
    is never called. Scenarios covered:

      * Cancellation at the cursor-select field picker (raised from the
        patched ``select``).
      * Cancellation at the free-text "new value" prompt (a later
        ``input`` call), after a field was chosen for "set".
    """

    def test_interrupt_at_field_picker_skips_update_app(self):
        def select_fn(prompt, items, multi=False, **kw):
            raise KeyboardInterrupt()

        rc, api, _stdout, _stderr, _real_input = self._drive_interactive(
            select_fn=select_fn,
        )
        self.assertEqual(rc, 130)
        api.update_app.assert_not_called()

    def test_interrupt_at_field_picker_renders_cancelled_marker(self):
        def select_fn(prompt, items, multi=False, **kw):
            raise KeyboardInterrupt()

        rc, _api, stdout, _stderr, _real_input = self._drive_interactive(
            select_fn=select_fn,
        )
        self.assertEqual(rc, 130)
        self.assertIn('Cancelled.', _stderr)

    def test_interrupt_at_per_field_action_skips_update_app(self):
        # The field picker chooses --install-command; the per-field
        # action menu (a later, non-multi ``select`` call) raises.
        def select_fn(prompt, items, multi=False, **kw):
            if multi:
                return {
                    row for row in items if row.startswith('--install-command')
                }
            raise KeyboardInterrupt()

        rc, api, _stdout, _stderr, _real_input = self._drive_interactive(
            select_fn=select_fn,
        )
        self.assertEqual(rc, 130)
        api.update_app.assert_not_called()

    def test_interrupt_at_per_field_action_renders_cancelled_marker(self):
        def select_fn(prompt, items, multi=False, **kw):
            if multi:
                return {
                    row for row in items if row.startswith('--install-command')
                }
            raise KeyboardInterrupt()

        rc, _api, stdout, _stderr, _real_input = self._drive_interactive(
            select_fn=select_fn,
        )
        self.assertEqual(rc, 130)
        self.assertIn('Cancelled.', _stderr)

    def test_interrupt_at_set_value_prompt_skips_update_app(self):
        # Field picker chooses --install-command; per-field action
        # chooses "set"; cancel before typing the new value.
        select_fn = _select_fields_and_actions(
            ('--install-command',),
            ['set'],
        )
        rc, api, _stdout, _stderr, _real_input = self._drive_interactive(
            select_fn=select_fn,
            input_responses=[KeyboardInterrupt()],
        )
        self.assertEqual(rc, 130)
        api.update_app.assert_not_called()


# ----------------------------------------------------------------------
# GetApp 404 / generic error on the interactive flow path.
# ----------------------------------------------------------------------


class TestInteractiveGetAppErrors(_InteractiveEditFlowTestCase):
    """On an interactive flow invocation, the orchestrator must
    raise (and surface) ``AmplifyError`` for ``GetApp`` failures
    BEFORE any prompt is issued and BEFORE any
    ``api.update_app`` call.
    """

    def test_get_app_404_raises_amplify_error_with_app_name(self):
        rc, api, _stdout, stderr, real_input = self._drive_interactive(
            get_app_return=None,
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn(f"App '{self._APP_NAME}'", stderr)
        self.assertIn('does not exist', stderr)
        # No prompt is ever issued — neither the field picker nor a
        # per-field prompt.
        real_input.assert_not_called()
        api.update_app.assert_not_called()

    def test_get_app_404_does_not_invoke_update_app(self):
        rc, api, _stdout, _stderr, _real_input = self._drive_interactive(
            get_app_return=None,
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        api.update_app.assert_not_called()

    def test_generic_amplify_error_surfaces_message_verbatim(self):
        rc, api, _stdout, stderr, real_input = self._drive_interactive(
            get_app_side_effect=AmplifyError('boom'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('boom', stderr)
        # No prompt is ever issued.
        real_input.assert_not_called()
        api.update_app.assert_not_called()

    def test_generic_amplify_error_does_not_invoke_update_app(self):
        rc, api, _stdout, _stderr, _real_input = self._drive_interactive(
            get_app_side_effect=AmplifyError('Internal failure'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        api.update_app.assert_not_called()


# ----------------------------------------------------------------------
# The field picker offers exactly the four build/source flags.
# ----------------------------------------------------------------------


class TestInteractiveMultiSelectChoices(_InteractiveEditFlowTestCase):
    """The interactive flow's cursor-select field picker offers
    exactly the four documented build and source flags
    (``--install-command``, ``--build-command``, ``--output-dir``,
    ``--root-dir``). Two complementary verification surfaces:

      * Spy on the ``items`` argument passed to the shared ``select``
        cursor menu to prove the picker is given the correct
        selectable list.
      * Inspect the rendered rows to prove every selectable choice
        appears as its own row.
    """

    def test_select_receives_exactly_six_rows(self):
        cmd = EditCommand(_make_session())
        captured = {}

        def _spy(prompt, items, multi=False, **kw):
            # Capture the rows and shortcut by returning the
            # "select none" outcome so the rest of the orchestrator
            # runs the no-changes branch.
            captured['items'] = list(items)
            return set()

        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient',
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials',
            ),
            patch(
                'awscli.customizations.amplifygen3.app.edit.select',
                side_effect=_spy,
            ),
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            api = mock_client_cls.return_value
            api.get_app.return_value = _full_interactive_app_fixture()
            api.update_app.return_value = {}
            cmd._run_main(_make_parsed_args(), _make_parsed_globals())

        self.assertEqual(len(captured.get('items', [])), 6)
        for label in _INTERACTIVE_LABELS:
            with self.subTest(label=label):
                self.assertTrue(
                    any(row.startswith(label) for row in captured['items']),
                    f'no row for {label} among {captured["items"]!r}',
                )

    def test_rendered_rows_list_every_choice(self):
        # Drive the real ``_run_interactive_edit_flow`` end-to-end and
        # have the user select none — the rows handed to the shared
        # picker must contain every selectable choice's label.
        captured = {}

        def _spy(prompt, items, multi=False, **kw):
            captured['items'] = list(items)
            return set()

        rc, _api, _stdout, _stderr, _real_input = self._drive_interactive(
            select_fn=_spy,
        )
        self.assertEqual(rc, 0)
        for label in _INTERACTIVE_LABELS:
            with self.subTest(label=label):
                self.assertTrue(
                    any(
                        row.startswith(label)
                        for row in captured.get('items', [])
                    ),
                )


# ----------------------------------------------------------------------
# CI display fallback
#
# When ``aws amplifygen3 app edit`` is invoked with no flags AND
# ``CI`` is active (``os.environ['CI'].lower() == 'true'``), the
# command takes the CI display fallback path:
#
#   * ``api.get_app`` is called exactly once with the name
#     resolved from ``amplify.jsonc``.
#   * ``_print_app`` renders the current settings to stdout.
#   * No prompt is ever issued.
#   * ``api.update_app`` is never called.
#   * RC 0.
#
# 404 / generic error from ``GetApp`` surfaces as RC 1 without ever issuing a prompt or invoking
# ``api.update_app``. The negative-control case
# (``CI='false'``) proves the interactive flow branch — not the
# CI display fallback — is selected when CI mode is not active.
# ----------------------------------------------------------------------


class _CiNoFlagUsageErrorTestCase(_EditFsTestCase):
    """Base class for the CI mode no-flag usage error tests.

    ``setUp`` writes a minimal ``amplify.jsonc`` with a known ``name``
    field so every test starts from a resolvable app — the
    rejection must not depend on the name being unresolvable. Tests
    override the environment per-case via
    ``mock.patch.dict(os.environ, {'CI': '<value>'}, clear=False)``
    so each invocation exercises the documented CI casing tolerance.
    """

    _APP_NAME = 'my-app'

    def setUp(self):
        super().setUp()
        self._write_config(f'{{"name": "{self._APP_NAME}"}}')

    def _drive_ci_no_flags(self, ci_value):
        """Run ``EditCommand._run_main`` with no flags under
        ``CI=<ci_value>``.

        Patches ``builtins.input`` with a ``side_effect`` that raises
        ``AssertionError`` so any accidental prompt fails the test
        loudly, and returns the patcher mock so callers can also
        ``.assert_not_called()`` on it. Returns
        ``(rc, api_mock, stdout, stderr, real_input_mock)``.
        """
        cmd = EditCommand(_make_session())
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.dict(
                os.environ,
                {'CI': ci_value},
                clear=False,
            ),
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient',
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials',
            ),
            patch(
                'builtins.input',
                side_effect=AssertionError(
                    'no prompt may be issued when CI mode is active'
                ),
            ) as real_input,
            patch(
                'sys.stdout',
                stdout,
            ),
            patch('sys.stderr', stderr),
        ):
            api = mock_client_cls.return_value
            api.get_app.return_value = _full_app_fixture()
            api.update_app.return_value = {}
            rc = cmd._run_main(_make_parsed_args(), _make_parsed_globals())
        return rc, api, stdout.getvalue(), stderr.getvalue(), real_input


# ----------------------------------------------------------------------
# No flags + CI active is a usage error, not a successful no-op.
# ----------------------------------------------------------------------


class TestCiNoFlagUsageError(_CiNoFlagUsageErrorTestCase):
    """With no flags AND ``CI=true``:

    * RC is 252 — invalid command line. Specifically NOT
      0: the whole point of the requirement revision is that a
      caller branching on the return code can tell a forgotten flag
      from an applied edit.
    * No ``GetApp`` and no ``UpdateApp`` call is made — the
      rejection is client-side and never reaches the service.
    * ``builtins.input`` is never called.
    * The message names a concrete corrective flag and points at
      ``aws amplifygen3 app get`` for the read-only case.
    """

    def test_returns_param_validation_rc(self):
        rc, _api, _stdout, _stderr, _real_input = self._drive_ci_no_flags(
            'true',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_rc_is_not_zero(self):
        # Pinned as its own case because RC 0 was the previous
        # behavior: an edit that changed nothing reported success.
        rc, _api, _stdout, _stderr, _real_input = self._drive_ci_no_flags(
            'true',
        )
        self.assertNotEqual(rc, 0)

    def test_get_app_is_never_called(self):
        # A usage error must not depend on, or be reported
        # as, a service failure.
        rc, api, _stdout, _stderr, _real_input = self._drive_ci_no_flags(
            'true',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        api.get_app.assert_not_called()

    def test_update_app_is_never_called(self):
        rc, api, _stdout, _stderr, _real_input = self._drive_ci_no_flags(
            'true',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        api.update_app.assert_not_called()

    def test_no_prompt_is_ever_issued(self):
        # The ``builtins.input`` patcher raises ``AssertionError`` if
        # invoked, so the assertion below is doubly protected: a
        # crash on call would already have surfaced as a failure.
        rc, _api, _stdout, _stderr, real_input = self._drive_ci_no_flags(
            'true',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        real_input.assert_not_called()

    def test_error_goes_to_stderr_not_stdout(self):
        rc, _api, stdout, stderr, _real_input = self._drive_ci_no_flags(
            'true',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('No settings to update', stderr)
        self.assertEqual(stdout, '')

    def test_message_states_a_flag_is_required(self):
        rc, _api, _stdout, stderr, _real_input = self._drive_ci_no_flags(
            'true',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('No settings to update', stderr)
        self.assertIn('at least one setting flag', stderr.lower())

    def test_message_names_a_concrete_corrective_flag(self):
        # The user must be able to copy-paste a fix rather
        # than go read the help output.
        rc, _api, _stdout, stderr, _real_input = self._drive_ci_no_flags(
            'true',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('aws amplifygen3 app edit --root-dir', stderr)

    def test_message_lists_every_settable_flag(self):
        # Pinned against ``_SETTABLE_FLAGS`` rather than a hand-copied
        # list so a flag added to the command without being declared
        # there fails here instead of quietly going unmentioned in the
        # message that is supposed to enumerate the user's options.
        rc, _api, _stdout, stderr, _real_input = self._drive_ci_no_flags(
            'true',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        for flag in _SETTABLE_FLAGS:
            with self.subTest(flag=flag):
                self.assertIn(f'--{flag}', stderr)

    def test_declared_settable_flags_cover_the_build_settings(self):
        # Guards the other direction: ``_SETTABLE_FLAGS`` must not drift
        # away from the four build settings it derives from.
        for label in _DISPLAY_LABELS:
            with self.subTest(label=label):
                self.assertIn(label, _SETTABLE_FLAGS)

    def test_message_points_at_app_get_for_reads(self):
        # Reading the current settings has a dedicated command, and
        # the error has to point there.
        rc, _api, _stdout, stderr, _real_input = self._drive_ci_no_flags(
            'true',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('aws amplifygen3 app get', stderr)


# ----------------------------------------------------------------------
# CI casing tolerance — case-insensitive 'true' triggers the error.
# ----------------------------------------------------------------------


class TestCiNoFlagUsageErrorCasingTolerance(_CiNoFlagUsageErrorTestCase):
    """Across the documented CI casing
    contract.

    ``_is_ci_mode`` does a case-insensitive equality check against
    ``'true'``. Repeating the assertions for the documented casing
    variants ``'True'`` / ``'TRUE'`` / ``'tRuE'`` proves the casing
    tolerance carries end-to-end through ``EditCommand`` (not just
    the helper unit under test in 4.5).
    """

    def _assert_usage_error_raised(self, ci_value):
        rc, api, stdout, stderr, real_input = self._drive_ci_no_flags(
            ci_value,
        )
        # RC 252 — the invocation is rejected as a usage error.
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        # Neither service operation is reached.
        api.get_app.assert_not_called()
        api.update_app.assert_not_called()
        # No prompt is ever issued — CI mode is active.
        real_input.assert_not_called()
        # The message lands on stderr, and stdout stays clean.
        self.assertIn('No settings to update', stderr)
        self.assertEqual(stdout, '')

    def test_capital_t_true_is_ci(self):
        self._assert_usage_error_raised('True')

    def test_all_caps_true_is_ci(self):
        self._assert_usage_error_raised('TRUE')

    def test_mixed_case_true_is_ci(self):
        self._assert_usage_error_raised('tRuE')


# ----------------------------------------------------------------------
# Negative control — CI='false' does NOT take the display fallback;
# the interactive flow path is taken instead.
# ----------------------------------------------------------------------


class TestCiNoFlagUsageErrorNegativeControl(_EditFsTestCase):
    """``CI='false'`` does NOT trigger the CI mode
    usage error; the interactive flow path is taken instead.

    This is the negative control for the CI mode tests: it pins the contract that
    only a case-insensitive match on ``'true'`` rejects a no-flag
    invocation. Any other value (including the literal ``'false'``)
    selects the interactive branch, which is what keeps the new error
    scoped to the case where prompting is genuinely impossible rather
    than making ``edit`` require a flag everywhere.

    The differentiating signal is whether ``builtins.input`` is
    called during the run. The CI mode branch never prompts (covered
    by the tests above); the interactive flow always calls
    ``input`` at least once (the multi-select prompt). Driving the run
    with a stub that returns the empty string for the first call lets
    the orchestrator land on the ``"No changes."`` exit and proves the
    interactive branch was selected.
    """

    _APP_NAME = 'my-app'

    def setUp(self):
        super().setUp()
        self._write_config(f'{{"name": "{self._APP_NAME}"}}')

    def test_ci_false_takes_interactive_edit_flow_path(self):
        cmd = EditCommand(_make_session())
        stdout = io.StringIO()
        stub = _StubInputFn([''])
        with (
            patch.dict(
                os.environ,
                {'CI': 'false'},
                clear=False,
            ),
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient',
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials',
            ),
            patch(
                'builtins.input',
                side_effect=stub,
            ) as real_input,
            patch(
                'sys.stdout',
                stdout,
            ),
            patch('sys.stderr'),
        ):
            api = mock_client_cls.return_value
            api.get_app.return_value = _full_interactive_app_fixture()
            api.update_app.return_value = {}
            rc = cmd._run_main(_make_parsed_args(), _make_parsed_globals())

        # Interactive path was selected — the multi-select prompt
        # fired exactly once. (The CI display fallback path never
        # calls ``input``.)
        self.assertEqual(real_input.call_count, 1)
        # Empty selection → ``"No changes."`` → no
        # ``UpdateApp`` request.
        self.assertEqual(rc, 0)
        api.update_app.assert_not_called()
        self.assertIn('No changes.', stdout.getvalue())


# ----------------------------------------------------------------------
# CI mode rejection precedes every service failure mode.
# ----------------------------------------------------------------------


class TestCiNoFlagUsageErrorPrecedesService(_CiNoFlagUsageErrorTestCase):
    """The previous display fallback called ``GetApp``, so it had
    two failure modes of its own: a 404 (RC 249) and any other
    service error (RC 255). Rejecting the invocation client-side
    removes both — the caller now gets the same RC 252 telling them
    to pass a flag whether or not the app exists and whether or
    not the service is healthy.

    These cases arm ``get_app`` to fail and assert the failure is
    never reached, which is a stronger statement than
    ``assert_not_called()`` alone: if a future change reintroduces a
    ``GetApp`` call on this path, the armed side effect surfaces
    as a changed RC rather than passing silently.
    """

    def _drive_with_failing_get_app(self, side_effect=None, return_value=None):
        cmd = EditCommand(_make_session())
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.dict(
                os.environ,
                {'CI': 'true'},
                clear=False,
            ),
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient',
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials',
            ),
            patch(
                'builtins.input',
                side_effect=AssertionError(
                    'no prompt may be issued when CI mode is active'
                ),
            ),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            api = mock_client_cls.return_value
            if side_effect is not None:
                api.get_app.side_effect = side_effect
            else:
                api.get_app.return_value = return_value
            rc = cmd._run_main(_make_parsed_args(), _make_parsed_globals())
        return rc, stderr.getvalue()

    def test_missing_app_still_reports_the_usage_error(self):
        # The usage error wins: the command never asks the service
        # anything, so a missing app is not reported.
        rc, stderr = self._drive_with_failing_get_app(return_value=None)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('No settings to update', stderr)
        self.assertNotIn('does not exist', stderr)

    def test_service_error_still_reports_the_usage_error(self):
        # The service is never called, so the caller is told what they
        # actually did wrong instead of an unrelated service failure.
        rc, stderr = self._drive_with_failing_get_app(
            side_effect=AmplifyError('boom'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('No settings to update', stderr)
        self.assertNotIn('boom', stderr)


class TestFirewallWebAcl(_EditFsTestCase):
    """``--firewall-web-acl`` association / disassociation via the dedicated
    AssociateWebACL / DisassociateWebACL operations.

    The firewall web ACL lives on separate service operations from
    UpdateApp. The flag is settable (its presence selects the update
    path), and the command resolves the app ARN via GetApp
    before the web ACL call.
    """

    _ACL = 'arn:aws:wafv2:us-east-1:123456789012:global/webacl/My/abc'
    _APP = {
        'AppName': 'my-app',
        'AppArn': 'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app',
    }

    def _run(self, parsed_args):
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.'
                'validate_aws_credentials'
            ),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            api = mock_client_cls.return_value
            api.get_app.return_value = dict(self._APP)
            api.update_app.return_value = {}
            api.associate_web_acl.return_value = {}
            api.disassociate_web_acl.return_value = {'WebAclArn': self._ACL}
            rc = cmd._run_main(parsed_args, _make_parsed_globals())
        return rc, api, stdout.getvalue(), stderr.getvalue()

    def test_firewall_web_acl_flag_alone_selects_update_path(self):
        rc, api, _, _ = self._run(
            _make_parsed_args(firewall_web_acl=self._ACL)
        )
        self.assertEqual(rc, 0)
        api.update_app.assert_not_called()

    def test_associate_passes_app_arn_and_acl(self):
        rc, api, stdout, _ = self._run(
            _make_parsed_args(firewall_web_acl=self._ACL)
        )
        self.assertEqual(rc, 0)
        api.associate_web_acl.assert_called_once_with(
            self._APP['AppArn'],
            self._ACL,
        )
        api.disassociate_web_acl.assert_not_called()
        self.assertIn('association requested', stdout)
        self.assertIn(self._ACL, stdout)

    def test_empty_string_disassociates(self):
        rc, api, stdout, _ = self._run(_make_parsed_args(firewall_web_acl=''))
        self.assertEqual(rc, 0)
        api.disassociate_web_acl.assert_called_once_with(
            self._APP['AppArn'],
        )
        api.associate_web_acl.assert_not_called()
        self.assertIn('removal requested', stdout)

    def test_disassociate_does_not_claim_removal_is_done(self):
        # The app stays DISASSOCIATING for about a minute after the call,
        # so the output must not report the removal as finished.
        rc, _, stdout, _ = self._run(_make_parsed_args(firewall_web_acl=''))
        self.assertEqual(rc, 0)
        self.assertNotIn('association removed', stdout)
        self.assertNotIn('\u2713', stdout)
        self.assertIn('app get', stdout)

    def test_disassociate_warns_detached_web_acl_is_billed(self):
        # Disassociating does not delete the web ACL, which stays in the
        # account under standard AWS WAF pricing.
        self._APP = dict(
            self._APP,
            WafConfigs=[{'WebAclArn': self._ACL}],
        )
        rc, api, stdout, stderr = self._run(
            _make_parsed_args(firewall_web_acl='')
        )
        self.assertEqual(rc, 0)
        # A stderr note, like app delete's note about integrations.
        self.assertIn(f'Note: web ACL {self._ACL} was not deleted', stderr)
        self.assertTrue(stderr.startswith('\nNote: '), stderr)
        self.assertIn('standard AWS WAF pricing', stderr)
        self.assertIn("Run 'aws wafv2 delete-web-acl'", stderr)
        self.assertNotIn('was not deleted', stdout)
        api.disassociate_web_acl.assert_called_once()

    def test_disassociate_warns_even_when_web_acl_unknown(self):
        rc, _, _, stderr = self._run(_make_parsed_args(firewall_web_acl=''))
        self.assertEqual(rc, 0)
        self.assertIn('Note: your web ACL was not deleted', stderr)

    def test_associate_does_not_print_pricing_note(self):
        _, _, stdout, stderr = self._run(
            _make_parsed_args(firewall_web_acl=self._ACL)
        )
        self.assertNotIn('was not deleted', stdout + stderr)

    def test_associate_points_to_status_while_associating(self):
        # The app stays ASSOCIATING for about a minute after the call.
        rc, _, stdout, _ = self._run(
            _make_parsed_args(firewall_web_acl=self._ACL)
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('\u2713', stdout)
        self.assertIn('app get', stdout)

    def test_resolves_app_arn_via_get_app(self):
        rc, api, _, _ = self._run(
            _make_parsed_args(firewall_web_acl=self._ACL)
        )
        self.assertEqual(rc, 0)
        api.get_app.assert_called_once_with('my-app')

    def test_combined_with_build_flag_runs_update_then_web_acl(self):
        rc, api, stdout, _ = self._run(
            _make_parsed_args(
                build_command='npm run build', firewall_web_acl=self._ACL
            )
        )
        self.assertEqual(rc, 0)
        api.update_app.assert_called_once()
        api.associate_web_acl.assert_called_once()
        # UpdateApp confirmation precedes the firewall confirmation.
        self.assertLess(
            stdout.index('App updated'),
            stdout.index('association requested'),
        )

    def test_web_acl_failure_after_update_reports_partial_success(self):
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.'
                'validate_aws_credentials'
            ),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            api = mock_client_cls.return_value
            api.get_app.return_value = dict(self._APP)
            api.update_app.return_value = {}
            api.associate_web_acl.side_effect = AmplifyError('wrong region')
            rc = cmd._run_main(
                _make_parsed_args(
                    build_command='npm run build', firewall_web_acl=self._ACL
                ),
                _make_parsed_globals(),
            )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        # Build settings were applied and confirmed on stdout.
        self.assertIn('App updated', stdout.getvalue())
        # The firewall error is surfaced on stderr with a partial-success note.
        err = stderr.getvalue()
        self.assertIn('wrong region', err)
        self.assertIn('other app settings were updated', err)

    def test_web_acl_only_failure_is_not_annotated_as_partial(self):
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.'
                'validate_aws_credentials'
            ),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            api = mock_client_cls.return_value
            api.get_app.return_value = dict(self._APP)
            api.associate_web_acl.side_effect = AmplifyError('wrong region')
            rc = cmd._run_main(
                _make_parsed_args(firewall_web_acl=self._ACL),
                _make_parsed_globals(),
            )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        err = stderr.getvalue()
        self.assertIn('wrong region', err)
        self.assertNotIn('other app settings were updated', err)

    def test_app_not_found_on_web_acl_path_raises(self):
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())
        stderr = io.StringIO()
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.'
                'validate_aws_credentials'
            ),
            patch('sys.stdout'),
            patch('sys.stderr', stderr),
        ):
            api = mock_client_cls.return_value
            api.get_app.return_value = None
            rc = cmd._run_main(
                _make_parsed_args(firewall_web_acl=self._ACL),
                _make_parsed_globals(),
            )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        api.associate_web_acl.assert_not_called()
        self.assertIn('does not exist', stderr.getvalue())

    # The service's own shape check (global scope only), made before any
    # call.
    _NOT_GLOBAL_WEB_ACL_ARNS = (
        'not-an-arn',
        'My-web-acl',
        'arn:aws:wafv2:us-east-1:123456789012:regional/webacl/My/abc',
        'arn:aws:wafv2:us-east-1:123456789012:global/webacl/My',
        'arn:aws:wafv2:us-east-1:123456789012:global/webacl/My/abc/extra',
        'arn:aws:wafv2:us-east-1:123456789012:global/webacl//abc',
        'arn:aws:wafv2:us-east-1:123456789012:global/ipset/My/abc',
        'arn:aws:waf:us-east-1:123456789012:global/webacl/My/abc',
        'arn:other:wafv2:us-east-1:123456789012:global/webacl/My/abc',
        'arn:aws:wafv2::123456789012:global/webacl/My/abc',
        'arn:aws:wafv2:us-east-1::global/webacl/My/abc',
        'aws:wafv2:us-east-1:123456789012:global/webacl/My/abc',
        # The parser's own cases: five segments, and six that do not
        # start with 'arn'.
        'arn:aws:wafv2:us-east-1:123456789012',
        'xxx:aws:wafv2:us-east-1:123456789012:global/webacl/n/i',
        # A region, account, name or id of only spaces is blank.
        'arn:aws:wafv2: :123456789012:global/webacl/My/abc',
        'arn:aws:wafv2:us-east-1: :global/webacl/My/abc',
        'arn:aws:wafv2:us-east-1:123456789012:global/webacl/ /abc',
        'arn:aws:wafv2:us-east-1:123456789012:global/webacl/My/ ',
    )

    def test_not_a_global_web_acl_arn_fails_before_any_call(self):
        for arn in self._NOT_GLOBAL_WEB_ACL_ARNS:
            with self.subTest(arn=arn):
                rc, api, stdout, stderr = self._run(
                    _make_parsed_args(
                        build_command='npm run build', firewall_web_acl=arn
                    )
                )
                self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                self.assertEqual(api.method_calls, [])
                self.assertEqual(stdout, '')

    def test_not_a_global_web_acl_arn_names_the_flag_and_the_shape(self):
        rc, _, _, stderr = self._run(
            _make_parsed_args(firewall_web_acl='not-an-arn')
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            "--firewall-web-acl: 'not-an-arn' is not the ARN of a global "
            '(CloudFront-scope) web ACL.',
            stderr,
        )
        self.assertIn(
            'arn:aws:wafv2:us-east-1:<account-id>:global/webacl/<name>/<id>',
            stderr,
        )
        self.assertNotIn('WebACLArn', stderr)

    def test_any_global_web_acl_arn_the_service_accepts_is_sent(self):
        for arn in (
            'arn:aws:wafv2:us-east-1:123456789012:global/webacl/My/abc',
            'arn:aws-cn:wafv2:us-east-1:123456789012:global/webacl/My/abc',
            # The parser splits on the first five colons only, so a
            # colon after them stays in the resource part.
            'arn:aws:wafv2:us-east-1:123456789012:global/webacl/My:x/abc',
        ):
            with self.subTest(arn=arn):
                rc, api, _, _ = self._run(
                    _make_parsed_args(firewall_web_acl=arn)
                )
                self.assertEqual(rc, 0)
                api.associate_web_acl.assert_called_once_with(
                    self._APP['AppArn'],
                    arn,
                )


# ----------------------------------------------------------------------
# --git / --git-branch
# ----------------------------------------------------------------------


def _git_app(url='https://github.com/acme/app', owner=None):
    """A GetApp response for an app connected to a repository.

    ``owner`` populates ``GitLabSource.Owner`` — the credential holder
    whose stored token the service uses for token lookup. The union
    member follows the provider, as it does on the wire: only
    ``GitLabSource`` declares ``Owner``. GetApp carries no production
    branch; see ``_production_env_summary``.
    """
    git_source = {'RepositoryUrl': url}
    if owner is not None:
        git_source['Owner'] = owner
    member = 'GitLabSource' if is_gitlab_url(url) else 'GitHubSource'
    return {
        'AppName': 'my-app',
        'SourceConfig': {member: git_source},
    }


def _production_env_summary(branch='main'):
    """The ListEnvironments entry that holds the app's production branch.

    The app stores no production branch: it is the single branch the
    PRODUCTION environment tracks.
    """
    return {
        'AppName': 'my-app',
        'EnvironmentName': 'production',
        'Type': 'PRODUCTION',
        'SourceConfig': {'GitSource': {'BranchMatchPatterns': [branch]}},
    }


def _unconnected_app():
    """A GetApp response for an app with no repository."""
    return {'AppName': 'my-app'}


def _env_summary(name, patterns=None):
    """A ListEnvironments entry; *patterns* None means it tracks nothing."""
    summary = {'AppName': 'my-app', 'EnvironmentName': name}
    if patterns is not None:
        summary['SourceConfig'] = {
            'GitSource': {'BranchMatchPatterns': list(patterns)},
        }
    return summary


def _list_repositories_mock(
    parsed_args, repositories=None, default_branch='main'
):
    """A ListRepositories mock for the GitHub installation check.

    *repositories* is a list of ``owner/name`` paths or an exception to
    raise. None covers the ``--git`` repository, so the check passes.
    Every entry reports *default_branch* as ``DefaultBranch``.
    """
    if repositories is None:
        repositories = []
        git = getattr(parsed_args, 'git', None)
        if isinstance(git, str) and git.strip():
            url = normalize_git_url(git.strip())
            repository = (
                _github_repository(url) if is_github_url(url) else None
            )
            if repository:
                repositories = ['/'.join(repository)]
    if isinstance(repositories, BaseException):
        return MagicMock(side_effect=repositories)
    return MagicMock(
        return_value={
            'Repositories': [
                {'RepositoryPath': p, 'DefaultBranch': default_branch}
                for p in repositories
            ],
        }
    )


def _git_wire_error(case):
    """The ClientError UpdateApp returns for a git failure.

    The codes and messages are the service's:
    'access-denied' is GIT_REPO_ACCESS_DENIED (an account is connected for
    the owner but can't reach the repository, e.g. a GitHub App scoped to
    other repositories), 'not-connected' is GIT_CONNECTION_NOT_FOUND.
    Assigned to the botocore client, so AmplifyApiClient translates it as
    it would a real response.
    """
    code, status, message = {
        'access-denied': (
            'AccessDeniedException',
            403,
            'The repository does not exist or we do not have permissions to '
            'the specified repository. Verify your repository and its '
            'permissions and try again.',
        ),
        'not-connected': (
            'ValidationException',
            400,
            'The Git account is not connected for use. Check the app in '
            'your account and try again.',
        ),
    }[case]
    return ClientError(
        {
            'Error': {'Code': code, 'Message': message},
            'ResponseMetadata': {'HTTPStatusCode': status},
        },
        'UpdateApp',
    )


class TestResolveGitSettings(unittest.TestCase):
    """``_resolve_git_settings`` maps the two flags onto update kwargs.

    UpdateApp's git members carry only the repository (and GitLab
    ``Owner``); the production branch is the branch the production
    environment tracks, so the stored branch is read from there and the
    returned ``production_branch`` drives the environment sync.
    """

    def setUp(self):
        self.api = MagicMock()
        self.api.get_app.return_value = _git_app()
        self.api.list_environments.return_value = [
            _production_env_summary('main'),
        ]

    def _resolve(self, git=None, branch=None, ci_mode=False):
        return _resolve_git_settings(
            self.api,
            'my-app',
            git,
            branch,
            ci_mode,
        )

    # -- no-op ----------------------------------------------------------

    def test_neither_flag_returns_empty(self):
        self.assertEqual(self._resolve(), {})

    def test_neither_flag_reads_nothing(self):
        self._resolve()
        self.assertEqual(self.api.get_app.call_count, 0)

    # -- connecting / changing a repository -----------------------------

    def test_git_url_forwarded(self):
        fields = self._resolve(git='https://github.com/acme/new')
        self.assertEqual(fields['git_source'], 'https://github.com/acme/new')

    def test_git_alone_with_the_stored_repository_keeps_its_branch(self):
        # The stored branch is the one the production environment tracks.
        self.api.list_environments.return_value = [
            _env_summary('preview', ['*', '!trunk']),
            _production_env_summary('trunk'),
        ]
        fields = self._resolve(git='https://github.com/acme/app.git')
        self.assertEqual(fields['production_branch'], 'trunk')
        self.assertNotIn(_BRANCH_SOURCE, fields)
        self.api.list_environments.assert_called_once_with('my-app')

    def test_same_repository_with_a_wildcard_production_uses_default(self):
        # A pattern names no single branch, so it can't be kept.
        production = _production_env_summary()
        production['SourceConfig']['GitSource']['BranchMatchPatterns'] = [
            'release/*',
        ]
        self.api.list_environments.return_value = [production]
        self.api.find_git_repository.return_value = {
            'RepositoryPath': 'acme/app',
            'DefaultBranch': 'develop',
        }
        fields = self._resolve(git='https://github.com/acme/app')
        self.assertEqual(fields['production_branch'], 'develop')
        self.assertEqual(fields[_BRANCH_SOURCE], _BRANCH_FROM_DEFAULT)

    def test_git_alone_with_a_new_repository_uses_its_default_branch(self):
        # The stored 'trunk' may not exist in the new repository.
        self.api.list_environments.return_value = [
            _production_env_summary('trunk'),
        ]
        self.api.find_git_repository.return_value = {
            'RepositoryPath': 'acme/new',
            'DefaultBranch': 'develop',
        }
        fields = self._resolve(git='https://github.com/acme/new')
        self.assertEqual(fields['production_branch'], 'develop')
        self.assertEqual(fields[_BRANCH_SOURCE], _BRANCH_FROM_DEFAULT)
        # The GitHub coverage check's lookup is reused, not repeated.
        self.api.find_git_repository.assert_called_once_with(
            'github',
            'acme',
            'acme/new',
        )
        # A different repository has no stored branch worth reading.
        self.api.list_environments.assert_not_called()

    def test_explicit_branch_wins_over_the_default_branch(self):
        self.api.find_git_repository.return_value = {
            'RepositoryPath': 'acme/new',
            'DefaultBranch': 'develop',
        }
        fields = self._resolve(
            git='https://github.com/acme/new',
            branch='release',
        )
        self.assertEqual(fields['production_branch'], 'release')
        self.assertNotIn(_BRANCH_SOURCE, fields)

    def test_unreadable_default_branch_falls_back_to_main(self):
        self.api.list_environments.return_value = [
            _production_env_summary('trunk'),
        ]
        self.api.find_git_repository.return_value = None
        fields = self._resolve(git='https://github.com/acme/new')
        self.assertEqual(fields['production_branch'], 'main')
        self.assertEqual(fields[_BRANCH_SOURCE], _BRANCH_FROM_FALLBACK)

    def test_gitlab_default_branch_is_read_for_the_resolved_account(self):
        self.api.list_git_accounts.return_value = [{'Username': 'group'}]
        self.api.find_git_repository.return_value = {
            'RepositoryPath': 'group/sub/app',
            'DefaultBranch': 'master',
        }
        fields = self._resolve(git='https://gitlab.com/group/sub/app')
        self.assertEqual(fields['production_branch'], 'master')
        self.assertEqual(fields['git_owner'], 'group')
        self.api.find_git_repository.assert_called_once_with(
            'gitlab',
            'group',
            'group/sub/app',
        )

    def test_default_branch_production_refuses_is_rejected(self):
        self.api.find_git_repository.return_value = {
            'RepositoryPath': 'acme/new',
            'DefaultBranch': 'feat+x',
        }
        with self.assertRaises(ValidationError) as ctx:
            self._resolve(git='https://github.com/acme/new')
        self.assertIn(
            "can't track the branch 'feat+x' (the repository's default "
            "branch).",
            str(ctx.exception),
        )
        self.assertIn('Pass --git-branch', str(ctx.exception))

    def test_git_on_unconnected_app_defaults_branch_to_main(self):
        # Matches the default amplifygen3 app create applies.
        self.api.get_app.return_value = _unconnected_app()
        fields = self._resolve(git='https://github.com/acme/app')
        self.assertEqual(fields['production_branch'], 'main')

    def test_scp_style_ssh_url_normalized_to_https(self):
        # Both HTTPS and SSH are accepted; SSH is normalized rather than
        # rejected, matching amplifygen3 app create.
        fields = self._resolve(git='git@github.com:acme/app.git')
        self.assertEqual(
            fields['git_source'],
            'https://github.com/acme/app.git',
        )

    def test_ssh_protocol_url_normalized_to_https(self):
        fields = self._resolve(git='ssh://git@github.com/acme/app.git')
        self.assertEqual(
            fields['git_source'],
            'https://github.com/acme/app.git',
        )

    def test_https_url_passes_through_unchanged(self):
        fields = self._resolve(git='https://github.com/acme/app.git')
        self.assertEqual(
            fields['git_source'],
            'https://github.com/acme/app.git',
        )

    def test_github_page_url_is_sent_in_the_form_update_app_accepts(self):
        # UpdateApp rejects .../tree/main as "not a supported format".
        fields = self._resolve(git='https://github.com/acme/new/tree/main')
        self.assertEqual(fields['git_source'], 'https://github.com/acme/new')
        self.api.find_git_repository.assert_called_once_with(
            'github',
            'acme',
            'acme/new',
        )

    def test_gitlab_page_url_is_sent_in_the_form_update_app_accepts(self):
        # UpdateApp would read .../-/tree/main as owner grp/sub/app/-/tree
        # and repository main.
        self.api.list_git_accounts.return_value = [{'Username': 'grp'}]
        fields = self._resolve(
            git='https://gitlab.com/grp/sub/app/-/tree/main',
            branch='main',
        )
        self.assertEqual(
            fields['git_source'],
            'https://gitlab.com/grp/sub/app',
        )
        self.assertEqual(fields['git_owner'], 'grp')

    def test_github_url_without_a_repository_is_rejected_before_reads(self):
        with self.assertRaises(ValidationError) as ctx:
            self._resolve(git='https://github.com/acme', branch='main')
        self.assertIn(
            'Pass --git https://github.com/<owner>/<repo>.',
            str(ctx.exception),
        )
        self.api.find_git_repository.assert_not_called()
        self.api.get_app.assert_not_called()

    def test_dot_resolves_from_local_remote(self):
        with patch(
            'awscli.customizations.amplifygen3.app.edit.resolve_asset_source',
            return_value={
                'type': 'git',
                'git_url': 'https://github.com/acme/local',
            },
        ) as mock_resolve:
            fields = self._resolve(git='.')
        mock_resolve.assert_called_once()
        self.assertEqual(
            fields['git_source'],
            'https://github.com/acme/local',
        )

    def test_both_flags_forwarded_without_reading_app(self):
        # Nothing needs carrying forward, so the read is skipped.
        fields = self._resolve(
            git='https://github.com/acme/app',
            branch='release',
        )
        self.assertEqual(fields['production_branch'], 'release')
        self.assertEqual(self.api.get_app.call_count, 0)

    # -- branch-only edits ----------------------------------------------

    def test_branch_alone_returns_only_the_branch(self):
        # The repository is unchanged and UpdateApp carries no branch, so
        # nothing goes to UpdateApp: no git_source, no git_owner.
        self.api.get_app.return_value = _git_app(
            url='https://github.com/acme/kept',
        )
        fields = self._resolve(branch='release')
        self.assertEqual(fields, {'production_branch': 'release'})

    def test_branch_alone_rejects_a_branch_production_refuses(self):
        with self.assertRaises(ValidationError) as ctx:
            self._resolve(branch='feat+x')
        self.assertIn("can't track the branch 'feat+x'", str(ctx.exception))

    def test_branch_alone_on_unconnected_app_raises(self):
        self.api.get_app.return_value = _unconnected_app()
        with self.assertRaises(AmplifyError) as ctx:
            self._resolve(branch='release')
        self.assertIn('not connected to a git repository', str(ctx.exception))

    def test_branch_alone_does_not_resolve_gitlab_owner(self):
        # Re-resolving on a branch-only edit would pop an account picker
        # for no reason.
        self.api.get_app.return_value = _git_app(
            url='https://gitlab.com/acme/app',
        )
        with patch(
            'awscli.customizations.amplifygen3.app.edit.resolve_gitlab_owner',
        ) as mock_owner:
            self._resolve(branch='release')
        self.assertEqual(mock_owner.call_count, 0)

    def test_branch_alone_on_gitlab_sends_no_owner(self):
        # No SourceConfig is sent on a branch-only edit, so the stored
        # owner has nothing to accompany.
        self.api.get_app.return_value = _git_app(
            url='https://gitlab.com/group/sub/app',
            owner='someuser',
        )
        fields = self._resolve(branch='release')
        self.assertNotIn('git_owner', fields)

    def test_branch_alone_omits_owner_when_none_stored(self):
        # A GitHub-connected app has no Owner; sending an empty one would be
        # meaningless.
        self.api.get_app.return_value = _git_app(
            url='https://github.com/acme/app',
        )
        fields = self._resolve(branch='release')
        self.assertNotIn('git_owner', fields)

    def test_changing_repository_re_derives_owner_not_carries_it(self):
        # A new repository may need a different credential holder, so the
        # stored owner must NOT leak onto a changed URL.
        self.api.get_app.return_value = _git_app(
            url='https://gitlab.com/group/old',
            owner='olduser',
        )
        with patch(
            'awscli.customizations.amplifygen3.app.edit.resolve_gitlab_owner',
            return_value='newuser',
        ):
            fields = self._resolve(git='https://gitlab.com/group/new')
        self.assertEqual(fields['git_owner'], 'newuser')

    def test_changing_gitlab_app_to_github_drops_stored_owner(self):
        # The GitLab credential holder does not apply to a GitHub repo.
        self.api.get_app.return_value = _git_app(
            url='https://gitlab.com/group/app',
            owner='olduser',
        )
        fields = self._resolve(git='https://github.com/acme/app')
        self.assertNotIn('git_owner', fields)

    # -- removing the git integration -----------------------------------

    def test_empty_git_removes_integration(self):
        # '' is the sentinel the API client turns into NoSource.
        self.assertEqual(self._resolve(git=''), {'git_source': ''})

    def test_whitespace_only_git_removes_integration(self):
        self.assertEqual(self._resolve(git='   '), {'git_source': ''})

    def test_removal_reads_nothing(self):
        # There is no stored value to carry forward.
        self._resolve(git='')
        self.assertEqual(self.api.get_app.call_count, 0)

    def test_removal_carries_no_branch(self):
        fields = self._resolve(git='')
        self.assertNotIn('production_branch', fields)

    def test_removal_with_branch_rejected(self):
        # SourceConfig is a union: NoSource cannot carry a branch.
        with self.assertRaises(AmplifyError) as ctx:
            self._resolve(git='', branch='release')
        self.assertIn('cannot be combined with', str(ctx.exception))

    def test_removal_resolves_no_gitlab_owner(self):
        with patch(
            'awscli.customizations.amplifygen3.app.edit.resolve_gitlab_owner',
        ) as mock_owner:
            fields = self._resolve(git='')
        self.assertEqual(mock_owner.call_count, 0)
        self.assertNotIn('git_owner', fields)

    # -- rejected inputs ------------------------------------------------

    def test_empty_branch_rejected(self):
        with self.assertRaises(AmplifyError) as ctx:
            self._resolve(branch='')
        self.assertIn('non-empty branch name', str(ctx.exception))

    def test_whitespace_only_branch_rejected_like_empty(self):
        with self.assertRaises(AmplifyError) as ctx:
            self._resolve(branch='   ')
        self.assertIn('non-empty branch name', str(ctx.exception))

    # -- inputs are stripped once, before both validation and the wire ---

    def test_branch_is_stripped_before_forwarding(self):
        # The value validated and the value forwarded must be the same
        # one: a padded branch name matches no real branch.
        fields = self._resolve(branch='  release  ')
        self.assertEqual(fields['production_branch'], 'release')

    def test_branch_supplied_with_git_is_stripped(self):
        fields = self._resolve(
            git='https://github.com/acme/app',
            branch='  release  ',
        )
        self.assertEqual(fields['production_branch'], 'release')

    def test_padded_git_url_is_stripped(self):
        fields = self._resolve(git='  https://github.com/acme/app  ')
        self.assertEqual(
            fields['git_source'],
            'https://github.com/acme/app',
        )

    def test_padded_dot_still_resolves_from_local_remote(self):
        # Unstripped, ' . ' would miss the infer-from-local-remotes
        # shortcut and be treated as a repository URL.
        with patch(
            'awscli.customizations.amplifygen3.app.edit.resolve_asset_source',
            return_value={
                'type': 'git',
                'git_url': 'https://github.com/acme/local',
            },
        ) as mock_resolve:
            fields = self._resolve(git='  .  ')
        mock_resolve.assert_called_once()
        self.assertEqual(mock_resolve.call_args.args[0], '.')
        self.assertEqual(
            fields['git_source'],
            'https://github.com/acme/local',
        )

    def test_missing_app_raises(self):
        self.api.get_app.return_value = None
        with self.assertRaises(AmplifyError) as ctx:
            self._resolve(git='https://github.com/acme/app')
        self.assertIn('does not exist', str(ctx.exception))

    # -- GitLab owner ---------------------------------------------------

    def test_gitlab_url_resolves_owner(self):
        with patch(
            'awscli.customizations.amplifygen3.app.edit.resolve_gitlab_owner',
            return_value='someuser',
        ) as mock_owner:
            fields = self._resolve(git='https://gitlab.com/group/sub/app')
        mock_owner.assert_called_once()
        self.assertEqual(fields['git_owner'], 'someuser')

    def test_github_url_resolves_no_owner(self):
        fields = self._resolve(git='https://github.com/acme/app')
        self.assertNotIn('git_owner', fields)


class TestGitFlagsWireBody(_EditFsTestCase):
    """The git flags serialize into ``SourceConfig.GitSource`` and batch
    into the same ``UpdateApp`` call as the build settings.

    Only the botocore client's ``update_app`` is mocked, so the real
    ``AmplifyApiClient.update_app`` builds the asserted body.
    """

    def _drive(
        self,
        parsed_args,
        get_app_return=None,
        update_side_effect=None,
        gitlab_accounts=None,
        github_repositories=None,
    ):
        """*github_repositories* is what ListRepositories returns: a list
        of ``owner/name`` paths, or an exception to raise. By default it
        covers the ``--git`` repository, so the GitHub check passes. The
        mock is kept as ``self.list_repositories``.

        ListEnvironments returns production and preview tracking
        branches, so a disconnect clears both. Its mock is kept as
        ``self.list_environments`` and UpdateEnvironment's as
        ``self.update_environment``.
        """
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())
        mock_update_app = MagicMock(
            return_value={},
            side_effect=update_side_effect,
        )
        self.list_repositories = _list_repositories_mock(
            parsed_args,
            github_repositories,
        )
        self.list_environments = MagicMock(
            return_value={
                'Environments': [
                    _production_env_summary('main'),
                    _env_summary('preview', ['*', '!main']),
                ]
            }
        )
        self.update_environment = MagicMock(return_value={})
        original_init = AmplifyApiClient.__init__

        def _patched_init(self_inner, *args, **kwargs):
            original_init(self_inner, *args, **kwargs)
            self_inner._client.update_app = mock_update_app
            self_inner._client.list_repositories = self.list_repositories
            self_inner._client.list_environments = self.list_environments
            self_inner._client.update_environment = self.update_environment
            # The region the command ran in: the console links are to it.
            self_inner._client.meta.region_name = 'us-east-2'
            # A connected GitLab account lets owner resolution succeed so
            # the failure lands on UpdateApp rather than earlier.
            self_inner.list_git_accounts = MagicMock(
                return_value=gitlab_accounts or []
            )

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials',
            ),
            patch.object(
                AmplifyApiClient,
                'get_app',
                return_value=(
                    _git_app() if get_app_return is None else get_app_return
                ),
            ),
            patch.object(
                AmplifyApiClient,
                '__init__',
                _patched_init,
            ),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            rc = cmd._run_main(parsed_args, _make_parsed_globals())
        return rc, mock_update_app, stdout.getvalue(), stderr.getvalue()

    def test_git_alone_sends_git_source(self):
        rc, mock_send, _, _ = self._drive(
            _make_parsed_args(git='https://github.com/acme/app'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            _captured_wire_body(mock_send),
            {
                'SourceConfig': {
                    'GitHubSource': {
                        'RepositoryUrl': 'https://github.com/acme/app',
                    },
                },
            },
        )

    def _environment_patterns(self):
        """``{environment: BranchMatchPatterns}`` sent to UpdateEnvironment."""
        return {
            c.kwargs['EnvironmentName']: c.kwargs['SourceConfig']['GitSource'][
                'BranchMatchPatterns'
            ]
            for c in self.update_environment.call_args_list
        }

    def test_git_and_branch_send_the_branch_to_the_environments(self):
        # UpdateApp's git member carries no ProductionBranch: the branch
        # is what the production environment tracks.
        rc, mock_send, _, _ = self._drive(
            _make_parsed_args(
                git='https://github.com/acme/app',
                git_branch='release',
            ),
        )
        self.assertEqual(rc, 0)
        git_source = _captured_wire_body(mock_send)['SourceConfig'][
            'GitHubSource'
        ]
        self.assertNotIn('ProductionBranch', git_source)
        self.assertEqual(
            self._environment_patterns(),
            {'production': ['release'], 'preview': ['*', '!release']},
        )

    def test_padded_branch_reaches_the_wire_stripped(self):
        # End-to-end guard: neither wire body may carry the padding.
        rc, mock_send, _, _ = self._drive(
            _make_parsed_args(
                git='  https://github.com/acme/app  ',
                git_branch='  release  ',
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            _captured_wire_body(mock_send)['SourceConfig']['GitHubSource'],
            {'RepositoryUrl': 'https://github.com/acme/app'},
        )
        self.assertEqual(
            self._environment_patterns()['production'],
            ['release'],
        )

    def test_branch_only_edit_sends_no_update_app(self):
        # The repository is unchanged and the app stores no branch, so a
        # branch-only edit is purely an environment change. Resending the
        # GitLab member (and its Owner) is not needed.
        rc, mock_send, stdout, _ = self._drive(
            _make_parsed_args(git_branch='release'),
            get_app_return=_git_app(
                url='https://gitlab.com/group/sub/app',
                owner='someuser',
            ),
        )
        self.assertEqual(rc, 0)
        mock_send.assert_not_called()
        self.assertEqual(
            self._environment_patterns(),
            {'production': ['release'], 'preview': ['*', '!release']},
        )
        self.assertNotIn('App updated', stdout)
        self.assertIn('Environment branches updated:', stdout)

    def test_branch_with_build_settings_updates_app_and_environments(self):
        rc, mock_send, _, _ = self._drive(
            _make_parsed_args(
                git_branch='release',
                build_command='npm run build',
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            _captured_wire_body(mock_send),
            {'Web': {'BuildConfig': {'BuildCommand': 'npm run build'}}},
        )
        self.assertEqual(
            self._environment_patterns()['production'],
            ['release'],
        )

    def test_gitlab_guidance_uses_the_connect_url(self):
        # The message names the console's connect page in the region the
        # command ran in. CI: no browser, and the console page is the link.
        with patch.dict(os.environ, {'CI': 'true'}):
            rc, _, _, stderr = self._drive(
                _make_parsed_args(git='https://gitlab.com/group/sub/app'),
                get_app_return=_git_app(
                    url='https://gitlab.com/group/sub/app',
                    owner='group',
                ),
                update_side_effect=GitConnectionError('not connected'),
                # The username must match the URL's first path segment
                # or resolve_gitlab_owner falls through to an account
                # picker, which would block on stdin.
                gitlab_accounts=[{'Username': 'group'}],
            )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn(
            "GitLab account 'group' can't access the repository "
            "'group/sub/app'.",
            stderr,
        )
        self.assertIn(git_connect_url('gitlab', 'us-east-2'), stderr)

    def test_git_batches_with_build_settings_in_one_call(self):
        rc, mock_send, _, _ = self._drive(
            _make_parsed_args(
                git='https://github.com/acme/app',
                build_command='npm run build',
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(mock_send.call_count, 1)
        body = _captured_wire_body(mock_send)
        self.assertIn('SourceConfig', body)
        self.assertEqual(
            body['Web']['BuildConfig'],
            {'BuildCommand': 'npm run build'},
        )

    def test_build_settings_alone_send_no_source_config(self):
        rc, mock_send, _, _ = self._drive(
            _make_parsed_args(build_command='npm run build'),
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('SourceConfig', _captured_wire_body(mock_send))

    def test_confirmation_lists_git_and_branch(self):
        _, _, stdout, _ = self._drive(
            _make_parsed_args(git='https://github.com/acme/app'),
        )
        self.assertIn('git: https://github.com/acme/app', stdout)
        self.assertIn('branch: main', stdout)

    def test_removal_sends_no_source_config_union_member(self):
        rc, mock_send, _, _ = self._drive(_make_parsed_args(git=''))
        self.assertEqual(rc, 0)
        self.assertEqual(
            _captured_wire_body(mock_send),
            {'SourceConfig': {'NoSource': {}}},
        )

    def test_removal_confirmation_states_blast_radius(self):
        # The service removes the webhook, so pushes stop
        # deploying, and the command then clears the environments'
        # branches, listing each one it cleared.
        _, _, stdout, _ = self._drive(_make_parsed_args(git=''))
        self.assertIn('removed', stdout)
        self.assertIn('local assets', stdout)
        self.assertIn('pushes to the repository no longer deploy', stdout)
        self.assertIn('Environment branches cleared:', stdout)
        self.assertIn('  - production: no longer tracks any branch', stdout)
        self.assertEqual(
            [
                c.kwargs['SourceConfig']
                for c in self.update_environment.call_args_list
            ],
            [{'NoSource': {}}, {'NoSource': {}}],
        )

    def test_removal_batches_with_build_settings(self):
        rc, mock_send, _, _ = self._drive(
            _make_parsed_args(git='', build_command='npm run build'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(mock_send.call_count, 1)
        body = _captured_wire_body(mock_send)
        self.assertEqual(body['SourceConfig'], {'NoSource': {}})
        self.assertEqual(
            body['Web']['BuildConfig'],
            {'BuildCommand': 'npm run build'},
        )

    def test_removal_with_branch_makes_no_wire_call(self):
        rc, mock_send, _, stderr = self._drive(
            _make_parsed_args(git='', git_branch='release'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(mock_send.call_count, 0)
        self.assertIn('cannot be combined with', stderr)

    def test_branch_on_unconnected_app_makes_no_wire_call(self):
        rc, mock_send, _, stderr = self._drive(
            _make_parsed_args(git_branch='release'),
            get_app_return=_unconnected_app(),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertEqual(mock_send.call_count, 0)
        self.assertIn('not connected to a git repository', stderr)

    def test_git_flag_selects_update_path_not_interactive(self):
        # A git flag alone must select the update path; the interactive
        # multi-select must never be reached.
        with patch(
            'awscli.customizations.amplifygen3.app.edit.'
            '_run_interactive_edit_flow',
        ) as mock_interactive:
            rc, mock_send, _, _ = self._drive(
                _make_parsed_args(git='https://github.com/acme/app'),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(mock_interactive.call_count, 0)
        self.assertEqual(mock_send.call_count, 1)


class TestInteractiveGitFields(_InteractiveEditFlowTestCase):
    """The interactive edit offers --git and --git-branch, resolved the
    same way as the flags: repository check, GitLab account menu, default
    branch, error wording and environment sync."""

    def _connected_app(self, url='https://github.com/acme/app'):
        app = _full_interactive_app_fixture()
        app['SourceConfig'] = _git_app(url=url)['SourceConfig']
        return app

    @staticmethod
    def _tracking(branch='main'):
        """configure_api hook: production tracks *branch*, which is where
        the app's production branch is read from."""

        def _configure(api):
            api.list_environments.return_value = [
                _production_env_summary(branch),
                _env_summary('preview', ['*', f'!{branch}']),
            ]

        return _configure

    def _select(self, fields, actions):
        """A fake select: picks the rows whose label is in *fields*, and
        answers each per-field prompt with the choice starting with
        ``actions[prompt]``. Records every (prompt, items) it sees."""
        seen = []

        def select_fn(prompt, items, multi=False, **kw):
            items = list(items)
            seen.append((prompt, items))
            if multi:
                return {row for row in items if row.split(':')[0] in fields}
            prefix = actions[prompt]
            return {next(i for i in items if i.startswith(prefix))}

        return select_fn, seen

    def test_picker_and_display_show_the_repository_and_branch(self):
        select_fn, seen = self._select(set(), {})
        rc, api, stdout, _, _ = self._drive_interactive(
            select_fn=select_fn,
            get_app_return=self._connected_app(),
            configure_api=self._tracking('main'),
        )
        self.assertEqual(rc, 0)
        api.list_environments.assert_called_once_with('my-app')
        rows = seen[0][1]
        self.assertTrue(
            any(
                r.startswith('--git:') and 'https://github.com/acme/app' in r
                for r in rows
            )
        )
        self.assertTrue(
            any(
                r.startswith('--git-branch:') and r.rstrip().endswith('main')
                for r in rows
            )
        )
        self.assertIn('git:', stdout)
        self.assertRegex(stdout, r'git-branch: +main\n')

    def test_switching_repository_uses_its_default_branch_and_moves_envs(self):
        select_fn, _ = self._select(
            {'--git'},
            {'--git:': 'Enter a repository URL'},
        )
        rc, api, stdout, stderr, _ = self._drive_interactive_with(
            select_fn,
            ['https://github.com/acme/other'],
            find={'RepositoryPath': 'acme/other', 'DefaultBranch': 'develop'},
        )
        self.assertEqual(rc, 0, stderr)
        kwargs = api.update_app.call_args.kwargs
        self.assertEqual(kwargs['git_source'], 'https://github.com/acme/other')
        # The branch is not an UpdateApp field; it moves the environments.
        self.assertNotIn('production_branch', kwargs)
        self.assertNotIn(_BRANCH_SOURCE, kwargs)
        self.assertEqual(api.update_environment.call_count, 2)
        self.assertEqual(
            api.update_environment.call_args_list[0].kwargs['git_branch'],
            ['develop'],
        )
        self.assertIn(
            "  - branch: develop (the repository's default branch)",
            stdout,
        )
        self.assertIn('Environment branches updated:', stdout)

    def test_branch_only_change(self):
        select_fn, _ = self._select(
            {'--git-branch'},
            {'--git-branch:': 'Enter a branch name'},
        )
        rc, api, _, stderr, _ = self._drive_interactive_with(
            select_fn,
            ['release'],
        )
        self.assertEqual(rc, 0, stderr)
        # Purely an environment change: the app stores no branch.
        api.update_app.assert_not_called()
        self.assertEqual(
            [
                (c.args, c.kwargs['git_branch'])
                for c in api.update_environment.call_args_list
            ],
            [
                (('my-app', 'production'), ['release']),
                (('my-app', 'preview'), ['*', '!release']),
            ],
        )

    def test_disconnect_skips_the_branch_prompt_and_clears_the_envs(self):
        select_fn, seen = self._select(
            {'--git', '--git-branch'},
            {'--git:': 'Disconnect'},
        )

        def _environments(api):
            api.list_environments.return_value = [
                _env_summary('production', ['main']),
                _env_summary('preview', ['*', '!main']),
            ]

        rc, api, stdout, _, _ = self._drive_interactive(
            select_fn=select_fn,
            get_app_return=self._connected_app(),
            configure_api=_environments,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(api.update_app.call_args.kwargs['git_source'], '')
        self.assertNotIn('--git-branch:', [prompt for prompt, _ in seen])
        self.assertEqual(
            [
                (c.args, c.kwargs)
                for c in api.update_environment.call_args_list
            ],
            [
                (('my-app', 'production'), {'git_branch': []}),
                (('my-app', 'preview'), {'git_branch': []}),
            ],
        )
        self.assertIn('pushes to the repository no longer deploy', stdout)
        self.assertIn('Environment branches cleared:', stdout)

    def test_disconnect_is_offered_only_when_connected(self):
        select_fn, seen = self._select(
            {'--git'},
            {'--git:': 'Keep current value'},
        )
        rc, _, stdout, _, _ = self._drive_interactive(
            select_fn=select_fn,
            get_app_return=_full_interactive_app_fixture(),
        )
        self.assertEqual(rc, 0)
        git_items = next(items for prompt, items in seen if prompt == '--git:')
        self.assertFalse(any(i.startswith('Disconnect') for i in git_items))
        self.assertIn('No changes.', stdout)

    def test_empty_entries_keep_the_current_values(self):
        select_fn, _ = self._select(
            {'--git', '--git-branch'},
            {
                '--git:': 'Enter a repository URL',
                '--git-branch:': 'Enter a branch name',
            },
        )
        rc, api, stdout, _, _ = self._drive_interactive_with(
            select_fn,
            ['', '   '],
        )
        self.assertEqual(rc, 0)
        api.update_app.assert_not_called()
        self.assertIn('No changes.', stdout)

    def test_repository_outside_the_installation_is_rejected(self):
        from awscli.customizations.amplifygen3.api import (
            GIT_REPOSITORY_ACCESS_DENIED,
        )

        select_fn, _ = self._select(
            {'--git'},
            {'--git:': 'Enter a repository URL'},
        )
        with patch(
            'awscli.customizations.amplifygen3.git._open_in_browser',
            return_value=False,
        ):
            rc, api, _, stderr, _ = self._drive_interactive_with(
                select_fn,
                ['https://github.com/example-org/test.git'],
                find=GitConnectionError(
                    'raw',
                    code=GIT_REPOSITORY_ACCESS_DENIED,
                ),
            )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        api.update_app.assert_not_called()
        self.assertIn(
            "Amplify can't access the GitHub repository "
            "'example-org/test'.",
            stderr,
        )

    def _drive_interactive_with(self, select_fn, inputs, find=None):
        """_drive_interactive on a connected GitHub app, with
        find_git_repository answering *find* (an entry or an exception).
        """

        def _configure(api):
            self._tracking('main')(api)
            if isinstance(find, BaseException):
                api.find_git_repository.side_effect = find
            else:
                api.find_git_repository.return_value = find

        return self._drive_interactive(
            select_fn=select_fn,
            input_responses=inputs,
            get_app_return=self._connected_app(),
            configure_api=_configure,
        )


class TestGitHubRepositoryCoverage(_EditFsTestCase):
    """--git with a GitHub repository needs the installation to cover it.

    UpdateApp only checks that the repository can be read, so it accepted
    a public repository the installation leaves out, and its pushes never
    deploy. The console only offers repositories from ListRepositories, and
    the CLI checks the same list before UpdateApp.
    """

    _drive = TestGitFlagsWireBody._drive
    _URL = 'https://github.com/example-org/test.git'

    def _edit(self, repositories, **extra):
        # CI, so no browser is opened from a unit test.
        with patch.dict(os.environ, {'CI': 'true'}):
            return self._drive(
                _make_parsed_args(git=self._URL, git_branch='main', **extra),
                github_repositories=repositories,
            )

    def test_repository_left_out_is_rejected_before_update_app(self):
        rc, mock_send, _, stderr = self._edit(['example-org/nextjs-sample'])
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(mock_send.call_count, 0)
        self.list_repositories.assert_called_once_with(
            Provider='GITHUB',
            Owner='example-org',
            MaxResults=50,
        )
        self.assertIn(
            "Amplify can't access the GitHub repository "
            "'example-org/test'.",
            stderr,
        )
        self.assertIn(
            "If the AWS Amplify GitHub App is installed on 'example-org', "
            'give it access to this repository',
            stderr,
        )

    def test_covered_repository_is_applied(self):
        rc, mock_send, _, _ = self._edit(
            ['example-org/nextjs-sample', 'example-org/test'],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(mock_send.call_count, 1)

    def test_unconnected_owner_is_rejected_before_update_app(self):
        error = ClientError(
            {
                'Error': {
                    'Code': 'GitConnectionDisconnectedException',
                    'Message': 'not connected',
                },
                'ResponseMetadata': {'HTTPStatusCode': 409},
            },
            'ListRepositories',
        )
        rc, mock_send, _, stderr = self._edit(error)
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(mock_send.call_count, 0)
        self.assertIn(
            "GitHub account 'example-org' is not connected to Amplify.",
            stderr,
        )

    def test_check_that_cannot_run_lets_update_app_decide(self):
        error = ClientError(
            {
                'Error': {
                    'Code': 'AccessDeniedException',
                    'Message': 'denied',
                },
                'ResponseMetadata': {'HTTPStatusCode': 403},
            },
            'ListRepositories',
        )
        rc, mock_send, _, _ = self._edit(error)
        self.assertEqual(rc, 0)
        self.assertEqual(mock_send.call_count, 1)

    def test_owner_flag_is_still_ignored_with_a_warning(self):
        rc, _, _, stderr = self._edit(
            ['example-org/test'],
            git_owner='someone',
        )
        self.assertEqual(rc, 0)
        self.assertIn(
            '--git-owner applies to GitLab repositories only.', stderr
        )

    def test_edits_that_keep_the_repository_make_no_check(self):
        # A branch-only edit keeps the stored repository, and a disconnect
        # has none to check.
        for args in (
            _make_parsed_args(git_branch='develop'),
            _make_parsed_args(git=''),
        ):
            with self.subTest(git=args.git):
                rc, _, _, _ = self._drive(args)
                self.assertEqual(rc, 0)
                self.list_repositories.assert_not_called()

    def test_gitlab_repository_makes_no_github_check(self):
        rc, _, _, _ = self._drive(
            _make_parsed_args(git='https://gitlab.com/group/sub/app'),
            gitlab_accounts=[{'Username': 'group'}],
        )
        self.assertEqual(rc, 0)
        # The only lookup is the GitLab default branch (a new repository).
        for call in self.list_repositories.call_args_list:
            self.assertEqual(call.kwargs['Provider'], 'GITLAB')


class TestGitHubRejectedByUpdateApp(_EditFsTestCase):
    """UpdateApp's two GitHub failures get guidance for the case it hit.

    The service reports an installation scoped to other repositories as
    GIT_REPO_ACCESS_DENIED, which is not "not connected". The installation
    check before UpdateApp catches the scoped case first; these cover
    UpdateApp rejecting a repository that check let through (for example
    access removed in between).
    """

    _drive = TestGitFlagsWireBody._drive
    _URL = 'https://github.com/Vandita2020/aws-sam-cli'

    def _edit(self, case):
        # CI, so no browser is opened from a unit test.
        with patch.dict(os.environ, {'CI': 'true'}):
            return self._drive(
                _make_parsed_args(git=self._URL, git_branch='main'),
                update_side_effect=_git_wire_error(case),
            )

    def test_app_scoped_to_other_repositories(self):
        rc, mock_send, _, stderr = self._edit('access-denied')
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(mock_send.call_count, 1)
        self.assertIn(
            "Amplify can't access the GitHub repository "
            "'Vandita2020/aws-sam-cli'. Check that the repository URL is "
            'correct.',
            stderr,
        )
        self.assertIn(
            "If the AWS Amplify GitHub App is installed on 'Vandita2020', "
            'give it access to this repository',
            stderr,
        )
        self.assertNotIn('not connected', stderr)

    def test_owner_not_connected(self):
        rc, _, _, stderr = self._edit('not-connected')
        # Same exit code as every other git connection error, and the
        # message is the CLI's own, not the raw service text.
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn(
            "GitHub account 'Vandita2020' is not connected to Amplify.",
            stderr,
        )
        self.assertIn(
            "Install the AWS Amplify GitHub App on 'Vandita2020'",
            stderr,
        )
        self.assertNotIn('Check the app in your account', stderr)

    def test_the_console_page_opens_outside_ci(self):
        with patch(
            'awscli.customizations.amplifygen3.git._open_in_browser',
            return_value=True,
        ) as browser:
            rc, _, _, stderr = self._drive(
                _make_parsed_args(git=self._URL, git_branch='main'),
                update_side_effect=_git_wire_error('access-denied'),
            )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        browser.assert_called_once_with(git_connect_url('github', 'us-east-2'))
        self.assertIn('Use the page that just opened', stderr)

    def test_other_update_failures_are_not_reworded(self):
        error = ClientError(
            {
                'Error': {
                    'Code': 'ValidationException',
                    'Message': (
                        'The provided repository URL is not a supported '
                        'format.'
                    ),
                },
                'ResponseMetadata': {'HTTPStatusCode': 400},
            },
            'UpdateApp',
        )
        with patch.dict(os.environ, {'CI': 'true'}):
            rc, _, _, stderr = self._drive(
                _make_parsed_args(git=self._URL, git_branch='main'),
                update_side_effect=error,
            )
        self.assertEqual(rc, SERVICE_VALIDATION_RC)
        self.assertIn('The provided repository URL is not a supported', stderr)
        self.assertNotIn('GitHub App', stderr)


class TestGitOwnerFlag(_EditFsTestCase):
    """--git-owner names the GitLab account for --git.

    Like the console, which has the user pick a connected account and
    then one of its repositories, the account is only set together with
    the repository, and it must be connected to Amplify.
    """

    _drive = TestGitFlagsWireBody._drive

    _URL = 'https://gitlab.com/my-group/app'
    _ACCOUNTS = [{'Username': 'account-one'}, {'Username': 'account-two'}]

    def _no_menu(self):
        return patch(
            'awscli.customizations.amplifygen3.git._arrow_key_menu',
            side_effect=AssertionError('must not prompt with --git-owner'),
        )

    def test_owner_skips_the_prompt_and_reaches_the_wire(self):
        with self._no_menu():
            rc, mock_send, stdout, _ = self._drive(
                _make_parsed_args(git=self._URL, git_owner='account-two'),
                gitlab_accounts=self._ACCOUNTS,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(
            _captured_wire_body(mock_send)['SourceConfig'],
            {
                'GitLabSource': {
                    'RepositoryUrl': self._URL,
                    'Owner': 'account-two',
                },
            },
        )
        self.assertIn('git-owner: account-two', stdout)

    def test_owner_is_matched_case_insensitively(self):
        # The connected spelling is sent, because that is the name the
        # service stored the token under.
        with self._no_menu():
            rc, mock_send, _, _ = self._drive(
                _make_parsed_args(git=self._URL, git_owner='  Account-Two '),
                gitlab_accounts=self._ACCOUNTS,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(
            _captured_wire_body(mock_send)['SourceConfig']['GitLabSource'][
                'Owner'
            ],
            'account-two',
        )

    def test_ci_with_several_accounts_needs_no_prompt(self):
        with self._no_menu(), patch.dict(os.environ, {'CI': 'true'}):
            rc, mock_send, _, _ = self._drive(
                _make_parsed_args(git=self._URL, git_owner='account-one'),
                gitlab_accounts=self._ACCOUNTS,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(mock_send.call_count, 1)

    def test_ci_without_owner_points_at_a_flag_that_now_exists(self):
        with patch.dict(os.environ, {'CI': 'true'}):
            rc, mock_send, _, stderr = self._drive(
                _make_parsed_args(git=self._URL),
                gitlab_accounts=self._ACCOUNTS,
            )
        self.assertNotEqual(rc, 0)
        self.assertEqual(mock_send.call_count, 0)
        self.assertIn('Pass --git-owner', stderr)
        names = [entry['name'] for entry in EditCommand.ARG_TABLE]
        self.assertIn('git-owner', names)

    def test_unconnected_owner_fails_before_update_app(self):
        # CI, so no authorization page is started from a unit test.
        with patch.dict(os.environ, {'CI': 'true'}):
            rc, mock_send, _, stderr = self._drive(
                _make_parsed_args(git=self._URL, git_owner='someone-else'),
                gitlab_accounts=[{'Username': 'account-one'}],
            )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(mock_send.call_count, 0)
        self.assertIn(
            "GitLab account 'someone-else' is not connected to Amplify.",
            stderr,
        )
        self.assertIn('Connected GitLab accounts: account-one', stderr)

    def test_owner_without_git_is_rejected(self):
        # The console has no account-only change: the account is picked
        # together with a repository.
        for extra in ({}, {'git_branch': 'develop'}):
            with self.subTest(extra=extra):
                rc, mock_send, _, stderr = self._drive(
                    _make_parsed_args(git_owner='account-two', **extra),
                    gitlab_accounts=self._ACCOUNTS,
                )
                self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                self.assertEqual(mock_send.call_count, 0)
                self.assertIn('--git-owner requires --git.', stderr)

    def test_owner_with_disconnect_is_rejected(self):
        rc, mock_send, _, stderr = self._drive(
            _make_parsed_args(git='', git_owner='account-two'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(mock_send.call_count, 0)
        self.assertIn('cannot be combined with --git-owner.', stderr)

        rc, _, _, stderr = self._drive(
            _make_parsed_args(
                git='',
                git_branch='develop',
                git_owner='account-two',
            ),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            'cannot be combined with --git-branch or --git-owner.',
            stderr,
        )

    def test_blank_owner_is_rejected(self):
        rc, mock_send, _, stderr = self._drive(
            _make_parsed_args(git=self._URL, git_owner='   '),
            gitlab_accounts=self._ACCOUNTS,
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(mock_send.call_count, 0)
        self.assertIn('--git-owner must be a non-empty string', stderr)

    def test_owner_rejected_by_update_app_says_to_pass_the_new_account(self):
        # UpdateApp checks access before it writes anything, so a
        # connected account that can't reach the repository is reported
        # from its answer, with the same guidance as app create.
        with patch.dict(os.environ, {'CI': 'true'}):
            rc, mock_send, _, stderr = self._drive(
                _make_parsed_args(git=self._URL, git_owner='Account-Two'),
                gitlab_accounts=self._ACCOUNTS,
                update_side_effect=_git_wire_error('access-denied'),
            )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        # UpdateApp was sent with the connected spelling.
        self.assertEqual(
            _captured_wire_body(mock_send)['SourceConfig']['GitLabSource'][
                'Owner'
            ],
            'account-two',
        )
        self.assertIn(
            "GitLab account 'account-two' can't access the repository "
            "'my-group/app'.",
            stderr,
        )
        self.assertIn('Open this link and connect the account:', stderr)
        self.assertIn('Set --git-owner to the account you connected.', stderr)

    def test_edit_makes_no_repository_access_pre_check(self):
        # UpdateApp checks access itself, so app edit makes no extra
        # ListGitBranches call, whichever way the account was chosen.
        for extra in ({'git_owner': 'account-two'}, {}):
            with (
                self.subTest(extra=extra),
                patch.object(
                    AmplifyApiClient,
                    'can_access_git_repository',
                ) as access,
                patch(
                    'awscli.customizations.amplifygen3.git._arrow_key_menu',
                    return_value=1,
                ),
            ):
                rc, mock_send, _, _ = self._drive(
                    _make_parsed_args(git=self._URL, **extra),
                    gitlab_accounts=self._ACCOUNTS,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(mock_send.call_count, 1)
            access.assert_not_called()

    def test_menu_choice_rejected_by_update_app_opens_the_connect_page(self):
        with (
            patch.object(
                AmplifyApiClient,
                'start_git_authorization',
                return_value='https://gitlab.com/oauth/authorize?state=abc',
            ),
            patch(
                'awscli.customizations.amplifygen3.git._arrow_key_menu',
                return_value=0,
            ),
            patch(
                'awscli.customizations.amplifygen3.git._open_in_browser',
                return_value=True,
            ) as browser,
        ):
            rc, _, _, stderr = self._drive(
                _make_parsed_args(git=self._URL),
                gitlab_accounts=self._ACCOUNTS,
                update_side_effect=_git_wire_error('access-denied'),
            )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        browser.assert_called_once_with(
            'https://gitlab.com/oauth/authorize?state=abc',
        )
        self.assertIn(
            "GitLab account 'account-one' can't access the repository "
            "'my-group/app'.",
            stderr,
        )
        self.assertIn('Approve access on the page that just opened', stderr)
        # No --git-owner was passed, so the steps don't mention it.
        self.assertNotIn('--git-owner', stderr)

    def test_not_connected_from_update_app_says_to_connect_that_account(self):
        # Driven with --git: a branch-only edit sends no UpdateApp, so it
        # can't get this error. Under CI, resolve_gitlab_owner returns the
        # only connected account without a menu (existing behavior).
        with patch.dict(os.environ, {'CI': 'true'}):
            rc, _, _, stderr = self._drive(
                _make_parsed_args(git=self._URL),
                get_app_return=_git_app(url=self._URL, owner='account-one'),
                gitlab_accounts=[{'Username': 'account-one'}],
                update_side_effect=_git_wire_error('not-connected'),
            )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn(
            "GitLab account 'account-one' is not connected to Amplify.",
            stderr,
        )
        self.assertIn("Sign in to gitlab.com as 'account-one'.", stderr)

    def test_owner_with_github_url_warns_and_sends_no_owner(self):
        rc, mock_send, _, stderr = self._drive(
            _make_parsed_args(
                git='https://github.com/acme/app',
                git_owner='account-two',
            ),
        )
        self.assertEqual(rc, 0)
        self.assertIn(
            '--git-owner applies to GitLab repositories only.',
            stderr,
        )
        self.assertEqual(
            _captured_wire_body(mock_send)['SourceConfig'],
            {
                'GitHubSource': {
                    'RepositoryUrl': 'https://github.com/acme/app',
                },
            },
        )

    def test_owner_is_not_listed_as_a_standalone_setting(self):
        # The CI no-flags error lists settings a user can pass alone,
        # and --git-owner is rejected on its own.
        self.assertNotIn('git-owner', _SETTABLE_FLAGS)

    def test_owner_round_trips_through_argparse(self):
        self._write_config('{"name": "my-app"}')
        captured = {}

        def _capture(self_cmd, parsed_args, parsed_globals):
            captured['args'] = parsed_args
            return 0

        with (
            patch.object(EditCommand, '_run_main', _capture),
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            EditCommand(_make_session())(
                ['--git', self._URL, '--git-owner', 'account-two'],
                _make_parsed_globals(),
            )
        self.assertEqual(captured['args'].git_owner, 'account-two')

    def test_help_documents_the_requirements(self):
        entry = next(
            e for e in EditCommand.ARG_TABLE if e['name'] == 'git-owner'
        )
        self.assertIsNone(entry['default'])
        self.assertFalse(entry['required'])
        self.assertIn('Requires --git', entry['help_text'])
        self.assertIn('connected to Amplify', entry['help_text'])
        self.assertIn('--git-owner', EditCommand.DESCRIPTION)


def _tracking_env(patterns, triggers):
    """A GetEnvironment response for an environment that tracks branches."""
    return {
        'SourceConfig': {
            'GitSource': {
                'BranchMatchPatterns': list(patterns),
                'DeploymentTriggerEvents': list(triggers),
            },
        },
    }


class TestGitFlagsSyncEnvironments(_EditFsTestCase):
    """A git source set by ``app edit`` also moves the environments.

    UpdateApp changes only the app. Like the console's "Connect Git
    repository" flow, the command then sets production to track the
    production branch and preview to track every other branch.

    The botocore client's ``update_app``, ``get_environment`` and
    ``update_environment`` are mocked, so the real
    ``AmplifyApiClient.update_environment`` builds the asserted bodies.
    """

    _CREATED_WITH_GIT = {
        'production': _tracking_env(['main'], ['PUSH']),
        'preview': _tracking_env(
            ['*', '!main'],
            ['PUSH', 'PULL_REQUEST', 'FORK_PULL_REQUEST'],
        ),
    }

    def _drive(
        self,
        parsed_args,
        get_app_return=None,
        environments=None,
        update_app_side_effect=None,
        update_env_side_effect=None,
        default_branch='main',
        env_summaries=None,
        get_app_side_effect=None,
    ):
        """*env_summaries* is what ListEnvironments returns (a list, or an
        exception to raise). By default production and preview track the
        branches of an app created with git. *get_app_side_effect*, when
        given, answers GetApp instead of *get_app_return*."""
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())
        environments = (
            self._CREATED_WITH_GIT if environments is None else environments
        )
        if env_summaries is None:
            env_summaries = [
                _production_env_summary('main'),
                _env_summary('preview', ['*', '!main']),
            ]
        if isinstance(env_summaries, BaseException):
            list_environments = MagicMock(side_effect=env_summaries)
        else:
            list_environments = MagicMock(
                return_value={'Environments': env_summaries},
            )

        def _get_environment(**kw):
            # A value that is an exception is raised, so a test can make
            # one environment unreadable.
            stored = environments[kw['EnvironmentName']]
            if isinstance(stored, BaseException):
                raise stored
            return stored

        mocks = {
            'update_app': MagicMock(
                return_value={},
                side_effect=update_app_side_effect,
            ),
            # Covers the --git repository, so the GitHub check passes.
            'list_repositories': _list_repositories_mock(
                parsed_args,
                default_branch=default_branch,
            ),
            'get_environment': MagicMock(side_effect=_get_environment),
            'list_environments': list_environments,
            'update_environment': MagicMock(
                return_value={},
                side_effect=update_env_side_effect,
            ),
            'associate_web_acl': MagicMock(return_value={}),
        }
        original_init = AmplifyApiClient.__init__

        def _patched_init(self_inner, *args, **kwargs):
            original_init(self_inner, *args, **kwargs)
            for name, mock in mocks.items():
                setattr(self_inner._client, name, mock)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.validate_aws_credentials',
            ),
            patch.object(
                AmplifyApiClient,
                'get_app',
                return_value=(
                    _git_app() if get_app_return is None else get_app_return
                ),
                side_effect=get_app_side_effect,
            ),
            patch.object(
                AmplifyApiClient,
                '__init__',
                _patched_init,
            ),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            rc = cmd._run_main(parsed_args, _make_parsed_globals())
        return rc, mocks, stdout.getvalue(), stderr.getvalue()

    @staticmethod
    def _env_bodies(mocks):
        """``{environment: SourceConfig}`` for each UpdateEnvironment call."""
        return {
            c.kwargs['EnvironmentName']: c.kwargs['SourceConfig']
            for c in mocks['update_environment'].call_args_list
        }

    # --- which edits move the environments ---

    def test_switching_repository_moves_both_environments(self):
        rc, mocks, stdout, _ = self._drive(
            _make_parsed_args(
                git='https://github.com/acme/other',
                git_branch='develop',
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            [
                c.kwargs['EnvironmentName']
                for c in mocks['update_environment'].call_args_list
            ],
            ['production', 'preview'],
        )
        # The environments already track branches, so only the patterns
        # are sent and the service keeps their stored triggers.
        self.assertEqual(
            self._env_bodies(mocks),
            {
                'production': {
                    'GitSource': {'BranchMatchPatterns': ['develop']},
                },
                'preview': {
                    'GitSource': {'BranchMatchPatterns': ['*', '!develop']},
                },
            },
        )
        for c in mocks['update_environment'].call_args_list:
            self.assertEqual(c.kwargs['AppName'], 'my-app')
        self.assertIn('Environment branches updated:', stdout)
        self.assertIn('  - production: develop\n', stdout)
        self.assertIn('  - preview: every branch except develop\n', stdout)

    def test_environments_are_updated_after_the_app(self):
        order = []
        rc, _, _, _ = self._drive(
            _make_parsed_args(
                git='https://github.com/acme/app',
                git_branch='develop',
            ),
            update_app_side_effect=lambda **kw: order.append('app') or {},
            update_env_side_effect=(
                lambda **kw: order.append(kw['EnvironmentName']) or {}
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(order, ['app', 'production', 'preview'])

    def test_branch_only_edit_updates_only_the_environments(self):
        # The app stores no production branch, so there is no UpdateApp.
        rc, mocks, stdout, _ = self._drive(
            _make_parsed_args(git_branch='develop'),
        )
        self.assertEqual(rc, 0)
        mocks['update_app'].assert_not_called()
        self.assertEqual(mocks['update_environment'].call_count, 2)
        self.assertNotIn('App updated', stdout)

    def test_repository_switch_without_branch_uses_the_new_default(self):
        # The old repository's 'trunk' may not exist in the new one (the
        # live case: aws-sam-cli has no 'main'), so the new repository's
        # default branch is used for the app and both environments.
        rc, mocks, stdout, _ = self._drive(
            _make_parsed_args(git='https://github.com/acme/other'),
            default_branch='release',
            env_summaries=[
                _production_env_summary('trunk'),
                _env_summary('preview', ['*', '!trunk']),
            ],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            mocks['update_app'].call_args.kwargs['SourceConfig'],
            {
                'GitHubSource': {
                    'RepositoryUrl': 'https://github.com/acme/other',
                }
            },
        )
        self.assertEqual(
            self._env_bodies(mocks),
            {
                'production': {
                    'GitSource': {'BranchMatchPatterns': ['release']},
                },
                'preview': {
                    'GitSource': {'BranchMatchPatterns': ['*', '!release']},
                },
            },
        )
        self.assertIn(
            "  - branch: release (the repository's default branch)",
            stdout,
        )
        # One ListRepositories call serves the coverage check and the
        # default branch.
        self.assertEqual(mocks['list_repositories'].call_count, 1)

    def test_same_repository_without_branch_keeps_the_stored_branch(self):
        for url in (
            'https://github.com/acme/app',
            'https://github.com/Acme/App.git',
            'git@github.com:acme/app.git',
        ):
            with self.subTest(url=url):
                # The stored branch is the one production tracks.
                rc, mocks, stdout, _ = self._drive(
                    _make_parsed_args(git=url),
                    default_branch='release',
                    env_summaries=[
                        _production_env_summary('trunk'),
                        _env_summary('preview', ['*', '!trunk']),
                    ],
                )
                self.assertEqual(rc, 0)
                self.assertEqual(
                    self._env_bodies(mocks)['production'],
                    {'GitSource': {'BranchMatchPatterns': ['trunk']}},
                )
                self.assertIn('  - branch: trunk\n', stdout)

    def test_branch_only_edit_moves_both_environments(self):
        rc, mocks, _, _ = self._drive(_make_parsed_args(git_branch='develop'))
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._env_bodies(mocks),
            {
                'production': {
                    'GitSource': {'BranchMatchPatterns': ['develop']},
                },
                'preview': {
                    'GitSource': {'BranchMatchPatterns': ['*', '!develop']},
                },
            },
        )

    def test_gitlab_repository_moves_both_environments(self):
        rc, mocks, _, _ = self._drive(
            _make_parsed_args(git_branch='develop'),
            get_app_return=_git_app(
                url='https://gitlab.com/group/sub/app',
                owner='someuser',
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(mocks['update_environment'].call_count, 2)

    def test_first_connect_seeds_create_app_triggers(self):
        # An app created without git has environments that track
        # nothing. Without explicit triggers UpdateEnvironment would
        # store none, so CreateApp's defaults are sent.
        rc, mocks, _, _ = self._drive(
            _make_parsed_args(git='https://github.com/acme/app'),
            get_app_return=_unconnected_app(),
            environments={'production': {}, 'preview': {'SourceConfig': {}}},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._env_bodies(mocks),
            {
                'production': {
                    'GitSource': {
                        'BranchMatchPatterns': ['main'],
                        'DeploymentTriggerEvents': ['PUSH'],
                    },
                },
                'preview': {
                    'GitSource': {
                        'BranchMatchPatterns': ['*', '!main'],
                        'DeploymentTriggerEvents': [
                            'PUSH',
                            'PULL_REQUEST',
                            'FORK_PULL_REQUEST',
                        ],
                    },
                },
            },
        )

    # The triggers CreateApp gives an app with a backend: fork PRs off,
    # since UpdateEnvironment refuses FORK_PULL_REQUEST for such an app.
    _BACKEND_APP_TRIGGER_BODIES = {
        'production': {
            'GitSource': {
                'BranchMatchPatterns': ['main'],
                'DeploymentTriggerEvents': ['PUSH'],
            },
        },
        'preview': {
            'GitSource': {
                'BranchMatchPatterns': ['*', '!main'],
                'DeploymentTriggerEvents': ['PUSH', 'PULL_REQUEST'],
            },
        },
    }

    def test_first_connect_on_app_with_backend_leaves_fork_prs_off(self):
        for status in ('READY', 'CREATING', 'DELETING'):
            with self.subTest(status=status):
                rc, mocks, stdout, _ = self._drive(
                    _make_parsed_args(git='https://github.com/acme/app'),
                    get_app_return={
                        'AppName': 'my-app',
                        'Backend': {'Status': status},
                    },
                    environments={'production': {}, 'preview': {}},
                )
                self.assertEqual(rc, 0)
                self.assertEqual(
                    self._env_bodies(mocks),
                    self._BACKEND_APP_TRIGGER_BODIES,
                )
                self.assertIn('  - preview: every branch except main', stdout)

    def test_git_with_backend_add_leaves_fork_prs_off(self):
        # UpdateApp adds the backend before the environments are set up,
        # so preview must not get the fork PR trigger either.
        added = []

        def _update_app(**kw):
            added.append(True)
            return {}

        def _get_app(*args, **kwargs):
            if added:
                return {'AppName': 'my-app', 'Backend': {'Status': 'CREATING'}}
            return _unconnected_app()

        rc, mocks, _, _ = self._drive(
            _make_parsed_args(
                git='https://github.com/acme/app',
                backend='add',
            ),
            get_app_side_effect=_get_app,
            update_app_side_effect=_update_app,
            environments={'production': {}, 'preview': {}},
            env_summaries=[
                _env_summary('production'),
                _env_summary('preview'),
            ],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            mocks['update_app'].call_args.kwargs.get('Backend'),
            {},
        )
        self.assertEqual(
            self._env_bodies(mocks),
            self._BACKEND_APP_TRIGGER_BODIES,
        )

    def test_reconnect_after_disconnect_on_app_with_backend(self):
        # A disconnect clears every environment's source, so connecting
        # again sends the defaults; preview's fork PR trigger stays off.
        rc, mocks, _, _ = self._drive(
            _make_parsed_args(
                git='https://github.com/acme/app',
                git_branch='main',
            ),
            get_app_return={
                'AppName': 'my-app',
                'Backend': {'Status': 'READY'},
            },
            environments={'production': {}, 'preview': {}},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._env_bodies(mocks),
            self._BACKEND_APP_TRIGGER_BODIES,
        )

    def test_failed_first_connect_prints_the_triggers_to_set(self):
        # env edit sends only the triggers it is given to an environment
        # that tracks no branch, so the printed commands name each trigger
        # the failed update would have turned on.
        from awscli.customizations.amplifygen3.exceptions import (
            AmplifyServiceError,
        )

        for app, fork_flag in (
            (_unconnected_app(), " --deploy-on-fork-pull-request enable"),
            (
                {'AppName': 'my-app', 'Backend': {'Status': 'READY'}},
                '',
            ),
        ):
            with self.subTest(app=app):
                rc, _, _, stderr = self._drive(
                    _make_parsed_args(git='https://github.com/acme/app'),
                    get_app_return=app,
                    environments={'production': {}, 'preview': {}},
                    update_env_side_effect=AmplifyServiceError('down'),
                )
                self.assertEqual(rc, SERVICE_FAILURE_RC)
                self.assertIn(
                    '  aws amplifygen3 env edit --app my-app --env '
                    "production --git-branch 'main' --deploy-on-push "
                    'enable\n',
                    stderr,
                )
                self.assertIn(
                    '  aws amplifygen3 env edit --app my-app --env preview '
                    "--git-branch '*' --git-branch '!main' "
                    '--deploy-on-push enable --deploy-on-pull-request '
                    f'enable{fork_flag}',
                    stderr,
                )
                if not fork_flag:
                    self.assertNotIn('--deploy-on-fork-pull-request', stderr)

    def test_failure_on_a_tracking_environment_prints_no_triggers(self):
        # Only the patterns were sent, so the stored triggers still hold.
        from awscli.customizations.amplifygen3.exceptions import (
            AmplifyServiceError,
        )

        rc, _, _, stderr = self._drive(
            _make_parsed_args(git_branch='develop'),
            update_env_side_effect=AmplifyServiceError('down'),
        )
        self.assertEqual(rc, SERVICE_FAILURE_RC)
        self.assertIn(
            "--env preview --git-branch '*' --git-branch '!develop'", stderr
        )
        self.assertNotIn('--deploy-on-', stderr)

    # --- a disconnect stops the environments tracking branches ---

    def test_disconnect_clears_every_environment_that_tracks_branches(self):
        # UpdateApp leaves the patterns in place, the console hides them
        # once the app has no repository, and env edit can't change them
        # then. Custom environments are included; one that tracks nothing
        # is left alone.
        rc, mocks, stdout, _ = self._drive(
            _make_parsed_args(git=''),
            env_summaries=[
                _env_summary('production', ['main']),
                _env_summary('preview', ['*', '!main']),
                _env_summary('staging', ['release/*']),
                _env_summary('qa'),
            ],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._env_bodies(mocks),
            {
                'production': {'NoSource': {}},
                'preview': {'NoSource': {}},
                'staging': {'NoSource': {}},
            },
        )
        mocks['list_environments'].assert_called_once_with(
            AppName='my-app',
        )
        mocks['get_environment'].assert_not_called()
        self.assertIn('Environment branches cleared:\n', stdout)
        for name in ('production', 'preview', 'staging'):
            self.assertIn(f'  - {name}: no longer tracks any branch\n', stdout)
        self.assertNotIn('qa:', stdout)
        self.assertNotIn('Environment branches updated', stdout)

    def test_disconnect_clears_the_environments_after_the_app(self):
        order = []
        rc, _, _, _ = self._drive(
            _make_parsed_args(git=''),
            update_app_side_effect=lambda **kw: order.append('app') or {},
            update_env_side_effect=(
                lambda **kw: order.append(kw['EnvironmentName']) or {}
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(order, ['app', 'production', 'preview'])

    def test_disconnect_with_no_tracking_environment_sends_no_update(self):
        rc, mocks, stdout, _ = self._drive(
            _make_parsed_args(git=''),
            env_summaries=[
                _env_summary('production'),
                _env_summary('preview'),
            ],
        )
        self.assertEqual(rc, 0)
        mocks['update_environment'].assert_not_called()
        self.assertNotIn('Environment branches cleared', stdout)

    def test_failed_disconnect_leaves_the_environments_alone(self):
        from awscli.customizations.amplifygen3.exceptions import (
            AmplifyServiceError,
        )

        rc, mocks, _, _ = self._drive(
            _make_parsed_args(git=''),
            update_app_side_effect=AmplifyServiceError('boom'),
        )
        self.assertEqual(rc, SERVICE_FAILURE_RC)
        mocks['list_environments'].assert_not_called()
        mocks['update_environment'].assert_not_called()

    def test_one_environment_failing_to_clear_still_clears_the_others(self):
        from awscli.customizations.amplifygen3.exceptions import (
            AmplifyServiceError,
        )

        def _fail_preview(**kw):
            if kw['EnvironmentName'] == 'preview':
                raise AmplifyServiceError('preview is unavailable')
            return {}

        rc, mocks, stdout, stderr = self._drive(
            _make_parsed_args(git=''),
            update_env_side_effect=_fail_preview,
        )
        self.assertEqual(rc, SERVICE_FAILURE_RC)
        self.assertEqual(mocks['update_environment'].call_count, 2)
        self.assertIn('  - production: no longer tracks any branch\n', stdout)
        self.assertNotIn('preview: no longer', stdout)
        self.assertIn(
            'The repository was removed, but the preview environment still '
            'tracks branches:',
            stderr,
        )
        self.assertIn('preview is unavailable', stderr)
        # Running the disconnect again retries the environments; env edit
        # can't, because it needs a connected app.
        self.assertIn(
            'To finish the change, run:\n'
            '  aws amplifygen3 app edit --app my-app --git ""',
            stderr,
        )

    def test_both_environments_failing_to_clear_names_both(self):
        from awscli.customizations.amplifygen3.exceptions import (
            AmplifyServiceError,
        )

        rc, _, stdout, stderr = self._drive(
            _make_parsed_args(git=''),
            update_env_side_effect=AmplifyServiceError('down'),
        )
        self.assertEqual(rc, SERVICE_FAILURE_RC)
        self.assertNotIn('Environment branches cleared', stdout)
        self.assertIn(
            'the production and preview environments still track branches',
            stderr,
        )

    def test_unlistable_environments_say_to_run_the_disconnect_again(self):
        from awscli.customizations.amplifygen3.exceptions import (
            AmplifyServiceError,
        )

        rc, mocks, stdout, stderr = self._drive(
            _make_parsed_args(git=''),
            env_summaries=AmplifyServiceError('list is down'),
        )
        self.assertEqual(rc, SERVICE_FAILURE_RC)
        mocks['update_environment'].assert_not_called()
        # The app change itself is still reported.
        self.assertIn('Git integration removed.', stdout)
        self.assertIn(
            "The repository was removed, but the environments' branches "
            "couldn't be read to clear them:",
            stderr,
        )
        self.assertIn('list is down', stderr)
        self.assertIn(
            'aws amplifygen3 app edit --app my-app --git ""',
            stderr,
        )

    def test_transport_failure_while_clearing_is_reported(self):
        from botocore.exceptions import EndpointConnectionError

        rc, mocks, _, stderr = self._drive(
            _make_parsed_args(git=''),
            update_env_side_effect=EndpointConnectionError(
                endpoint_url='https://example.invalid',
            ),
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(mocks['update_environment'].call_count, 2)
        self.assertIn('still track branches', stderr)

    def test_clear_failure_notes_an_unapplied_firewall_change(self):
        from awscli.customizations.amplifygen3.exceptions import (
            AmplifyServiceError,
        )

        rc, mocks, _, stderr = self._drive(
            _make_parsed_args(
                git='',
                firewall_web_acl='arn:aws:wafv2:us-east-1:123:global/webacl/x/y',
            ),
            update_env_side_effect=AmplifyServiceError('down'),
        )
        self.assertEqual(rc, SERVICE_FAILURE_RC)
        mocks['associate_web_acl'].assert_not_called()
        self.assertIn('The --firewall-web-acl change was not applied.', stderr)

    def test_build_settings_alone_leave_the_environments_alone(self):
        rc, mocks, _, _ = self._drive(
            _make_parsed_args(build_command='npm run build'),
        )
        self.assertEqual(rc, 0)
        mocks['update_environment'].assert_not_called()

    def test_failed_app_update_leaves_the_environments_alone(self):
        from awscli.customizations.amplifygen3.exceptions import (
            AmplifyServiceError,
        )

        rc, mocks, _, _ = self._drive(
            _make_parsed_args(
                git='https://github.com/acme/app',
                git_branch='develop',
            ),
            update_app_side_effect=AmplifyServiceError('boom'),
        )
        self.assertEqual(rc, SERVICE_FAILURE_RC)
        mocks['update_environment'].assert_not_called()

    # --- the production branch is checked before anything is written ---

    def test_branch_production_would_reject_fails_before_update_app(self):
        for branch in ('release/*', '!main', 'feat+x', 'a b'):
            with self.subTest(branch=branch):
                rc, mocks, _, stderr = self._drive(
                    _make_parsed_args(git_branch=branch),
                )
                self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                mocks['update_app'].assert_not_called()
                mocks['update_environment'].assert_not_called()
                self.assertIn(
                    "The production environment can't track the branch",
                    stderr,
                )

    def test_ordinary_branch_names_are_accepted(self):
        for branch in ('main', 'release/1.2', 'feature_x-y.z'):
            with self.subTest(branch=branch):
                rc, mocks, _, _ = self._drive(
                    _make_parsed_args(git_branch=branch),
                )
                self.assertEqual(rc, 0)
                self.assertEqual(
                    self._env_bodies(mocks)['production'],
                    {'GitSource': {'BranchMatchPatterns': [branch]}},
                )

    # --- partial failure after the app was updated ---

    def test_one_environment_failing_still_updates_the_other(self):
        from awscli.customizations.amplifygen3.exceptions import (
            AmplifyServiceError,
        )

        def _fail_preview(**kw):
            if kw['EnvironmentName'] == 'preview':
                raise AmplifyServiceError('preview is unavailable')
            return {}

        rc, mocks, stdout, stderr = self._drive(
            _make_parsed_args(
                git='https://github.com/acme/app',
                git_branch='develop',
            ),
            update_env_side_effect=_fail_preview,
        )
        self.assertEqual(rc, SERVICE_FAILURE_RC)
        self.assertEqual(mocks['update_environment'].call_count, 2)
        self.assertIn('  - production: develop\n', stdout)
        self.assertNotIn('preview: every branch', stdout)
        self.assertIn(
            'The app was updated, but the branches of the preview '
            'environment were not:',
            stderr,
        )
        self.assertIn('preview is unavailable', stderr)
        self.assertIn(
            "aws amplifygen3 env edit --app my-app --env preview "
            "--git-branch '*' --git-branch '!develop'",
            stderr,
        )

    def test_both_environments_failing_lists_both_commands(self):
        from awscli.customizations.amplifygen3.exceptions import (
            AmplifyServiceError,
        )

        rc, _, stdout, stderr = self._drive(
            _make_parsed_args(
                git='https://github.com/acme/app',
                git_branch='develop',
            ),
            update_env_side_effect=AmplifyServiceError('down'),
        )
        self.assertEqual(rc, SERVICE_FAILURE_RC)
        self.assertNotIn('Environment branches updated', stdout)
        self.assertIn(
            'the branches of the production and preview environments were not',
            stderr,
        )
        self.assertIn(
            "--env production --git-branch 'develop'",
            stderr,
        )
        self.assertIn(
            "--env preview --git-branch '*' --git-branch '!develop'",
            stderr,
        )

    def test_unreadable_environment_counts_as_a_failure(self):
        from awscli.customizations.amplifygen3.exceptions import (
            AmplifyResourceNotFoundError,
        )

        rc, mocks, _, stderr = self._drive(
            _make_parsed_args(git_branch='develop'),
            environments={
                'production': AmplifyResourceNotFoundError('no such env'),
                'preview': self._CREATED_WITH_GIT['preview'],
            },
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertEqual(
            [
                c.kwargs['EnvironmentName']
                for c in mocks['update_environment'].call_args_list
            ],
            ['preview'],
        )
        self.assertIn('branches of the production environment', stderr)

    def test_transport_failure_is_reported_like_a_service_failure(self):
        from botocore.exceptions import EndpointConnectionError

        rc, mocks, _, stderr = self._drive(
            _make_parsed_args(
                git='https://github.com/acme/app',
                git_branch='develop',
            ),
            update_env_side_effect=EndpointConnectionError(
                endpoint_url='https://example.invalid',
            ),
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(mocks['update_environment'].call_count, 2)
        self.assertIn('The app was updated, but the branches', stderr)

    def test_branch_only_failure_does_not_claim_the_app_was_updated(self):
        # A branch-only edit sends no UpdateApp, so the failure wording
        # must not say the app was updated.
        from awscli.customizations.amplifygen3.exceptions import (
            AmplifyServiceError,
        )

        rc, mocks, _, stderr = self._drive(
            _make_parsed_args(git_branch='develop'),
            update_env_side_effect=AmplifyServiceError('down'),
        )
        self.assertEqual(rc, SERVICE_FAILURE_RC)
        mocks['update_app'].assert_not_called()
        self.assertNotIn('The app was updated', stderr)
        self.assertIn(
            'The branches of the production and preview environments '
            'were not updated: ',
            stderr,
        )
        self.assertIn("--env production --git-branch 'develop'", stderr)

    def test_failure_notes_an_unapplied_firewall_change(self):
        from awscli.customizations.amplifygen3.exceptions import (
            AmplifyServiceError,
        )

        rc, mocks, _, stderr = self._drive(
            _make_parsed_args(
                git_branch='develop',
                firewall_web_acl='arn:aws:wafv2:us-east-1:123:global/webacl/x/y',
            ),
            update_env_side_effect=AmplifyServiceError('down'),
        )
        self.assertEqual(rc, SERVICE_FAILURE_RC)
        mocks['associate_web_acl'].assert_not_called()
        self.assertIn('The --firewall-web-acl change was not applied.', stderr)

    # --- help text ---

    def test_help_says_both_flags_move_the_environments(self):
        flag_help = {
            entry['name']: entry.get('help_text', '')
            for entry in EditCommand.ARG_TABLE
        }
        for flag in ('git', 'git-branch'):
            with self.subTest(flag=flag):
                self.assertIn('production', flag_help[flag])
                self.assertIn('preview', flag_help[flag])
        self.assertIn(
            'preview environments deploy from', EditCommand.DESCRIPTION
        )

    def test_help_says_a_disconnect_stops_branch_tracking(self):
        git_help = next(
            e['help_text'] for e in EditCommand.ARG_TABLE if e['name'] == 'git'
        )
        self.assertIn('every environment stops tracking branches', git_help)
        self.assertIn(
            'the environments stop tracking branches',
            EditCommand.DESCRIPTION,
        )

    def test_git_help_describes_the_default_branch(self):
        git_help = next(
            e['help_text'] for e in EditCommand.ARG_TABLE if e['name'] == 'git'
        )
        self.assertIn("the repository's default branch", git_help)


class TestGitArgTableRoundTrip(_EditFsTestCase):
    """Both flags round-trip through argparse into ``parsed_args``."""

    def _captured_args(self, argv):
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())
        captured = {}

        def _capture(self_cmd, parsed_args, parsed_globals):
            captured['args'] = parsed_args
            return 0

        with (
            patch.object(EditCommand, '_run_main', _capture),
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            cmd(argv, _make_parsed_globals())
        return captured['args']

    def test_git_round_trips(self):
        args = self._captured_args(['--git', 'https://github.com/acme/app'])
        self.assertEqual(args.git, 'https://github.com/acme/app')

    def test_branch_round_trips(self):
        args = self._captured_args(['--git-branch', 'release'])
        self.assertEqual(args.git_branch, 'release')

    def test_git_defaults_to_none_when_omitted(self):
        args = self._captured_args(['--build-command', 'npm run build'])
        self.assertIsNone(args.git)
        self.assertIsNone(args.git_branch)

    def test_empty_git_round_trips_as_empty_string(self):
        # The empty string must reach the command (which rejects it),
        # not be collapsed into None.
        args = self._captured_args(['--git', ''])
        self.assertEqual(args.git, '')

    def test_both_flags_in_arg_table(self):
        names = [entry['name'] for entry in EditCommand.ARG_TABLE]
        self.assertIn('git', names)
        self.assertIn('git-branch', names)

    def test_git_help_names_the_env_branch_tracking_prerequisite(self):
        entry = next(e for e in EditCommand.ARG_TABLE if e['name'] == 'git')
        self.assertIn('amplifygen3 env edit --git-branch', entry['help_text'])


class TestBackendFlag(_EditFsTestCase):
    """``--backend add`` adds a backend through UpdateApp; ``--backend
    remove`` deletes it through DeleteBackendFromApp and needs
    ``--allow-destroy``."""

    _APP = {'AppName': 'my-app'}
    _APP_WITH_BACKEND = {
        'AppName': 'my-app',
        'Backend': {'Status': 'READY', 'MigrationsDirectory': 'migrations'},
    }
    _APP_DELETING_BACKEND = {
        'AppName': 'my-app',
        'Backend': {'Status': 'DELETING'},
    }

    def _run(
        self,
        argv,
        app=None,
        ci=False,
        list_error=None,
        environments=None,
    ):
        """*environments* is what ListEnvironments returns; by default
        production and preview, tracking no branch."""
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())
        stdout = io.StringIO()
        stderr = io.StringIO()
        env = {'CI': 'true'} if ci else {'CI': ''}
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.'
                'validate_aws_credentials'
            ) as validate,
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
            patch.dict(os.environ, env),
        ):
            api = mock_client_cls.return_value
            api.get_app.return_value = (
                None if app is False else dict(app or self._APP)
            )
            api.update_app.return_value = {}
            api.delete_backend_from_app.return_value = None
            api.list_environments.return_value = (
                [
                    {'EnvironmentName': 'production'},
                    {'EnvironmentName': 'preview'},
                ]
                if environments is None
                else environments
            )
            if list_error is not None:
                api.list_environments.side_effect = list_error
            rc = cmd(argv, _make_parsed_globals())
        self.validate = validate
        return rc, api, stdout.getvalue(), stderr.getvalue()

    def test_backend_is_a_settable_flag(self):
        self.assertIn('backend', _SETTABLE_FLAGS)
        self.assertNotIn('allow-destroy', _SETTABLE_FLAGS)

    def test_backend_accepts_only_add_and_remove(self):
        entry = next(
            e for e in EditCommand.ARG_TABLE if e['name'] == 'backend'
        )
        self.assertEqual(entry['choices'], ['add', 'remove'])

    def test_other_values_are_rejected_by_argparse(self):
        for value in ('{}', '', 'yes', 'MigrationsDirectory=db'):
            with self.subTest(value=value):
                with self.assertRaises(ArgParseException) as ctx:
                    self._run(['--backend', value])
                self.assertIn('invalid choice', str(ctx.exception))

    def test_add_sends_a_default_backend(self):
        rc, api, stdout, stderr = self._run(['--backend', 'add'])
        self.assertEqual(rc, 0)
        api.update_app.assert_called_once_with(
            'my-app',
            backend_config={},
        )
        api.delete_backend_from_app.assert_not_called()
        self.assertIn('backend: added', stdout)
        self.assertIn('being created', stdout)
        self.assertIn('local init --type fullstack', stderr)
        self.assertTrue(stderr.startswith('\nNote: '), stderr)

    def test_add_rides_in_the_same_update_as_other_settings(self):
        rc, api, _, _ = self._run(
            ['--backend', 'add', '--root-dir', 'apps/web'],
        )
        self.assertEqual(rc, 0)
        api.update_app.assert_called_once_with(
            'my-app',
            root_dir='apps/web',
            backend_config={},
        )

    def test_add_on_app_with_backend_is_a_no_op(self):
        rc, api, stdout, _ = self._run(
            ['--backend', 'add'],
            app=self._APP_WITH_BACKEND,
        )
        self.assertEqual(rc, 0)
        api.update_app.assert_not_called()
        self.assertIn('already has a backend', stdout)

    def test_add_on_app_with_backend_still_applies_other_settings(self):
        rc, api, stdout, _ = self._run(
            ['--backend', 'add', '--root-dir', 'apps/web'],
            app=self._APP_WITH_BACKEND,
        )
        self.assertEqual(rc, 0)
        api.update_app.assert_called_once_with(
            'my-app',
            root_dir='apps/web',
        )
        self.assertIn('already has a backend', stdout)
        self.assertNotIn('backend: added', stdout)

    def test_add_while_backend_is_deleting_fails_before_update(self):
        rc, api, _, stderr = self._run(
            ['--backend', 'add', '--root-dir', 'apps/web'],
            app=self._APP_DELETING_BACKEND,
        )
        self.assertNotEqual(rc, 0)
        self.assertIn('still being removed', stderr)
        api.update_app.assert_not_called()

    def test_add_on_missing_app_fails_before_update(self):
        rc, api, _, _ = self._run(['--backend', 'add'], app=False)
        self.assertNotEqual(rc, 0)
        api.update_app.assert_not_called()

    @staticmethod
    def _tracking(name, triggers):
        """A ListEnvironments entry for an environment tracking main."""
        return {
            'EnvironmentName': name,
            'SourceConfig': {
                'GitSource': {
                    'BranchMatchPatterns': ['main'],
                    'DeploymentTriggerEvents': list(triggers),
                },
            },
        }

    def test_add_is_refused_while_preview_deploys_fork_pull_requests(self):
        # CreateApp turns fork PRs on for preview of an app connected to
        # git, and UpdateApp refuses a backend while any environment has
        # them on. The refusal comes first, worded for the CLI.
        rc, api, stdout, stderr = self._run(
            ['--backend', 'add', '--root-dir', 'apps/web'],
            environments=[
                self._tracking('production', ['PUSH']),
                self._tracking(
                    'preview',
                    ['PUSH', 'PULL_REQUEST', 'FORK_PULL_REQUEST'],
                ),
            ],
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        api.update_app.assert_not_called()
        api.list_environments.assert_called_once_with('my-app')
        self.assertEqual(stdout, '')
        self.assertIn(
            "A backend can't be added to app 'my-app' while the preview "
            'environment deploys pull requests from forked repositories.',
            stderr,
        )
        self.assertIn('No settings were changed.', stderr)
        self.assertIn(
            'Turn them off, then run this command again:\n'
            '  aws amplifygen3 env edit --app my-app --env preview '
            '--deploy-on-fork-pull-request disable',
            stderr,
        )
        self.assertNotIn('--env production', stderr)
        self.assertNotIn('DeploymentTriggerEvents', stderr)

    def test_add_refusal_names_every_environment_with_fork_pull_requests(
        self,
    ):
        rc, api, _, stderr = self._run(
            ['--backend', 'add'],
            environments=[
                self._tracking('preview', ['FORK_PULL_REQUEST']),
                self._tracking('staging', ['PUSH', 'FORK_PULL_REQUEST']),
            ],
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        api.update_app.assert_not_called()
        self.assertIn(
            'while the preview and staging environments deploy',
            stderr,
        )
        for name in ('preview', 'staging'):
            self.assertIn(
                f'--env {name} --deploy-on-fork-pull-request disable',
                stderr,
            )

    def test_add_goes_ahead_when_no_environment_deploys_fork_pull_requests(
        self,
    ):
        rc, api, _, _ = self._run(
            ['--backend', 'add'],
            environments=[
                self._tracking('production', ['PUSH']),
                self._tracking('preview', ['PUSH', 'PULL_REQUEST']),
            ],
        )
        self.assertEqual(rc, 0)
        api.update_app.assert_called_once_with('my-app', backend_config={})

    def test_add_on_app_with_backend_lists_no_environments(self):
        rc, api, _, _ = self._run(
            ['--backend', 'add'],
            app=self._APP_WITH_BACKEND,
        )
        self.assertEqual(rc, 0)
        api.list_environments.assert_not_called()

    def test_remove_without_allow_destroy_fails_before_any_call(self):
        for ci in (False, True):
            with self.subTest(ci=ci):
                rc, api, _, stderr = self._run(
                    ['--backend', 'remove'],
                    ci=ci,
                )
                self.assertEqual(rc, 252)
                self.assertIn('--allow-destroy', stderr)
                self.validate.assert_not_called()
                api.get_app.assert_not_called()
                api.delete_backend_from_app.assert_not_called()

    def test_remove_with_allow_destroy_deletes_the_backend(self):
        rc, api, stdout, stderr = self._run(
            ['--backend', 'remove', '--allow-destroy'],
            app=self._APP_WITH_BACKEND,
        )
        self.assertEqual(rc, 0)
        api.delete_backend_from_app.assert_called_once_with('my-app')
        api.update_app.assert_not_called()
        self.assertIn('Backend removal requested', stdout)
        self.assertIn('preview, production', stdout)
        self.assertIn('amplify.jsonc was not changed', stderr)
        self.assertIn('\nNote: amplify.jsonc was not changed', stderr)

    def test_remove_names_every_environment_when_unreadable(self):
        rc, api, stdout, _ = self._run(
            ['--backend', 'remove', '--allow-destroy'],
            app=self._APP_WITH_BACKEND,
            list_error=AmplifyError('denied'),
        )
        self.assertEqual(rc, 0)
        api.delete_backend_from_app.assert_called_once_with('my-app')
        self.assertIn('every environment', stdout)

    def test_remove_on_app_without_backend_is_a_no_op(self):
        rc, api, stdout, _ = self._run(
            ['--backend', 'remove', '--allow-destroy'],
        )
        self.assertEqual(rc, 0)
        api.delete_backend_from_app.assert_not_called()
        self.assertIn('nothing to remove', stdout)

    def test_remove_while_deleting_is_a_no_op(self):
        rc, api, stdout, _ = self._run(
            ['--backend', 'remove', '--allow-destroy'],
            app=self._APP_DELETING_BACKEND,
        )
        self.assertEqual(rc, 0)
        api.delete_backend_from_app.assert_not_called()
        self.assertIn('already being removed', stdout)

    def test_remove_on_missing_app_fails(self):
        rc, api, _, _ = self._run(
            ['--backend', 'remove', '--allow-destroy'],
            app=False,
        )
        self.assertNotEqual(rc, 0)
        api.delete_backend_from_app.assert_not_called()

    def test_remove_cannot_be_combined_with_other_settings(self):
        rc, api, _, stderr = self._run(
            ['--backend', 'remove', '--allow-destroy', '--root-dir', 'web'],
            app=self._APP_WITH_BACKEND,
        )
        self.assertEqual(rc, 252)
        self.assertIn('--root-dir', stderr)
        api.delete_backend_from_app.assert_not_called()
        api.update_app.assert_not_called()

    def test_allow_destroy_without_backend_removal_is_rejected(self):
        for argv in (
            ['--allow-destroy', '--root-dir', 'web'],
            ['--allow-destroy', '--backend', 'add'],
        ):
            with self.subTest(argv=argv):
                rc, api, _, stderr = self._run(argv)
                self.assertEqual(rc, 252)
                self.assertIn('--allow-destroy', stderr)
                api.update_app.assert_not_called()

    def test_ci_no_flag_error_lists_backend(self):
        rc, _, _, stderr = self._run([], ci=True)
        self.assertEqual(rc, 252)
        self.assertIn('--backend', stderr)


if __name__ == '__main__':
    unittest.main()


class TestStructuredOutput(_EditFsTestCase):
    """``--output`` / ``--query`` print one document of what the edit sent,
    keyed by option name; the confirmation lines go to stderr."""

    _APP = {
        'AppName': 'my-app',
        'AppArn': 'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app',
    }

    def _run(self, argv, app=None):
        self._write_config('{"name": "my-app"}')
        cmd = EditCommand(_make_session())
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch(
                'awscli.customizations.amplifygen3.app.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.app.edit.'
                'validate_aws_credentials'
            ),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
            patch.dict(os.environ, {'CI': ''}),
        ):
            api = mock_client_cls.return_value
            api.get_app.return_value = dict(app or self._APP)
            api.update_app.return_value = {}
            api.list_environments.return_value = [
                {'EnvironmentName': 'production'},
                {'EnvironmentName': 'preview'},
            ]
            rc = cmd(argv, _make_parsed_globals(output='json'))
        return rc, api, stdout.getvalue(), stderr.getvalue()

    def test_build_settings_are_one_document(self):
        rc, _, stdout, stderr = self._run(
            ['--build-command', 'npm run build', '--root-dir', ''],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout),
            {
                'AppName': 'my-app',
                'Changes': {'build-command': 'npm run build', 'root-dir': ''},
            },
        )
        self.assertIn('App updated', stderr)

    def test_backend_add_is_listed(self):
        rc, _, stdout, _ = self._run(['--backend', 'add'])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout)['Changes'], {'backend': 'add'})

    def test_backend_remove_is_listed_when_requested(self):
        rc, api, stdout, _ = self._run(
            ['--backend', 'remove', '--allow-destroy'],
            app=dict(self._APP, Backend={'Status': 'READY'}),
        )
        self.assertEqual(rc, 0)
        api.delete_backend_from_app.assert_called_once_with('my-app')
        self.assertEqual(
            json.loads(stdout)['Changes'],
            {'backend': 'remove'},
        )

    def test_backend_remove_with_no_backend_changes_nothing(self):
        rc, api, stdout, _ = self._run(
            ['--backend', 'remove', '--allow-destroy'],
        )
        self.assertEqual(rc, 0)
        api.delete_backend_from_app.assert_not_called()
        self.assertEqual(json.loads(stdout)['Changes'], {})

    def test_firewall_removal_is_listed(self):
        rc, _, stdout, stderr = self._run(['--firewall-web-acl', ''])
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout)['Changes'],
            {'firewall-web-acl': ''},
        )
        self.assertIn('Firewall removal requested', stderr)
