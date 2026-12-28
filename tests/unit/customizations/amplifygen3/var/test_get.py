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
"""Tests for :mod:`awscli.customizations.amplifygen3.var.get`.

Covers:

* hit returns RC 0 and writes the value to stdout,
* hit on a sensitive variable writes ``'******'`` to stdout (no
  debug/verbose bypass),
* miss returns RC 1 with the exact stderr message,
* ``--env staging`` forwards ``'staging'`` to ``backend.get_variable``,
* omitted env defaults to ``'preview'``,
* exactly one ``backend.list_variables`` call per invocation (it
  reads every page of ``ListEnvironmentVariables``; the paging is
  pinned in ``test_integration.py``).

The tests drive the command through its ``__call__`` entrypoint so
the argparse defaults (``env=preview``) are exercised by the real
parser rather than hand-built ``parsed_args``. The backend is
mocked at module-import scope to isolate the test from the wire
layer.
"""

import io
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.customizations.amplifygen3.var.get import VarGetCommand
from awscli.customizations.amplifygen3.var.masking import MASK_TOKEN

_APP = 'my-app'
_PLAINTEXT = 'PLAINTEXT'
_SENSITIVE = 'SENSITIVE'


def _normalized(key, value, var_type):
    """Build a backend-shaped variable dict (matches the in-memory
    shape produced by :class:`VariableBackend.list_variables`)."""
    return {
        'Key': key,
        'Value': None if var_type == _SENSITIVE else value,
        'Type': var_type,
        'Comment': None,
        'Scope': 'ALL',
    }


def _make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    # Real parsed_globals always carry these; a bare MagicMock would
    # make `output` / `query` truthy Mocks, which would send every
    # assertion below down the structured-output path.
    pg.output = output
    pg.query = None
    pg.color = 'off'
    return pg


def _make_session():
    """Build a session mock that the ``BasicCommand.__call__``
    dispatcher can drive without tripping argparse's parameter
    validator.

    See the matching helper in ``test_download.py`` for the
    rationale: ``__call__`` calls
    ``session.emit_first_non_none_response`` for each arg-table
    entry; if the session returns a ``MagicMock`` there, that mock
    is then passed to ``validate_parameters`` and rejected as a
    non-string. Returning ``None`` opts the arg out of the
    plugin-override hook.
    """
    session = MagicMock()
    session.emit_first_non_none_response.return_value = None
    session.user_agent_extra = ''
    return session


class _GetHarness:
    """Reusable patch context for ``VarGetCommand`` tests.

    Patches the four collaborators the command imports:

    * ``AmplifyApiClient`` -- replaced with a ``MagicMock`` so no wire
      call is attempted.
    * ``VariableBackend`` -- replaced with a stub whose
      ``get_variable`` and ``list_variables`` are individually
      configurable. ``get_variable`` is wired to delegate to
      ``list_variables`` so the assertion "exactly one
      ``list_variables`` call per invocation" exercises the real
      cost model.
    * ``resolve_app_name`` -- short-circuited to a fixed string
      so the test does not depend on cwd / config files.
    * ``validate_aws_credentials`` -- short-circuited so the test
      does not require live STS.
    """

    def __init__(self, variables):
        # ``variables`` is the list returned by ``list_variables``.
        # ``get_variable`` defaults to a list+filter implementation
        # over that list -- mirroring the real backend's composite
        # so the call-count assertion is meaningful.
        self._variables = list(variables)

    def __enter__(self):
        self._patches = [
            patch(
                'awscli.customizations.amplifygen3.var.get.AmplifyApiClient'
            ),
            patch('awscli.customizations.amplifygen3.var.get.VariableBackend'),
            patch(
                'awscli.customizations.amplifygen3.var.get.resolve_app_name',
                return_value=_APP,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.get.'
                'validate_aws_credentials',
            ),
        ]
        (
            self.api_cls,
            self.backend_cls,
            self.resolve_app,
            self.validate_creds,
        ) = [p.start() for p in self._patches]
        self.backend = MagicMock()
        self.backend.list_variables.return_value = list(self._variables)

        # Wire ``get_variable`` to delegate to ``list_variables``
        # so the production cost model (one list call per get) is
        # what the tests assert against.
        def _get(env, key):
            for variable in self.backend.list_variables(env):
                if variable['Key'] == key:
                    return variable
            return None

        self.backend.get_variable.side_effect = _get
        self.backend_cls.return_value = self.backend
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        for p in reversed(self._patches):
            p.stop()


