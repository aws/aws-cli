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
"""Tests for :mod:`awscli.customizations.amplifygen3.var.unset`.

Covers:

* hit returns RC 0 and calls ``backend.unset_variable`` exactly
  once with the right env+key,
* the underlying ``AmplifyApiClient.delete_environment_variables`` is
  called with a single-element ``keys=[key]`` list (verifying the
  bulk-DELETE wire shape -- there is no per-key wire endpoint, so
  the per-key CLI verb is composed over the bulk operation),
* miss returns RC 1 with the exact ``AmplifyError`` message from the
  backend (``No changes made.``),
* ``--env staging`` forwards ``'staging'`` to ``backend.unset_variable``,
* omitted env defaults to ``'preview'``.

Tests drive the command through its ``__call__`` entrypoint so the
argparse defaults (``env=preview``) are exercised by the real
parser rather than hand-built ``parsed_args``. The backend is
mocked at module-import scope to isolate the test from the wire
layer; one separate test exercises the real
:class:`VariableBackend` against a mocked
:class:`AmplifyApiClient` so the bulk-DELETE wire shape
(``keys=[key]``) is asserted end-to-end.
"""

import io
import json
import unittest
from unittest.mock import MagicMock, patch

import jmespath

from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.customizations.amplifygen3.var.backend import VariableBackend
from awscli.customizations.amplifygen3.var.unset import VarUnsetCommand

_APP = 'my-app'


