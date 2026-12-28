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
"""Tests for :mod:`awscli.customizations.amplifygen3.var.upload`.

Covers:

* Parse failure raises :class:`AmplifyError`, prints nothing, and
  calls no backend write.
* Empty file raises :class:`AmplifyError`, prints nothing, and calls
  no backend write.
* Empty values: a file containing ``KEY1=val1\\nSECRET_KEY=\\n``
  raises :class:`AmplifyError` naming ``SECRET_KEY`` when it is not
  already a Secret, does NOT call ``bulk_upload_variables``, and does
  NOT print any keys. An empty value for an existing Secret keeps it.
* Successful upload with ``--secrets API_KEY,DB_URL`` skips the
  prompt and forwards exactly those keys with ``Type='SENSITIVE'``.
* Successful upload without ``--secrets`` calls
  :func:`select_secret_keys` with the Keys that are not already
  Secrets, and an existing Secret stays a Secret whatever is chosen.
* Key listing on stdout precedes the ``bulk_upload_variables``
  call.
* ``--secrets`` referencing an unknown key raises
  :class:`AmplifyError`.
* Collision: integration-contributed Keys are silently dropped
  from the upload list with a stderr notice; the remaining Keys
  upload normally.
* Additive merge/upsert semantics: the leaf issues exactly one
  :meth:`VariableBackend.bulk_upload_variables` call carrying the
  parsed keys. The wire's PUT is merge/upsert keyed by Variable
  Key, so env Keys absent from the file are left unchanged. The
  command does NOT issue a DELETE for missing keys.

The tests drive :class:`VarUploadCommand` through its ``__call__``
entrypoint so the argparse defaults (``file=.env``, ``env=preview``)
are exercised by the real parser. The backend is mocked at
module-import scope to isolate the test from the wire layer; one
test exercises the real :class:`VariableBackend` against a mocked
:class:`AmplifyApiClient` to assert the additive-upsert wire-call
shape end to end.
"""

import io
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.customizations.amplifygen3.var.backend import VariableBackend
from awscli.customizations.amplifygen3.var.upload import VarUploadCommand

_APP = 'my-app'
_ACCOUNT_ID = '123456789012'
_REGION = 'us-east-1'
_PLAINTEXT = 'PLAINTEXT'
_SENSITIVE = 'SENSITIVE'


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
    parsing directly. Same shape used by the sibling test files.
    """
    session = MagicMock()
    session.emit_first_non_none_response.return_value = None
    session.user_agent_extra = ''
    return session


def _normalized(key, value, var_type):
    """Build a backend-shaped variable dict (matches the in-memory
    shape produced by :meth:`VariableBackend.list_variables`)."""
    return {
        'Key': key,
        'Value': None if var_type == _SENSITIVE else value,
        'Type': var_type,
        'Comment': None,
    }


def _integration_entry(name='database', integration_id='int-001'):
    return {'IntegrationName': name, 'IntegrationId': integration_id}


class _UploadHarness:
    """Reusable patch context for :class:`VarUploadCommand` tests.

    Patches the collaborators the command imports so the tests
    isolate the leaf-command logic from the wire client and the
    interactive prompt:

    * ``AmplifyApiClient`` -- replaced with a ``MagicMock`` so no
      wire call is attempted.
    * ``VariableBackend`` -- replaced with a stub whose
      ``list_variables`` / ``list_integration_variables`` /
      ``bulk_upload_variables`` can be configured per test.
    * ``resolve_app_name`` and ``validate_aws_credentials`` --
      short-circuited to fixed values so the test does not depend
      on cwd / config files / live STS. ``validate_aws_credentials``
      returns the account ID, which the command reuses.
    """

    def __init__(
        self,
        existing_variables=None,
        integration_variables=None,
    ):
        # ``existing_variables`` shapes the env's current state,
        # used to compute ``existing_secret_keys`` for the
        # interactive-prompt preselection assertions.
        # ``integration_variables`` shapes the integration map
        # consulted by the collision check.
        self._existing = list(existing_variables or [])
        self._integration_variables = dict(integration_variables or {})

    def __enter__(self):
        self._patches = [
            patch(
                'awscli.customizations.amplifygen3.var.upload.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.var.upload.VariableBackend'
            ),
            patch(
                'awscli.customizations.amplifygen3.var.upload.'
                'resolve_app_name',
                return_value=_APP,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.upload.'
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
        self.backend.list_variables.return_value = list(self._existing)
        self.backend.list_integration_variables.return_value = dict(
            self._integration_variables,
        )
        self.backend_cls.return_value = self.backend
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        for p in reversed(self._patches):
            p.stop()


class _TempDotenvMixin:
    """Provides a tempdir and a ``_write`` helper for tests that
    materialise a dotenv file on disk."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmpdir = self._tmp.name

    def _path(self, name='.env'):
        return os.path.join(self.tmpdir, name)

    def _write(self, content, name='.env'):
        path = self._path(name)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(content)
        return path


def _run_command(args, harness=None):
    """Drive :class:`VarUploadCommand` through its ``__call__`` entry.

    Returns ``(rc, harness, stdout_chunks, stderr_chunks)`` so
    callers can inspect both the I/O and the patched backend's
    call history.
    """
    cmd = VarUploadCommand(_make_session())
    parsed_globals = _make_parsed_globals()
    if harness is None:
        harness = _UploadHarness()
    with (
        harness,
        patch('sys.stdout') as mock_stdout,
        patch('sys.stderr') as mock_stderr,
    ):
        rc = cmd(args, parsed_globals)
    stdout_chunks = [c.args[0] for c in mock_stdout.write.call_args_list]
    stderr_chunks = [c.args[0] for c in mock_stderr.write.call_args_list]
    return rc, harness, stdout_chunks, stderr_chunks


class TestParseFailure(_TempDotenvMixin, unittest.TestCase):
    """Parse failure raises ``AmplifyError``, prints
    nothing, and does not write."""

    def test_missing_file_is_a_config_failure_no_writes(self):
        # ``parse_dotenv`` raises ``ConfigError`` when the file
        # does not exist. The command's standard envelope
        # renders the message on stderr; nothing is written to
        # stdout, and the backend is constructed lazily AFTER
        # the parse step so ``bulk_upload_variables`` is never
        # called.
        target = self._path('.env')
        rc, harness, stdout, stderr = _run_command([target])
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(''.join(stdout), '')
        self.assertIn(f'Dotenv file not found: {target}', ''.join(stderr))
        harness.backend.bulk_upload_variables.assert_not_called()
        # ``list_variables`` is also never reached -- the parse
        # failure short-circuits before backend construction.
        harness.backend.list_variables.assert_not_called()

    def test_malformed_line_is_a_config_failure_no_writes(self):
        # A line without an ``=`` cannot be parsed; the parser
        # raises with ``path:line_no`` context, and the upload
        # path aborts before any backend write or stdout.
        path = self._write('NODE_ENV=production\nthis is not an assignment\n')
        rc, harness, stdout, stderr = _run_command([path])
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(''.join(stdout), '')
        # The error message includes ``path:2`` so the user can
        # find the offending line.
        self.assertIn(f'{path}:2', ''.join(stderr))
        harness.backend.bulk_upload_variables.assert_not_called()


class TestEmptyFile(_TempDotenvMixin, unittest.TestCase):
    """Empty / no-assignment files raise
    ``ConfigError``, print nothing, and do not write."""

    def test_truly_empty_file_raises_no_writes(self):
        # ``parse_dotenv`` returns ``{}`` for an empty file; the
        # upload path then raises a "no variables found" error
        # before any backend write.
        path = self._write('')
        rc, harness, stdout, stderr = _run_command([path])
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(''.join(stdout), '')
        self.assertIn('No variables found in', ''.join(stderr))
        harness.backend.bulk_upload_variables.assert_not_called()

    def test_comments_only_file_raises_no_writes(self):
        # Comments and blank lines parse to ``{}`` -- the file is
        # syntactically valid but contains zero assignments.
        path = self._write('# only comments\n\n# another comment\n')
        rc, harness, stdout, stderr = _run_command([path])
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(''.join(stdout), '')
        self.assertIn('No variables found in', ''.join(stderr))
        harness.backend.bulk_upload_variables.assert_not_called()


