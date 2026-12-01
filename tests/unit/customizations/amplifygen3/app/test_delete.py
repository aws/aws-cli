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
"""Tests for ``aws amplifygen3 app delete``.

This module targets ``DeleteCommand``: after confirmation and
credential validation, the command enumerates the app's environments
(``list_environments`` / ``get_environment``) to clean up their
Amplify-managed IAM roles, then issues the server-side
``AmplifyApiClient.delete_app(app_name)`` call. It does NOT
enumerate or delete deployments, or integration resources, on any code
path, and it never calls ``delete_environment`` or
``delete_deployment`` itself (that is the service's job, via the
``DeleteApp`` cascade).

Confirmation is the shared ``--yes``/``-y`` gate every ``delete`` command
uses (see ``awscli.customizations.amplifygen3.prompts.confirm_deletion``):
``--yes``/``-y`` skips a plain ``y/N`` prompt and proceeds immediately; a
headless (CI) session without it is rejected (RC 252) before any wire
call; declining the prompt (any reply other than ``y``/``yes``) is a
clean no-op, RC 0.

The suite is organized as:

* Shared fixtures (:class:`_FakeApi`, :func:`_make_command`,
  :func:`_run`, :class:`_DeleteFsTestCase`).
* Property tests exercised over fixed tables of representative inputs
  (iterated with ``subTest``).
* Example-based unit tests and help-text contract tests.

Outcome mapping exercised throughout (design "Data Models"):

* clean return (the ``delete_app`` wrapper returns ``None`` on a
  successful ``DELETE``) -> success (RC 0, ``_render_success``)
* ``AmplifyResourceNotFoundError`` -> idempotent (RC 0, ``_render_idempotent``)
* any other ``AmplifyError``   -> RC 1, ``Failed to delete app ...``

Note on cancellation: ``DeleteCommand`` inherits
``AmplifyBaseCommand._run_main``, whose ``KeyboardInterrupt`` envelope
returns ``INTERRUPT_EXIT_CODE`` (130) and writes ``Cancelled.\\n`` to
stderr -- the same convention every other amplify leaf uses and asserts.
Declining the confirmation prompt is distinct: it is a graceful
cancellation handled inside ``confirm_deletion`` and returns RC 0.
"""

import contextlib
import io
import itertools
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.app.command import AppCommand
from awscli.customizations.amplifygen3.app.delete import DeleteCommand
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    AuthError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_AUTHORIZED_RC,
)

# The real ``AmplifyApiClient.delete_app`` wrapper returns ``None`` on a
# successful ``DELETE`` and only *raises* ``AmplifyResourceNotFoundError`` on
# a 404. ``DeleteCommand`` therefore treats any clean return (including
# ``None``) as success and only the raised exception as the idempotent
# not-found signal. ``_DELETE_SUCCESS`` models the real success return.
_DELETE_SUCCESS = None


# Sentinel content for the ``amplify.jsonc`` / ``package.json`` files
# dropped into the temp cwd by :class:`_DeleteFsTestCase`. The
# file-preservation property re-reads these bytes (and st_mtime_ns)
# after each run to assert the command never touched them.
_SENTINEL_AMPLIFY_JSONC = '{"name": "test-app"}'
_SENTINEL_PACKAGE_JSON = '{"name": "package-name", "version": "1.0.0"}'


# Fixed, representative app names. They span mixed case, digits, the two
# punctuation characters that appear in real app names, and the
# 1..12 length range.
_EXAMPLE_NAMES = [
    'proj',
    'My-App_1',
    'ABC',
    'a',
    'x9',
    'Test_App-01',
]

# Representative error-message payloads for the runtime-error properties,
# including the empty-string edge case and messages carrying punctuation.
_EXAMPLE_ERROR_MESSAGES = [
    '',
    'boom',
    'service exploded',
    '404: app not found',
    'timeout after 30s; retry later',
]


def _make_session():
    """Build a botocore session mock the ``BasicCommand`` dispatcher can
    drive."""
    session = MagicMock()
    session.emit_first_non_none_response.return_value = None
    session.user_agent_extra = ''
    return session


def _make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    """Build a ``parsed_globals`` namespace with the three attributes the
    command reads: ``region``, ``endpoint_url``, ``output``."""
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    pg.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    pg.query = None
    pg.color = 'off'
    return pg


def _make_parsed_args(app=None, config='amplify.jsonc', yes=True):
    """Build a ``parsed_args`` namespace with ``app`` / ``config`` /
    ``yes``.

    Every attribute the command reads is set explicitly: a bare
    ``MagicMock`` attribute is a truthy child mock rather than the
    argparse default. ``yes`` defaults to ``True`` (``--yes``) so tests
    that are not specifically about confirmation drive the confirmed
    path without having to know about the gate.
    """
    args = MagicMock()
    args.app = app
    args.config = config
    args.yes = yes
    return args


class _FakeApi:
    """In-memory stand-in for :class:`AmplifyApiClient`.

    Records every method call on an ordered :pyattr:`calls` list as a
    ``(method_name, args_tuple)`` tuple. The command's real wire calls
    are ``list_environments``, ``get_environment`` (IAM-role cleanup,
    looped per environment), and ``delete_app``; the two
    ``delete_integration_*`` stubs exist purely so the "zero
    integration calls" property can assert on them if they were ever
    (incorrectly) invoked.

    ``environments`` models the app's environments as a list of
    ``EnvironmentSummary``-shaped dicts (``{'EnvironmentName': ...}``)
    -- defaults to empty, i.e. an app with no environments.
    ``env_role_arns`` maps an environment name to the
    ``EnvironmentRoleArn`` string ``get_environment`` returns for it
    (defaults to no role ARN, i.e. ``get_environment`` returns a dict
    without ``EnvironmentRoleArn``).

    The single ``delete_app`` outcome is driven by ``delete_result``:

      * a ``BaseException`` instance -> raised (covers
        ``AmplifyResourceNotFoundError``, other ``AmplifyError``, and
        ``KeyboardInterrupt``),
      * a callable -> invoked with ``app_name``,
      * anything else -> returned as-is (``_DELETE_SUCCESS`` for a clean
        delete, ``None`` for the idempotent no-op).
    """

    def __init__(
        self,
        delete_result=_DELETE_SUCCESS,
        environments=None,
        env_role_arns=None,
        list_environments_result=None,
        get_environment_results=None,
        app_exists=True,
    ):
        self.calls = []
        # GetApp, read before the prompt, is kept apart from ``calls``
        # (the changes and the IAM cleanup's reads that follow it), so a
        # declined or refused run still records no ``calls``.
        self.get_app_calls = []
        self._app_exists = app_exists
        self._delete_result = delete_result
        self._environments = [] if environments is None else environments
        self._env_role_arns = env_role_arns or {}
        self._list_environments_result = list_environments_result
        self._get_environment_results = get_environment_results or {}

    def _resolve(self, value, *args):
        if isinstance(value, BaseException):
            raise value
        if callable(value):
            return value(*args)
        return value

    def get_app(self, app_name):
        self.get_app_calls.append(app_name)
        return {'AppName': app_name} if self._app_exists else None

    def delete_app(self, app_name):
        self.calls.append(('delete_app', (app_name,)))
        return self._resolve(self._delete_result, app_name)

    def list_environments(self, app_name, max_results=None):
        self.calls.append(('list_environments', (app_name,)))
        return (
            self._resolve(
                self._list_environments_result,
                app_name,
            )
            if self._list_environments_result is not None
            else (self._environments)
        )

    def get_environment(self, app_name, environment_name):
        self.calls.append(('get_environment', (app_name, environment_name)))
        if environment_name in self._get_environment_results:
            return self._resolve(
                self._get_environment_results[environment_name],
                app_name,
                environment_name,
            )
        role_arn = self._env_role_arns.get(environment_name)
        return {'EnvironmentRoleArn': role_arn} if role_arn else {}

    # Integration-teardown stubs. The command must NEVER call these; they
    # record each call, so any integration teardown is caught by the "no
    # forbidden calls" check rather than silently ignored.
    def delete_integration_configuration(self, *args):
        self.calls.append(('delete_integration_configuration', args))
        return None

    def delete_integration_connection(self, *args):
        self.calls.append(('delete_integration_connection', args))
        return None


