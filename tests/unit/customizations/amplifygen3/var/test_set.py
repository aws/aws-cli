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
"""Tests for :mod:`awscli.customizations.amplifygen3.var.set`.

Covers:

* plain ``set KEY VALUE`` (no flags) calls ``backend.set_variable``
  with ``sensitive=False`` and ``comment=None``,
* ``--type PLAINTEXT`` is the default behavior (equivalent to no
  ``--type`` and no ``--secret``),
* ``--type SENSITIVE`` with no ``--secret`` triggers the hidden
  TTY prompt or stdin pipe and stores with ``sensitive=True``,
* ``--secret`` is the same as ``--type SENSITIVE``,
* ``--comment "hello"`` is forwarded as the ``comment=`` kwarg,
* missing value without ``--secret`` and without
  ``--type SENSITIVE`` raises :class:`AmplifyError` and does NOT
  call :meth:`backend.set_variable`,
* key validation matches the Smithy ``EnvVarKey`` shape -- leading
  underscore, leading digit, hyphen / dot / other non-``[A-Za-z0-9_]``
  characters, and over-length keys are all rejected,
* value validation matches the Smithy ``EnvVarValue`` shape -- empty
  values and over-length values are rejected,
* integration-collision raises :class:`AmplifyError` naming the
  integration and does NOT call :meth:`backend.set_variable`,
"""

import io
import json
import os
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
)
from awscli.customizations.amplifygen3.var.set import VarSetCommand

_APP = 'my-app'
_ACCOUNT_ID = '123456789012'
_REGION = 'us-east-1'


def _make_parsed_globals(
    region=_REGION, endpoint_url=None, output=None, query=None
):
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    # Real parsed_globals always carry these; a bare MagicMock would make
    # `output` and `query` truthy Mocks and select structured output.
    pg.output = output
    pg.query = query
    pg.color = 'off'
    return pg


def _make_session():
    """Build a session mock that the ``BasicCommand.__call__``
    dispatcher can drive without tripping argparse's parameter
    validator.

    Returning ``None`` from ``emit_first_non_none_response`` opts
    each arg out of the plugin-override hook so argparse handles
    parsing directly.
    """
    session = MagicMock()
    session.emit_first_non_none_response.return_value = None
    session.user_agent_extra = ''
    return session


class _SetHarness:
    """Reusable patch context for :class:`VarSetCommand` tests.

    Patches the collaborators the command imports:

    * ``AmplifyApiClient`` -- replaced with a ``MagicMock`` so no
      wire call is attempted.
    * ``VariableBackend`` -- replaced with a stub so ``set_variable``
      / ``list_integration_variables`` / ``get_variable`` can be
      asserted independently.
    * ``resolve_app_name`` and ``validate_aws_credentials`` --
      short-circuited to fixed values so the test does not depend on
      cwd / config files / live STS. ``validate_aws_credentials``
      returns the account ID, which the command reuses.
    """

    def __init__(
        self,
        integration_variables=None,
        existing_variables=None,
        existing_keeps_scope=False,
    ):
        self._integration_variables = dict(integration_variables or {})
        self._existing = list(existing_variables or [])
        # The service leaves an existing variable's scope alone when a
        # write names none; opt in to model that.
        self._existing_keeps_scope = existing_keeps_scope

    def __enter__(self):
        self._patches = [
            patch(
                'awscli.customizations.amplifygen3.var.set.AmplifyApiClient'
            ),
            patch('awscli.customizations.amplifygen3.var.set.VariableBackend'),
            patch(
                'awscli.customizations.amplifygen3.var.set.resolve_app_name',
                return_value=_APP,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.set.'
                'validate_aws_credentials',
                return_value=_ACCOUNT_ID,
            ),
        ]
        (
            self.api_cls,
            self.backend_cls,
            self.resolve_app,
            self.validate_creds,
        ) = [p.start() for p in self._patches]
        self.backend = MagicMock()
        self.backend.list_integration_variables.return_value = dict(
            self._integration_variables,
        )
        # ``get_variable`` is wired to a list+filter over the in-
        # memory store so the Property-13 assertion (post-set
        # get_variable returns the user value) exercises a real
        # composite rather than a no-op mock.
        self._store = list(self._existing)

        def _list_vars(env):  # noqa: ARG001
            return list(self._store)

        def _get_variable(env, key):  # noqa: ARG001
            for variable in self._store:
                if variable['Key'] == key:
                    return variable
            return None

        def _set_variable(  # noqa: ARG001
            env,
            key,
            value,
            *,
            sensitive=False,
            comment=None,
            scope=None,
        ):
            new_entry = {
                'Key': key,
                'Value': value,
                'Type': 'SENSITIVE' if sensitive else 'PLAINTEXT',
                'Comment': comment,
                'Scope': scope,
            }
            for i, variable in enumerate(self._store):
                if variable['Key'] == key:
                    if scope is None and self._existing_keeps_scope:
                        new_entry['Scope'] = variable.get('Scope')
                    self._store[i] = new_entry
                    return
            self._store.append(new_entry)

        self.backend.list_variables.side_effect = _list_vars
        self.backend.get_variable.side_effect = _get_variable
        self.backend.set_variable.side_effect = _set_variable
        self.backend_cls.return_value = self.backend
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        for p in reversed(self._patches):
            p.stop()


def _run_command(args, harness=None):
    """Drive :class:`VarSetCommand` through its ``__call__`` entry.

    Returns ``(rc, harness, stdout_chunks, stderr_chunks)`` so
    callers can inspect both the I/O and the patched backend's
    call history.
    """
    cmd = VarSetCommand(_make_session())
    parsed_globals = _make_parsed_globals()
    if harness is None:
        harness = _SetHarness()
    with (
        harness,
        patch('sys.stdout') as mock_stdout,
        patch('sys.stderr') as mock_stderr,
    ):
        rc = cmd(args, parsed_globals)
    stdout_chunks = [call.args[0] for call in mock_stdout.write.call_args_list]
    stderr_chunks = [call.args[0] for call in mock_stderr.write.call_args_list]
    return rc, harness, stdout_chunks, stderr_chunks


def _integration_entry(name='database', integration_id='int-001'):
    return {'IntegrationName': name, 'IntegrationId': integration_id}


class TestPlainSet(unittest.TestCase):
    """Plain ``set KEY VALUE`` with no flags."""

    def test_plain_set_calls_backend_with_plaintext_defaults(self):
        rc, harness, _, stderr = _run_command(['NODE_ENV', 'production'])
        self.assertEqual(rc, 0)
        self.assertEqual(''.join(stderr), '')
        harness.backend.set_variable.assert_called_once_with(
            'preview',
            'NODE_ENV',
            'production',
            sensitive=False,
            comment=None,
            scope=None,
        )

    def test_long_form_env_forwarded(self):
        rc, harness, _, _ = _run_command(
            ['NODE_ENV', 'production', '--env', 'production'],
        )
        self.assertEqual(rc, 0)
        harness.backend.set_variable.assert_called_once_with(
            'production',
            'NODE_ENV',
            'production',
            sensitive=False,
            comment=None,
            scope=None,
        )

    def test_short_form_env_forwarded(self):
        rc, harness, _, _ = _run_command(
            ['NODE_ENV', 'production', '-e', 'staging'],
        )
        self.assertEqual(rc, 0)
        harness.backend.set_variable.assert_called_once_with(
            'staging',
            'NODE_ENV',
            'production',
            sensitive=False,
            comment=None,
            scope=None,
        )