def _make_parsed_globals(
    region='us-east-1', endpoint_url=None, output=None, query=None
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

    See the matching helper in ``test_get.py`` / ``test_set.py``
    for the rationale: ``__call__`` calls
    ``session.emit_first_non_none_response`` for each arg-table
    entry; if the session returns a ``MagicMock`` there, that mock
    is then passed to ``validate_parameters`` and rejected as a
    non-string. Returning ``None`` opts each arg out of the
    plugin-override hook so argparse handles parsing directly.
    """
    session = MagicMock()
    session.emit_first_non_none_response.return_value = None
    session.user_agent_extra = ''
    return session


class _UnsetHarness:
    """Reusable patch context for :class:`VarUnsetCommand` tests.

    Patches the four collaborators the command imports:

    * ``AmplifyApiClient`` -- replaced with a ``MagicMock`` so no
      wire call is attempted.
    * ``VariableBackend`` -- replaced with a stub whose
      ``unset_variable`` can be configured per-test (default:
      success). The ``side_effect`` knob lets tests inject
      :class:`AmplifyError` to exercise the miss path.
    * ``resolve_app_name`` -- short-circuited to a fixed
      string so the test does not depend on cwd / config files.
    * ``validate_aws_credentials`` -- short-circuited so the test
      does not require live STS.
    """

    def __init__(self, unset_side_effect=None):
        # ``unset_side_effect`` is forwarded to
        # ``backend.unset_variable.side_effect``. Pass an
        # ``AmplifyError`` instance to exercise the miss
        # path; leave as ``None`` for the success case (the mock
        # then returns its default ``MagicMock`` sentinel, which
        # the command discards).
        self._unset_side_effect = unset_side_effect

    def __enter__(self):
        self._patches = [
            patch(
                'awscli.customizations.amplifygen3.var.unset.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.var.unset.VariableBackend'
            ),
            patch(
                'awscli.customizations.amplifygen3.var.unset.resolve_app_name',
                return_value=_APP,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.unset.'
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
        if self._unset_side_effect is not None:
            self.backend.unset_variable.side_effect = self._unset_side_effect
        self.backend_cls.return_value = self.backend
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        for p in reversed(self._patches):
            p.stop()


def _run_command(args, unset_side_effect=None):
    """Drive :class:`VarUnsetCommand` through its ``__call__`` entry.

    Returns ``(rc, harness, stdout_chunks, stderr_chunks)`` so
    callers can inspect both the I/O and the patched backend's
    call history.
    """
    cmd = VarUnsetCommand(_make_session())
    parsed_globals = _make_parsed_globals()
    with (
        _UnsetHarness(unset_side_effect=unset_side_effect) as harness,
        patch('sys.stdout') as mock_stdout,
        patch('sys.stderr') as mock_stderr,
    ):
        rc = cmd(args, parsed_globals)
    stdout_chunks = [call.args[0] for call in mock_stdout.write.call_args_list]
    stderr_chunks = [call.args[0] for call in mock_stderr.write.call_args_list]
    return rc, harness, stdout_chunks, stderr_chunks


class TestHit(unittest.TestCase):
    """Successful unset returns RC 0 and forwards the right
    ``(env, key)`` to the backend."""

    def test_hit_returns_rc_0_and_calls_backend_once(self):
        rc, harness, stdout, stderr = _run_command(['OLD_KEY'])
        self.assertEqual(rc, 0)
        # Symmetric with ``var set``: the success path confirms what
        # changed and in which environment, so the ``--env`` default
        # (preview) is visible rather than implied. Errors still go to
        # the standard stderr envelope, so stderr stays clean here.
        self.assertEqual(
            ''.join(stdout), '\u2713 Unset OLD_KEY in preview environment\n'
        )
        self.assertEqual(''.join(stderr), '')
        # Exactly one ``unset_variable`` call with the resolved
        # default env and the user-supplied key.
        harness.backend.unset_variable.assert_called_once_with(
            'preview',
            'OLD_KEY',
        )


class TestEnvFlagDefaulting(unittest.TestCase):
    """The shared ``--env`` / ``-e`` arg defaults to ``preview``."""

    def test_omitted_env_targets_preview(self):
        rc, harness, _, _ = _run_command(['OLD_KEY'])
        self.assertEqual(rc, 0)
        # Confirm the resolved env passed to the backend is
        # ``'preview'`` -- the defaulting site is single-source
        # in ``utils.resolve_target_envs``.
        harness.backend.unset_variable.assert_called_once_with(
            'preview',
            'OLD_KEY',
        )

    def test_long_form_env_forwarded_to_backend(self):
        rc, harness, _, _ = _run_command(
            ['OLD_KEY', '--env', 'staging'],
        )
        self.assertEqual(rc, 0)
        harness.backend.unset_variable.assert_called_once_with(
            'staging',
            'OLD_KEY',
        )

    def test_short_form_env_forwarded_to_backend(self):
        rc, harness, _, _ = _run_command(
            ['OLD_KEY', '-e', 'production'],
        )
        self.assertEqual(rc, 0)
        harness.backend.unset_variable.assert_called_once_with(
            'production',
            'OLD_KEY',
        )


class TestMultiEnvUnset(unittest.TestCase):
    """``-e`` is repeatable, as on ``var set``: every listed environment
    is unset, not just the last one."""

    def _unset_envs(self, harness):
        return [c.args for c in harness.backend.unset_variable.call_args_list]

    def test_repeated_env_unsets_each_in_order(self):
        rc, harness, stdout, stderr = _run_command(
            ['OLD_KEY', '-e', 'preview', '-e', 'production'],
        )
        self.assertEqual(rc, 0, msg=''.join(stderr))
        self.assertEqual(
            self._unset_envs(harness),
            [('preview', 'OLD_KEY'), ('production', 'OLD_KEY')],
        )
        self.assertEqual(
            ''.join(stdout),
            '\u2713 preview\n\u2713 production\n',
        )

    def test_comma_separated_env_matches_repeated_flag(self):
        rc, harness, _, _ = _run_command(
            ['OLD_KEY', '-e', 'preview,production'],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._unset_envs(harness),
            [('preview', 'OLD_KEY'), ('production', 'OLD_KEY')],
        )

    def test_a_miss_in_one_env_still_unsets_the_others(self):
        def _missing_in_preview(env, key):
            if env == 'preview':
                raise AmplifyError('OLD_KEY does not exist. No changes made.')

        rc, harness, stdout, _ = _run_command(
            ['OLD_KEY', '-e', 'preview', '-e', 'production'],
            unset_side_effect=_missing_in_preview,
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(
            self._unset_envs(harness),
            [('preview', 'OLD_KEY'), ('production', 'OLD_KEY')],
        )
        self.assertEqual(
            ''.join(stdout),
            '\u2717 preview: OLD_KEY does not exist. No changes made.\n'
            '\u2713 production\n',
        )

    def test_duplicate_env_rejected_before_any_call(self):
        rc, harness, _, stderr = _run_command(
            ['OLD_KEY', '-e', 'preview', '-e', 'preview'],
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            "--env contains duplicate environment 'preview'.",
            ''.join(stderr),
        )
        harness.backend.unset_variable.assert_not_called()


class TestMiss(unittest.TestCase):
    """Miss (404 from the wire) returns RC 1 with the exact
    ``AmplifyError`` message from the backend."""

    def test_miss_returns_rc_1_with_backend_amplify_error_message(self):
        # The API client translates a 404 / ResourceNotFoundException
        # to an AmplifyError carrying the ``No changes made.``
        # message verbatim. The backend re-raises unchanged, and
        # this command's standard envelope renders it on stderr.
        message = (
            "The following environment variables for environment "
            "'preview' do not exist: MISSING_KEY. No changes made."
        )
        rc, harness, stdout, stderr = _run_command(
            ['MISSING_KEY'],
            unset_side_effect=AmplifyError(message),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        # Stdout silent on the error path -- no partial output.
        self.assertEqual(''.join(stdout), '')
        # Stderr carries the exact AmplifyError message with a
        # trailing newline (the standard envelope appends ``\n``).
        self.assertEqual(''.join(stderr), f'{message}\n')
        # ``unset_variable`` was still called exactly once (the
        # 404 came from the wire, not from a precondition check).
        harness.backend.unset_variable.assert_called_once_with(
            'preview',
            'MISSING_KEY',
        )


class TestBulkDeleteWireShape(unittest.TestCase):
    """End-to-end check that the per-key CLI verb is composed over
    the bulk DELETE wire endpoint with a single-element ``Keys``
    list. There is no per-key wire route,
    so the cost / shape of one ``amplifygen3 var unset`` is one bulk
    DELETE with ``len(Keys) == 1``."""

    def test_unset_variable_calls_delete_with_single_element_keys(
        self,
    ):
        # Drive the real :class:`VariableBackend` against a mocked
        # :class:`AmplifyApiClient` so the bulk-DELETE call shape is
        # asserted at the API-client boundary, not just at the
        # backend's stubbed surface.
        api = MagicMock()
        backend = VariableBackend(api, _APP)
        backend.unset_variable('preview', 'OLD_KEY')
        api.delete_environment_variables.assert_called_once_with(
            _APP,
            'preview',
            ['OLD_KEY'],
        )
        # The ``Keys`` list passed to the wire contains exactly one
        # element -- the user-supplied key. The Smithy contract
        # constraint ``@length(min: 1)`` is satisfied without the
        # CLI ever batching multiple keys into a single call.
        positional = api.delete_environment_variables.call_args.args
        keys_list = positional[2]
        self.assertEqual(len(keys_list), 1)
        self.assertEqual(keys_list, ['OLD_KEY'])


class TestErrorEnvelope(unittest.TestCase):
    """Standard ``AmplifyError`` / ``KeyboardInterrupt`` envelope
    from the design's Error Handling section."""

    def test_keyboard_interrupt_returns_rc_130_with_cancelled_message(
        self,
    ):
        rc, harness, stdout, stderr = _run_command(
            ['OLD_KEY'],
            unset_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(rc, 130)
        # Stdout silent; stderr carries ``Cancelled.\n``.
        self.assertEqual(''.join(stdout), '')
        self.assertEqual(''.join(stderr), 'Cancelled.\n')


def _run_structured(args, unset_side_effect=None, output='json', query=None):
    """Run ``var unset`` with ``--output`` / ``--query`` and capture real
    stdout text. Returns ``(rc, harness, stdout, stderr)``."""
    session = _make_session()
    # A real session resolves an unset ``output`` config to None.
    session.get_config_variable.return_value = None
    cmd = VarUnsetCommand(session)
    with (
        _UnsetHarness(unset_side_effect=unset_side_effect) as harness,
        patch('sys.stdout', new_callable=io.StringIO) as out,
        patch('sys.stderr', new_callable=io.StringIO) as err,
    ):
        rc = cmd(args, _make_parsed_globals(output=output, query=query))
    return rc, harness, out.getvalue(), err.getvalue()


class TestStructuredOutput(unittest.TestCase):
    """``--output`` / ``--query`` print one document describing the
    removal, as on ``var set``, and no ``✓``/``✗`` result lines."""

    def test_single_env_document(self):
        rc, harness, stdout, stderr = _run_structured(['OLD_KEY'])
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout),
            {
                'AppName': _APP,
                'Key': 'OLD_KEY',
                'Environments': [
                    {'EnvironmentName': 'preview', 'Status': 'SUCCEEDED'},
                ],
            },
        )
        self.assertEqual(stderr, '')
        harness.backend.unset_variable.assert_called_once_with(
            'preview',
            'OLD_KEY',
        )

    def test_query_alone_selects_the_document(self):
        rc, _, stdout, _ = _run_structured(
            ['OLD_KEY'],
            output=None,
            query=jmespath.compile('Key'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout), 'OLD_KEY')

    def test_multi_env_partial_failure_is_listed_and_exits_non_zero(self):
        def _missing_in_preview(env, key):
            if env == 'preview':
                raise AmplifyError('OLD_KEY does not exist. No changes made.')

        rc, _, stdout, _ = _run_structured(
            ['OLD_KEY', '-e', 'preview', '-e', 'production'],
            unset_side_effect=_missing_in_preview,
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(
            json.loads(stdout)['Environments'],
            [
                {
                    'EnvironmentName': 'preview',
                    'Status': 'FAILED',
                    'Error': 'OLD_KEY does not exist. No changes made.',
                },
                {'EnvironmentName': 'production', 'Status': 'SUCCEEDED'},
            ],
        )
        self.assertNotIn('\u2713', stdout)
        self.assertNotIn('\u2717', stdout)

    def test_single_env_failure_prints_no_document(self):
        # As in text mode, a single environment's failure is the standard
        # error, not a document with one FAILED entry.
        rc, _, stdout, stderr = _run_structured(
            ['OLD_KEY'],
            unset_side_effect=AmplifyError('Not found.'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')
        self.assertIn('Not found.', stderr)

    def test_other_formats_render_the_document(self):
        for fmt, expected in (
            ('yaml', 'Key: OLD_KEY'),
            ('text', 'OLD_KEY'),
        ):
            with self.subTest(output=fmt):
                rc, _, stdout, _ = _run_structured(['OLD_KEY'], output=fmt)
                self.assertEqual(rc, 0)
                self.assertIn(expected, stdout)
                self.assertNotIn('Unset OLD_KEY', stdout)


if __name__ == '__main__':
    unittest.main()