class TestEmptyValuePreflight(_TempDotenvMixin, unittest.TestCase):
    """An empty value for a Key that is not already a Secret raises
    ``AmplifyError`` BEFORE printing keys and BEFORE any backend
    write."""

    def test_empty_value_names_offending_key(self):
        # The Smithy ``EnvVarValue`` shape is ``@length(min: 1)``,
        # so ``SECRET_KEY=`` is invalid wire input unless it means
        # "keep this Secret". The environment is read to tell, and
        # the user sees an attributable error pointing at the
        # specific key and the environment where it is no Secret.
        path = self._write('KEY1=val1\nSECRET_KEY=\n')
        rc, harness, stdout, stderr = _run_command([path])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        # No keys printed -- the check short-circuits before the
        # print loop. Stdout is silent.
        self.assertEqual(''.join(stdout), '')
        # The error message names the offending key by name so
        # the user knows which entry to fix.
        message = ''.join(stderr)
        self.assertIn("'SECRET_KEY'", message)
        self.assertIn('empty value', message)
        self.assertIn('is not a secret in preview', message)
        # Backend write was never attempted.
        harness.backend.bulk_upload_variables.assert_not_called()

    def test_empty_value_first_in_file_still_blocks(self):
        # The pre-flight inspects every parsed entry; the
        # offending key need not appear last to be caught.
        path = self._write('SECRET_KEY=\nOTHER=value\n')
        rc, harness, _, stderr = _run_command([path])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn("'SECRET_KEY'", ''.join(stderr))
        harness.backend.bulk_upload_variables.assert_not_called()


class TestSecretsFlagShortCircuit(_TempDotenvMixin, unittest.TestCase):
    """``--secrets`` short-circuits the interactive
    prompt and forwards exactly the listed keys with
    ``Type='SENSITIVE'``."""

    def test_secrets_flag_marks_listed_keys_as_sensitive(self):
        path = self._write(
            'API_KEY=value1\nDB_URL=value2\nNODE_ENV=production\n'
        )
        # Patch ``select_secret_keys`` so we can prove the
        # interactive path is NOT taken when ``--secrets`` is
        # supplied.
        with patch(
            'awscli.customizations.amplifygen3.var.upload.select_secret_keys',
        ) as mock_select:
            rc, harness, _, _ = _run_command(
                [path, '--secrets', 'API_KEY,DB_URL'],
            )
        self.assertEqual(rc, 0)
        # Interactive prompt was bypassed.
        mock_select.assert_not_called()
        # Exactly one bulk-upload call with the resolved
        # ``EnvVarInput`` shape.
        harness.backend.bulk_upload_variables.assert_called_once()
        env, variables = harness.backend.bulk_upload_variables.call_args.args
        self.assertEqual(env, 'preview')
        # The full parsed key set is forwarded; the ``Type`` for
        # each key is exactly the membership in ``--secrets``.
        by_key = {v['Key']: v for v in variables}
        self.assertEqual(
            set(by_key.keys()),
            {'API_KEY', 'DB_URL', 'NODE_ENV'},
        )
        self.assertEqual(by_key['API_KEY']['Type'], _SENSITIVE)
        self.assertEqual(by_key['DB_URL']['Type'], _SENSITIVE)
        self.assertEqual(by_key['NODE_ENV']['Type'], _PLAINTEXT)
        # Values are the literal parsed values (no masking on
        # the wire input -- the wire stores the actual secret).
        self.assertEqual(by_key['API_KEY']['Value'], 'value1')
        self.assertEqual(by_key['DB_URL']['Value'], 'value2')
        self.assertEqual(by_key['NODE_ENV']['Value'], 'production')

    def test_secrets_flag_with_whitespace_padding_trimmed(self):
        # The flag value is comma-separated with whitespace
        # tolerated around each entry. Empty tokens between
        # commas are dropped.
        path = self._write('API_KEY=v1\nDB_URL=v2\n')
        with patch(
            'awscli.customizations.amplifygen3.var.upload.select_secret_keys',
        ):
            rc, harness, _, _ = _run_command(
                [path, '--secrets', '  API_KEY , DB_URL  ,'],
            )
        self.assertEqual(rc, 0)
        env, variables = harness.backend.bulk_upload_variables.call_args.args
        by_key = {v['Key']: v for v in variables}
        self.assertEqual(by_key['API_KEY']['Type'], _SENSITIVE)
        self.assertEqual(by_key['DB_URL']['Type'], _SENSITIVE)


class TestInteractivePromptPreselection(
    _TempDotenvMixin,
    unittest.TestCase,
):
    """Without ``--secrets`` the prompt offers the Keys that are not
    already Secrets; an existing Secret is not offered, and stays one."""

    def test_existing_secret_is_not_offered_and_stays_secret(self):
        # The env contains two Secret entries; the file contains
        # one of them plus a brand-new key. The existing Secret is
        # not offered (it stays a Secret whatever is chosen), and
        # an env Secret absent from the file is not part of this
        # upload at all.
        path = self._write('API_KEY=v1\nNEW_KEY=v2\n')
        existing = [
            _normalized('API_KEY', None, _SENSITIVE),
            _normalized('STRIPE_KEY', None, _SENSITIVE),
            _normalized('OLD_NODE_ENV', 'staging', _PLAINTEXT),
        ]
        harness = _UploadHarness(existing_variables=existing)
        with patch(
            'awscli.customizations.amplifygen3.var.upload.select_secret_keys',
            return_value=set(),
        ) as mock_select:
            rc, harness, _, stderr = _run_command([path], harness=harness)
        self.assertEqual(rc, 0)
        # ``select_secret_keys`` was called exactly once, with only
        # the Key that still needs a choice and nothing pre-checked.
        mock_select.assert_called_once()
        called_args, called_kwargs = mock_select.call_args
        self.assertEqual(called_args[0], ['NEW_KEY'])
        self.assertEqual(called_kwargs['preselected'], set())
        self.assertIn(
            'Already secrets, so they stay secrets: API_KEY',
            ''.join(stderr),
        )
        _, variables = harness.backend.bulk_upload_variables.call_args.args
        self.assertEqual(
            [(v['Key'], v['Type']) for v in variables],
            [('API_KEY', _SENSITIVE), ('NEW_KEY', _PLAINTEXT)],
        )

    def test_preselected_empty_when_no_existing_secrets(self):
        # An env with no existing Secrets -> ``preselected`` is
        # the empty set (the intersection of two empty-or-disjoint
        # sets is empty).
        path = self._write('A=1\nB=2\n')
        existing = [
            _normalized('OLD', 'value', _PLAINTEXT),
        ]
        harness = _UploadHarness(existing_variables=existing)
        with patch(
            'awscli.customizations.amplifygen3.var.upload.select_secret_keys',
            return_value=set(),
        ) as mock_select:
            rc, harness, _, _ = _run_command([path], harness=harness)
        self.assertEqual(rc, 0)
        called_kwargs = mock_select.call_args.kwargs
        self.assertEqual(called_kwargs['preselected'], set())