class TestMultiEnvSet(unittest.TestCase):
    """``-e``/``--env`` is repeatable: one write per environment.

    A single environment (including the omitted-flag ``preview``
    default) keeps the original contract — silent on success, errors
    through the standard stderr envelope. Several environments switch to
    continue-on-failure with one result line per environment and an
    aggregate RC.
    """

    def test_repeated_env_writes_to_each_in_order(self):
        rc, harness, stdout, stderr = _run_command(
            ['NODE_ENV', 'production', '-e', 'preview', '-e', 'production'],
        )
        self.assertEqual(rc, 0, msg=f'stderr: {"".join(stderr)}')
        self.assertEqual(
            [c.args[0] for c in harness.backend.set_variable.call_args_list],
            ['preview', 'production'],
        )
        # The same (key, value, type, comment) is written everywhere.
        for call in harness.backend.set_variable.call_args_list:
            self.assertEqual(call.args[1:], ('NODE_ENV', 'production'))
            self.assertEqual(
                call.kwargs,
                {'sensitive': False, 'comment': None, 'scope': None},
            )

    def test_comma_separated_env_matches_repeated_flag(self):
        rc, harness, _, _ = _run_command(
            ['NODE_ENV', 'production', '-e', 'preview,production'],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            [c.args[0] for c in harness.backend.set_variable.call_args_list],
            ['preview', 'production'],
        )

    def test_multi_env_prints_one_result_line_per_env(self):
        rc, _, stdout, _ = _run_command(
            ['NODE_ENV', 'production', '-e', 'preview', '-e', 'production'],
        )
        self.assertEqual(rc, 0)
        output = ''.join(stdout)
        self.assertIn('\u2713 preview\n', output)
        self.assertIn('\u2713 production\n', output)

    def test_single_env_prints_a_confirmation_not_a_result_line(self):
        # The one-environment path confirms the write, but keeps its own
        # wording rather than borrowing the multi-env "u2713 <env>" line:
        # it still bypasses run_multi_env so failures reach the standard
        # stderr envelope unchanged. It does share the leading checkmark
        # with the multi-env result line, signalling success the same way.
        rc, _, stdout, stderr = _run_command(
            ['NODE_ENV', 'production', '-e', 'preview'],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            ''.join(stdout), '\u2713 Set NODE_ENV in preview environment\n'
        )
        self.assertEqual(''.join(stderr), '')

    def test_confirmation_names_the_default_env_when_env_omitted(self):
        # The reason this line exists: --env silently defaults to
        # preview, so the target must be visible in the output.
        rc, _, stdout, _ = _run_command(['NODE_ENV', 'production'])
        self.assertEqual(rc, 0)
        self.assertEqual(
            ''.join(stdout), '\u2713 Set NODE_ENV in preview environment\n'
        )

    def test_confirmation_never_echoes_the_value(self):
        # Unconditional, for either Type -- see set.py. A PLAINTEXT
        # value is withheld too, so the secret guarantee does not depend
        # on branching on ``sensitive`` correctly.
        rc, _, stdout, _ = _run_command(
            ['NODE_ENV', 'super-distinctive-value', '-e', 'preview'],
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('super-distinctive-value', ''.join(stdout))

    def test_no_confirmation_when_the_write_fails(self):
        # The confirmation is written after the backend call, so a
        # rejected write must not print a line claiming success.
        harness = _SetHarness()
        cmd = VarSetCommand(_make_session())
        with harness, patch('sys.stdout') as mock_stdout, patch('sys.stderr'):
            harness.backend.set_variable.side_effect = AmplifyError(
                'Environment not found.'
            )
            rc = cmd(
                ['NODE_ENV', 'production', '-e', 'preview'],
                _make_parsed_globals(),
            )
        stdout = ''.join(c.args[0] for c in mock_stdout.write.call_args_list)
        self.assertNotEqual(rc, 0)
        self.assertNotIn('Set NODE_ENV', stdout)

    def test_collision_is_checked_per_env(self):
        # An integration may be connected to only some of the targeted
        # environments, so the owned-key check runs per environment.
        rc, harness, _, _ = _run_command(
            ['NODE_ENV', 'production', '-e', 'preview', '-e', 'production'],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            [
                c.args[0]
                for c in harness.backend.list_integration_variables.call_args_list
            ],
            ['preview', 'production'],
        )

    def test_partial_failure_attempts_all_and_returns_rc1(self):
        harness = _SetHarness()

        def _fail_on_production(env, key, value, **kwargs):
            if env == 'production':
                raise AmplifyError('Environment not found.')

        cmd = VarSetCommand(_make_session())
        with harness, patch('sys.stdout') as mock_stdout, patch('sys.stderr'):
            harness.backend.set_variable.side_effect = _fail_on_production
            rc = cmd(
                [
                    'NODE_ENV',
                    'production',
                    '-e',
                    'preview',
                    '-e',
                    'production',
                    '-e',
                    'staging',
                ],
                _make_parsed_globals(),
            )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        # Continue-on-failure: staging is still attempted after
        # production fails.
        self.assertEqual(
            [c.args[0] for c in harness.backend.set_variable.call_args_list],
            ['preview', 'production', 'staging'],
        )
        output = ''.join(
            call.args[0] for call in mock_stdout.write.call_args_list
        )
        self.assertIn('\u2713 preview\n', output)
        self.assertIn(
            '\u2717 production: Environment not found.\n',
            output,
        )
        self.assertIn('\u2713 staging\n', output)

    def test_duplicate_env_rejected_before_any_write(self):
        rc, harness, _, stderr = _run_command(
            ['NODE_ENV', 'production', '-e', 'preview', '-e', 'preview'],
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            "--env contains duplicate environment 'preview'.",
            ''.join(stderr),
        )
        harness.backend.set_variable.assert_not_called()
        harness.backend.list_integration_variables.assert_not_called()

    def test_slash_in_env_rejected_before_any_write(self):
        rc, harness, _, stderr = _run_command(
            ['NODE_ENV', 'production', '-e', 'pre/view'],
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            "--env must not contain '/' (got 'pre/view').",
            ''.join(stderr),
        )
        harness.backend.set_variable.assert_not_called()

    def test_secret_value_is_prompted_once_for_all_envs(self):
        # The hidden prompt must not repeat per environment: one
        # secret is read and written to each target.
        cmd = VarSetCommand(_make_session())
        with (
            _SetHarness() as harness,
            patch('sys.stdout'),
            patch('sys.stderr'),
            patch('sys.stdin') as mock_stdin,
            patch(
                'awscli.customizations.amplifygen3.var.prompts.'
                'getpass.getpass',
                return_value='hunter2',
            ) as mock_getpass,
        ):
            mock_stdin.isatty.return_value = True
            rc = cmd(
                [
                    'DB_PASSWORD',
                    '--secret',
                    '-e',
                    'preview',
                    '-e',
                    'production',
                ],
                _make_parsed_globals(),
            )
        self.assertEqual(rc, 0)
        mock_getpass.assert_called_once_with('Value for DB_PASSWORD: ')
        self.assertEqual(
            harness.backend.set_variable.call_args_list,
            [
                unittest.mock.call(
                    'preview',
                    'DB_PASSWORD',
                    'hunter2',
                    sensitive=True,
                    comment=None,
                    scope=None,
                ),
                unittest.mock.call(
                    'production',
                    'DB_PASSWORD',
                    'hunter2',
                    sensitive=True,
                    comment=None,
                    scope=None,
                ),
            ],
        )

    def test_env_arg_is_repeatable_and_defaults_to_preview(self):
        import argparse

        cmd = VarSetCommand(_make_session())
        env_arg = cmd.arg_table['env']
        # ``argument_model`` must be cleared or BasicCommand.__call__
        # validates the appended list against a scalar-string shape.
        self.assertIsNone(env_arg.argument_model)
        parser = argparse.ArgumentParser()
        env_arg.add_to_parser(parser)
        self.assertEqual(
            parser.parse_args(['-e', 'a', '--env', 'b']).env,
            ['a', 'b'],
        )
        # No argparse-level default: append would try to copy-and-append
        # onto a string. The preview fallback lives in
        # ``resolve_target_envs`` instead.
        self.assertIsNone(parser.parse_args([]).env)


class TestTypeFlagDefaults(unittest.TestCase):
    """``--type PLAINTEXT`` is the default behavior."""

    def test_type_plaintext_explicit_matches_no_flag(self):
        # Explicit --type PLAINTEXT produces the exact same backend
        # call shape as the no-flag form. The flag is therefore
        # safe to add to a script for clarity without changing
        # behavior.
        rc, harness, _, _ = _run_command(
            ['NODE_ENV', 'production', '--type', 'PLAINTEXT'],
        )
        self.assertEqual(rc, 0)
        harness.backend.set_variable.assert_called_once_with(
            'preview',
            'NODE_ENV',
            'production',
            sensitive=False,
            comment=None,
            scope=None,
        )


class TestTypeSensitiveTriggersPrompt(unittest.TestCase):
    """``--type SENSITIVE`` triggers the hidden prompt/pipe path."""

    def test_type_sensitive_triggers_tty_hidden_prompt(self):
        cmd = VarSetCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        # ``isatty=True`` forces the getpass branch in
        # ``secret_prompt``. The patched getpass returns the
        # secret value; the backend receives ``sensitive=True``.
        with (
            _SetHarness() as harness,
            patch('sys.stdout'),
            patch('sys.stderr'),
            patch('sys.stdin') as mock_stdin,
            patch(
                'awscli.customizations.amplifygen3.var.prompts.'
                'getpass.getpass',
                return_value='hunter2',
            ) as mock_getpass,
        ):
            mock_stdin.isatty.return_value = True
            rc = cmd(['DB_PASSWORD', '--type', 'SENSITIVE'], parsed_globals)
        self.assertEqual(rc, 0)
        mock_getpass.assert_called_once_with('Value for DB_PASSWORD: ')
        harness.backend.set_variable.assert_called_once_with(
            'preview',
            'DB_PASSWORD',
            'hunter2',
            sensitive=True,
            comment=None,
            scope=None,
        )

    def test_type_sensitive_triggers_stdin_pipe_read(self):
        cmd = VarSetCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        # ``isatty=False`` forces the stdin.read branch. The
        # trailing newline supplied by the shell is stripped, and
        # the backend receives ``sensitive=True``.
        with (
            _SetHarness() as harness,
            patch('sys.stdout'),
            patch('sys.stderr'),
            patch('sys.stdin') as mock_stdin,
        ):
            mock_stdin.isatty.return_value = False
            mock_stdin.read.return_value = 'piped-secret\n'
            rc = cmd(['DB_PASSWORD', '--type', 'SENSITIVE'], parsed_globals)
        self.assertEqual(rc, 0)
        mock_stdin.read.assert_called_once_with()
        harness.backend.set_variable.assert_called_once_with(
            'preview',
            'DB_PASSWORD',
            'piped-secret',
            sensitive=True,
            comment=None,
            scope=None,
        )

    def test_ci_mode_on_a_tty_refuses_instead_of_prompting(self):
        # ``CI=true`` with a terminal attached: the value has to come
        # from stdin, not a prompt. Before the guard moved above the
        # ``isatty`` branch this blocked in ``getpass`` with nobody to
        # answer, which is the shape an agent-driven run hits because
        # agents set CI by detection and often allocate a pty.
        cmd = VarSetCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        with (
            _SetHarness() as harness,
            patch('sys.stdout'),
            patch('sys.stderr') as mock_stderr,
            patch('sys.stdin') as mock_stdin,
            patch.dict(os.environ, {'CI': 'true'}, clear=False),
            patch(
                'awscli.customizations.amplifygen3.var.prompts.'
                'getpass.getpass',
                side_effect=AssertionError('must not prompt under CI'),
            ) as mock_getpass,
        ):
            mock_stdin.isatty.return_value = True
            rc = cmd(['DB_PASSWORD', '--secret'], parsed_globals)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        mock_getpass.assert_not_called()
        harness.backend.set_variable.assert_not_called()
        written = ''.join(
            c.args[0] for c in mock_stderr.write.call_args_list if c.args
        )
        self.assertIn('Cannot prompt for the value of DB_PASSWORD', written)

    def test_ci_mode_off_a_tty_still_reads_the_pipe(self):
        # The guard is scoped to the prompt, not to CI mode as a whole:
        # piping the secret in is the documented way to set one from a
        # pipeline and must keep working.
        cmd = VarSetCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        with (
            _SetHarness() as harness,
            patch('sys.stdout'),
            patch('sys.stderr'),
            patch('sys.stdin') as mock_stdin,
            patch.dict(os.environ, {'CI': 'true'}, clear=False),
        ):
            mock_stdin.isatty.return_value = False
            mock_stdin.read.return_value = 'piped-secret\n'
            rc = cmd(['DB_PASSWORD', '--secret'], parsed_globals)
        self.assertEqual(rc, 0)
        harness.backend.set_variable.assert_called_once_with(
            'preview',
            'DB_PASSWORD',
            'piped-secret',
            sensitive=True,
            comment=None,
            scope=None,
        )


class TestSecretFlagBackCompat(unittest.TestCase):
    """``--secret`` is equivalent to ``--type SENSITIVE``."""

    def test_secret_flag_alone_routes_through_prompt(self):
        cmd = VarSetCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        with (
            _SetHarness() as harness,
            patch('sys.stdout'),
            patch('sys.stderr'),
            patch('sys.stdin') as mock_stdin,
            patch(
                'awscli.customizations.amplifygen3.var.prompts.'
                'getpass.getpass',
                return_value='hunter2',
            ),
        ):
            mock_stdin.isatty.return_value = True
            rc = cmd(['API_KEY', '--secret'], parsed_globals)
        self.assertEqual(rc, 0)
        # ``--secret`` produces the same backend call shape as
        # ``--type SENSITIVE``.
        harness.backend.set_variable.assert_called_once_with(
            'preview',
            'API_KEY',
            'hunter2',
            sensitive=True,
            comment=None,
            scope=None,
        )

    def test_secret_and_type_sensitive_together_agree(self):
        cmd = VarSetCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        with (
            _SetHarness() as harness,
            patch('sys.stdout'),
            patch('sys.stderr'),
            patch('sys.stdin') as mock_stdin,
            patch(
                'awscli.customizations.amplifygen3.var.prompts.'
                'getpass.getpass',
                return_value='hunter2',
            ),
        ):
            mock_stdin.isatty.return_value = True
            rc = cmd(
                ['API_KEY', '--secret', '--type', 'SENSITIVE'],
                parsed_globals,
            )
        self.assertEqual(rc, 0)
        harness.backend.set_variable.assert_called_once_with(
            'preview',
            'API_KEY',
            'hunter2',
            sensitive=True,
            comment=None,
            scope=None,
        )


class TestCommentForwarded(unittest.TestCase):
    """``--comment`` is forwarded as the ``comment=`` kwarg."""

    def test_comment_string_passed_through(self):
        rc, harness, _, _ = _run_command(
            ['NODE_ENV', 'production', '--comment', 'hello'],
        )
        self.assertEqual(rc, 0)
        harness.backend.set_variable.assert_called_once_with(
            'preview',
            'NODE_ENV',
            'production',
            sensitive=False,
            comment='hello',
            scope=None,
        )


class TestMissingValueRejected(unittest.TestCase):
    """Missing positional value without ``--secret`` /
    ``--type SENSITIVE`` raises :class:`AmplifyError` and does not
    write."""

    def test_missing_value_raises_and_does_not_call_set_variable(self):
        rc, harness, _, stderr = _run_command(['NODE_ENV'])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            ''.join(stderr),
            'A value is required when --secret is not set.\n',
        )
        # The backend write path was never reached; the collision
        # check was also skipped because the value error fires
        # first.
        harness.backend.set_variable.assert_not_called()
        harness.backend.list_integration_variables.assert_not_called()


