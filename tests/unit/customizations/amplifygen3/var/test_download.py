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
"""Tests for :mod:`awscli.customizations.amplifygen3.var.download`.

Covers:

* defaulting the positional ``file`` to ``.env`` when omitted,
* a custom path being honored,
* ``--env`` / ``-e`` defaulting to ``preview``,
* sensitive variables (``Type == 'SENSITIVE'``) emitted with an
  empty value,
* every Key emitted including integration-contributed keys,
* output bytes contain no integration marker,
* on-disk masking — no secret value substring appears in the file,
* a round-trip download → upload pre-flight: the on-disk file
  contains an empty-string sentinel for each secret entry, which
  the empty-value check in :class:`VarUploadCommand`'s pre-flight
  catches, so the round-trip fails with an attributable error.

The tests drive the command through its ``__call__`` entrypoint so
the argparse defaults (``file=.env``, ``env=preview``) are exercised
by the real parser rather than hand-built ``parsed_args``. The
backend is mocked at module-import scope to isolate the test from
the wire layer.
"""

import io
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
)
from awscli.customizations.amplifygen3.var.dotenv import parse_dotenv
from awscli.customizations.amplifygen3.var.download import VarDownloadCommand
from awscli.testutils import skip_if_windows
from tests.unit.customizations.amplifygen3.step_order import step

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
    }


def _make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    # Real parsed_globals always carry these; a bare MagicMock would make
    # `output` and `query` truthy Mocks and select structured output.
    pg.output = output
    pg.query = None
    pg.color = 'off'
    return pg