def _run_command(args, variables):
    """Drive ``VarGetCommand`` through its ``__call__`` entry.

    Returns ``(rc, harness, stdout_chunks, stderr_chunks)`` so
    callers can inspect both the I/O and the patched backend's
    call history.
    """
    cmd = VarGetCommand(_make_session())
    parsed_globals = _make_parsed_globals()
    with (
        _GetHarness(variables) as harness,
        patch('sys.stdout') as mock_stdout,
        patch('sys.stderr') as mock_stderr,
    ):
        rc = cmd(args, parsed_globals)
    stdout_chunks = [call.args[0] for call in mock_stdout.write.call_args_list]
    stderr_chunks = [call.args[0] for call in mock_stderr.write.call_args_list]
    return rc, harness, stdout_chunks, stderr_chunks


class TestHit(unittest.TestCase):
    """Plaintext hit returns the literal value."""

    def test_plaintext_hit_returns_zero_and_writes_value_to_stdout(
        self,
    ):
        rc, harness, stdout, stderr = _run_command(
            args=['NODE_ENV'],
            variables=[
                _normalized('NODE_ENV', 'production', _PLAINTEXT),
            ],
        )
        self.assertEqual(rc, 0)
        # Stdout carries the literal value with a trailing newline;
        # stderr is silent on the success path.
        self.assertEqual(''.join(stdout), 'production\n')
        self.assertEqual(''.join(stderr), '')