class TestKeyListingBeforeBackendWrite(
    _TempDotenvMixin,
    unittest.TestCase,
):
    """Every parsed key is printed to stdout BEFORE
    the ``bulk_upload_variables`` call."""

    def test_keys_printed_before_bulk_upload_variables_call(self):
        # The proof shape: record stdout writes and
        # ``bulk_upload_variables`` invocation in one ordered
        # call list, then assert every key line appears before
        # the backend call. We use a single ``Mock`` as the
        # parent so the relative ordering is recorded.
        path = self._write('API_KEY=v1\nDB_URL=v2\nNODE_ENV=production\n')
        with patch(
            'awscli.customizations.amplifygen3.var.upload.select_secret_keys',
            return_value=set(),
        ):
            recorder = MagicMock()
            with (
                _UploadHarness() as harness,
                patch('sys.stdout') as mock_stdout,
                patch('sys.stderr'),
            ):
                # Wire both the stdout writes and the backend
                # call to the shared recorder so we can assert
                # relative ordering across them.
                recorder.attach_mock(
                    mock_stdout.write,
                    'stdout_write',
                )
                recorder.attach_mock(
                    harness.backend.bulk_upload_variables,
                    'bulk_upload_variables',
                )
                cmd = VarUploadCommand(_make_session())
                rc = cmd([path], _make_parsed_globals())
        self.assertEqual(rc, 0)
        # Walk the merged call list and find the indices of the
        # three key lines and the bulk_upload call.
        indices_for_key = {}
        bulk_index = None
        for i, c in enumerate(recorder.method_calls):
            if c[0] == 'stdout_write' and c.args:
                line = c.args[0]
                for key in ('API_KEY', 'DB_URL', 'NODE_ENV'):
                    if line.strip() == key:
                        indices_for_key[key] = i
            if c[0] == 'bulk_upload_variables':
                bulk_index = i
        # Every parsed key was printed.
        self.assertEqual(
            set(indices_for_key.keys()),
            {'API_KEY', 'DB_URL', 'NODE_ENV'},
        )
        self.assertIsNotNone(bulk_index)
        # And every key line precedes the backend call.
        for key, idx in indices_for_key.items():
            self.assertLess(
                idx,
                bulk_index,
                f"Key {key!r} printed at {idx} but bulk_upload "
                f"call at {bulk_index}",
            )