# Method names the command must never invoke on any code path.
_FORBIDDEN_METHODS = frozenset(
    {
        'list_deployments',
        'delete_deployment',
        'delete_environment',
        'delete_integration_configuration',
        'delete_integration_connection',
    }
)

# Every wire call the command is now allowed to make.
_ALLOWED_METHODS = frozenset(
    {
        'list_environments',
        'get_environment',
        'delete_app',
    }
)


def _make_command(fake_api=None):
    """Construct a :class:`DeleteCommand` and return
    ``(command, session, fake_api)``."""
    if fake_api is None:
        fake_api = _FakeApi()
    session = _make_session()
    cmd = DeleteCommand(session)
    return cmd, session, fake_api


def _run(
    cmd,
    *,
    app=None,
    config='amplify.jsonc',
    yes=True,
    output=None,
    ci=False,
    input_return='y',
    input_side_effect=None,
    fake_api,
    resolved_name=None,
    validate_side_effect=None,
    stderr_obj=None,
):
    """Drive ``DeleteCommand._run_main`` end-to-end and capture output.

    :param resolved_name: when not ``None``, ``resolve_app_name`` is
        patched to return this verbatim (pass ``''`` to force a
        resolution failure). When ``None`` the real four-source resolver
        runs against the current working directory.
    :param yes: value forwarded as ``parsed_args.yes`` (``--yes``/``-y``).
        Defaults to ``True`` so tests that are not exercising the
        confirmation gate itself drive the confirmed path without
        needing to answer a prompt.
    :param input_return: the value ``builtins.input`` returns when the
        interactive ``y/N`` prompt is reached (only relevant when
        ``yes=False``).
    :param input_side_effect: overrides ``input_return`` with a raised
        exception (``EOFError`` / ``KeyboardInterrupt``) or a callable.
    :param validate_side_effect: when set, ``validate_aws_credentials``
        is patched to raise it (credential-failure path).
    :param stderr_obj: substitute stderr object (used to inject a
        ``KeyboardInterrupt`` at a specific write).
    :returns: ``(rc, stdout_text, stderr_text, recorded_calls)``.
    """
    stdout_buf = io.StringIO()
    stderr_buf = stderr_obj if stderr_obj is not None else io.StringIO()
    parsed_args = _make_parsed_args(app=app, config=config, yes=yes)
    parsed_globals = _make_parsed_globals(output=output)

    if input_side_effect is not None:
        _input = input_side_effect
    else:

        def _input(prompt=''):
            return input_return

    # Force CI on/off deterministically regardless of the ambient
    # environment (test hosts frequently set CI=true).
    env = {'CI': 'true'} if ci else {'CI': ''}

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, env, clear=False))
        stack.enter_context(
            patch(
                'awscli.customizations.amplifygen3.app.delete.AmplifyApiClient',
                return_value=fake_api,
            )
        )
        stack.enter_context(patch('builtins.input', side_effect=_input))
        stack.enter_context(patch('sys.stdout', stdout_buf))
        stack.enter_context(patch('sys.stderr', stderr_buf))
        if validate_side_effect is not None:
            stack.enter_context(
                patch(
                    'awscli.customizations.amplifygen3.app.delete.'
                    'validate_aws_credentials',
                    side_effect=validate_side_effect,
                )
            )
        else:
            stack.enter_context(
                patch(
                    'awscli.customizations.amplifygen3.app.delete.'
                    'validate_aws_credentials',
                )
            )
        if resolved_name is not None:
            stack.enter_context(
                patch(
                    'awscli.customizations.amplifygen3.app.delete.'
                    'resolve_app_name',
                    return_value=resolved_name,
                )
            )
        rc = cmd._run_main(parsed_args, parsed_globals)

    return (
        rc,
        stdout_buf.getvalue(),
        stderr_buf.getvalue(),
        list(fake_api.calls),
    )