class TestSensitiveHit(unittest.TestCase):
    """Sensitive hit emits the mask token."""

    def test_sensitive_hit_writes_mask_token_to_stdout(self):
        rc, harness, stdout, stderr = _run_command(
            args=['API_KEY'],
            # SENSITIVE entries arrive from the backend with
            # Value=None (the wire omits the field; the backend
            # normalizes it). The masking helper substitutes the
            # mask token regardless of the underlying Value, so a
            # defense-in-depth fixture with a non-None Value is
            # also masked -- see ``test_secret_value_does_not_leak``.
            variables=[_normalized('API_KEY', None, _SENSITIVE)],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(''.join(stdout), '******\n')
        self.assertEqual(''.join(stderr), '')

    def test_secret_value_does_not_leak_through_display_path(self):
        # Defense-in-depth: even if a future wire change leaked a
        # SENSITIVE entry's Value, the display path must mask it.
        # The masking helper is single-arg by design so there is no
        # toggle to bypass it.
        secret = 'SUPER-SECRET-TOKEN'
        rc, _, stdout, _ = _run_command(
            args=['API_KEY'],
            variables=[
                {
                    'Key': 'API_KEY',
                    'Value': secret,
                    'Type': _SENSITIVE,
                    'Comment': None,
                },
            ],
        )
        self.assertEqual(rc, 0)
        joined = ''.join(stdout)
        self.assertNotIn(secret, joined)
        self.assertEqual(joined, '******\n')


class TestMiss(unittest.TestCase):
    """Miss returns RC 1 with the exact stderr message."""

    def test_miss_returns_rc_1_and_writes_error_to_stderr(self):
        rc, _, stdout, stderr = _run_command(
            args=['MISSING_KEY'],
            variables=[
                _normalized('NODE_ENV', 'production', _PLAINTEXT),
            ],
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        # Stdout must be silent on the miss path -- no partial
        # output, no blank line.
        self.assertEqual(''.join(stdout), '')
        # Exact message format with the key name and resolved env
        # interpolated. The default env is ``'preview'``.
        self.assertEqual(
            ''.join(stderr),
            "Variable 'MISSING_KEY' not found in environment 'preview'.\n",
        )

    def test_miss_message_uses_resolved_env(self):
        # The error message interpolates the resolved env, not the
        # default. Pass ``--env production`` and confirm the
        # message names ``'production'``.
        rc, _, _, stderr = _run_command(
            args=['MISSING_KEY', '--env', 'production'],
            variables=[],
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertEqual(
            ''.join(stderr),
            "Variable 'MISSING_KEY' not found in environment 'production'.\n",
        )


class TestEnvFlagDefaulting(unittest.TestCase):
    """The shared ``--env`` / ``-e`` arg defaults to ``preview``."""

    def test_omitted_env_targets_preview(self):
        rc, harness, _, _ = _run_command(
            args=['NODE_ENV'],
            variables=[_normalized('NODE_ENV', 'x', _PLAINTEXT)],
        )
        self.assertEqual(rc, 0)
        # The backend was asked for the ``preview`` env on its
        # ``list_variables`` call (composite for ``get_variable``).
        harness.backend.list_variables.assert_called_once_with(
            'preview',
        )

    def test_long_form_env_forwarded_to_backend(self):
        rc, harness, _, _ = _run_command(
            args=['NODE_ENV', '--env', 'staging'],
            variables=[_normalized('NODE_ENV', 'x', _PLAINTEXT)],
        )
        self.assertEqual(rc, 0)
        # ``get_variable`` is the surface tested here; the
        # underlying ``list_variables`` is asserted once below.
        harness.backend.get_variable.assert_called_once_with(
            'staging',
            'NODE_ENV',
        )

    def test_short_form_env_forwarded_to_backend(self):
        rc, harness, _, _ = _run_command(
            args=['NODE_ENV', '-e', 'staging'],
            variables=[_normalized('NODE_ENV', 'x', _PLAINTEXT)],
        )
        self.assertEqual(rc, 0)
        harness.backend.get_variable.assert_called_once_with(
            'staging',
            'NODE_ENV',
        )


class TestSingleListCallPerInvocation(unittest.TestCase):
    """``backend.get_variable`` is a single ``list_variables`` call
    (which reads every page) followed by a linear filter."""

    def test_hit_issues_exactly_one_list_variables_call(self):
        rc, harness, _, _ = _run_command(
            args=['NODE_ENV'],
            variables=[
                _normalized('NODE_ENV', 'production', _PLAINTEXT),
                _normalized('API_KEY', None, _SENSITIVE),
            ],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(harness.backend.list_variables.call_count, 1)

    def test_miss_issues_exactly_one_list_variables_call(self):
        rc, harness, _, _ = _run_command(
            args=['MISSING_KEY'],
            variables=[
                _normalized('NODE_ENV', 'production', _PLAINTEXT),
            ],
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        # Even on miss, the wire is consulted exactly once -- there
        # is no retry, no fallback list call, no per-key probe.
        self.assertEqual(harness.backend.list_variables.call_count, 1)


class TestErrorEnvelope(unittest.TestCase):
    """Standard ``AmplifyError`` / ``KeyboardInterrupt`` envelope from
    the design's Error Handling section."""

    def test_amplify_error_from_backend_is_rendered_to_stderr(self):
        cmd = VarGetCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        with (
            patch(
                'awscli.customizations.amplifygen3.var.get.AmplifyApiClient',
            ),
            patch(
                'awscli.customizations.amplifygen3.var.get.VariableBackend',
            ) as backend_cls,
            patch(
                'awscli.customizations.amplifygen3.var.get.resolve_app_name',
                return_value=_APP,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.get.'
                'validate_aws_credentials',
            ),
            patch('sys.stderr') as mock_stderr,
            patch(
                'sys.stdout',
            ) as mock_stdout,
        ):
            backend = MagicMock()
            backend.get_variable.side_effect = AmplifyError(
                "Environment 'preview' not found for app 'my-app'."
            )
            backend_cls.return_value = backend
            rc = cmd(['NODE_ENV'], parsed_globals)
        self.assertEqual(rc, GENERAL_ERROR_RC)
        # Stdout silent on error path; stderr carries the message.
        self.assertEqual(mock_stdout.write.call_count, 0)
        mock_stderr.write.assert_any_call(
            "Environment 'preview' not found for app 'my-app'.\n"
        )

    def test_keyboard_interrupt_returns_rc_130_with_cancelled_message(
        self,
    ):
        cmd = VarGetCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        with (
            patch(
                'awscli.customizations.amplifygen3.var.get.AmplifyApiClient',
            ),
            patch(
                'awscli.customizations.amplifygen3.var.get.VariableBackend',
            ) as backend_cls,
            patch(
                'awscli.customizations.amplifygen3.var.get.resolve_app_name',
                return_value=_APP,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.get.'
                'validate_aws_credentials',
            ),
            patch('sys.stderr') as mock_stderr,
        ):
            backend = MagicMock()
            backend.get_variable.side_effect = KeyboardInterrupt()
            backend_cls.return_value = backend
            rc = cmd(['NODE_ENV'], parsed_globals)
        self.assertEqual(rc, 130)
        mock_stderr.write.assert_any_call('Cancelled.\n')


def _run_structured(variables, args, output='json'):
    """Drive ``VarGetCommand`` with ``--output`` set.

    ``sys.stdout`` is patched with a real ``StringIO`` (not a
    ``MagicMock``) because the structured path writes through
    ``awscli.formatter``, which needs a genuine text stream. Returns
    ``(rc, stdout_str)``.
    """
    session = _make_session()
    session.get_config_variable.return_value = None
    cmd = VarGetCommand(session)
    parsed_globals = _make_parsed_globals(output=output)
    stdout, stderr = io.StringIO(), io.StringIO()
    with (
        _GetHarness(variables),
        patch('sys.stdout', stdout),
        patch('sys.stderr', stderr),
    ):
        rc = cmd(args, parsed_globals)
    return rc, stdout.getvalue()


class TestStructuredOutput(unittest.TestCase):
    """``--output`` emits Key / Value / Type instead of the bare value,
    with masking preserved.
    """

    def test_json_emits_key_value_type(self):
        rc, stdout = _run_structured(
            [_normalized('NODE_ENV', 'production', _PLAINTEXT)],
            ['NODE_ENV'],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout),
            {
                'Key': 'NODE_ENV',
                'Value': 'production',
                'Type': _PLAINTEXT,
                'Scope': 'ALL',
            },
        )

    def test_json_masks_a_sensitive_value(self):
        rc, stdout = _run_structured(
            [_normalized('API_KEY', 'unused', _SENSITIVE)],
            ['API_KEY'],
        )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload['Value'], MASK_TOKEN)
        self.assertEqual(payload['Type'], _SENSITIVE)

    def test_secret_value_does_not_leak_into_structured_output(self):
        # Even if the wire starts populating Value for a SENSITIVE
        # entry, it must not reach --output.
        secret = 'super-secret-do-not-emit'
        leaky = {
            'Key': 'API_KEY',
            'Value': secret,
            'Type': _SENSITIVE,
            'Comment': None,
        }
        rc, stdout = _run_structured([leaky], ['API_KEY'])
        self.assertEqual(rc, 0)
        self.assertNotIn(secret, stdout)
        self.assertEqual(json.loads(stdout)['Value'], MASK_TOKEN)

    def test_json_does_not_emit_the_bare_value_line(self):
        _, stdout = _run_structured(
            [_normalized('NODE_ENV', 'production', _PLAINTEXT)],
            ['NODE_ENV'],
        )
        self.assertNotEqual(stdout, 'production\n')


class TestCommentShown(unittest.TestCase):
    """``--output json`` carries the comment ``var set --comment`` stored; the text view prints the value alone."""

    def _variable(self, **fields):
        return dict(
            {'Key': 'CMT_VAR', 'Value': 'VAR_VALUE', 'Type': 'PLAINTEXT', 'Comment': None, 'Scope': 'ALL'},
            **fields,
        )

    def test_json_has_the_comment(self):
        rc, out = _run_structured([self._variable(Comment='the comment')], ['CMT_VAR'])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), {
            'Key': 'CMT_VAR', 'Value': 'VAR_VALUE', 'Type': 'PLAINTEXT',
            'Comment': 'the comment', 'Scope': 'ALL',
        })

    def test_json_without_a_comment_has_no_comment_key(self):
        for comment in (None, ''):
            with self.subTest(comment=comment):
                _, out = _run_structured([self._variable(Comment=comment)], ['CMT_VAR'])
                self.assertEqual(list(json.loads(out)), ['Key', 'Value', 'Type', 'Scope'])

    def test_a_secret_is_masked_and_keeps_its_comment(self):
        variable = self._variable(Type='SENSITIVE', Value=None, Comment='rotate in March')
        _, out = _run_structured([variable], ['CMT_VAR'])
        entry = json.loads(out)
        self.assertEqual(entry['Value'], '******')
        self.assertEqual(entry['Comment'], 'rotate in March')

    def test_the_text_view_still_prints_only_the_value(self):
        rc, _, stdout, _ = _run_command(['CMT_VAR'], [self._variable(Comment='the comment')])
        self.assertEqual(rc, 0)
        self.assertEqual(''.join(stdout), 'VAR_VALUE\n')


if __name__ == '__main__':
    unittest.main()