class TestKeyValidation(unittest.TestCase):
    """Smithy ``EnvVarKey`` constraints enforced locally."""

    def test_leading_underscore_key_rejected(self):
        # The Smithy pattern ``^[a-zA-Z][a-zA-Z0-9_]*$`` requires a
        # leading letter, so ``_FOO`` is rejected even though it
        # would be a valid Python identifier.
        rc, harness, _, stderr = _run_command(['_FOO', 'bar'])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn("Invalid variable key '_FOO'", ''.join(stderr))
        harness.backend.set_variable.assert_not_called()

    def test_leading_digit_key_rejected(self):
        rc, harness, _, stderr = _run_command(['1FOO', 'bar'])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn("Invalid variable key '1FOO'", ''.join(stderr))
        harness.backend.set_variable.assert_not_called()

    def test_hyphen_in_key_rejected(self):
        rc, harness, _, stderr = _run_command(['FOO-BAR', 'baz'])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn("Invalid variable key 'FOO-BAR'", ''.join(stderr))
        harness.backend.set_variable.assert_not_called()

    def test_dot_in_key_rejected(self):
        rc, harness, _, stderr = _run_command(['FOO.BAR', 'baz'])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn("Invalid variable key 'FOO.BAR'", ''.join(stderr))
        harness.backend.set_variable.assert_not_called()

    def test_space_in_key_rejected(self):
        # Argparse would split on the space if we passed it
        # unquoted, so ``FOO BAR`` reaches the validator as a
        # single positional. ``\s`` is not in the allowed character
        # class, so it is rejected.
        rc, harness, _, stderr = _run_command(['FOO BAR', 'baz'])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn("Invalid variable key 'FOO BAR'", ''.join(stderr))
        harness.backend.set_variable.assert_not_called()

    def test_too_long_key_rejected(self):
        # Smithy ``EnvVarKey @length(max: 128)``. A 129-char key
        # otherwise matches the pattern but exceeds the length cap.
        long_key = 'A' + 'B' * 128  # length 129
        rc, harness, _, stderr = _run_command([long_key, 'value'])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            f"Invalid variable key '{long_key}'",
            ''.join(stderr),
        )
        harness.backend.set_variable.assert_not_called()

    def test_max_length_key_accepted(self):
        # Boundary: a 128-char key matching the pattern is valid.
        max_key = 'A' + 'B' * 127  # length 128
        rc, harness, _, _ = _run_command([max_key, 'value'])
        self.assertEqual(rc, 0)
        harness.backend.set_variable.assert_called_once_with(
            'preview',
            max_key,
            'value',
            sensitive=False,
            comment=None,
            scope=None,
        )