class _DownloadHarness:
    """Reusable patch context for ``VarDownloadCommand`` tests.

    Patches the four collaborators the command imports:

    * ``AmplifyApiClient`` — replaced with a ``MagicMock`` so no wire
      call is attempted.
    * ``VariableBackend`` — replaced with a stub whose
      ``list_variables`` returns the supplied fixture.
    * ``resolve_app_name`` — short-circuited to a fixed string
      so the test does not depend on cwd / config files.
    * ``validate_aws_credentials`` — short-circuited so the test
      does not require live STS. Returns the account ID, which the
      command reuses.
    """

    def __init__(self, variables):
        self._variables = variables

    def __enter__(self):
        self._patches = [
            patch(
                'awscli.customizations.amplifygen3.var.download.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.var.download.'
                'VariableBackend'
            ),
            patch(
                'awscli.customizations.amplifygen3.var.download.'
                'resolve_app_name',
                return_value=_APP,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.download.'
                'validate_aws_credentials',
                return_value='123456789012',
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
        # Default to no integration-contributed variables. Tests
        # that exercise the integration merge path override this on
        # the returned harness; leaving it as a fresh MagicMock
        # would yield non-iterable garbage from ``.items()``.
        self.backend.list_integration_variables.return_value = {}
        self.backend_cls.return_value = self.backend
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        for p in reversed(self._patches):
            p.stop()


def _make_session():
    """Build a session mock that the ``BasicCommand.__call__``
    dispatcher can drive without tripping argparse's parameter
    validator.

    Notably, ``__call__`` calls
    ``session.emit_first_non_none_response`` for each arg-table
    entry; if the session returns a ``MagicMock`` there, that mock
    is then passed to ``validate_parameters`` and rejected as a
    non-string. Returning ``None`` opts the arg out of the
    plugin-override hook, which is the documented behavior for an
    arg without a custom plugin override.
    """
    session = MagicMock()
    session.emit_first_non_none_response.return_value = None
    session.user_agent_extra = ''
    return session


def _run_command(args, variables):
    """Drive ``VarDownloadCommand`` through its ``__call__`` entry.

    Returns ``(rc, harness)`` so callers can inspect the patched
    backend's call history. The tempdir-aware caller writes the
    output file inside the test's tempdir; this helper does not own
    the path.
    """
    cmd = VarDownloadCommand(_make_session())
    parsed_globals = _make_parsed_globals()
    with _DownloadHarness(variables) as harness:
        rc = cmd(args, parsed_globals)
    return rc, harness


class _TempfileMixin:
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmpdir = self._tmp.name

    def _path(self, name='.env'):
        return os.path.join(self.tmpdir, name)

    def _read(self, path):
        with open(path, encoding='utf-8') as f:
            return f.read()


class TestPositionalFileDefault(_TempfileMixin, unittest.TestCase):
    """Defaulting the positional ``file`` arg to ``.env``."""

    def test_no_positional_writes_to_dot_env_in_cwd(self):
        # The argparse default for the positional ``file`` is
        # literally ``.env``; resolved relative to the current
        # working directory at write time. Run inside the test's
        # tempdir to avoid clobbering anything.
        original_cwd = os.getcwd()
        os.chdir(self.tmpdir)
        try:
            rc, harness = _run_command(
                args=[],
                variables=[
                    _normalized('A', '1', _PLAINTEXT),
                ],
            )
        finally:
            os.chdir(original_cwd)
        self.assertEqual(rc, 0)
        # The file landed at ``.env`` in the cwd at the time the
        # write happened, which is the tempdir.
        self.assertTrue(os.path.exists(self._path('.env')))
        self.assertEqual(self._read(self._path('.env')), 'A=1\n')

    def test_custom_path_is_honored(self):
        target = self._path('.env.local')
        rc, harness = _run_command(
            args=[target],
            variables=[
                _normalized('A', '1', _PLAINTEXT),
                _normalized('B', '2', _PLAINTEXT),
            ],
        )
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(target))
        self.assertEqual(self._read(target), 'A=1\nB=2\n')


class TestEnvFlagDefaulting(_TempfileMixin, unittest.TestCase):
    """The shared ``--env`` / ``-e`` arg defaults to ``preview``."""

    def test_omitted_env_targets_preview(self):
        target = self._path('.env')
        rc, harness = _run_command(
            args=[target],
            variables=[_normalized('A', '1', _PLAINTEXT)],
        )
        self.assertEqual(rc, 0)
        # The backend was asked for the `preview` env.
        harness.backend.list_variables.assert_called_once_with(
            'preview',
        )

    def test_long_form_env_forwarded_to_backend(self):
        target = self._path('.env')
        rc, harness = _run_command(
            args=['--env', 'production', target],
            variables=[_normalized('A', '1', _PLAINTEXT)],
        )
        self.assertEqual(rc, 0)
        harness.backend.list_variables.assert_called_once_with(
            'production',
        )

    def test_short_form_env_forwarded_to_backend(self):
        target = self._path('.env')
        rc, harness = _run_command(
            args=['-e', 'staging', target],
            variables=[_normalized('A', '1', _PLAINTEXT)],
        )
        self.assertEqual(rc, 0)
        harness.backend.list_variables.assert_called_once_with(
            'staging',
        )


class TestSensitiveEntryEmission(_TempfileMixin, unittest.TestCase):
    """Sensitive variables emit ``KEY=``."""

    def test_sensitive_entry_written_with_empty_value(self):
        target = self._path('.env')
        rc, _ = _run_command(
            args=[target],
            variables=[
                _normalized('NODE_ENV', 'production', _PLAINTEXT),
                _normalized('API_KEY', None, _SENSITIVE),
            ],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._read(target),
            'NODE_ENV=production\nAPI_KEY=\n',
        )

    def test_secret_value_does_not_appear_in_output_bytes(self):
        # Defense-in-depth: even if a future wire change leaked a
        # SENSITIVE entry's Value, the on-disk file must not carry
        # the secret. We construct a SENSITIVE entry with a
        # non-None Value (which the backend would normally
        # normalize) and assert the Value is still masked on the
        # write path.
        target = self._path('.env')
        secret = 'SUPER-SECRET-TOKEN'
        rc, _ = _run_command(
            args=[target],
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
        contents = self._read(target)
        self.assertNotIn(secret, contents)
        # Cross-check the explicit shape so a regression that
        # accidentally writes ``KEY=****** `` or another placeholder
        # would be caught.
        self.assertEqual(contents, 'API_KEY=\n')


class TestEveryKeyEmitted(_TempfileMixin, unittest.TestCase):
    """Every Key from the env lands in the file, including those
    contributed by integrations.

    Integration-contributed Keys are merged client-side from
    :meth:`VariableBackend.list_integration_variables` (the wire's
    ``ListEnvironmentVariables`` does not include them in its
    response). Each entry's resolved ``Value`` -- the value the
    service stamped into the contributing
    ``IntegrationConfiguration`` -- is written into the dotenv so a
    downloaded file mirrors what the running app would observe at
    deploy time.
    """

    def test_integration_contributed_keys_are_emitted_with_values(self):
        # Integration-contributed Keys live on
        # ``list_integration_variables``; ``list_variables`` carries
        # only user-set entries. Both are merged in the writer.
        target = self._path('.env')
        cmd = VarDownloadCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        with _DownloadHarness(
            [
                _normalized('NODE_ENV', 'production', _PLAINTEXT),
                _normalized('API_KEY', None, _SENSITIVE),
            ]
        ) as harness:
            harness.backend.list_integration_variables.return_value = {
                'BUCKET_NAME': {
                    'Key': 'BUCKET_NAME',
                    'Value': 'amplify-buckett-1234567890',
                    'IntegrationName': 'uploads',
                    'IntegrationId': 'int-uploads-1',
                },
                'DATABASE_HOST': {
                    'Key': 'DATABASE_HOST',
                    'Value': 'db.local',
                    'IntegrationName': 'database',
                    'IntegrationId': 'int-database-1',
                },
            }
            rc = cmd([target], parsed_globals)
        self.assertEqual(rc, 0)
        parsed = parse_dotenv(target)
        # User-set keys land first, integration keys after, in the
        # order the integration map yields them. Every Key is
        # present.
        self.assertEqual(
            set(parsed.keys()),
            {'NODE_ENV', 'API_KEY', 'BUCKET_NAME', 'DATABASE_HOST'},
        )
        # Resolved Values from the IntegrationConfiguration are
        # written into the file.
        self.assertEqual(
            parsed['BUCKET_NAME'],
            'amplify-buckett-1234567890',
        )
        self.assertEqual(parsed['DATABASE_HOST'], 'db.local')
        # User-set entries are unaffected by the merge.
        self.assertEqual(parsed['NODE_ENV'], 'production')
        # SENSITIVE entries still carry the empty-string sentinel.
        self.assertEqual(parsed['API_KEY'], '')

    def test_integration_key_without_value_emits_empty(self):
        # A stored integration record may have no ``Value`` field.
        # The merge must not raise
        # and the line format must stay uniform -- ``KEY=`` rather
        # than a Python repr or a dropped row.
        target = self._path('.env')
        cmd = VarDownloadCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        with _DownloadHarness([]) as harness:
            harness.backend.list_integration_variables.return_value = {
                'LEGACY_KEY': {
                    'Key': 'LEGACY_KEY',
                    'Value': None,
                    'IntegrationName': 'legacy',
                    'IntegrationId': '',
                },
            }
            rc = cmd([target], parsed_globals)
        self.assertEqual(rc, 0)
        self.assertEqual(self._read(target), 'LEGACY_KEY=\n')

    def test_user_value_takes_precedence_on_key_conflict(self):
        # When a user-set Key collides with an integration Key,
        # the user value wins -- mirrors the docstring's
        # "User-set entries take precedence on Key conflict" rule
        # so a hand-set override survives the merge.
        target = self._path('.env')
        cmd = VarDownloadCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        with _DownloadHarness(
            [
                _normalized(
                    'BUCKET_NAME',
                    'user-override-bucket',
                    _PLAINTEXT,
                ),
            ]
        ) as harness:
            harness.backend.list_integration_variables.return_value = {
                'BUCKET_NAME': {
                    'Key': 'BUCKET_NAME',
                    'Value': 'integration-bucket',
                    'IntegrationName': 'uploads',
                    'IntegrationId': 'int-uploads-1',
                },
            }
            rc = cmd([target], parsed_globals)
        self.assertEqual(rc, 0)
        parsed = parse_dotenv(target)
        self.assertEqual(list(parsed.keys()), ['BUCKET_NAME'])
        self.assertEqual(parsed['BUCKET_NAME'], 'user-override-bucket')


class TestNoIntegrationMarkerInOutput(_TempfileMixin, unittest.TestCase):
    """Integration variables and user Variables share the same line
    format."""

    def test_output_has_no_integration_marker_bytes(self):
        target = self._path('.env')
        rc, _ = _run_command(
            args=[target],
            variables=[
                _normalized('USER_VAR', 'value', _PLAINTEXT),
                _normalized('DATABASE_HOST', 'db.local', _PLAINTEXT),
            ],
        )
        self.assertEqual(rc, 0)
        contents = self._read(target)
        # No comment lines, no annotation prefix, no marker tokens.
        # A regression that adds e.g. ``# integration: ...`` above
        # an integration variable would trip immediately on this
        # exact-byte check.
        self.assertEqual(
            contents,
            'USER_VAR=value\nDATABASE_HOST=db.local\n',
        )
        self.assertNotIn('#', contents)
        self.assertNotIn('integration', contents.lower())


class TestRoundTripSecretSentinel(_TempfileMixin, unittest.TestCase):
    """Pin the cross-property invariant between ``download`` and ``upload``.

    A downloaded file that contains a SENSITIVE entry carries an
    empty-string value for that key on disk. ``VarUploadCommand``
    rejects any parsed entry whose value
    is the empty string before any wire call, with an attributable
    error naming the offending key. This test verifies the
    sentinel-shaped contract: the file contains an empty-string
    value that the upload pre-flight will detect.

    This test intentionally does NOT invoke the upload command.
    Instead, it parses the file with the same parser the upload
    command uses and asserts the sentinel shape is present.
    """

    def test_downloaded_secret_emits_empty_string_sentinel(self):
        target = self._path('.env')
        rc, _ = _run_command(
            args=[target],
            variables=[
                _normalized('NODE_ENV', 'production', _PLAINTEXT),
                _normalized('API_KEY', None, _SENSITIVE),
                _normalized('DB_PASSWORD', None, _SENSITIVE),
            ],
        )
        self.assertEqual(rc, 0)
        # Parse the on-disk file with the production parser and
        # confirm each SENSITIVE entry projects to an empty-string
        # value -- the exact sentinel the upload pre-flight
        # check (``v == ''``) will catch in VarUploadCommand.
        parsed = parse_dotenv(target)
        self.assertEqual(parsed['API_KEY'], '')
        self.assertEqual(parsed['DB_PASSWORD'], '')
        # Plaintext entries round-trip with their literal value;
        # that's what makes the sentinel attributable to the
        # secrets specifically rather than to a generic empty file.
        self.assertEqual(parsed['NODE_ENV'], 'production')


class TestSuccessMessage(_TempfileMixin, unittest.TestCase):
    """A confirmation naming the count and output path is written to
    stdout after a successful download so the command is not silent."""

    def test_success_message_names_count_and_path(self):
        target = self._path('.env')
        cmd = VarDownloadCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        with (
            _DownloadHarness(
                [
                    _normalized('A', '1', _PLAINTEXT),
                    _normalized('B', '2', _PLAINTEXT),
                ]
            ),
            patch('sys.stdout') as mock_stdout,
        ):
            rc = cmd([target], parsed_globals)
        self.assertEqual(rc, 0)
        mock_stdout.write.assert_any_call(
            f'\u2713 Downloaded 2 environment variables to {target}\n'
        )


class TestStructuredOutput(_TempfileMixin, unittest.TestCase):
    """``--output`` / ``--query`` print one document naming the file and
    the keys written, never a value, instead of the confirmation line."""

    def test_json_document_names_the_file_and_keys(self):
        variables = [
            _normalized('API_URL', 'https://example.com', _PLAINTEXT),
            _normalized('DB_PASSWORD', 'hunter2', _SENSITIVE),
        ]
        target = self._path('.env')
        cmd = VarDownloadCommand(_make_session())
        with (
            _DownloadHarness(variables),
            patch('sys.stdout', new_callable=io.StringIO) as out,
        ):
            rc = cmd([target], _make_parsed_globals(output='json'))
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(out.getvalue()),
            {
                'AppName': _APP,
                'EnvironmentName': 'preview',
                'File': target,
                'Keys': ['API_URL', 'DB_PASSWORD'],
            },
        )
        self.assertNotIn('hunter2', out.getvalue())
        self.assertNotIn('https://example.com', out.getvalue())
        self.assertTrue(os.path.exists(target))


class TestFileCheckedBeforeTheCalls(_TempfileMixin, unittest.TestCase):
    """A file that cannot be written is refused before the STS call and the
    variable reads. The file is written last, so they would be spent on
    variables it cannot keep, and their errors would hide its own."""

    def _download(self, target):
        """Run ``var download target``; return the exit code, the calls it
        made in order, and its stderr."""
        order = []
        variables = [_normalized('A', '1', _PLAINTEXT)]
        cmd = VarDownloadCommand(_make_session())
        err = io.StringIO()
        with _DownloadHarness(variables) as harness, patch('sys.stderr', err):
            harness.validate_creds.side_effect = step(
                order, 'caller', '123456789012'
            )
            harness.backend.list_variables.side_effect = step(
                order, 'variables', variables
            )
            harness.backend.list_integration_variables.side_effect = step(
                order, 'integration variables', {}
            )
            rc = cmd([target], _make_parsed_globals())
        return rc, order, err.getvalue()

    def test_a_missing_folder_is_refused_before_any_call(self):
        target = os.path.join(self.tmpdir, 'no-such-dir', '.env')
        rc, order, err = self._download(target)
        self.assertEqual(
            order,
            [],
            'var download called STS and read the variables before it found '
            f'that the folder of {target} does not exist',
        )
        # The OS's own words: "No such file or directory", or on Windows
        # "The system cannot find the file specified".
        with self.assertRaises(FileNotFoundError) as missing:
            os.stat(os.path.dirname(target))
        self.assertIn(missing.exception.strerror, err)
        self.assertIn('exists and is writable', err)
        self.assertEqual(rc, GENERAL_ERROR_RC)

    @skip_if_windows('Windows has no POSIX folder write bit.')
    def test_a_folder_it_cannot_write_is_refused_before_any_call(self):
        if os.geteuid() == 0:
            self.skipTest('root writes a read-only folder')
        folder = self._path('read-only')
        os.mkdir(folder, 0o555)
        self.addCleanup(os.chmod, folder, 0o755)
        target = os.path.join(folder, '.env')
        rc, order, err = self._download(target)
        self.assertEqual(
            order,
            [],
            'var download called STS and read the variables before it found '
            f'that it cannot write {target}',
        )
        self.assertIn(f'{folder} is not writable by this user', err)
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertFalse(os.path.exists(target))


class TestErrorEnvelope(_TempfileMixin, unittest.TestCase):
    """Standard ``AmplifyError`` / ``KeyboardInterrupt`` envelope from
    the design's Error Handling section."""

    def test_amplify_error_from_backend_is_rendered_to_stderr(self):
        target = self._path('.env')
        cmd = VarDownloadCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        with (
            patch(
                'awscli.customizations.amplifygen3.var.download.AmplifyApiClient',
            ),
            patch(
                'awscli.customizations.amplifygen3.var.download.VariableBackend',
            ) as backend_cls,
            patch(
                'awscli.customizations.amplifygen3.var.download.'
                'resolve_app_name',
                return_value=_APP,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.download.'
                'validate_aws_credentials',
            ),
            patch('sys.stderr') as mock_stderr,
        ):
            backend = MagicMock()
            backend.list_variables.side_effect = AmplifyError(
                "Environment 'preview' not found for app 'my-app'."
            )
            backend_cls.return_value = backend
            rc = cmd([target], parsed_globals)
        self.assertEqual(rc, GENERAL_ERROR_RC)
        # The error message went to stderr; no file should have
        # been written.
        self.assertFalse(os.path.exists(target))
        mock_stderr.write.assert_any_call(
            "Environment 'preview' not found for app 'my-app'.\n"
        )

    def test_keyboard_interrupt_returns_rc_130_with_cancelled_message(
        self,
    ):
        target = self._path('.env')
        cmd = VarDownloadCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        with (
            patch(
                'awscli.customizations.amplifygen3.var.download.AmplifyApiClient',
            ),
            patch(
                'awscli.customizations.amplifygen3.var.download.VariableBackend',
            ) as backend_cls,
            patch(
                'awscli.customizations.amplifygen3.var.download.'
                'resolve_app_name',
                return_value=_APP,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.download.'
                'validate_aws_credentials',
            ),
            patch('sys.stderr') as mock_stderr,
        ):
            backend = MagicMock()
            backend.list_variables.side_effect = KeyboardInterrupt()
            backend_cls.return_value = backend
            rc = cmd([target], parsed_globals)
        self.assertEqual(rc, 130)
        self.assertFalse(os.path.exists(target))
        mock_stderr.write.assert_any_call('Cancelled.\n')


if __name__ == '__main__':
    unittest.main()