class TestSecretsFlagUnknownKey(_TempDotenvMixin, unittest.TestCase):
    """``--secrets`` referencing an unknown key raises
    :class:`ValidationError` and does not read or write."""

    def test_unknown_key_in_secrets_flag_rejected(self):
        # ``GHOST_KEY`` is not in the parsed file. The flag is
        # validated against the parsed keys before the backend is
        # touched, so the upload aborts with a key-attributable
        # error and no side effects at all.
        path = self._write('API_KEY=v1\n')
        rc, harness, stdout, stderr = _run_command(
            [path, '--secrets', 'API_KEY,GHOST_KEY'],
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        message = ''.join(stderr)
        self.assertIn('--secrets references unknown keys', message)
        self.assertIn('GHOST_KEY', message)
        # The parsed-key list is part of the
        # message so the user can see what the file actually held.
        self.assertIn("Parsed keys: ['API_KEY']", message)
        # Backend write was never attempted.
        harness.backend.bulk_upload_variables.assert_not_called()


class TestLocalRejectionPrecedesAnyRead(
    _TempDotenvMixin,
    unittest.TestCase,
):
    """Locally-rejected invocations must not reach the backend.

    ``PARAM_VALIDATION_ERROR_RC`` asserts the CLI refused the input
    without calling the service, so these assert the absence of the
    two reads (``list_variables`` and ``list_integration_variables``)
    rather than only the exit code. An exit-code assertion alone
    would still pass if the checks slid back below the reads.
    """

    def test_unknown_secrets_key_skips_both_reads(self):
        path = self._write('API_KEY=v1\n')
        rc, harness, stdout, stderr = _run_command(
            [path, '--secrets', 'GHOST_KEY'],
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        harness.backend.list_variables.assert_not_called()
        harness.backend.list_integration_variables.assert_not_called()
        harness.backend.bulk_upload_variables.assert_not_called()
        self.assertEqual(''.join(stdout), '')

    def test_ci_mode_without_secrets_flag_skips_both_reads(self):
        # No ``--secrets`` on a non-TTY stdin under CI: the
        # interactive prompt cannot run, so the command fails up
        # front instead of paying for two reads and then failing
        # inside the prompt.
        path = self._write('API_KEY=v1\n')
        with (
            patch.dict(os.environ, {'CI': 'true'}),
            patch('sys.stdin') as mock_stdin,
        ):
            mock_stdin.isatty.return_value = False
            rc, harness, stdout, stderr = _run_command([path])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            'Cannot prompt for secret selection in CI mode',
            ''.join(stderr),
        )
        harness.backend.list_variables.assert_not_called()
        harness.backend.list_integration_variables.assert_not_called()
        harness.backend.bulk_upload_variables.assert_not_called()

    def test_ci_mode_on_a_tty_also_skips_both_reads(self):
        # Same refusal with a terminal attached: CI mode alone decides,
        # so an agent-driven run with a pty never reaches the
        # prompt_toolkit checklist.
        path = self._write('API_KEY=v1\n')
        with (
            patch.dict(os.environ, {'CI': 'true'}),
            patch('sys.stdin') as mock_stdin,
            patch(
                'awscli.customizations.amplifygen3.var.upload.'
                'select_secret_keys',
                side_effect=AssertionError('must not prompt under CI'),
            ) as mock_select,
        ):
            mock_stdin.isatty.return_value = True
            rc, harness, stdout, stderr = _run_command([path])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        mock_select.assert_not_called()
        self.assertIn(
            'Cannot prompt for secret selection in CI mode',
            ''.join(stderr),
        )
        harness.backend.list_variables.assert_not_called()
        harness.backend.list_integration_variables.assert_not_called()
        harness.backend.bulk_upload_variables.assert_not_called()

    def test_tty_without_ci_still_reaches_the_prompt(self):
        # A terminal without CI still reaches the prompt, so not every
        # TTY upload is an error.
        path = self._write('API_KEY=v1\n')
        env_without_ci = {k: v for k, v in os.environ.items() if k != 'CI'}
        with (
            patch.dict(os.environ, env_without_ci, clear=True),
            patch('sys.stdin') as mock_stdin,
            patch(
                'awscli.customizations.amplifygen3.var.upload.'
                'select_secret_keys',
                return_value=set(),
            ) as mock_select,
        ):
            mock_stdin.isatty.return_value = True
            rc, harness, stdout, stderr = _run_command([path])
        self.assertEqual(rc, 0)
        mock_select.assert_called_once()

    def test_closed_stdin_without_secrets_flag_names_the_flag(self):
        # Not CI, but stdin is closed (`< /dev/null` from a script): the
        # numeric fallback hits EOF, which must surface as a validation
        # error naming --secrets, not "EOF when reading a line", and
        # nothing is uploaded.
        path = self._write('API_KEY=v1\n')
        env_without_ci = {k: v for k, v in os.environ.items() if k != 'CI'}
        with (
            patch.dict(os.environ, env_without_ci, clear=True),
            patch('sys.stdin') as mock_stdin,
            patch(
                'awscli.customizations.amplifygen3.var.upload.'
                'select_secret_keys',
                side_effect=EOFError,
            ),
        ):
            mock_stdin.isatty.return_value = False
            rc, harness, stdout, stderr = _run_command([path])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--secrets', ''.join(stderr))
        harness.backend.bulk_upload_variables.assert_not_called()

    def test_ci_mode_with_secrets_flag_still_uploads(self):
        # The guard is scoped to the no-flag case: passing
        # ``--secrets`` is exactly the documented escape hatch, so
        # CI + non-TTY must still succeed.
        path = self._write('API_KEY=v1\n')
        with (
            patch.dict(os.environ, {'CI': 'true'}),
            patch('sys.stdin') as mock_stdin,
        ):
            mock_stdin.isatty.return_value = False
            rc, harness, stdout, stderr = _run_command(
                [path, '--secrets', 'API_KEY'],
            )
        self.assertEqual(rc, 0)
        harness.backend.bulk_upload_variables.assert_called_once()


class TestCollisionWithoutOverride(_TempDotenvMixin, unittest.TestCase):
    """Integration-contributed Keys are silently dropped from the
    upload list and the remaining Keys upload normally.

    A skip notice is emitted to stderr naming each dropped Key with
    its contributing integration; the run still exits RC 0 so a
    re-uploaded ``amplifygen3 var download`` file does not fail just
    because the env now has integrations attached. There is no
    opt-out flag -- integration-contributed Keys are owned by the
    integration and cannot be uploaded through this command.
    """

    def test_colliding_keys_are_skipped_and_remainder_uploads(self):
        path = self._write(
            'NODE_ENV=production\nDATABASE_HOST=localhost\nAPI_KEY=value\n'
        )
        # Two of the three parsed keys collide with the
        # integration map. Only the remaining key (NODE_ENV)
        # should land on the wire.
        harness = _UploadHarness(
            integration_variables={
                'DATABASE_HOST': _integration_entry(
                    name='database',
                    integration_id='int-001',
                ),
                'API_KEY': _integration_entry(
                    name='github',
                    integration_id='int-002',
                ),
            },
        )
        with patch(
            'awscli.customizations.amplifygen3.var.upload.select_secret_keys',
            return_value=set(),
        ):
            rc, harness, stdout, stderr = _run_command(
                [path],
                harness=harness,
            )
        self.assertEqual(rc, 0)
        # The skip notice on stderr names every dropped key
        # alongside its integration and tells the user where to
        # change the value (the integration owner).
        message = ''.join(stderr)
        self.assertIn('Skipping the following keys', message)
        self.assertIn(
            "DATABASE_HOST: contributed by integration 'database'",
            message,
        )
        self.assertIn(
            "API_KEY: contributed by integration 'github'",
            message,
        )
        self.assertIn('integration owner', message)
        # The parsed-key list on stdout reflects the post-filter
        # set -- only NODE_ENV is uploaded, and the per-key list
        # printed before the wire call must match what's sent.
        out = ''.join(stdout)
        self.assertIn('Found 1 variables', out)
        self.assertIn('  NODE_ENV', out)
        self.assertNotIn('  DATABASE_HOST', out)
        self.assertNotIn('  API_KEY', out)
        # ``list_integration_variables`` was consulted exactly
        # once (the integration filter).
        harness.backend.list_integration_variables.assert_called_once_with(
            'preview',
        )
        # The wire call ran with exactly the surviving key.
        harness.backend.bulk_upload_variables.assert_called_once()
        env, variables = harness.backend.bulk_upload_variables.call_args.args
        self.assertEqual(env, 'preview')
        keys_uploaded = [v['Key'] for v in variables]
        self.assertEqual(keys_uploaded, ['NODE_ENV'])

    def test_all_keys_collide_suppresses_wire_call(self):
        # When every parsed Key is integration-contributed, the
        # filter empties the upload list. The wire's
        # ``EnvVarInputList`` is ``@length(min: 1)`` so we must
        # NOT call bulk_upload_variables. RC is still 0 and a
        # short status message tells the user nothing was
        # uploaded.
        path = self._write('DATABASE_HOST=localhost\nAPI_KEY=value\n')
        harness = _UploadHarness(
            integration_variables={
                'DATABASE_HOST': _integration_entry(
                    name='database',
                    integration_id='int-001',
                ),
                'API_KEY': _integration_entry(
                    name='github',
                    integration_id='int-002',
                ),
            },
        )
        rc, harness, stdout, stderr = _run_command(
            [path],
            harness=harness,
        )
        self.assertEqual(rc, 0)
        out = ''.join(stdout)
        self.assertIn('Found 0 variables', out)
        self.assertIn('No user-managed variables to upload.', out)
        # Both keys are named in the skip notice.
        message = ''.join(stderr)
        self.assertIn('DATABASE_HOST', message)
        self.assertIn('API_KEY', message)
        # No wire call.
        harness.backend.bulk_upload_variables.assert_not_called()

    def test_no_collisions_does_not_emit_skip_notice(self):
        # The skip notice is gated on the presence of at least
        # one collision -- a clean upload (no overlap with
        # integration-contributed Keys) must NOT print it.
        path = self._write('NODE_ENV=production\n')
        harness = _UploadHarness(
            integration_variables={
                'BUCKET_NAME': _integration_entry(
                    name='uploads',
                    integration_id='int-001',
                ),
            },
        )
        with patch(
            'awscli.customizations.amplifygen3.var.upload.select_secret_keys',
            return_value=set(),
        ):
            rc, harness, stdout, stderr = _run_command(
                [path],
                harness=harness,
            )
        self.assertEqual(rc, 0)
        message = ''.join(stderr)
        self.assertNotIn('Skipping', message)
        # Still consulted once -- the filter runs unconditionally.
        harness.backend.list_integration_variables.assert_called_once_with(
            'preview',
        )
        harness.backend.bulk_upload_variables.assert_called_once()


class TestAdditiveUpsertWireShape(
    _TempDotenvMixin,
    unittest.TestCase,
):
    """Additive merge/upsert semantics for upload.

    The wire's ``PutEnvironmentVariables`` is merge/upsert keyed
    by Variable Key -- it adds or replaces submitted Keys, but
    Keys present in the env and absent from the request body are
    LEFT UNCHANGED. ``amplifygen3 var upload`` issues exactly one PUT
    carrying the parsed keys; it does NOT issue a DELETE for env
    Keys missing from the upload.
    """

    def test_bulk_upload_alone_is_merge_upsert_no_implicit_delete(self):
        # The backend's ``bulk_upload_variables`` is a thin
        # wrapper around the wire PUT; it does NOT implicitly
        # delete missing keys. Verify that calling it directly
        # issues exactly one PUT carrying exactly the submitted
        # entries -- and NO DELETE.
        api = MagicMock()
        backend = VariableBackend(api, _APP)
        upload = [
            {
                'Key': 'API_KEY',
                'Value': 'v1',
                'Type': _SENSITIVE,
                'Comment': None,
            },
            {
                'Key': 'NODE_ENV',
                'Value': 'production',
                'Type': _PLAINTEXT,
                'Comment': None,
            },
        ]
        backend.bulk_upload_variables('preview', upload)

        api.put_environment_variables.assert_called_once()
        api.delete_environment_variables.assert_not_called()
        positional = api.put_environment_variables.call_args.args
        app_arg, env_arg, variables_arg = positional
        self.assertEqual(app_arg, _APP)
        self.assertEqual(env_arg, 'preview')
        keys_on_wire = [v['Key'] for v in variables_arg]
        self.assertEqual(keys_on_wire, ['API_KEY', 'NODE_ENV'])
        # Wire shape per ``EnvVarInput``: ``Comment=None`` is
        # stripped by the backend's translator.
        self.assertEqual(
            variables_arg[0],
            {'Key': 'API_KEY', 'Value': 'v1', 'Type': _SENSITIVE},
        )
        self.assertEqual(
            variables_arg[1],
            {
                'Key': 'NODE_ENV',
                'Value': 'production',
                'Type': _PLAINTEXT,
            },
        )

    def test_upload_command_issues_put_only_no_delete(self):
        # End-to-end: a parsed file with two keys uploaded against
        # an env that contains a third key (``KEPT_KEY``) issues
        # exactly one PUT for the parsed keys, and NO DELETE.
        # ``KEPT_KEY`` is left untouched on the env (additive
        # upsert -- the wire PUT does not remove missing keys).
        path = self._write('API_KEY=v1\nNODE_ENV=production\n')
        cmd = VarUploadCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        api = MagicMock()
        # Existing env has three keys; ``KEPT_KEY`` is the one
        # not in the upload.
        api.list_environment_variables.return_value = [
            {'Key': 'API_KEY', 'Type': _SENSITIVE},
            {'Key': 'NODE_ENV', 'Value': 'preview', 'Type': _PLAINTEXT},
            {'Key': 'KEPT_KEY', 'Value': 'old', 'Type': _PLAINTEXT},
        ]
        api.list_integration_connections.return_value = []
        with (
            patch(
                'awscli.customizations.amplifygen3.var.upload.AmplifyApiClient',
                return_value=api,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.upload.'
                'resolve_app_name',
                return_value=_APP,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.upload.'
                'validate_aws_credentials',
                return_value=_ACCOUNT_ID,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.upload.select_secret_keys',
                return_value={'API_KEY'},
            ),
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            rc = cmd([path], parsed_globals)
        self.assertEqual(rc, 0)
        # No DELETE call is issued -- the upload is additive.
        api.delete_environment_variables.assert_not_called()
        # And the PUT carries exactly the parsed key list.
        api.put_environment_variables.assert_called_once()
        _, _, variables_arg = api.put_environment_variables.call_args.args
        keys_on_wire = [v['Key'] for v in variables_arg]
        self.assertEqual(keys_on_wire, ['API_KEY', 'NODE_ENV'])

    def test_upload_issues_put_only_when_env_subset_of_upload(self):
        # When the env's existing key set is already a subset of
        # the upload, the leaf still issues a single PUT and no
        # DELETE -- behavior is identical regardless of how the
        # env's existing keys relate to the parsed set.
        path = self._write('API_KEY=v1\nNODE_ENV=production\n')
        cmd = VarUploadCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        api = MagicMock()
        # Existing env contains only Keys that are also in the
        # upload.
        api.list_environment_variables.return_value = [
            {'Key': 'API_KEY', 'Type': _SENSITIVE},
        ]
        api.list_integration_connections.return_value = []
        with (
            patch(
                'awscli.customizations.amplifygen3.var.upload.AmplifyApiClient',
                return_value=api,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.upload.'
                'resolve_app_name',
                return_value=_APP,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.upload.'
                'validate_aws_credentials',
                return_value=_ACCOUNT_ID,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.upload.select_secret_keys',
                return_value={'API_KEY'},
            ),
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            rc = cmd([path], parsed_globals)
        self.assertEqual(rc, 0)
        # No DELETE call -- additive upsert never deletes.
        api.delete_environment_variables.assert_not_called()
        api.put_environment_variables.assert_called_once()


class TestEnvFlagDefaulting(_TempDotenvMixin, unittest.TestCase):
    """The shared ``--env`` / ``-e`` arg defaults to ``preview``."""

    def test_omitted_env_targets_preview(self):
        path = self._write('A=1\n')
        with patch(
            'awscli.customizations.amplifygen3.var.upload.select_secret_keys',
            return_value=set(),
        ):
            rc, harness, _, _ = _run_command([path])
        self.assertEqual(rc, 0)
        # The backend was asked for ``preview`` everywhere:
        # the existing-secret-keys lookup, the integration
        # collision lookup, and the bulk PUT.
        harness.backend.list_variables.assert_called_once_with(
            'preview',
        )
        harness.backend.list_integration_variables.assert_called_once_with(
            'preview',
        )
        env, _ = harness.backend.bulk_upload_variables.call_args.args
        self.assertEqual(env, 'preview')

    def test_long_form_env_forwarded_to_backend(self):
        path = self._write('A=1\n')
        with patch(
            'awscli.customizations.amplifygen3.var.upload.select_secret_keys',
            return_value=set(),
        ):
            rc, harness, _, _ = _run_command(
                [path, '--env', 'production'],
            )
        self.assertEqual(rc, 0)
        env, _ = harness.backend.bulk_upload_variables.call_args.args
        self.assertEqual(env, 'production')

    def test_short_form_env_forwarded_to_backend(self):
        path = self._write('A=1\n')
        with patch(
            'awscli.customizations.amplifygen3.var.upload.select_secret_keys',
            return_value=set(),
        ):
            rc, harness, _, _ = _run_command(
                [path, '-e', 'staging'],
            )
        self.assertEqual(rc, 0)
        env, _ = harness.backend.bulk_upload_variables.call_args.args
        self.assertEqual(env, 'staging')


class _SideEffectHarness(_UploadHarness):
    """An :class:`_UploadHarness` that sets ``side_effect`` on backend
    methods as it is entered, since entering builds a fresh backend."""

    def __init__(self, **side_effects):
        super().__init__()
        self._side_effects = side_effects

    def __enter__(self):
        super().__enter__()
        for method, effect in self._side_effects.items():
            getattr(self.backend, method).side_effect = effect
        return self


class TestMultiEnvUpload(_TempDotenvMixin, unittest.TestCase):
    """``-e`` is repeatable, as on ``var set``: the file goes to every
    listed environment, not just the last one."""

    _MULTI = ['-e', 'preview', '-e', 'production']

    def _uploads(self, harness):
        return [
            (env, [(v['Key'], v['Type']) for v in variables])
            for env, variables in (
                c.args
                for c in harness.backend.bulk_upload_variables.call_args_list
            )
        ]

    def test_uploads_to_each_env_in_order(self):
        path = self._write('A=1\nB=2\n')
        rc, harness, stdout, stderr = _run_command(
            [path, '--secrets', 'B'] + self._MULTI,
        )
        self.assertEqual(rc, 0, msg=''.join(stderr))
        expected = [('A', _PLAINTEXT), ('B', _SENSITIVE)]
        self.assertEqual(
            self._uploads(harness),
            [('preview', expected), ('production', expected)],
        )
        out = ''.join(stdout)
        self.assertIn('Found 2 variables', out)
        self.assertTrue(
            out.endswith('\u2713 preview\n\u2713 production\n'),
            out,
        )

    def test_comma_separated_env_matches_repeated_flag(self):
        path = self._write('A=1\n')
        rc, harness, _, _ = _run_command(
            [path, '--secrets', '', '-e', 'preview,production'],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            [env for env, _ in self._uploads(harness)],
            ['preview', 'production'],
        )

    def test_every_env_is_read_before_any_write(self):
        path = self._write('A=1\n')
        rc, harness, _, _ = _run_command(
            [path, '--secrets', ''] + self._MULTI,
        )
        self.assertEqual(rc, 0)
        names = [c[0] for c in harness.backend.mock_calls]
        first_write = names.index('bulk_upload_variables')
        self.assertEqual(
            names[:first_write],
            ['list_variables', 'list_integration_variables'] * 2,
        )

    def test_a_failed_read_stops_before_any_write(self):
        path = self._write('A=1\n')

        def _missing_production(env):
            if env == 'production':
                raise AmplifyError("Environment 'production' not found.")
            return []

        rc, harness, _, stderr = _run_command(
            [path, '--secrets', ''] + self._MULTI,
            harness=_SideEffectHarness(list_variables=_missing_production),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn("'production' not found", ''.join(stderr))
        harness.backend.bulk_upload_variables.assert_not_called()

    def test_prompt_runs_once_preselecting_secrets_from_any_env(self):
        path = self._write('A=1\nB=2\nC=3\n')
        existing = {
            'preview': [_normalized('A', None, _SENSITIVE)],
            'production': [_normalized('B', None, _SENSITIVE)],
        }
        with (
            patch(
                'awscli.customizations.amplifygen3.var.upload.select_secret_keys',
                return_value={'A', 'B'},
            ) as select,
            patch(
                'awscli.customizations.amplifygen3.var.upload._is_ci_mode',
                return_value=False,
            ),
        ):
            rc, harness, _, _ = _run_command(
                [path] + self._MULTI,
                harness=_SideEffectHarness(list_variables=existing.get),
            )
        self.assertEqual(rc, 0)
        select.assert_called_once()
        self.assertEqual(select.call_args.kwargs['preselected'], {'A', 'B'})
        expected = [('A', _SENSITIVE), ('B', _SENSITIVE), ('C', _PLAINTEXT)]
        self.assertEqual(
            self._uploads(harness),
            [('preview', expected), ('production', expected)],
        )

    def test_integration_keys_are_skipped_per_env(self):
        path = self._write('DATABASE_URL=x\nAPI_URL=y\n')
        integrations = {
            'preview': {},
            'production': {'DATABASE_URL': _integration_entry()},
        }
        rc, harness, stdout, stderr = _run_command(
            [path, '--secrets', ''] + self._MULTI,
            harness=_SideEffectHarness(
                list_integration_variables=integrations.get,
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._uploads(harness),
            [
                (
                    'preview',
                    [('DATABASE_URL', _PLAINTEXT), ('API_URL', _PLAINTEXT)],
                ),
                ('production', [('API_URL', _PLAINTEXT)]),
            ],
        )
        self.assertIn(
            'Skipping the following keys in production',
            ''.join(stderr),
        )
        self.assertIn('Found 2 variables', ''.join(stdout))

    def test_an_env_with_every_key_skipped_gets_no_write(self):
        path = self._write('DATABASE_URL=x\n')
        integrations = {
            'preview': {},
            'production': {'DATABASE_URL': _integration_entry()},
        }
        rc, harness, stdout, _ = _run_command(
            [path, '--secrets', ''] + self._MULTI,
            harness=_SideEffectHarness(
                list_integration_variables=integrations.get,
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            [env for env, _ in self._uploads(harness)],
            ['preview'],
        )
        self.assertIn('\u2713 production\n', ''.join(stdout))

    def test_a_failed_write_still_attempts_the_rest(self):
        path = self._write('A=1\n')

        def _fail_preview(env, variables):
            if env == 'preview':
                raise AmplifyError('Throttled.')

        rc, harness, stdout, _ = _run_command(
            [path, '--secrets', ''] + self._MULTI,
            harness=_SideEffectHarness(bulk_upload_variables=_fail_preview),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(
            [env for env, _ in self._uploads(harness)],
            ['preview', 'production'],
        )
        self.assertTrue(
            ''.join(stdout).endswith(
                '\u2717 preview: Throttled.\n\u2713 production\n',
            ),
        )

    def test_duplicate_env_rejected_before_any_read(self):
        path = self._write('A=1\n')
        rc, harness, _, stderr = _run_command(
            [path, '--secrets', '', '-e', 'preview', '-e', 'preview'],
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('duplicate environment', ''.join(stderr))
        self.assertEqual(harness.backend.method_calls, [])

    def test_structured_document_lists_every_environment(self):
        path = self._write('DATABASE_URL=x\nAPI_KEY=s3cr3t-value\n')
        integrations = {
            'preview': {},
            'production': {'DATABASE_URL': _integration_entry()},
        }

        def _fail_preview(env, variables):
            if env == 'preview':
                raise AmplifyError('Throttled.')

        rc, _, stdout, _ = _run_structured(
            [path, '--secrets', 'API_KEY'] + self._MULTI,
            harness=_SideEffectHarness(
                list_integration_variables=integrations.get,
                bulk_upload_variables=_fail_preview,
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertNotIn('s3cr3t-value', stdout)
        self.assertEqual(
            json.loads(stdout),
            {
                'AppName': _APP,
                'File': path,
                'Environments': [
                    {
                        'EnvironmentName': 'preview',
                        'Status': 'FAILED',
                        'Error': 'Throttled.',
                        'Skipped': [],
                    },
                    {
                        'EnvironmentName': 'production',
                        'Status': 'SUCCEEDED',
                        'Uploaded': [{'Key': 'API_KEY', 'Type': _SENSITIVE}],
                        'Skipped': [
                            {
                                'Key': 'DATABASE_URL',
                                'IntegrationName': 'database',
                            }
                        ],
                    },
                ],
            },
        )


class TestErrorEnvelope(_TempDotenvMixin, unittest.TestCase):
    """Standard ``AmplifyError`` / ``KeyboardInterrupt`` envelope
    from the design's Error Handling section."""

    def test_keyboard_interrupt_returns_rc_130_with_cancelled_message(
        self,
    ):
        # Simulate the user ``Ctrl-C``ing during the interactive
        # secret-selection prompt. The interrupt propagates
        # through the prompt, and the standard envelope renders
        # ``Cancelled.\n`` on stderr without any backend write.
        path = self._write('API_KEY=v1\n')
        with patch(
            'awscli.customizations.amplifygen3.var.upload.select_secret_keys',
            side_effect=KeyboardInterrupt(),
        ):
            rc, harness, _, stderr = _run_command([path])
        self.assertEqual(rc, 130)
        self.assertIn('Cancelled.\n', ''.join(stderr))
        harness.backend.bulk_upload_variables.assert_not_called()


class TestRegionResolution(_TempDotenvMixin, unittest.TestCase):
    """``upload`` uses the region the caller configured.

    The region used to build both the ``AmplifyApiClient`` (SigV4 signing
    region, and so the endpoint) and the backend's ``EnvironmentArn`` is the
    explicit ``--region`` flag when supplied, otherwise the caller's
    ``AWS_REGION`` / ``AWS_DEFAULT_REGION`` / profile region -- one region for
    both, so the signature and the ARN agree. With none, the command fails
    before any call.
    """

    def _run_with_session_region(self, *, flag_region, config_region):
        # Drive ``upload`` with the secrets short-circuit so we
        # exercise the real ``_make_backend`` path. The
        # ``_UploadHarness`` patches ``AmplifyApiClient`` and
        # ``VariableBackend`` at module scope so we can inspect
        # what region they were constructed with.
        path = self._write('API_KEY=v1\n')
        cmd = VarUploadCommand(_make_session())
        # Wire the session to return ``config_region`` when
        # ``upload._make_backend`` consults
        # ``session.get_config_variable('region')`` via
        # ``resolve_region``. The ``_make_session`` helper above
        # returns a ``MagicMock`` whose ``user_agent_extra``
        # attribute is a plain string, so we override the method
        # surface here.
        cmd._session.get_config_variable = MagicMock(
            return_value=config_region,
        )
        parsed_globals = _make_parsed_globals(region=flag_region)
        with (
            _UploadHarness() as harness,
            patch('sys.stdout'),
            patch('sys.stderr'),
            patch(
                'awscli.customizations.amplifygen3.var.upload.'
                'select_secret_keys',
                return_value=set(),
            ),
        ):
            rc = cmd([path, '--secrets', ''], parsed_globals)
        return rc, harness

    def test_uses_the_configured_region_when_no_flag(self):
        # No ``--region`` flag: the session's region (``~/.aws/config`` or
        # AWS_REGION) is used for BOTH the AmplifyApiClient signing region
        # and the backend's EnvironmentArn.
        rc, harness = self._run_with_session_region(
            flag_region=None,
            config_region='us-west-2',
        )
        self.assertEqual(rc, 0)
        api_kwargs = harness.api_cls.call_args.kwargs
        self.assertEqual(api_kwargs['region_name'], 'us-west-2')
        backend_kwargs = harness.backend_cls.call_args.kwargs
        self.assertEqual(backend_kwargs['region'], 'us-west-2')

    def test_explicit_flag_overrides_the_configured_region(self):
        # Explicit ``--region`` wins over the session value -- standard AWS
        # CLI precedence.
        path = self._write('API_KEY=v1\n')
        cmd = VarUploadCommand(_make_session())
        cmd._session.get_config_variable = MagicMock(
            return_value='us-east-1',
        )
        parsed_globals = _make_parsed_globals(region='ap-south-1')
        with (
            _UploadHarness() as harness,
            patch('sys.stdout'),
            patch('sys.stderr'),
            patch(
                'awscli.customizations.amplifygen3.var.upload.'
                'select_secret_keys',
                return_value=set(),
            ),
        ):
            rc = cmd([path], parsed_globals)
        self.assertEqual(rc, 0)
        api_kwargs = harness.api_cls.call_args.kwargs
        self.assertEqual(api_kwargs['region_name'], 'ap-south-1')
        backend_kwargs = harness.backend_cls.call_args.kwargs
        self.assertEqual(backend_kwargs['region'], 'ap-south-1')

    def test_no_region_anywhere_fails_before_any_call(self):
        # Neither ``--region`` nor a session default: there is no region to
        # sign for, so the command says so instead of guessing one.
        rc, harness = self._run_with_session_region(
            flag_region=None,
            config_region=None,
        )
        self.assertNotEqual(rc, 0)
        harness.api_cls.assert_not_called()
        harness.backend.bulk_upload_variables.assert_not_called()


def _run_structured(args, harness=None, output='json'):
    """Run ``var upload`` with ``--output`` and capture real stdout text.

    Returns ``(rc, harness, stdout, stderr)``.
    """
    session = _make_session()
    # A real session resolves an unset ``output`` config to None.
    session.get_config_variable.return_value = None
    cmd = VarUploadCommand(session)
    harness = harness or _UploadHarness()
    with (
        harness,
        patch('sys.stdout', new_callable=io.StringIO) as out,
        patch('sys.stderr', new_callable=io.StringIO) as err,
    ):
        rc = cmd(args, _make_parsed_globals(output=output))
    return rc, harness, out.getvalue(), err.getvalue()


class TestStructuredOutput(_TempDotenvMixin, unittest.TestCase):
    """``--output`` prints one document naming what was uploaded and
    skipped, never a value, instead of the key list and summary lines."""

    _FILE = 'API_URL=https://x.example\nAPI_KEY=s3cr3t-value\n'

    def test_document_lists_uploaded_keys_with_their_type(self):
        path = self._write(self._FILE)
        rc, harness, stdout, stderr = _run_structured(
            [path, '--secrets', 'API_KEY'],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout),
            {
                'AppName': _APP,
                'EnvironmentName': 'preview',
                'File': path,
                'Uploaded': [
                    {'Key': 'API_URL', 'Type': _PLAINTEXT},
                    {'Key': 'API_KEY', 'Type': _SENSITIVE},
                ],
                'Skipped': [],
            },
        )
        self.assertEqual(stderr, '')
        harness.backend.bulk_upload_variables.assert_called_once()

    def test_no_values_and_no_human_lines(self):
        path = self._write(self._FILE)
        _, _, stdout, _ = _run_structured([path, '--secrets', 'API_KEY'])
        self.assertNotIn('https://x.example', stdout)
        self.assertNotIn('s3cr3t-value', stdout)
        self.assertNotIn('Found 2 variables', stdout)
        self.assertNotIn('Uploaded 2 variables', stdout)

    def test_integration_keys_are_reported_as_skipped(self):
        path = self._write('DATABASE_URL=x\nAPI_URL=y\n')
        harness = _UploadHarness(
            integration_variables={
                'DATABASE_URL': _integration_entry(name='database'),
            }
        )
        rc, harness, stdout, stderr = _run_structured(
            [path, '--secrets', ''],
            harness=harness,
        )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertEqual(
            payload['Uploaded'],
            [{'Key': 'API_URL', 'Type': _PLAINTEXT}],
        )
        self.assertEqual(
            payload['Skipped'],
            [{'Key': 'DATABASE_URL', 'IntegrationName': 'database'}],
        )
        # The human notice stays on stderr, off the document's stream.
        self.assertIn('DATABASE_URL', stderr)

    def test_every_key_skipped_still_prints_a_document(self):
        path = self._write('DATABASE_URL=x\n')
        harness = _UploadHarness(
            integration_variables={
                'DATABASE_URL': _integration_entry(name='database'),
            }
        )
        rc, harness, stdout, _ = _run_structured(
            [path, '--secrets', ''],
            harness=harness,
        )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload['Uploaded'], [])
        self.assertEqual(
            payload['Skipped'],
            [{'Key': 'DATABASE_URL', 'IntegrationName': 'database'}],
        )
        self.assertNotIn('No user-managed variables', stdout)
        harness.backend.bulk_upload_variables.assert_not_called()

    def test_prompt_stays_off_stdout_under_output(self):
        # The interactive checklist draws on stdout, so with --output the
        # selection uses the stderr numeric prompt instead.
        path = self._write(self._FILE)
        with (
            patch(
                'awscli.customizations.amplifygen3.var.upload.select_secret_keys',
                return_value={'API_KEY'},
            ) as select,
            patch(
                'awscli.customizations.amplifygen3.var.upload._is_ci_mode',
                return_value=False,
            ),
        ):
            rc, _, stdout, _ = _run_structured([path])
        self.assertEqual(rc, 0)
        self.assertIs(select.call_args.kwargs['interactive'], False)
        self.assertEqual(
            json.loads(stdout)['Uploaded'][1],
            {'Key': 'API_KEY', 'Type': _SENSITIVE},
        )

    def test_text_mode_keeps_the_interactive_prompt(self):
        path = self._write(self._FILE)
        with (
            patch(
                'awscli.customizations.amplifygen3.var.upload.select_secret_keys',
                return_value=set(),
            ) as select,
            patch(
                'awscli.customizations.amplifygen3.var.upload._is_ci_mode',
                return_value=False,
            ),
        ):
            rc, _, _, _ = _run_command([path])
        self.assertEqual(rc, 0)
        self.assertIs(select.call_args.kwargs['interactive'], True)

    def test_other_formats_render_the_document(self):
        for fmt, expected in (
            ('yaml', 'Key: API_URL'),
            ('table', 'API_URL'),
            ('text', 'API_URL'),
        ):
            with self.subTest(output=fmt):
                path = self._write(self._FILE)
                rc, _, stdout, _ = _run_structured(
                    [path, '--secrets', 'API_KEY'],
                    output=fmt,
                )
                self.assertEqual(rc, 0)
                self.assertIn(expected, stdout)
                self.assertNotIn('s3cr3t-value', stdout)
                self.assertNotIn('Found 2 variables', stdout)


def _run_text(args, harness, answer=None, output=None):
    """Run ``var upload`` with real stdout / stderr text.

    With ``answer``, the secret selection runs for real through the
    numeric prompt (stdin is not a TTY) and reads ``answer``; the
    rows it printed are in stderr. Returns ``(rc, harness, stdout,
    stderr)``.
    """
    session = _make_session()
    session.get_config_variable.return_value = None
    cmd = VarUploadCommand(session)
    with (
        harness,
        patch('sys.stdout', new_callable=io.StringIO) as out,
        patch('sys.stderr', new_callable=io.StringIO) as err,
        patch('sys.stdin') as stdin,
        patch('builtins.input', return_value=answer) as reply,
        patch.dict(os.environ, {'CI': 'false'}),
    ):
        stdin.isatty.return_value = False
        rc = cmd(args, _make_parsed_globals(output=output))
    if answer is None:
        reply.assert_not_called()
    return rc, harness, out.getvalue(), err.getvalue()


def _secret(key):
    return _normalized(key, None, _SENSITIVE)


def _plain(key):
    return _normalized(key, 'old', _PLAINTEXT)


def _by_env(**variables_by_env):
    """A harness whose environments each hold their own variables."""
    return _SideEffectHarness(
        list_variables=lambda env: list(variables_by_env.get(env, [])),
    )


def _sent(harness):
    return [
        (env, [(v['Key'], v['Type'], v['Value']) for v in variables])
        for env, variables in (
            c.args
            for c in harness.backend.bulk_upload_variables.call_args_list
        )
    ]


class TestExistingSecretsStaySecret(_TempDotenvMixin, unittest.TestCase):
    """A Key that is already a Secret in an environment stays a Secret
    there: the file's value replaces the stored one, and an empty value
    keeps it. Decided per environment, as on ``var set``."""

    _MULTI = ['-e', 'preview', '-e', 'production']

    def test_a_secret_left_out_of_secrets_stays_secret(self):
        # The CI shape: --secrets is required there, and a script no
        # longer has to list every existing Secret to keep it one.
        path = self._write('API_KEY=s3cr3t-value\nNODE_ENV=production\n')
        rc, harness, stdout, stderr = _run_text(
            [path, '--secrets', ''],
            _by_env(preview=[_secret('API_KEY')]),
        )
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(
            _sent(harness),
            [
                (
                    'preview',
                    [
                        ('API_KEY', _SENSITIVE, 's3cr3t-value'),
                        ('NODE_ENV', _PLAINTEXT, 'production'),
                    ],
                )
            ],
        )
        self.assertIn('Already secrets, so they stay secrets: API_KEY', stderr)
        self.assertTrue(
            stdout.endswith(
                '\u2713 Uploaded 2 variables '
                '(1 marked as secret, 1 secret updated)\n'
            ),
            stdout,
        )
        self.assertNotIn('s3cr3t-value', stdout + stderr)

    def test_the_summary_counts_new_and_updated_secrets(self):
        path = self._write('A=1\nB=2\nC=3\n')
        _, _, stdout, _ = _run_text(
            [path, '--secrets', 'C'],
            _by_env(preview=[_secret('A'), _secret('B')]),
        )
        self.assertIn('(3 marked as secret, 2 secrets updated)', stdout)

    def test_the_summary_is_unchanged_when_no_secret_existed(self):
        path = self._write('A=1\nB=2\n')
        _, _, stdout, stderr = _run_text(
            [path, '--secrets', 'B'], _by_env(preview=[_plain('A')])
        )
        self.assertIn(
            '\u2713 Uploaded 2 variables (1 marked as secret)\n', stdout
        )
        self.assertEqual(stderr, '')

    def test_the_prompt_offers_only_keys_that_need_a_choice(self):
        path = self._write('API_KEY=new\nNODE_ENV=production\nSITE=x\n')
        rc, harness, _, stderr = _run_text(
            [path],
            _by_env(preview=[_secret('API_KEY')]),
            answer='2',
        )
        self.assertEqual(rc, 0, stderr)
        self.assertIn('  1) [ ] NODE_ENV\n  2) [ ] SITE\n', stderr)
        self.assertNotIn(') [x] API_KEY', stderr)
        self.assertEqual(
            [(k, t) for _, sent in _sent(harness) for k, t, _ in sent],
            [
                ('API_KEY', _SENSITIVE),
                ('NODE_ENV', _PLAINTEXT),
                ('SITE', _SENSITIVE),
            ],
        )

    def test_no_prompt_when_every_key_is_already_a_secret(self):
        path = self._write('A=1\nB=2\n')
        with patch(
            'awscli.customizations.amplifygen3.var.upload.select_secret_keys',
        ) as select:
            rc, harness, stdout, _ = _run_text(
                [path], _by_env(preview=[_secret('A'), _secret('B')])
            )
        self.assertEqual(rc, 0)
        select.assert_not_called()
        self.assertIn('(2 marked as secret, 2 secrets updated)', stdout)

    def test_an_empty_secret_keeps_its_value_and_is_not_sent(self):
        # The download -> upload round trip: ``var download`` writes
        # every Secret as ``KEY=``.
        path = self._write('API_KEY=\nNODE_ENV=production\n')
        rc, harness, stdout, stderr = _run_text(
            [path, '--secrets', ''],
            _by_env(preview=[_secret('API_KEY')]),
        )
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(
            _sent(harness),
            [('preview', [('NODE_ENV', _PLAINTEXT, 'production')])],
        )
        self.assertIn(
            'Keeping these secrets unchanged -- their value is empty in '
            f'{path}:\n  API_KEY\n',
            stderr,
        )
        self.assertIn(f'Found 1 variables in {path}:\n  NODE_ENV\n', stdout)
        self.assertIn('(0 marked as secret)', stdout)

    def test_a_file_of_empty_secrets_writes_nothing(self):
        path = self._write('A=\nB=\n')
        rc, harness, stdout, _ = _run_text(
            [path], _by_env(preview=[_secret('A'), _secret('B')])
        )
        self.assertEqual(rc, 0)
        harness.backend.bulk_upload_variables.assert_not_called()
        self.assertTrue(stdout.endswith('No variables to upload.\n'), stdout)

    def test_an_empty_value_for_a_plain_variable_is_still_refused(self):
        path = self._write('NODE_ENV=\n')
        rc, harness, stdout, stderr = _run_text(
            [path, '--secrets', ''], _by_env(preview=[_plain('NODE_ENV')])
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(stdout, '')
        self.assertEqual(
            stderr,
            f"Variable 'NODE_ENV' has an empty value in {path}, and it is "
            'not a secret in preview. Supply a value: an empty value is '
            'accepted only for a variable that is already a secret, and '
            'keeps its stored value.\n',
        )
        harness.backend.bulk_upload_variables.assert_not_called()

    def test_an_empty_value_fails_where_the_key_is_no_secret(self):
        # A Secret in preview only: production would get an empty
        # value, so nothing is written anywhere.
        path = self._write('API_KEY=\nA=1\n')
        rc, harness, stdout, stderr = _run_text(
            [path, '--secrets', ''] + self._MULTI,
            _by_env(preview=[_secret('API_KEY')]),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('is not a secret in production.', stderr)
        self.assertEqual(stdout, '')
        harness.backend.bulk_upload_variables.assert_not_called()

    def test_an_empty_secret_where_an_integration_owns_it_elsewhere(self):
        # Production never receives API_KEY, so only preview's type
        # counts.
        path = self._write('API_KEY=\nA=1\n')
        harness = _SideEffectHarness(
            list_variables=lambda env: (
                [_secret('API_KEY')] if env == 'preview' else []
            ),
            list_integration_variables=lambda env: (
                {'API_KEY': _integration_entry()}
                if env == 'production'
                else {}
            ),
        )
        rc, harness, _, stderr = _run_text(
            [path, '--secrets', ''] + self._MULTI, harness
        )
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(
            _sent(harness),
            [
                ('preview', [('A', _PLAINTEXT, '1')]),
                ('production', [('A', _PLAINTEXT, '1')]),
            ],
        )

    def test_a_secret_in_one_env_stays_secret_only_there(self):
        path = self._write('API_KEY=new\n')
        rc, harness, stdout, stderr = _run_text(
            [path, '--secrets', ''] + self._MULTI,
            _by_env(
                preview=[_secret('API_KEY')], production=[_plain('API_KEY')]
            ),
        )
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(
            _sent(harness),
            [
                ('preview', [('API_KEY', _SENSITIVE, 'new')]),
                ('production', [('API_KEY', _PLAINTEXT, 'new')]),
            ],
        )
        self.assertIn(
            'API_KEY stays a secret in preview, where it already is one. '
            'To make it a plain variable there, unset it and set it '
            'again.\n',
            stderr,
        )
        self.assertNotIn('Already secrets', stderr)
        self.assertTrue(
            stdout.endswith('\u2713 preview\n\u2713 production\n'), stdout
        )

    def test_choosing_a_partial_secret_makes_it_secret_everywhere(self):
        path = self._write('API_KEY=new\n')
        rc, harness, _, stderr = _run_text(
            [path, '--secrets', 'API_KEY'] + self._MULTI,
            _by_env(preview=[_secret('API_KEY')]),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            [(env, sent[0][1]) for env, sent in _sent(harness)],
            [('preview', _SENSITIVE), ('production', _SENSITIVE)],
        )
        self.assertNotIn('stays a secret', stderr)

    def test_a_partial_secret_is_offered_pre_checked(self):
        path = self._write('API_KEY=new\nB=2\n')
        rc, _, _, stderr = _run_text(
            [path] + self._MULTI,
            _by_env(preview=[_secret('API_KEY')]),
            answer='',
        )
        self.assertEqual(rc, 0)
        self.assertIn('  1) [x] API_KEY\n  2) [ ] B\n', stderr)

    def test_the_document_lists_unchanged_secrets(self):
        path = self._write('API_KEY=\nA=1\n')
        rc, _, stdout, _ = _run_text(
            [path, '--secrets', ''],
            _by_env(preview=[_secret('API_KEY')]),
            output='json',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout),
            {
                'AppName': _APP,
                'EnvironmentName': 'preview',
                'File': path,
                'Uploaded': [{'Key': 'A', 'Type': _PLAINTEXT}],
                'Skipped': [],
                'Unchanged': [{'Key': 'API_KEY'}],
            },
        )

    def test_the_several_environment_document_lists_unchanged_secrets(self):
        path = self._write('API_KEY=\nA=1\n')
        rc, _, stdout, _ = _run_text(
            [path, '--secrets', ''] + self._MULTI,
            _by_env(
                preview=[_secret('API_KEY')], production=[_secret('API_KEY')]
            ),
            output='json',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            [e['Unchanged'] for e in json.loads(stdout)['Environments']],
            [[{'Key': 'API_KEY'}], [{'Key': 'API_KEY'}]],
        )


if __name__ == '__main__':
    unittest.main()