class TestValueValidation(unittest.TestCase):
    """Smithy ``EnvVarValue`` constraints enforced locally."""

    def test_too_long_value_rejected(self):
        # Smithy ``EnvVarValue @length(max: 4096)``. A 4097-char
        # value is rejected before any backend write.
        long_value = 'x' * 4097
        rc, harness, _, stderr = _run_command(['NODE_ENV', long_value])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            "Variable value for 'NODE_ENV' exceeds 4096",
            ''.join(stderr),
        )
        harness.backend.set_variable.assert_not_called()

    def test_max_length_value_accepted(self):
        # Boundary: exactly 4096 chars is valid.
        max_value = 'x' * 4096
        rc, harness, _, _ = _run_command(['NODE_ENV', max_value])
        self.assertEqual(rc, 0)
        harness.backend.set_variable.assert_called_once_with(
            'preview',
            'NODE_ENV',
            max_value,
            sensitive=False,
            comment=None,
            scope=None,
        )

    def test_empty_value_with_plaintext_rejected(self):
        # Smithy ``EnvVarValue @length(min: 1)``. Empty values
        # are rejected pre-wire even when the user explicitly
        # passes ``--type PLAINTEXT``.
        rc, harness, _, stderr = _run_command(
            ['NODE_ENV', '', '--type', 'PLAINTEXT'],
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            "A value is required for variable 'NODE_ENV'",
            ''.join(stderr),
        )
        harness.backend.set_variable.assert_not_called()