class _DeleteFsTestCase(unittest.TestCase):
    """Base TestCase giving each test a fresh temp cwd plus sentinel
    ``amplify.jsonc`` / ``package.json`` files for the file-preservation
    assertions."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._orig_cwd = os.getcwd()
        os.chdir(self._tmpdir)
        self._amplify_jsonc_path = os.path.join(self._tmpdir, 'amplify.jsonc')
        self._package_json_path = os.path.join(self._tmpdir, 'package.json')
        with open(self._amplify_jsonc_path, 'w', encoding='utf-8') as f:
            f.write(_SENTINEL_AMPLIFY_JSONC)
        with open(self._package_json_path, 'w', encoding='utf-8') as f:
            f.write(_SENTINEL_PACKAGE_JSON)

    def tearDown(self):
        os.chdir(self._orig_cwd)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _snapshot(self, path):
        with open(path, 'rb') as f:
            data = f.read()
        return data, os.stat(path).st_mtime_ns


# ======================================================================
# Confirmation gate (--yes/-y, y/N prompt)
# ======================================================================


class TestConfirmation(unittest.TestCase):
    """Shared confirm_deletion() gate: --yes/-y skips the prompt; without
    it, an interactive session is asked a plain y/N question naming the
    resolved app; a headless (CI) session is rejected before any wire
    call. Declining is a clean no-op, RC 0."""

    def test_yes_flag_skips_prompt_and_deletes(self):
        fake = _FakeApi(delete_result=_DELETE_SUCCESS)
        cmd = _make_command(fake_api=fake)[0]
        with patch('builtins.input') as mock_input:
            rc, _out, _err, calls = _run(
                cmd,
                yes=True,
                resolved_name='proj',
                fake_api=fake,
            )
        mock_input.assert_not_called()
        self.assertEqual(rc, 0)
        self.assertEqual(
            calls,
            [('list_environments', ('proj',)), ('delete_app', ('proj',))],
        )

    def test_interactive_yes_reply_deletes(self):
        fake = _FakeApi(delete_result=_DELETE_SUCCESS)
        cmd = _make_command(fake_api=fake)[0]
        for reply in ('y', 'Y', 'yes', 'YES', 'Yes'):
            with self.subTest(reply=reply):
                fake.calls.clear()
                rc, _out, _err, calls = _run(
                    cmd,
                    yes=False,
                    resolved_name='proj',
                    input_return=reply,
                    fake_api=fake,
                )
                self.assertEqual(rc, 0)
                self.assertEqual(
                    calls,
                    [
                        ('list_environments', ('proj',)),
                        ('delete_app', ('proj',)),
                    ],
                )

    def test_interactive_declined_reply_skips_wire_call(self):
        fake = _FakeApi(delete_result=_DELETE_SUCCESS)
        cmd = _make_command(fake_api=fake)[0]
        for reply in ('n', 'no', '', 'nope', 'x'):
            with self.subTest(reply=reply):
                fake.calls.clear()
                rc, stdout, _err, calls = _run(
                    cmd,
                    yes=False,
                    resolved_name='proj',
                    input_return=reply,
                    fake_api=fake,
                )
                self.assertEqual(rc, 0)
                self.assertEqual(calls, [])
                self.assertIn('was not deleted', stdout)

    def test_declining_with_json_output_emits_structured_document(self):
        # The decline notice must stay inside the JSON-only stdout
        # contract: --output json / --query expect exactly one JSON
        # document on stdout, not a plain-text notice.
        fake = _FakeApi(delete_result=_DELETE_SUCCESS)
        cmd = _make_command(fake_api=fake)[0]
        rc, stdout, _err, calls = _run(
            cmd,
            yes=False,
            resolved_name='proj',
            input_return='n',
            output='json',
            fake_api=fake,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])
        doc = json.loads(stdout)
        self.assertEqual(doc['AppName'], 'proj')
        self.assertIs(doc['deleted'], False)

    def test_eof_on_prompt_declines_cleanly(self):
        fake = _FakeApi(delete_result=_DELETE_SUCCESS)
        cmd = _make_command(fake_api=fake)[0]
        rc, stdout, _err, calls = _run(
            cmd,
            yes=False,
            resolved_name='proj',
            input_side_effect=EOFError(),
            fake_api=fake,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])
        self.assertIn('was not deleted', stdout)

    def test_prompt_names_the_app_and_is_irreversible(self):
        fake = _FakeApi()
        cmd = _make_command(fake_api=fake)[0]
        _rc, _out, stderr, _calls = _run(
            cmd,
            yes=False,
            resolved_name='my-proj',
            input_return='n',
            fake_api=fake,
        )
        self.assertIn('my-proj', stderr)
        self.assertIn('[y/N]', stderr)
        self.assertIn('cannot be undone', stderr)

    def test_headless_without_yes_returns_rc_252(self):
        fake = _FakeApi()
        cmd = _make_command(fake_api=fake)[0]
        with patch('builtins.input') as mock_input:
            rc, stdout, stderr, calls = _run(
                cmd,
                yes=False,
                ci=True,
                resolved_name='proj',
                fake_api=fake,
            )
        mock_input.assert_not_called()
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--yes', stderr)
        self.assertEqual(stdout, '')
        self.assertEqual(calls, [])

    def test_headless_with_yes_deletes_without_prompting(self):
        fake = _FakeApi(delete_result=_DELETE_SUCCESS)
        cmd = _make_command(fake_api=fake)[0]
        with patch('builtins.input') as mock_input:
            rc, _out, _err, calls = _run(
                cmd,
                yes=True,
                ci=True,
                resolved_name='proj',
                fake_api=fake,
            )
        mock_input.assert_not_called()
        self.assertEqual(rc, 0)
        self.assertEqual(
            calls,
            [('list_environments', ('proj',)), ('delete_app', ('proj',))],
        )

    def test_credentials_are_checked_before_the_prompt(self):
        # The app is read before the prompt, so credentials come first:
        # a run without them never asks to delete anything.
        fake = _FakeApi()
        cmd = _make_command(fake_api=fake)[0]
        rc, _out, err, calls = _run(
            cmd,
            yes=False,
            resolved_name='proj',
            input_return='y',
            validate_side_effect=AuthError('no creds'),
            fake_api=fake,
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertNotIn('[y/N]', err)
        self.assertEqual(calls, [])
        self.assertEqual(fake.get_app_calls, [])

    def test_declining_reads_the_app_but_changes_nothing(self):
        fake = _FakeApi()
        cmd = _make_command(fake_api=fake)[0]
        with patch(
            'awscli.customizations.amplifygen3.app.delete.'
            'validate_aws_credentials',
        ) as mock_creds:
            parsed_args = _make_parsed_args(yes=False)
            parsed_globals = _make_parsed_globals()
            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    patch.dict(os.environ, {'CI': ''}, clear=False)
                )
                stack.enter_context(
                    patch(
                        'awscli.customizations.amplifygen3.app.delete.'
                        'AmplifyApiClient',
                        return_value=fake,
                    )
                )
                stack.enter_context(
                    patch(
                        'awscli.customizations.amplifygen3.app.delete.'
                        'resolve_app_name',
                        return_value='proj',
                    )
                )
                stack.enter_context(patch('builtins.input', return_value='n'))
                stack.enter_context(patch('sys.stdout', io.StringIO()))
                stack.enter_context(patch('sys.stderr', io.StringIO()))
                rc = cmd._run_main(parsed_args, parsed_globals)
            self.assertEqual(rc, 0)
            mock_creds.assert_called_once()
            self.assertEqual(fake.get_app_calls, ['proj'])
            self.assertEqual(fake.calls, [])


# ======================================================================
# Property-based tests
# ======================================================================


class TestSingleDeleteCall(unittest.TestCase):
    """Exactly one delete_app call on the confirmed path, preceded by
    exactly one list_environments call (IAM-role cleanup enumeration)
    for an app with no environments."""

    def test_exactly_one_delete_app_call(self):
        for name, json_mode in itertools.product(
            _EXAMPLE_NAMES,
            (False, True),
        ):
            with self.subTest(name=name, json_mode=json_mode):
                fake_api = _FakeApi(delete_result=_DELETE_SUCCESS)
                cmd, _s, fake_api = _make_command(fake_api=fake_api)
                rc, _out, _err, calls = _run(
                    cmd,
                    resolved_name=name,
                    output='json' if json_mode else None,
                    fake_api=fake_api,
                )
                self.assertEqual(rc, 0)
                self.assertEqual(
                    calls,
                    [('list_environments', (name,)), ('delete_app', (name,))],
                )


class TestZeroChildAndIntegrationCalls(unittest.TestCase):
    """Zero child-teardown and zero integration/list calls on every path."""

    _PATHS = [
        'success',
        'idempotent_notfound',
        'declined',
        'eof',
        'ctrl_c',
        'resolution_failure',
        'headless_no_yes',
        'credential_failure',
        'runtime_error',
    ]

    def _drive(self, path, name):
        if path == 'success':
            fake = _FakeApi(delete_result=_DELETE_SUCCESS)
            return _run(
                _make_command(fake_api=fake)[0],
                resolved_name=name,
                fake_api=fake,
            )
        if path == 'idempotent_notfound':
            fake = _FakeApi(
                delete_result=AmplifyResourceNotFoundError('missing')
            )
            return _run(
                _make_command(fake_api=fake)[0],
                resolved_name=name,
                fake_api=fake,
            )
        if path == 'declined':
            fake = _FakeApi()
            return _run(
                _make_command(fake_api=fake)[0],
                resolved_name=name,
                yes=False,
                input_return='n',
                fake_api=fake,
            )
        if path == 'eof':
            fake = _FakeApi()
            return _run(
                _make_command(fake_api=fake)[0],
                resolved_name=name,
                yes=False,
                input_side_effect=EOFError(),
                fake_api=fake,
            )
        if path == 'ctrl_c':
            fake = _FakeApi(delete_result=KeyboardInterrupt())
            return _run(
                _make_command(fake_api=fake)[0],
                resolved_name=name,
                fake_api=fake,
            )
        if path == 'resolution_failure':
            fake = _FakeApi()
            return _run(
                _make_command(fake_api=fake)[0],
                resolved_name='',
                fake_api=fake,
            )
        if path == 'headless_no_yes':
            fake = _FakeApi()
            return _run(
                _make_command(fake_api=fake)[0],
                yes=False,
                ci=True,
                resolved_name=name,
                fake_api=fake,
            )
        if path == 'credential_failure':
            fake = _FakeApi()
            return _run(
                _make_command(fake_api=fake)[0],
                resolved_name=name,
                validate_side_effect=AuthError('no creds'),
                fake_api=fake,
            )
        if path == 'runtime_error':
            fake = _FakeApi(delete_result=AmplifyError('boom'))
            return _run(
                _make_command(fake_api=fake)[0],
                resolved_name=name,
                fake_api=fake,
            )
        raise AssertionError(path)

    def test_no_forbidden_calls_on_any_path(self):
        for path, name in itertools.product(self._PATHS, _EXAMPLE_NAMES):
            with self.subTest(path=path, name=name):
                _rc, _out, _err, calls = self._drive(path, name)
                method_names = {m for m, _args in calls}
                self.assertEqual(method_names & _FORBIDDEN_METHODS, set())
                # The only wire calls the command ever makes are
                # list_environments/get_environment (IAM-role cleanup)
                # and delete_app.
                self.assertLessEqual(method_names, _ALLOWED_METHODS)


# ======================================================================
# IAM role cleanup (the fix: `app delete` must not orphan the app's
# environments' Amplify-managed IAM roles)
# ======================================================================


class TestIamRoleCleanup(unittest.TestCase):
    """``app delete`` cleans up every environment's Amplify-managed IAM
    role, before ``delete_app``, mirroring ``env delete``'s existing
    single-environment cleanup pattern."""

    _PREVIEW_PROD_ENVIRONMENTS = [
        {'EnvironmentName': 'preview'},
        {'EnvironmentName': 'production'},
    ]

    def _role_arn(self, app, env):
        return (
            f'arn:aws:iam::123456789012:role/Amplify-{app}-{env}-role-abcd1234'
        )

    def test_preview_and_production_roles_both_deleted_before_delete_app(
        self,
    ):
        app = 'my-app'
        fake = _FakeApi(
            delete_result=_DELETE_SUCCESS,
            environments=self._PREVIEW_PROD_ENVIRONMENTS,
            env_role_arns={
                'preview': self._role_arn(app, 'preview'),
                'production': self._role_arn(app, 'production'),
            },
        )
        with patch(
            'awscli.customizations.amplifygen3.app.delete.'
            'delete_iam_role_for_env'
        ) as mock_iam_delete:
            mock_iam_delete.return_value = True
            rc, _out, _err, calls = _run(
                _make_command(fake_api=fake)[0],
                resolved_name=app,
                fake_api=fake,
            )

        self.assertEqual(rc, 0)
        # Both roles are deleted BEFORE delete_app: list_environments and
        # every get_environment call precede it in the recorded order.
        delete_app_index = calls.index(('delete_app', (app,)))
        for i, call in enumerate(calls):
            if call[0] in ('list_environments', 'get_environment'):
                self.assertLess(i, delete_app_index)
        self.assertEqual(mock_iam_delete.call_count, 2)
        called_role_names = {c.args[1] for c in mock_iam_delete.call_args_list}
        self.assertEqual(
            called_role_names,
            {
                f'Amplify-{app}-preview-role-abcd1234',
                f'Amplify-{app}-production-role-abcd1234',
            },
        )

    def test_frontend_only_app_still_cleans_up_both_roles(self):
        # create_iam_roles doesn't branch on frontend/backend -- it always
        # provisions preview + production roles -- so a "frontend-only"
        # app (represented here, as elsewhere in this codebase, simply as
        # an app whose only environments are the two built-ins with no
        # backend-specific config) must get the same cleanup.
        app = 'frontend-app'
        fake = _FakeApi(
            delete_result=_DELETE_SUCCESS,
            environments=self._PREVIEW_PROD_ENVIRONMENTS,
            env_role_arns={
                'preview': self._role_arn(app, 'preview'),
                'production': self._role_arn(app, 'production'),
            },
        )
        with patch(
            'awscli.customizations.amplifygen3.app.delete.'
            'delete_iam_role_for_env'
        ) as mock_iam_delete:
            mock_iam_delete.return_value = True
            rc, _out, _err, calls = _run(
                _make_command(fake_api=fake)[0],
                resolved_name=app,
                fake_api=fake,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(mock_iam_delete.call_count, 2)
        self.assertIn(('delete_app', (app,)), calls)

    def test_custom_environment_role_also_cleaned_up(self):
        app = 'my-app'
        environments = self._PREVIEW_PROD_ENVIRONMENTS + [
            {'EnvironmentName': 'staging'},
        ]
        fake = _FakeApi(
            delete_result=_DELETE_SUCCESS,
            environments=environments,
            env_role_arns={
                'preview': self._role_arn(app, 'preview'),
                'production': self._role_arn(app, 'production'),
                'staging': self._role_arn(app, 'staging'),
            },
        )
        with patch(
            'awscli.customizations.amplifygen3.app.delete.'
            'delete_iam_role_for_env'
        ) as mock_iam_delete:
            mock_iam_delete.return_value = True
            rc, _out, _err, _calls = _run(
                _make_command(fake_api=fake)[0],
                resolved_name=app,
                fake_api=fake,
            )

        self.assertEqual(rc, 0)
        called_role_names = {c.args[1] for c in mock_iam_delete.call_args_list}
        self.assertEqual(
            called_role_names,
            {
                f'Amplify-{app}-preview-role-abcd1234',
                f'Amplify-{app}-production-role-abcd1234',
                f'Amplify-{app}-staging-role-abcd1234',
            },
        )

    def test_non_amplify_managed_role_is_not_deleted(self):
        # A customer-provided role ARN does not match the Amplify-managed
        # naming convention, so get_amplify_role_name_for_env returns None
        # and delete_iam_role_for_env must never be called for it.
        app = 'my-app'
        fake = _FakeApi(
            delete_result=_DELETE_SUCCESS,
            environments=[{'EnvironmentName': 'staging'}],
            env_role_arns={
                'staging': 'arn:aws:iam::123456789012:role/CustomerRole',
            },
        )
        with patch(
            'awscli.customizations.amplifygen3.app.delete.'
            'delete_iam_role_for_env'
        ) as mock_iam_delete:
            rc, _out, _err, _calls = _run(
                _make_command(fake_api=fake)[0],
                resolved_name=app,
                fake_api=fake,
            )

        self.assertEqual(rc, 0)
        mock_iam_delete.assert_not_called()

    def test_one_role_deletion_failure_warns_and_continues(self):
        app = 'my-app'
        fake = _FakeApi(
            delete_result=_DELETE_SUCCESS,
            environments=self._PREVIEW_PROD_ENVIRONMENTS,
            env_role_arns={
                'preview': self._role_arn(app, 'preview'),
                'production': self._role_arn(app, 'production'),
            },
        )

        def _iam_delete_side_effect(session, role_name, region_name=None):
            if 'preview' in role_name:
                raise AmplifyError('AccessDenied deleting role')
            return True

        with patch(
            'awscli.customizations.amplifygen3.app.delete.'
            'delete_iam_role_for_env',
            side_effect=_iam_delete_side_effect,
        ) as mock_iam_delete:
            rc, _out, stderr, calls = _run(
                _make_command(fake_api=fake)[0],
                resolved_name=app,
                fake_api=fake,
            )

        # Both roles are attempted despite the first one failing.
        self.assertEqual(mock_iam_delete.call_count, 2)
        # A warning is written to stderr naming the failed environment.
        self.assertIn('preview', stderr)
        self.assertIn('Warning', stderr)
        # delete_app still runs, and the command still succeeds overall.
        self.assertIn(('delete_app', (app,)), calls)
        self.assertEqual(rc, 0)

    def test_list_environments_failure_warns_and_still_deletes_app(self):
        # Models an app that is already partially gone (or any other
        # list_environments failure): the command must not crash, must
        # warn, and must still call delete_app.
        app = 'my-app'
        fake = _FakeApi(
            delete_result=_DELETE_SUCCESS,
            list_environments_result=AmplifyResourceNotFoundError(
                'App not found'
            ),
        )
        rc, _out, stderr, calls = _run(
            _make_command(fake_api=fake)[0], resolved_name=app, fake_api=fake
        )

        self.assertEqual(rc, 0)
        self.assertIn('Warning', stderr)
        self.assertEqual(
            calls, [('list_environments', (app,)), ('delete_app', (app,))]
        )

    def test_get_environment_failure_for_one_env_warns_and_continues(self):
        app = 'my-app'
        fake = _FakeApi(
            delete_result=_DELETE_SUCCESS,
            environments=self._PREVIEW_PROD_ENVIRONMENTS,
            env_role_arns={
                'production': self._role_arn(app, 'production'),
            },
            get_environment_results={
                'preview': AmplifyError('transient failure'),
            },
        )
        with patch(
            'awscli.customizations.amplifygen3.app.delete.'
            'delete_iam_role_for_env'
        ) as mock_iam_delete:
            mock_iam_delete.return_value = True
            rc, _out, stderr, calls = _run(
                _make_command(fake_api=fake)[0],
                resolved_name=app,
                fake_api=fake,
            )

        self.assertEqual(rc, 0)
        self.assertIn('Warning', stderr)
        # Only the production role gets deleted (preview's get_environment
        # failed), but the command continues and still deletes the app.
        mock_iam_delete.assert_called_once_with(
            unittest.mock.ANY,
            f'Amplify-{app}-production-role-abcd1234',
            region_name='us-east-1',
            parsed_globals=unittest.mock.ANY,
        )
        self.assertIn(('delete_app', (app,)), calls)

    def test_zero_environments_skips_role_deletion_and_still_deletes_app(
        self,
    ):
        app = 'my-app'
        fake = _FakeApi(delete_result=_DELETE_SUCCESS, environments=[])
        with patch(
            'awscli.customizations.amplifygen3.app.delete.'
            'delete_iam_role_for_env'
        ) as mock_iam_delete:
            rc, _out, _err, calls = _run(
                _make_command(fake_api=fake)[0],
                resolved_name=app,
                fake_api=fake,
            )

        self.assertEqual(rc, 0)
        mock_iam_delete.assert_not_called()
        self.assertEqual(
            calls, [('list_environments', (app,)), ('delete_app', (app,))]
        )


class TestIdempotentDispatch(unittest.TestCase):
    """Idempotent not-found handling from a single signal."""

    def test_dispatch_matches_outcome(self):
        for name, kind in itertools.product(
            _EXAMPLE_NAMES,
            ('success', 'notfound', 'other_error'),
        ):
            with self.subTest(name=name, kind=kind):
                if kind == 'success':
                    result = _DELETE_SUCCESS
                elif kind == 'notfound':
                    result = AmplifyResourceNotFoundError('missing')
                else:
                    result = AmplifyError('kaboom')
                fake = _FakeApi(delete_result=result)
                cmd = _make_command(fake_api=fake)[0]
                rc, stdout, stderr, calls = _run(
                    cmd, resolved_name=name, fake_api=fake
                )

                self.assertEqual(
                    calls,
                    [('list_environments', (name,)), ('delete_app', (name,))],
                )
                if kind == 'success':
                    self.assertEqual(rc, 0)
                    self.assertIn('deleted', stdout)
                    self.assertNotIn('does not exist', stdout)
                elif kind == 'notfound':
                    self.assertEqual(rc, 0)
                    self.assertIn(
                        'does not exist. Nothing was deleted.', stdout
                    )
                else:
                    self.assertEqual(rc, GENERAL_ERROR_RC)
                    self.assertIn(f'Failed to delete app {name}:', stderr)


class TestResolutionParity(unittest.TestCase):
    """Resolution parity with ``aws amplifygen3 app create``."""

    @staticmethod
    def _write(path, name):
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({'name': name}, f)

    _NAME_ARGS = [None, 'proj']
    _AMPLIFY_NAMES = [None, 'amplify-proj']
    _PKG_NAMES = [None, 'pkg-proj', '@org/scoped']
    _CONFIG_FILES = ['amplify.jsonc', 'custom.jsonc']

    def test_forwarded_name_equals_resolver_output(self):
        from awscli.customizations.amplifygen3.app.utils import (
            resolve_app_name,
        )

        for name_arg, amplify_name, pkg_name, config_file in itertools.product(
            self._NAME_ARGS,
            self._AMPLIFY_NAMES,
            self._PKG_NAMES,
            self._CONFIG_FILES,
        ):
            with self.subTest(
                name_arg=name_arg,
                amplify_name=amplify_name,
                pkg_name=pkg_name,
                config_file=config_file,
            ):
                prev_cwd = os.getcwd()
                tmpdir = tempfile.mkdtemp()
                try:
                    os.chdir(tmpdir)
                    if amplify_name is not None:
                        self._write(
                            os.path.join(tmpdir, config_file), amplify_name
                        )
                    if pkg_name is not None:
                        self._write(
                            os.path.join(tmpdir, 'package.json'), pkg_name
                        )

                    expected = resolve_app_name(name_arg, config_file)
                    # Source 4 (cwd basename) is always non-empty here, so
                    # resolution never fails in this property.
                    self.assertTrue(expected)

                    fake = _FakeApi(delete_result=_DELETE_SUCCESS)
                    cmd = _make_command(fake_api=fake)[0]
                    rc, _out, _err, calls = _run(
                        cmd, app=name_arg, config=config_file, fake_api=fake
                    )

                    self.assertEqual(rc, 0)
                    self.assertEqual(
                        calls,
                        [
                            ('list_environments', (expected,)),
                            ('delete_app', (expected,)),
                        ],
                    )
                finally:
                    os.chdir(prev_cwd)
                    shutil.rmtree(tmpdir, ignore_errors=True)


class TestValidationOrder(unittest.TestCase):
    """Validation order and pre-delete no-mutation."""

    def _drive(self, *, resolved_name, yes, ci, validate_side_effect):
        parsed_args = _make_parsed_args(yes=yes)
        parsed_globals = _make_parsed_globals()
        cmd = DeleteCommand(_make_session())
        env = {'CI': 'true'} if ci else {'CI': ''}
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, env, clear=False))
            client_cls = stack.enter_context(
                patch(
                    'awscli.customizations.amplifygen3.app.delete.AmplifyApiClient'
                )
            )
            validate = stack.enter_context(
                patch(
                    'awscli.customizations.amplifygen3.app.delete.'
                    'validate_aws_credentials'
                )
            )
            if validate_side_effect is not None:
                validate.side_effect = validate_side_effect
            stack.enter_context(
                patch(
                    'awscli.customizations.amplifygen3.app.delete.'
                    'resolve_app_name',
                    return_value=resolved_name,
                )
            )
            stack.enter_context(
                patch('builtins.input', side_effect=EOFError())
            )
            stack.enter_context(patch('sys.stdout', io.StringIO()))
            stack.enter_context(patch('sys.stderr', io.StringIO()))
            rc = cmd._run_main(parsed_args, parsed_globals)
        return rc, client_cls, validate

    def test_no_later_step_runs(self):
        stages = ['resolve', 'confirmation_headless', 'credentials']
        for name, stage in itertools.product(_EXAMPLE_NAMES, stages):
            with self.subTest(name=name, stage=stage):
                if stage == 'resolve':
                    rc, client_cls, validate = self._drive(
                        resolved_name='',
                        yes=True,
                        ci=False,
                        validate_side_effect=None,
                    )
                    self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                    validate.assert_not_called()
                    client_cls.assert_not_called()
                elif stage == 'confirmation_headless':
                    rc, client_cls, validate = self._drive(
                        resolved_name=name,
                        yes=False,
                        ci=True,
                        validate_side_effect=None,
                    )
                    self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                    validate.assert_not_called()
                    client_cls.assert_not_called()
                else:  # credentials
                    rc, client_cls, validate = self._drive(
                        resolved_name=name,
                        yes=True,
                        ci=False,
                        validate_side_effect=AuthError('no creds'),
                    )
                    self.assertEqual(rc, CONFIGURATION_ERROR_RC)
                    validate.assert_called_once()
                    # The client is constructed only AFTER credentials
                    # validate.
                    client_cls.assert_not_called()


class TestRuntimeError(unittest.TestCase):
    """Runtime error to RC 1 with documented prefix and verbatim message."""

    def test_runtime_error_rc1_exact_stderr(self):
        for name, e_message in itertools.product(
            _EXAMPLE_NAMES,
            _EXAMPLE_ERROR_MESSAGES,
        ):
            with self.subTest(name=name, e_message=e_message):
                fake = _FakeApi(delete_result=AmplifyError(e_message))
                cmd = _make_command(fake_api=fake)[0]
                # JSON mode suppresses the optional progress line so stderr
                # carries only the error line (RC 9 errors stay plain text).
                rc, stdout, stderr, _calls = _run(
                    cmd, resolved_name=name, output='json', fake_api=fake
                )
                self.assertEqual(rc, GENERAL_ERROR_RC)
                self.assertEqual(
                    stderr, f'Failed to delete app {name}: {e_message}\n'
                )
                self.assertEqual(stdout, '')


class TestJsonOutputAndSuppression(_DeleteFsTestCase):
    """JSON-mode output and suppression."""

    def test_json_mode_shapes_and_suppression(self):
        for name, kind in itertools.product(
            _EXAMPLE_NAMES,
            ('success', 'idempotent'),
        ):
            with self.subTest(name=name, kind=kind):
                result = (
                    _DELETE_SUCCESS
                    if kind == 'success'
                    else AmplifyResourceNotFoundError('missing')
                )
                fake = _FakeApi(delete_result=result)
                cmd = _make_command(fake_api=fake)[0]
                rc, stdout, stderr, _calls = _run(
                    cmd, resolved_name=name, output='json', fake_api=fake
                )
                self.assertEqual(rc, 0)
                doc = json.loads(stdout)
                self.assertEqual(doc['AppName'], name)
                if kind == 'success':
                    self.assertIs(doc['deleted'], True)
                    self.assertNotIn('deployments', doc)
                    self.assertNotIn('environments', doc)
                else:
                    self.assertIs(doc['deleted'], False)
                    self.assertIn(name, doc['message'])
                # JSON mode suppresses the progress line and the
                # integration hint.
                self.assertEqual(stderr, '')

    def test_human_mode_message_and_stderr(self):
        for name, kind in itertools.product(
            _EXAMPLE_NAMES,
            ('success', 'idempotent'),
        ):
            with self.subTest(name=name, kind=kind):
                result = (
                    _DELETE_SUCCESS
                    if kind == 'success'
                    else AmplifyResourceNotFoundError('missing')
                )
                fake = _FakeApi(delete_result=result)
                cmd = _make_command(fake_api=fake)[0]
                # --yes skips the prompt so the progress line and hint are
                # exercised on the success path without a stdin dependency.
                rc, stdout, stderr, _calls = _run(
                    cmd, resolved_name=name, yes=True, fake_api=fake
                )
                self.assertEqual(rc, 0)
                if kind == 'success':
                    self.assertEqual(stdout, f"\u2713 App '{name}' deleted.\n")
                    self.assertNotIn('deployments', stdout)
                    self.assertIn("Deleting app", stderr)  # progress line
                    self.assertIn(
                        'aws amplifygen3 integration delete', stderr
                    )  # hint
                else:
                    self.assertIn(
                        'does not exist. Nothing was deleted.', stdout
                    )
                    # The integration hint is gated on the success message
                    # only.
                    self.assertNotIn(
                        'aws amplifygen3 integration delete', stderr
                    )

    def test_json_mode_error_is_plain_text(self):
        for name, e_message in itertools.product(
            _EXAMPLE_NAMES,
            _EXAMPLE_ERROR_MESSAGES,
        ):
            with self.subTest(name=name, e_message=e_message):
                fake = _FakeApi(delete_result=AmplifyError(e_message))
                cmd = _make_command(fake_api=fake)[0]
                rc, stdout, stderr, _calls = _run(
                    cmd, resolved_name=name, output='json', fake_api=fake
                )
                self.assertEqual(rc, GENERAL_ERROR_RC)
                self.assertEqual(stdout, '')
                self.assertEqual(
                    stderr, f'Failed to delete app {name}: {e_message}\n'
                )


class TestIntegrationCarveOutAndFilePreservation(_DeleteFsTestCase):
    """Integration carve-out and local-file preservation."""

    _SCENARIOS = [
        'success',
        'idempotent',
        'validation_failure',
        'runtime_error',
        'interrupt',
    ]

    def _drive(self, scenario, name):
        if scenario == 'success':
            fake = _FakeApi(delete_result=_DELETE_SUCCESS)
            return _run(
                _make_command(fake_api=fake)[0],
                resolved_name=name,
                fake_api=fake,
            )
        if scenario == 'idempotent':
            fake = _FakeApi(
                delete_result=AmplifyResourceNotFoundError('missing')
            )
            return _run(
                _make_command(fake_api=fake)[0],
                resolved_name=name,
                fake_api=fake,
            )
        if scenario == 'validation_failure':
            fake = _FakeApi()
            return _run(
                _make_command(fake_api=fake)[0],
                resolved_name='',
                fake_api=fake,
            )
        if scenario == 'runtime_error':
            fake = _FakeApi(delete_result=AmplifyError('boom'))
            return _run(
                _make_command(fake_api=fake)[0],
                resolved_name=name,
                fake_api=fake,
            )
        # interrupt
        fake = _FakeApi(delete_result=KeyboardInterrupt())
        return _run(
            _make_command(fake_api=fake)[0], resolved_name=name, fake_api=fake
        )

    def test_files_preserved_and_no_integration_calls(self):
        before_amplify = self._snapshot(self._amplify_jsonc_path)
        before_pkg = self._snapshot(self._package_json_path)

        for name, scenario in itertools.product(
            _EXAMPLE_NAMES,
            self._SCENARIOS,
        ):
            with self.subTest(name=name, scenario=scenario):
                _rc, _stdout, stderr, calls = self._drive(scenario, name)

                method_names = {m for m, _a in calls}
                self.assertNotIn(
                    'delete_integration_configuration', method_names
                )
                self.assertNotIn('delete_integration_connection', method_names)

                self.assertEqual(
                    self._snapshot(self._amplify_jsonc_path), before_amplify
                )
                self.assertEqual(
                    self._snapshot(self._package_json_path), before_pkg
                )

                if scenario == 'success':
                    self.assertIn('aws amplifygen3 integration delete', stderr)


class TestCancellation(unittest.TestCase):
    """Cancellation invariants.

    NOTE: ``DeleteCommand`` inherits the shared ``AmplifyBaseCommand``
    interrupt envelope, which returns RC 130 and writes ``Cancelled.\\n``
    to stderr (the convention used and asserted by every other amplify
    leaf).
    """

    class _InterruptingStderr(io.StringIO):
        def __init__(self, trigger):
            super().__init__()
            self._trigger = trigger
            self._armed = True

        def write(self, s):
            if self._armed and self._trigger in s:
                self._armed = False
                raise KeyboardInterrupt()
            return super().write(s)

    def test_interrupt_returns_rc_130_no_extra_calls(self):
        points = ['prompt', 'stdin', 'during_delete']
        for name, point in itertools.product(_EXAMPLE_NAMES, points):
            with self.subTest(name=name, point=point):
                if point == 'prompt':
                    fake = _FakeApi()
                    stderr_obj = self._InterruptingStderr('[y/N]')
                    rc, stdout, stderr, calls = _run(
                        _make_command(fake_api=fake)[0],
                        resolved_name=name,
                        yes=False,
                        input_return='y',
                        stderr_obj=stderr_obj,
                        fake_api=fake,
                    )
                elif point == 'stdin':
                    fake = _FakeApi()

                    def _raise(prompt=''):
                        raise KeyboardInterrupt()

                    rc, stdout, stderr, calls = _run(
                        _make_command(fake_api=fake)[0],
                        resolved_name=name,
                        yes=False,
                        input_side_effect=_raise,
                        fake_api=fake,
                    )
                else:  # during_delete
                    fake = _FakeApi(delete_result=KeyboardInterrupt())
                    rc, stdout, stderr, calls = _run(
                        _make_command(fake_api=fake)[0],
                        resolved_name=name,
                        fake_api=fake,
                    )

                self.assertEqual(rc, 130)
                self.assertEqual(stdout, '')
                self.assertIn('Cancelled.\n', stderr)
                method_names = {m for m, _a in calls}
                self.assertEqual(method_names & _FORBIDDEN_METHODS, set())
                if point == 'during_delete':
                    # IAM cleanup (list_environments on this app with no
                    # environments) runs before the interrupted delete_app
                    # call; nothing runs after it (no compensating
                    # rollback).
                    self.assertEqual(
                        calls,
                        [
                            ('list_environments', (name,)),
                            ('delete_app', (name,)),
                        ],
                    )
                else:
                    self.assertNotIn('delete_app', method_names)


class TestSuccessNamesApp(unittest.TestCase):
    """Success message names the resolved app name."""

    def test_success_message_names_app(self):
        for name, json_mode in itertools.product(
            _EXAMPLE_NAMES,
            (False, True),
        ):
            with self.subTest(name=name, json_mode=json_mode):
                fake = _FakeApi(delete_result=_DELETE_SUCCESS)
                cmd = _make_command(fake_api=fake)[0]
                rc, stdout, _err, _calls = _run(
                    cmd,
                    resolved_name=name,
                    output='json' if json_mode else None,
                    fake_api=fake,
                )
                self.assertEqual(rc, 0)
                if json_mode:
                    self.assertEqual(json.loads(stdout)['AppName'], name)
                else:
                    self.assertIn(name, stdout)
                    self.assertEqual(stdout, f"\u2713 App '{name}' deleted.\n")


# ======================================================================
# Example-based unit tests
# ======================================================================


class TestArgTableShape(unittest.TestCase):
    """The command declares exactly app / config / yes, all optional,
    with ``config`` defaulting to ``amplify.jsonc``.

    Asserted against ``_build_arg_table()`` rather than the declarative
    ``ARG_TABLE``: ``--app`` carries a ``-a`` short alias and ``--yes``
    a ``-y`` short alias, both spliced in there.
    """

    def setUp(self):
        self.arg_table = DeleteCommand(_make_session())._build_arg_table()

    def test_arg_table_has_exactly_three_flags(self):
        self.assertEqual(set(self.arg_table), {'app', 'config', 'yes'})
        self.assertEqual(len(self.arg_table), 3)

    def test_app_is_listed_first(self):
        # The generated synopsis follows arg-table order, so --app
        # is listed ahead of the rest.
        self.assertEqual(list(self.arg_table)[0], 'app')

    def test_app_and_config_optional(self):
        for name in ('app', 'config'):
            self.assertFalse(self.arg_table[name].required)

    def test_yes_has_short_alias_and_defaults_false(self):
        self.assertEqual(self.arg_table['yes']._short_name, '-y')
        self.assertEqual(self.arg_table['yes']._action, 'store_true')
        self.assertEqual(self.arg_table['yes']._default, False)

    def test_confirm_flag_no_longer_exists(self):
        self.assertNotIn('confirm', self.arg_table)


class TestSubcommandRegistration(unittest.TestCase):
    """``delete`` is registered on ``AppCommand`` after ``edit``."""

    def test_delete_registered_with_correct_class(self):
        registered = {
            e['name']: e['command_class'] for e in AppCommand.SUBCOMMANDS
        }
        self.assertIn('delete', registered)
        self.assertIs(registered['delete'], DeleteCommand)

    def test_delete_follows_edit(self):
        names = [e['name'] for e in AppCommand.SUBCOMMANDS]
        self.assertEqual(names.index('delete'), names.index('edit') + 1)

    def test_update_alias_is_not_registered(self):
        names = [e['name'] for e in AppCommand.SUBCOMMANDS]
        self.assertNotIn('update', names)


class TestExampleEdgeCases(unittest.TestCase):
    """Single-event edge cases for ``DeleteCommand``."""

    def test_resolution_failure_rc2_zero_delete(self):
        fake = _FakeApi()
        rc, _out, stderr, calls = _run(
            _make_command(fake_api=fake)[0], resolved_name='', fake_api=fake
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('Could not resolve', stderr)
        self.assertEqual(calls, [])

    def test_success_via_none_return_rc0(self):
        # The real wrapper returns None on a successful DELETE; that is
        # success, NOT the idempotent not-found path.
        fake = _FakeApi(delete_result=None)
        rc, stdout, _err, calls = _run(
            _make_command(fake_api=fake)[0],
            resolved_name='my-proj',
            fake_api=fake,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, "\u2713 App 'my-proj' deleted.\n")
        self.assertEqual(
            calls,
            [
                ('list_environments', ('my-proj',)),
                ('delete_app', ('my-proj',)),
            ],
        )

    def test_idempotent_via_not_found_rc0(self):
        fake = _FakeApi(delete_result=AmplifyResourceNotFoundError('missing'))
        rc, stdout, _err, calls = _run(
            _make_command(fake_api=fake)[0],
            resolved_name='my-proj',
            fake_api=fake,
        )
        self.assertEqual(rc, 0)
        self.assertIn('does not exist. Nothing was deleted.', stdout)
        self.assertEqual(
            calls,
            [
                ('list_environments', ('my-proj',)),
                ('delete_app', ('my-proj',)),
            ],
        )

    def test_idempotent_message_is_marked_with_cross_mark(self):
        fake = _FakeApi(delete_result=AmplifyResourceNotFoundError('missing'))
        rc, stdout, _err, _calls = _run(
            _make_command(fake_api=fake)[0],
            resolved_name='my-proj',
            fake_api=fake,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            stdout,
            "\u2717 App 'my-proj' does not exist. Nothing was deleted.\n",
        )

    def test_progress_line_is_marked_with_in_progress_mark(self):
        fake = _FakeApi(delete_result=_DELETE_SUCCESS)
        rc, _out, stderr, _calls = _run(
            _make_command(fake_api=fake)[0],
            resolved_name='my-proj',
            fake_api=fake,
        )
        self.assertEqual(rc, 0)
        self.assertIn("\u2192 Deleting app 'my-proj'...\n", stderr)

    def test_runtime_error_rc1_prefix_empty_stdout(self):
        fake = _FakeApi(delete_result=AmplifyError('service exploded'))
        rc, stdout, stderr, _calls = _run(
            _make_command(fake_api=fake)[0],
            resolved_name='my-proj',
            fake_api=fake,
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Failed to delete app my-proj:', stderr)
        self.assertEqual(stdout, '')

    def test_stderr_write_failure_still_rc1(self):
        class _RaisingStderr(io.StringIO):
            def write(self, s):
                raise OSError('closed stderr')

        fake = _FakeApi(delete_result=AmplifyError('boom'))
        # JSON mode: no progress-line write, so the only stderr write is
        # the error line -- and even that failing must not change RC 1.
        rc, _stdout, _stderr, _calls = _run(
            _make_command(fake_api=fake)[0],
            resolved_name='my-proj',
            output='json',
            stderr_obj=_RaisingStderr(),
            fake_api=fake,
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)

    def test_structured_output_gate_drives_renderer_dispatch(self):
        parsed_args = _make_parsed_args(yes=True)
        parsed_globals = _make_parsed_globals(output='json')
        for json_return in (True, False):
            fake = _FakeApi(delete_result=_DELETE_SUCCESS)
            cmd = DeleteCommand(_make_session())
            stdout_buf = io.StringIO()
            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    patch.dict(os.environ, {'CI': ''}, clear=False)
                )
                stack.enter_context(
                    patch(
                        'awscli.customizations.amplifygen3.app.delete.'
                        'AmplifyApiClient',
                        return_value=fake,
                    )
                )
                stack.enter_context(
                    patch(
                        'awscli.customizations.amplifygen3.app.delete.'
                        'validate_aws_credentials'
                    )
                )
                stack.enter_context(
                    patch(
                        'awscli.customizations.amplifygen3.app.delete.'
                        'resolve_app_name',
                        return_value='my-proj',
                    )
                )
                mock_json = stack.enter_context(
                    patch(
                        'awscli.customizations.amplifygen3.app.delete.'
                        'wants_structured_output',
                        return_value=json_return,
                    )
                )
                stack.enter_context(
                    patch('builtins.input', side_effect=EOFError())
                )
                stack.enter_context(patch('sys.stdout', stdout_buf))
                stack.enter_context(patch('sys.stderr', io.StringIO()))
                rc = cmd._run_main(parsed_args, parsed_globals)
            self.assertEqual(rc, 0)
            mock_json.assert_called_with(parsed_globals)
            stdout = stdout_buf.getvalue()
            if json_return:
                self.assertEqual(json.loads(stdout)['deleted'], True)
            else:
                self.assertEqual(stdout, "\u2713 App 'my-proj' deleted.\n")

    def test_help_short_circuits_without_constructing_client(self):
        # ``--help`` routes through ``create_help_command`` and never
        # reaches ``_run_main``, so ``AmplifyApiClient`` is never built.
        # The real help renderer is stubbed so the test does not depend
        # on a pager being present on the host.
        cmd = DeleteCommand(_make_session())
        help_stub = MagicMock(return_value=0)
        with (
            patch.object(
                DeleteCommand, 'create_help_command', return_value=help_stub
            ) as make_help,
            patch(
                'awscli.customizations.amplifygen3.app.delete.AmplifyApiClient'
            ) as client_cls,
            patch('sys.stdout', io.StringIO()),
            patch('sys.stderr', io.StringIO()),
        ):
            rc = cmd(['help'], _make_parsed_globals())
        self.assertIn(rc, (0, None))
        make_help.assert_called_once()
        help_stub.assert_called_once()
        client_cls.assert_not_called()


# ======================================================================
# Help-text contract tests
# ======================================================================


class TestHelpTextContract(unittest.TestCase):
    """Static help-text substring contract."""

    def test_description_substrings(self):
        description = DeleteCommand.DESCRIPTION
        self.assertIn('Delete an Amplify app', description)
        self.assertIn('environments', description)
        self.assertIn('deployments', description)
        self.assertIn('server-side', description)
        self.assertIn('aws amplifygen3 integration delete', description)
        self.assertIn('--yes', description)
        self.assertIn('headless', description)
        self.assertIn('amplify.jsonc', description)
        self.assertTrue(
            'preserved' in description or 'not removed' in description
        )
        # The description must disclose the client-side IAM role
        # cleanup: the command does more than a single service call.
        self.assertIn('IAM', description)
        self.assertIn('best-effort', description)

    def test_help_app_ordered_substrings(self):
        help_app = (
            DeleteCommand(_make_session())
            ._build_arg_table()['app']
            .documentation
        )
        i_amplify = help_app.index('amplify.jsonc')
        i_pkg = help_app.index('package.json')
        i_dirname = help_app.index('current directory name')
        self.assertLess(i_amplify, i_pkg)
        self.assertLess(i_pkg, i_dirname)

    def test_help_config_substrings(self):
        help_config = next(
            entry['help_text']
            for entry in DeleteCommand.ARG_TABLE
            if entry['name'] == 'config'
        )
        self.assertIn('amplify.jsonc', help_config)
        self.assertIn('current directory', help_config)


class TestDataDeletionDisclosure(unittest.TestCase):
    """Help, prompt and output say every environment's backend database
    goes with the app, can't be recovered, and that log groups are
    kept."""

    def test_help_says_every_environment_database_is_deleted(self):
        description = DeleteCommand.DESCRIPTION
        self.assertIn("every environment's backend database", description)
        self.assertIn('tables, rows and auth users', description)
        self.assertIn('No final snapshot', description)
        self.assertIn('cannot be recovered', description)
        self.assertIn('in the background', description)
        self.assertIn('/aws/amplifygen3/<app>/', description)
        self.assertIn('are kept', description)

    def test_prompt_says_every_environment_database_is_deleted(self):
        fake = _FakeApi(delete_result=_DELETE_SUCCESS)
        cmd = _make_command(fake_api=fake)[0]
        rc, _out, stderr, calls = _run(
            cmd,
            yes=False,
            resolved_name='proj',
            input_return='n',
            fake_api=fake,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])
        self.assertIn("every environment's backend database", stderr)
        self.assertIn('tables, rows and auth users', stderr)
        self.assertIn('cannot be recovered', stderr)
        self.assertIn(
            'Log groups under /aws/amplifygen3/proj/ are kept', stderr
        )

    def test_success_output_says_databases_are_deleted_and_logs_kept(self):
        fake = _FakeApi(delete_result=_DELETE_SUCCESS)
        cmd = _make_command(fake_api=fake)[0]
        rc, stdout, stderr, _calls = _run(
            cmd,
            yes=True,
            resolved_name='proj',
            fake_api=fake,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, "\u2713 App 'proj' deleted.\n")
        self.assertIn(
            "every environment's backend database, if the app had a "
            "backend, is deleted with it",
            stderr,
        )
        self.assertIn('cannot be recovered', stderr)
        self.assertIn('can take a few minutes', stderr)
        self.assertIn(
            'log groups under /aws/amplifygen3/proj/ are kept', stderr
        )

    def test_success_notes_start_after_a_blank_line(self):
        fake = _FakeApi(delete_result=_DELETE_SUCCESS)
        cmd = _make_command(fake_api=fake)[0]
        rc, _stdout, stderr, _calls = _run(
            cmd,
            yes=True,
            resolved_name='proj',
            fake_api=fake,
        )
        self.assertEqual(rc, 0)
        # The notes go to stderr, which a terminal shows right under the
        # result line, so a blank line sets them apart from what is above.
        lines = stderr.splitlines()
        note = next(i for i, line in enumerate(lines) if 'Note:' in line)
        self.assertEqual(lines[note - 1], '', stderr)

    def test_json_output_has_no_data_deletion_notes(self):
        fake = _FakeApi(delete_result=_DELETE_SUCCESS)
        cmd = _make_command(fake_api=fake)[0]
        rc, stdout, stderr, _calls = _run(
            cmd,
            yes=True,
            resolved_name='proj',
            output='json',
            fake_api=fake,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout)['deleted'], True)
        self.assertEqual(stderr, '')


def _real_api_raising(operation, error):
    """Build a REAL :class:`AmplifyApiClient` whose botocore client raises.

    The mock is installed at the botocore client boundary, so everything
    above it is the production code path:
    ``_TranslatingClient`` -> :func:`translate_client_error` ->
    ``AmplifyApiClient.<operation>``'s own ``except AmplifyError`` block.

    An empty ``calls`` list is attached so the returned client can be
    passed to :func:`_run` wherever :class:`_FakeApi` normally goes.
    """
    botocore_client = MagicMock()
    # The command always calls list_environments first (IAM-role
    # cleanup) regardless of which operation this helper is testing; give
    # it a real, iterable response so the pre-delete_app enumeration does
    # not itself blow up when the targeted operation is delete_app.
    botocore_client.list_environments.return_value = {'Environments': []}
    getattr(botocore_client, operation).side_effect = error
    session = MagicMock()
    session.create_client.return_value = botocore_client
    api = AmplifyApiClient(session)
    api.calls = []
    return api


def _wire_error(code, status, message):
    return ClientError(
        {
            'Error': {'Code': code, 'Message': message, 'Type': 'Sender'},
            'ResponseMetadata': {
                'HTTPStatusCode': status,
                'RequestId': 'req-test',
            },
        },
        'DeleteApp',
    )


class TestComposedMessageAcrossApiLayer(unittest.TestCase):
    """Message assertions that run the REAL ``api.py`` layer.

    Every other error test in this module injects a bare ``AmplifyError``
    into :class:`_FakeApi`, which stands in for the layer beneath it.
    These tests mock at the botocore client boundary instead, so the
    composed message is asserted end to end.

    ``TelemetryRecorder`` is stubbed out because it is enabled by real
    user config and emits over the network on the error path.
    """

    def setUp(self):
        patcher = patch(
            'awscli.customizations.amplifygen3.base.TelemetryRecorder'
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_denied_delete_has_one_prefix_and_keeps_app_name(self):
        api = _real_api_raising(
            'delete_app',
            _wire_error(
                'AccessDeniedException',
                403,
                'You are not authorized to perform this operation.',
            ),
        )
        rc, stdout, stderr, _calls = _run(
            _make_command(fake_api=api)[0],
            resolved_name='my-proj',
            fake_api=api,
        )
        self.assertEqual(rc, SERVICE_NOT_AUTHORIZED_RC)
        self.assertEqual(stdout, '')
        self.assertIn(
            'Failed to delete app my-proj: '
            'You are not authorized to perform this operation.\n',
            stderr,
        )
        # The operation is named exactly once.
        self.assertEqual(stderr.count('Failed to delete app'), 1)

    def test_not_found_passthrough_adds_no_prefix(self):
        # ``api.delete_app`` re-raises AmplifyResourceNotFoundError
        # untouched, so the idempotent path stays clean. This is also the
        # control for the test above: it proves the harness really does
        # reach the api layer rather than bypassing it.
        api = _real_api_raising(
            'delete_app',
            _wire_error('ResourceNotFoundException', 404, 'No such app.'),
        )
        rc, stdout, stderr, _calls = _run(
            _make_command(fake_api=api)[0],
            resolved_name='my-proj',
            fake_api=api,
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('Failed to delete app', stdout + stderr)


class TestAppThatDoesNotExist(unittest.TestCase):
    """``app delete`` reads the app before asking to delete it: an app
    that does not exist gets the "nothing to do" result at once, with no
    prompt, no IAM cleanup and no warning about its environments."""

    def _run_missing(self, **kwargs):
        fake = _FakeApi(app_exists=False)
        cmd = _make_command(fake_api=fake)[0]
        rc, out, err, calls = _run(
            cmd,
            resolved_name='nextjs-demo',
            fake_api=fake,
            **kwargs,
        )
        return rc, out, err, calls, fake

    def test_no_prompt_for_an_app_that_does_not_exist(self):
        rc, out, err, calls, fake = self._run_missing(yes=False)
        self.assertEqual(rc, 0)
        self.assertNotIn('[y/N]', err)
        self.assertIn(
            "App 'nextjs-demo' does not exist. Nothing was deleted.",
            out + err,
        )
        self.assertEqual(fake.get_app_calls, ['nextjs-demo'])
        self.assertEqual(calls, [])

    def test_no_cleanup_or_warning_with_yes(self):
        rc, out, err, calls, _ = self._run_missing(yes=True)
        self.assertEqual(rc, 0)
        self.assertNotIn('could not list environments', err)
        self.assertNotIn('Deleting app', err)
        self.assertEqual(calls, [])

    def test_json_output_says_nothing_was_deleted(self):
        rc, out, _, calls, _ = self._run_missing(yes=True, output='json')
        self.assertEqual(rc, 0)
        document = json.loads(out)
        self.assertEqual(document['AppName'], 'nextjs-demo')
        self.assertIs(document['deleted'], False)
        self.assertEqual(calls, [])

    def test_an_app_deleted_after_the_check_is_still_nothing_to_do(self):
        # GetApp found it, then DeleteApp did not: someone else deleted
        # it in between. Still the idempotent result.
        fake = _FakeApi(delete_result=AmplifyResourceNotFoundError('gone'))
        cmd = _make_command(fake_api=fake)[0]
        rc, out, err, _ = _run(cmd, resolved_name='proj', fake_api=fake)
        self.assertEqual(rc, 0)
        self.assertIn(
            "App 'proj' does not exist. Nothing was deleted.", out + err
        )


if __name__ == '__main__':
    unittest.main()