class TestIntegrationCollision(unittest.TestCase):
    """Collision detection blocks writes to integration-contributed
    Keys."""

    def test_collision_raises_and_does_not_write(self):
        harness = _SetHarness(
            integration_variables={
                'DATABASE_HOST': _integration_entry(
                    name='database',
                    integration_id='int-001',
                ),
            },
        )
        rc, harness, _, stderr = _run_command(
            ['DATABASE_HOST', 'localhost'],
            harness=harness,
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        # Error message names the integration so the user knows
        # which integration is contributing the Key. The message
        # tells them the Key is owned by the integration and
        # cannot be overridden through ``amplifygen3 var set`` -- there
        # is no opt-out flag.
        msg = ''.join(stderr)
        self.assertIn("Key 'DATABASE_HOST'", msg)
        self.assertIn("integration 'database'", msg)
        self.assertIn('cannot be overridden', msg)
        self.assertIn('integration owner', msg)
        # set_variable was never called -- the collision check
        # short-circuited before the wire write.
        harness.backend.set_variable.assert_not_called()
        # The collision check was made exactly once.
        harness.backend.list_integration_variables.assert_called_once_with(
            'preview',
        )

    def test_no_collision_when_key_is_not_in_integration_variables(
        self,
    ):
        # Sanity: the collision check is only triggered for Keys
        # that actually match an integration variable. A user-only
        # Key passes through unchanged.
        harness = _SetHarness(
            integration_variables={
                'DATABASE_HOST': _integration_entry(),
            },
        )
        rc, harness, _, _ = _run_command(
            ['NODE_ENV', 'production'],
            harness=harness,
        )
        self.assertEqual(rc, 0)
        harness.backend.set_variable.assert_called_once_with(
            'preview',
            'NODE_ENV',
            'production',
            sensitive=False,
            comment=None,
            scope=None,
        )


class TestErrorEnvelope(unittest.TestCase):
    """Standard ``AmplifyError`` / ``KeyboardInterrupt`` envelope from
    the design's Error Handling section."""

    def test_keyboard_interrupt_returns_rc_130_with_cancelled_message(
        self,
    ):
        cmd = VarSetCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        with (
            _SetHarness() as harness,
            patch('sys.stderr') as mock_stderr,
            patch('sys.stdout'),
            patch('sys.stdin') as mock_stdin,
            patch(
                'awscli.customizations.amplifygen3.var.prompts.'
                'getpass.getpass',
                side_effect=KeyboardInterrupt(),
            ),
        ):
            mock_stdin.isatty.return_value = True
            rc = cmd(['DB_PASSWORD', '--secret'], parsed_globals)
        self.assertEqual(rc, 130)
        mock_stderr.write.assert_any_call('Cancelled.\n')
        # The interrupt fires inside secret_prompt, before any
        # backend wiring -- no write happens.
        harness.backend.set_variable.assert_not_called()


class TestSecretPlusPositionalValueRejected(unittest.TestCase):
    """``--secret`` (or equivalent ``--type SENSITIVE``)
    combined with a positional ``<value>`` is rejected BEFORE any
    prompt, stdin read, or backend call.

    This guards against silently discarding the positional value
    (which is already in the user's shell history) in favour of a
    different value typed at the prompt -- a confusing failure mode
    that would otherwise produce two divergent secret candidates
    for the same invocation.
    """

    _EXPECTED_MESSAGE = (
        'Cannot combine a positional value argument with --secret '
        '/ --type SENSITIVE. Remove the positional value and '
        're-run; the value will be read from a secure prompt (or '
        'from stdin when piped).'
    )

    def test_secret_flag_with_positional_value_rejected(self):
        # ``--secret KEY VALUE`` must fail with the exact
        # message, must NOT call ``secret_prompt`` (no TTY prompt
        # appears, no stdin read fires), and must NOT call
        # ``backend.set_variable`` (no wire write).
        cmd = VarSetCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        with (
            _SetHarness() as harness,
            patch('sys.stdout'),
            patch('sys.stderr') as mock_stderr,
            patch('sys.stdin') as mock_stdin,
            patch(
                'awscli.customizations.amplifygen3.var.set.secret_prompt',
            ) as mock_secret_prompt,
            patch(
                'awscli.customizations.amplifygen3.var.prompts.'
                'getpass.getpass',
            ) as mock_getpass,
        ):
            # Make the TTY branch deterministic: if the check did not
            # short-circuit, it would drive ``getpass`` rather than hang
            # on a real terminal.
            mock_stdin.isatty.return_value = True
            mock_stdin.read.return_value = ''
            rc = cmd(
                ['X', 'mypassword', '--secret'],
                parsed_globals,
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        # Exact message check -- the wording is part of the public
        # contract.
        stderr_text = ''.join(
            call.args[0] for call in mock_stderr.write.call_args_list
        )
        self.assertIn(self._EXPECTED_MESSAGE, stderr_text)
        # Neither the wrapper helper nor the underlying getpass /
        # stdin path was invoked -- the pre-check fires before any
        # of them.
        mock_secret_prompt.assert_not_called()
        mock_getpass.assert_not_called()
        mock_stdin.read.assert_not_called()
        # No backend write happened, and we did not even consult
        # the integration map -- the value-vs-flag conflict fires
        # before either path is reached.
        harness.backend.set_variable.assert_not_called()
        harness.backend.list_integration_variables.assert_not_called()

    def test_type_sensitive_with_positional_value_rejected(self):
        # ``--type SENSITIVE KEY VALUE`` (no ``--secret`` flag)
        # must produce identical behaviour: same error message,
        # no prompt, no backend write. The rule covers both
        # spellings of the secret-mode opt-in.
        cmd = VarSetCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        with (
            _SetHarness() as harness,
            patch('sys.stdout'),
            patch('sys.stderr') as mock_stderr,
            patch('sys.stdin') as mock_stdin,
            patch(
                'awscli.customizations.amplifygen3.var.set.secret_prompt',
            ) as mock_secret_prompt,
            patch(
                'awscli.customizations.amplifygen3.var.prompts.'
                'getpass.getpass',
            ) as mock_getpass,
        ):
            mock_stdin.isatty.return_value = True
            mock_stdin.read.return_value = ''
            rc = cmd(
                ['X', 'mypassword', '--type', 'SENSITIVE'],
                parsed_globals,
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        stderr_text = ''.join(
            call.args[0] for call in mock_stderr.write.call_args_list
        )
        self.assertIn(self._EXPECTED_MESSAGE, stderr_text)
        mock_secret_prompt.assert_not_called()
        mock_getpass.assert_not_called()
        mock_stdin.read.assert_not_called()
        harness.backend.set_variable.assert_not_called()
        harness.backend.list_integration_variables.assert_not_called()


class TestScopeChoices(unittest.TestCase):
    def test_scope_takes_only_the_scopes_the_service_accepts(self):
        scope = next(
            a for a in VarSetCommand.ARG_TABLE if a['name'] == 'scope'
        )
        self.assertEqual(scope['choices'], ['ALL', 'BACKEND'])


def _run_structured(args, harness=None, output='json', on_enter=None):
    """Run ``var set`` with ``--output`` and capture real stdout text.

    ``on_enter`` runs inside the harness, before the command, so a test can
    configure the patched backend. Returns ``(rc, harness, stdout, stderr)``.
    """
    session = _make_session()
    # A real session resolves an unset ``output`` config to None.
    session.get_config_variable.return_value = None
    cmd = VarSetCommand(session)
    harness = harness or _SetHarness()
    with (
        harness,
        patch('sys.stdout', new_callable=io.StringIO) as out,
        patch('sys.stderr', new_callable=io.StringIO) as err,
    ):
        if on_enter is not None:
            on_enter(harness)
        rc = cmd(args, _make_parsed_globals(output=output))
    return rc, harness, out.getvalue(), err.getvalue()


class TestStructuredOutput(unittest.TestCase):
    """``--output`` prints one document describing the write, never the
    value, and no ``✓``/``✗`` result lines."""

    def test_single_env_document(self):
        rc, harness, stdout, stderr = _run_structured(
            ['NODE_ENV', 'production'],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout),
            {
                'AppName': _APP,
                'Key': 'NODE_ENV',
                'Type': 'PLAINTEXT',
                'Environments': [
                    {'EnvironmentName': 'preview', 'Status': 'SUCCEEDED'},
                ],
            },
        )
        self.assertEqual(stderr, '')
        harness.backend.set_variable.assert_called_once()

    def test_value_never_appears_in_the_document(self):
        _, _, stdout, _ = _run_structured(['API_URL', 'https://x.example'])
        self.assertNotIn('https://x.example', stdout)
        self.assertNotIn('Set API_URL', stdout)

    def test_secret_document_has_type_sensitive_and_no_value(self):
        with patch(
            'awscli.customizations.amplifygen3.var.set.secret_prompt',
            return_value='s3cr3t-value',
        ):
            rc, _, stdout, _ = _run_structured(['API_KEY', '--secret'])
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload['Type'], 'SENSITIVE')
        self.assertNotIn('s3cr3t-value', stdout)

    def test_scope_and_comment_are_reported_when_passed(self):
        _, _, stdout, _ = _run_structured(
            [
                'NODE_ENV',
                'production',
                '--scope',
                'BACKEND',
                '--comment',
                'note',
            ],
        )
        payload = json.loads(stdout)
        self.assertEqual(payload['Scope'], 'BACKEND')
        self.assertEqual(payload['Comment'], 'note')

    def test_scope_and_comment_are_omitted_when_not_passed(self):
        _, _, stdout, _ = _run_structured(['NODE_ENV', 'production'])
        payload = json.loads(stdout)
        self.assertNotIn('Scope', payload)
        self.assertNotIn('Comment', payload)

    def test_multi_env_lists_every_environment_in_order(self):
        rc, _, stdout, _ = _run_structured(
            ['NODE_ENV', 'production', '-e', 'preview', '-e', 'production'],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout)['Environments'],
            [
                {'EnvironmentName': 'preview', 'Status': 'SUCCEEDED'},
                {'EnvironmentName': 'production', 'Status': 'SUCCEEDED'},
            ],
        )

    def test_multi_env_partial_failure_reports_it_and_exits_non_zero(self):
        def fail_on_production(harness):
            def _set(env, key, value, **kwargs):
                if env == 'production':
                    raise AmplifyError('Environment not found.')

            harness.backend.set_variable.side_effect = _set

        rc, _, stdout, _ = _run_structured(
            [
                'NODE_ENV',
                'production',
                '-e',
                'preview',
                '-e',
                'production',
                '-e',
                'staging',
            ],
            on_enter=fail_on_production,
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout)['Environments'],
            [
                {'EnvironmentName': 'preview', 'Status': 'SUCCEEDED'},
                {
                    'EnvironmentName': 'production',
                    'Status': 'FAILED',
                    'Error': 'Environment not found.',
                },
                {'EnvironmentName': 'staging', 'Status': 'SUCCEEDED'},
            ],
        )
        self.assertNotIn('\u2713', stdout)
        self.assertNotIn('\u2717', stdout)

    def test_multi_env_exit_code_matches_the_text_path(self):
        def fail_everywhere(harness):
            harness.backend.set_variable.side_effect = AmplifyError('boom')

        args = ['NODE_ENV', 'production', '-e', 'preview', '-e', 'production']
        rc_json, _, _, _ = _run_structured(args, on_enter=fail_everywhere)
        harness = _SetHarness()
        cmd = VarSetCommand(_make_session())
        with harness, patch('sys.stdout'), patch('sys.stderr'):
            harness.backend.set_variable.side_effect = AmplifyError('boom')
            rc_text = cmd(args, _make_parsed_globals())
        self.assertEqual(rc_json, rc_text)

    def test_single_env_failure_prints_no_document(self):
        # As in text mode, a single environment's failure is the standard
        # error, not a document with one FAILED entry.
        def fail(harness):
            harness.backend.set_variable.side_effect = AmplifyError(
                'Environment not found.'
            )

        rc, _, stdout, stderr = _run_structured(
            ['NODE_ENV', 'production'],
            on_enter=fail,
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(stdout, '')
        self.assertIn('Environment not found.', stderr)

    def test_other_formats_render_the_document(self):
        for fmt, expected in (
            ('yaml', 'Key: NODE_ENV'),
            ('table', 'NODE_ENV'),
            ('text', 'NODE_ENV'),
        ):
            with self.subTest(output=fmt):
                rc, _, stdout, _ = _run_structured(
                    ['NODE_ENV', 'production'],
                    output=fmt,
                )
                self.assertEqual(rc, 0)
                self.assertIn(expected, stdout)
                self.assertNotIn('Set NODE_ENV', stdout)


_BACKEND_AUTH_WITH_SMTP = {
    'appName': 'my-app',
    'platform': {
        'customEmail': {
            'smtp': {
                'host': 'smtp.example.com',
                'port': 587,
                'username': '${env:SMTP_USERNAME}',
                'password': '${env:SMTP_PASSWORD}',
                'from': 'no-reply@example.com',
            }
        }
    },
}
_CONFIG_REFERENCING_SMTP = {'backend': {'auth': _BACKEND_AUTH_WITH_SMTP}}
_READ_CONFIG = 'awscli.customizations.amplifygen3.var.set.read_config'


def _run_with_config(args, config, harness=None, output=None):
    """Run ``var set`` as if ``config`` were the project's amplify.jsonc."""
    with patch(_READ_CONFIG, return_value=config):
        if output is None:
            return _run_command(args, harness)
        return _run_structured(args, harness, output=output)


class TestBackendOnlyScopeWarning(unittest.TestCase):
    """A variable the backend settings reference belongs in scope BACKEND.

    ``var set`` defaults to ALL, which also hands the value to the build
    and the runtime. The warning arrives right after the write, so the
    mistake shows now and not when ``deploy`` runs.
    """

    def _warning(self, stderr):
        return ''.join(stderr)

    def test_a_referenced_variable_stored_with_the_default_scope_warns(self):
        rc, harness, stdout, stderr = _run_with_config(
            ['SMTP_PASSWORD', 'hunter2'],
            _CONFIG_REFERENCING_SMTP,
        )
        self.assertEqual(rc, 0)
        harness.backend.set_variable.assert_called_once()
        text = self._warning(stderr)
        self.assertIn(
            'SMTP_PASSWORD is referenced by the backend settings', text
        )
        self.assertIn('scope ALL in preview', text)
        self.assertIn(
            'aws amplifygen3 var set SMTP_PASSWORD <value> --scope BACKEND --env preview',
            text,
        )
        self.assertIn(
            'Set SMTP_PASSWORD in preview environment', ''.join(stdout)
        )

    def test_the_command_to_run_keeps_the_secret_flag(self):
        with patch(
            'awscli.customizations.amplifygen3.var.set.secret_prompt',
            return_value='hunter2',
        ):
            _, _, _, stderr = _run_with_config(
                ['SMTP_PASSWORD', '--secret'],
                _CONFIG_REFERENCING_SMTP,
            )
        self.assertIn(
            'var set SMTP_PASSWORD --scope BACKEND --secret --env preview',
            self._warning(stderr),
        )

    def test_the_suggested_command_for_a_plain_variable_runs_as_printed(self):
        # The warning's own command, fed back through the real parser
        # with a value in place of the placeholder, must succeed.
        import shlex

        _, _, _, stderr = _run_with_config(
            ['SMTP_USERNAME', 'user'],
            _CONFIG_REFERENCING_SMTP,
        )
        command = next(
            line.strip()
            for line in self._warning(stderr).splitlines()
            if line.strip().startswith('aws amplifygen3 var set')
        )
        args = shlex.split(command.replace('<value>', 'user'))[4:]
        self.assertEqual(args[0], 'SMTP_USERNAME')
        rc, harness, _, again = _run_with_config(args, {})
        self.assertEqual(rc, 0, self._warning(again))
        harness.backend.set_variable.assert_called_once_with(
            'preview',
            'SMTP_USERNAME',
            'user',
            sensitive=False,
            comment=None,
            scope='BACKEND',
        )

    def test_the_suggested_command_for_a_secret_runs_as_printed(self):
        import shlex

        with patch(
            'awscli.customizations.amplifygen3.var.set.secret_prompt',
            return_value='pw',
        ):
            _, _, _, stderr = _run_with_config(
                ['SMTP_PASSWORD', '--secret'],
                _CONFIG_REFERENCING_SMTP,
            )
            command = next(
                line.strip()
                for line in self._warning(stderr).splitlines()
                if line.strip().startswith('aws amplifygen3 var set')
            )
            rc, harness, _, again = _run_with_config(
                shlex.split(command)[4:], {}
            )
        self.assertEqual(rc, 0, self._warning(again))
        harness.backend.set_variable.assert_called_once_with(
            'preview',
            'SMTP_PASSWORD',
            'pw',
            sensitive=True,
            comment=None,
            scope='BACKEND',
        )

    def test_the_warning_never_carries_the_value(self):
        _, _, stdout, stderr = _run_with_config(
            ['SMTP_PASSWORD', 'hunter2'],
            _CONFIG_REFERENCING_SMTP,
        )
        self.assertNotIn('hunter2', self._warning(stderr) + ''.join(stdout))

    def test_backend_scope_is_not_warned_about_and_needs_no_read(self):
        rc, harness, _, stderr = _run_with_config(
            ['SMTP_PASSWORD', 'x', '--scope', 'BACKEND'],
            _CONFIG_REFERENCING_SMTP,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(self._warning(stderr), '')
        harness.backend.get_variable.assert_not_called()

    def test_an_explicit_all_warns_without_a_read(self):
        _, harness, _, stderr = _run_with_config(
            ['SMTP_PASSWORD', 'x', '--scope', 'ALL'],
            _CONFIG_REFERENCING_SMTP,
        )
        self.assertIn('scope ALL in preview', self._warning(stderr))
        harness.backend.get_variable.assert_not_called()

    def test_an_unreferenced_variable_is_left_alone_and_costs_no_read(self):
        rc, harness, _, stderr = _run_with_config(
            ['NODE_ENV', 'production'],
            _CONFIG_REFERENCING_SMTP,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(self._warning(stderr), '')
        harness.backend.get_variable.assert_not_called()

    def test_no_config_means_no_warning(self):
        for config in (None, {}, {'name': 'my-app'}):
            _, _, _, stderr = _run_with_config(['SMTP_PASSWORD', 'x'], config)
            self.assertEqual(self._warning(stderr), '', config)

    def test_an_existing_backend_variable_keeps_its_scope_and_is_not_warned_about(
        self,
    ):
        existing = [
            {
                'Key': 'SMTP_PASSWORD',
                'Value': None,
                'Type': 'SENSITIVE',
                'Scope': 'BACKEND',
            }
        ]
        harness = _SetHarness(
            existing_variables=existing, existing_keeps_scope=True
        )
        rc, _, _, stderr = _run_with_config(
            ['SMTP_PASSWORD', 'rotated'],
            _CONFIG_REFERENCING_SMTP,
            harness,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(self._warning(stderr), '')

    def test_an_existing_all_variable_stays_all_and_is_warned_about(self):
        existing = [
            {
                'Key': 'SMTP_PASSWORD',
                'Value': None,
                'Type': 'SENSITIVE',
                'Scope': 'ALL',
            }
        ]
        harness = _SetHarness(
            existing_variables=existing, existing_keeps_scope=True
        )
        _, _, _, stderr = _run_with_config(
            ['SMTP_PASSWORD', 'rotated'],
            _CONFIG_REFERENCING_SMTP,
            harness,
        )
        self.assertIn('scope ALL in preview', self._warning(stderr))

    def test_a_reference_under_one_environment_warns_for_that_environment_only(
        self,
    ):
        config = {
            'env': {
                'preview': {'backend': {'auth': _BACKEND_AUTH_WITH_SMTP}},
                'production': {},
            }
        }
        _, _, _, stderr = _run_with_config(
            ['SMTP_PASSWORD', 'x', '-e', 'preview', '-e', 'production'],
            config,
        )
        text = self._warning(stderr)
        self.assertIn('scope ALL in preview,', text)
        self.assertNotIn('production', text)

    def test_several_environments_are_named_together(self):
        _, _, _, stderr = _run_with_config(
            ['SMTP_PASSWORD', 'x', '-e', 'preview', '-e', 'production'],
            _CONFIG_REFERENCING_SMTP,
        )
        text = self._warning(stderr)
        self.assertEqual(text.count('Warning:'), 1)
        self.assertIn('scope ALL in preview and production,', text)
        self.assertIn('--env preview --env production', text)

    def test_an_environment_whose_write_failed_is_not_named(self):
        def fail_in_production(harness):
            real = harness.backend.set_variable.side_effect

            def set_variable(env, *args, **kwargs):
                if env == 'production':
                    raise AmplifyError('boom')
                return real(env, *args, **kwargs)

            harness.backend.set_variable.side_effect = set_variable

        harness = _SetHarness()
        with (
            patch(_READ_CONFIG, return_value=_CONFIG_REFERENCING_SMTP),
            patch('sys.stdout'),
            patch('sys.stderr', new_callable=io.StringIO) as err,
            harness,
        ):
            fail_in_production(harness)
            rc = VarSetCommand(_make_session())(
                ['SMTP_PASSWORD', 'x', '-e', 'preview', '-e', 'production'],
                _make_parsed_globals(),
            )
        self.assertNotEqual(rc, 0)
        self.assertIn('scope ALL in preview,', err.getvalue())
        self.assertNotIn(
            'production', err.getvalue().split('Warning:')[-1].split('\n')[0]
        )

    def test_a_failed_read_back_never_turns_success_into_failure(self):
        harness = _SetHarness()
        with (
            patch(_READ_CONFIG, return_value=_CONFIG_REFERENCING_SMTP),
            patch('sys.stdout'),
            patch('sys.stderr', new_callable=io.StringIO) as err,
            harness,
        ):
            harness.backend.get_variable.side_effect = AmplifyError(
                'throttled'
            )
            rc = VarSetCommand(_make_session())(
                ['SMTP_PASSWORD', 'x'],
                _make_parsed_globals(),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(err.getvalue(), '')

    def test_structured_output_stays_one_document_and_the_warning_goes_to_stderr(
        self,
    ):
        rc, _, out, err = _run_with_config(
            ['SMTP_PASSWORD', 'x'],
            _CONFIG_REFERENCING_SMTP,
            output='json',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)['Key'], 'SMTP_PASSWORD')
        self.assertIn('scope ALL in preview', err)


_SECRET_PROMPT = 'awscli.customizations.amplifygen3.var.set.secret_prompt'


class TestPublicPrefixSecretWarning(unittest.TestCase):
    """A secret named with a framework's public prefix can reach the browser.

    The warning is advice after a successful write: it never changes the exit
    code, and it only applies to a secret that the build receives (scope ALL).
    """

    def _set(self, args, harness=None, output=None):
        with patch(_SECRET_PROMPT, return_value='FAKE'):
            return _run_with_config(args, None, harness, output)

    def test_a_secret_named_with_a_public_prefix_warns(self):
        rc, harness, stdout, stderr = self._set(
            ['VITE_FAKE_SECRET', '--secret', '-e', 'preview']
        )
        self.assertEqual(rc, 0)
        harness.backend.set_variable.assert_called_once()
        self.assertIn(
            'Set VITE_FAKE_SECRET in preview environment', ''.join(stdout)
        )
        text = ''.join(stderr)
        self.assertIn('Warning: VITE_FAKE_SECRET is stored as a secret', text)
        self.assertIn('starting with VITE_', text)

    def test_every_framework_prefix_warns(self):
        for key in (
            'VITE_X',
            'NEXT_PUBLIC_X',
            'NUXT_PUBLIC_X',
            'PUBLIC_X',
        ):
            with self.subTest(key):
                _, _, _, stderr = self._set([key, '--secret'])
                self.assertIn(f'Warning: {key} is stored', ''.join(stderr))

    def test_type_sensitive_is_a_secret_too(self):
        _, _, _, stderr = self._set(['VITE_X', '--type', 'SENSITIVE'])
        self.assertIn('Warning: VITE_X is stored', ''.join(stderr))

    def test_the_help_names_the_prefixes_as_literals(self):
        # A bare ``VITE_`` ends in an underscore, which the help renderer
        # reads as a link and breaks the sentence around.
        from awscli.customizations.amplifygen3.var.set import VarSetCommand

        description = VarSetCommand.DESCRIPTION
        for prefix in ('VITE_', 'NEXT_PUBLIC_', 'NUXT_PUBLIC_', 'PUBLIC_'):
            with self.subTest(prefix):
                self.assertIn(f'``{prefix}``', description)

    def test_a_plain_variable_with_the_prefix_is_public_on_purpose(self):
        for args in (['VITE_X', 'v'], ['VITE_X', 'v', '--scope', 'ALL']):
            with self.subTest(args):
                rc, harness, _, stderr = _run_with_config(args, None)
                self.assertEqual(rc, 0)
                self.assertEqual(''.join(stderr), '')
                harness.backend.get_variable.assert_not_called()

    def test_a_secret_without_the_prefix_is_left_alone_and_costs_no_read(self):
        rc, harness, _, stderr = self._set(['API_KEY', '--secret'])
        self.assertEqual(rc, 0)
        self.assertEqual(''.join(stderr), '')
        harness.backend.get_variable.assert_not_called()

    def test_backend_scope_never_reaches_the_build_so_it_is_not_warned_about(
        self,
    ):
        rc, harness, _, stderr = self._set(
            ['VITE_X', '--secret', '--scope', 'BACKEND']
        )
        self.assertEqual(rc, 0)
        self.assertEqual(''.join(stderr), '')
        harness.backend.get_variable.assert_not_called()

    def test_an_explicit_all_warns_without_a_read(self):
        _, harness, _, stderr = self._set(
            ['VITE_X', '--secret', '--scope', 'ALL']
        )
        self.assertIn('Warning: VITE_X is stored', ''.join(stderr))
        harness.backend.get_variable.assert_not_called()

    def test_an_existing_backend_secret_keeps_its_scope_and_is_not_warned_about(
        self,
    ):
        existing = [
            {
                'Key': 'VITE_X',
                'Value': None,
                'Type': 'SENSITIVE',
                'Scope': 'BACKEND',
            }
        ]
        harness = _SetHarness(
            existing_variables=existing, existing_keeps_scope=True
        )
        rc, _, _, stderr = self._set(['VITE_X', '--secret'], harness)
        self.assertEqual(rc, 0)
        self.assertEqual(''.join(stderr), '')

    def test_an_existing_all_secret_stays_all_and_is_warned_about(self):
        existing = [
            {
                'Key': 'VITE_X',
                'Value': None,
                'Type': 'SENSITIVE',
                'Scope': 'ALL',
            }
        ]
        harness = _SetHarness(
            existing_variables=existing, existing_keeps_scope=True
        )
        _, _, _, stderr = self._set(['VITE_X', '--secret'], harness)
        self.assertIn('Warning: VITE_X is stored', ''.join(stderr))

    def test_several_environments_warn_once(self):
        rc, _, _, stderr = self._set(
            ['VITE_X', '--secret', '-e', 'preview', '-e', 'production']
        )
        self.assertEqual(rc, 0)
        self.assertEqual(''.join(stderr).count('Warning:'), 1)

    def test_the_warning_never_carries_the_value(self):
        with patch(_SECRET_PROMPT, return_value='hunter2-do-not-print'):
            _, _, stdout, stderr = _run_with_config(
                ['VITE_X', '--secret'], None
            )
        self.assertNotIn('hunter2', ''.join(stdout) + ''.join(stderr))

    def test_structured_output_stays_one_document_and_the_warning_goes_to_stderr(
        self,
    ):
        rc, _, out, err = self._set(['VITE_X', '--secret'], output='json')
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)['Key'], 'VITE_X')
        self.assertIn('Warning: VITE_X is stored', err)


if __name__ == '__main__':
    unittest.main()
