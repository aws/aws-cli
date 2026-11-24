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
"""Tests for :mod:`awscli.customizations.amplifygen3.var.list`.

Covers:

* lists every key in the target environment,
* output is sorted by ``Key`` for deterministic ordering,
* sensitive rows (``Type == 'SENSITIVE'``) emit ``'******'`` as the
  value (no debug/verbose bypass),
* plaintext rows emit the literal value,
* ``--env`` defaulting to ``'preview'``,
* ``--env production`` forwarded to ``backend.list_variables``.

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

import jmespath

from awscli.argparser import ArgParseException, ArgTableArgParser
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
)
from awscli.customizations.amplifygen3.var.backend import VariableBackend
from awscli.customizations.amplifygen3.var.list import VarListCommand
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

    ``__call__`` calls ``session.emit_first_non_none_response`` for
    each arg-table entry; if the session returns a ``MagicMock``
    there, that mock is then passed to ``validate_parameters`` and
    rejected as a non-string. Returning ``None`` opts the arg out
    of the plugin-override hook.
    """
    session = MagicMock()
    session.emit_first_non_none_response.return_value = None
    session.user_agent_extra = ''
    return session


class _ListHarness:
    """Reusable patch context for ``VarListCommand`` tests.

    Patches the four collaborators the command imports:

    * ``AmplifyApiClient`` -- replaced with a ``MagicMock`` so no
      wire call is attempted.
    * ``VariableBackend`` -- replaced with a stub whose
      ``list_variables`` returns the supplied fixture.
    * ``resolve_app_name`` -- short-circuited to a fixed
      string so the test does not depend on cwd / config files.
    * ``validate_aws_credentials`` -- short-circuited so the test
      does not require live STS. Returns the account ID, which the
      ``--all`` merge path reuses.
    """

    def __init__(self, variables):
        self._variables = list(variables)

    def __enter__(self):
        self._patches = [
            patch(
                'awscli.customizations.amplifygen3.var.list.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.var.list.VariableBackend'
            ),
            patch(
                'awscli.customizations.amplifygen3.var.list.resolve_app_name',
                return_value=_APP,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.list.'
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
        # that exercise ``--all`` override this on the returned
        # harness; leaving it as a fresh MagicMock would yield
        # non-iterable garbage from ``.items()`` when the merge
        # path runs.
        self.backend.list_integration_variables.return_value = {}
        self.backend_cls.return_value = self.backend
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        for p in reversed(self._patches):
            p.stop()


def _run_command(args, variables):
    """Drive ``VarListCommand`` through its ``__call__`` entry.

    Returns ``(rc, harness, stdout_chunks, stderr_chunks)`` so
    callers can inspect both the I/O and the patched backend's
    call history.
    """
    cmd = VarListCommand(_make_session())
    parsed_globals = _make_parsed_globals()
    with (
        _ListHarness(variables) as harness,
        patch('sys.stdout') as mock_stdout,
        patch('sys.stderr') as mock_stderr,
    ):
        rc = cmd(args, parsed_globals)
    stdout_chunks = [call.args[0] for call in mock_stdout.write.call_args_list]
    stderr_chunks = [call.args[0] for call in mock_stderr.write.call_args_list]
    return rc, harness, stdout_chunks, stderr_chunks


class TestEveryKeyEmitted(unittest.TestCase):
    """Lists every Key in the env, including
    integration-contributed Keys."""

    def test_lists_every_key_in_the_environment(self):
        rc, _, stdout, stderr = _run_command(
            args=[],
            variables=[
                _normalized('NODE_ENV', 'production', _PLAINTEXT),
                _normalized('DATABASE_HOST', 'db.local', _PLAINTEXT),
                _normalized('API_KEY', None, _SENSITIVE),
            ],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(''.join(stderr), '')
        # Every key landed in stdout. Three input variables -> three
        # output lines (each line emits via a separate ``write``).
        joined = ''.join(stdout)
        self.assertIn('NODE_ENV=', joined)
        self.assertIn('DATABASE_HOST=', joined)
        self.assertIn('API_KEY=', joined)


class TestOutputSortedByKey(unittest.TestCase):
    """Output is sorted by ``Key`` regardless of input order."""

    def test_unsorted_input_is_emitted_in_sorted_order(self):
        rc, _, stdout, _ = _run_command(
            args=[],
            variables=[
                _normalized('ZEBRA', '3', _PLAINTEXT),
                _normalized('alpha', '1', _PLAINTEXT),
                _normalized('Beta', '2', _PLAINTEXT),
            ],
        )
        self.assertEqual(rc, 0)
        # Lexicographic sort on ``Key`` -- uppercase ASCII sorts
        # before lowercase, matching ``sorted()`` defaults. The
        # exact output is deterministic.
        self.assertEqual(
            ''.join(stdout),
            'Beta=2\nZEBRA=3\nalpha=1\n',
        )


class TestSensitiveValuesMasked(unittest.TestCase):
    """Sensitive rows emit ``'******'``."""

    def test_sensitive_row_emits_mask_token(self):
        rc, _, stdout, _ = _run_command(
            args=[],
            variables=[
                _normalized('NODE_ENV', 'production', _PLAINTEXT),
                _normalized('API_KEY', None, _SENSITIVE),
            ],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            ''.join(stdout),
            'API_KEY=******\nNODE_ENV=production\n',
        )

    def test_secret_value_does_not_leak_through_display_path(self):
        # Defense-in-depth: even if a future wire change leaked a
        # SENSITIVE entry's Value, the display path must mask it.
        # The masking helper is single-arg by design so there is
        # no toggle to bypass it.
        secret = 'SUPER-SECRET-TOKEN'
        rc, _, stdout, _ = _run_command(
            args=[],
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
        self.assertEqual(joined, 'API_KEY=******\n')


class TestPlaintextValuesEmittedLiterally(unittest.TestCase):
    """Plaintext rows emit the literal value."""

    def test_plaintext_row_emits_literal_value(self):
        rc, _, stdout, _ = _run_command(
            args=[],
            variables=[
                _normalized('NODE_ENV', 'production', _PLAINTEXT),
                _normalized('PORT', '8080', _PLAINTEXT),
            ],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            ''.join(stdout),
            'NODE_ENV=production\nPORT=8080\n',
        )


class TestEnvFlagDefaulting(unittest.TestCase):
    """The shared ``--env`` / ``-e`` arg defaults to ``preview``."""

    def test_omitted_env_targets_preview(self):
        rc, harness, _, _ = _run_command(
            args=[],
            variables=[_normalized('A', '1', _PLAINTEXT)],
        )
        self.assertEqual(rc, 0)
        # The backend was asked for the ``preview`` env.
        harness.backend.list_variables.assert_called_once_with(
            'preview',
        )

    def test_long_form_env_forwarded_to_backend(self):
        rc, harness, _, _ = _run_command(
            args=['--env', 'production'],
            variables=[_normalized('A', '1', _PLAINTEXT)],
        )
        self.assertEqual(rc, 0)
        harness.backend.list_variables.assert_called_once_with(
            'production',
        )

    def test_short_form_env_forwarded_to_backend(self):
        rc, harness, _, _ = _run_command(
            args=['-e', 'staging'],
            variables=[_normalized('A', '1', _PLAINTEXT)],
        )
        self.assertEqual(rc, 0)
        harness.backend.list_variables.assert_called_once_with(
            'staging',
        )


class TestEmptyEnvironment(unittest.TestCase):
    """An env with no variables says so on stderr and RC 0; stdout stays
    empty so a redirect to a .env file writes an empty file."""

    def test_empty_environment_says_so_on_stderr(self):
        rc, _, stdout, stderr = _run_command(
            args=[],
            variables=[],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(''.join(stdout), '')
        self.assertEqual(
            ''.join(stderr),
            "No variables set for environment 'preview'.\n"
            "Set one with 'aws amplifygen3 var set NAME VALUE'.\n",
        )


class TestErrorEnvelope(unittest.TestCase):
    """Standard ``AmplifyError`` / ``KeyboardInterrupt`` envelope from
    the design's Error Handling section."""

    def test_amplify_error_from_backend_is_rendered_to_stderr(self):
        cmd = VarListCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        with (
            patch(
                'awscli.customizations.amplifygen3.var.list.AmplifyApiClient',
            ),
            patch(
                'awscli.customizations.amplifygen3.var.list.VariableBackend',
            ) as backend_cls,
            patch(
                'awscli.customizations.amplifygen3.var.list.resolve_app_name',
                return_value=_APP,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.list.'
                'validate_aws_credentials',
            ),
            patch('sys.stderr') as mock_stderr,
            patch(
                'sys.stdout',
            ) as mock_stdout,
        ):
            backend = MagicMock()
            backend.list_variables.side_effect = AmplifyError(
                "Environment 'preview' not found for app 'my-app'."
            )
            backend_cls.return_value = backend
            rc = cmd([], parsed_globals)
        self.assertEqual(rc, GENERAL_ERROR_RC)
        # Stdout silent on error path; stderr carries the message.
        self.assertEqual(mock_stdout.write.call_count, 0)
        mock_stderr.write.assert_any_call(
            "Environment 'preview' not found for app 'my-app'.\n"
        )

    def test_keyboard_interrupt_returns_rc_130_with_cancelled_message(
        self,
    ):
        cmd = VarListCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        with (
            patch(
                'awscli.customizations.amplifygen3.var.list.AmplifyApiClient',
            ),
            patch(
                'awscli.customizations.amplifygen3.var.list.VariableBackend',
            ) as backend_cls,
            patch(
                'awscli.customizations.amplifygen3.var.list.resolve_app_name',
                return_value=_APP,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.list.'
                'validate_aws_credentials',
            ),
            patch('sys.stderr') as mock_stderr,
        ):
            backend = MagicMock()
            backend.list_variables.side_effect = KeyboardInterrupt()
            backend_cls.return_value = backend
            rc = cmd([], parsed_globals)
        self.assertEqual(rc, 130)
        mock_stderr.write.assert_any_call('Cancelled.\n')


def _run_command_all(args, variables, integration_variables=None):
    """Drive ``VarListCommand`` for the ``--all`` path.

    Adds a patch on top of the default harness so the merge branch
    can resolve the region without live AWS (the account ID comes
    from the harness's ``validate_aws_credentials`` stub):

    * ``resolve_region`` -- short-circuited to ``us-east-1`` so the
      backend builds a valid EnvironmentArn without consulting the
      real (region-pinned) resolver.
    """
    cmd = VarListCommand(_make_session())
    parsed_globals = _make_parsed_globals()
    with (
        _ListHarness(variables) as harness,
        patch(
            'awscli.customizations.amplifygen3.var.list.resolve_region',
            return_value='us-east-1',
        ),
        patch('sys.stdout') as mock_stdout,
        patch(
            'sys.stderr',
        ) as mock_stderr,
    ):
        harness.backend.list_integration_variables.return_value = dict(
            integration_variables or {}
        )
        rc = cmd(args, parsed_globals)
    stdout_chunks = [call.args[0] for call in mock_stdout.write.call_args_list]
    stderr_chunks = [call.args[0] for call in mock_stderr.write.call_args_list]
    return rc, harness, stdout_chunks, stderr_chunks


class TestAllFlagHidesIntegrationVariablesByDefault(unittest.TestCase):
    """Without ``--all``, integration-contributed Keys are filtered
    out of the listing client-side.

    The wire's ``ListEnvironmentVariables`` returns
    integration-contributed Keys alongside user-authored Keys on
    some envs, so the filter is enforced by consulting
    :meth:`VariableBackend.list_integration_variables` and dropping
    every Key that appears in the integration-variable map. The
    merged-view path (``--all``) re-includes them.
    """

    def test_default_path_filters_integration_keys_from_listing(self):
        # The wire surfaces both user-set and integration Keys via
        # ``list_variables``. Without ``--all`` the integration Keys
        # MUST be dropped from the output.
        rc, harness, stdout, _ = _run_command_all(
            args=[],
            variables=[
                _normalized('NODE_ENV', 'production', _PLAINTEXT),
                _normalized(
                    'BUCKET_NAME',
                    'amplify-buckett-1234567890',
                    _PLAINTEXT,
                ),
                _normalized(
                    'BUCKET_REGION',
                    'us-east-1',
                    _PLAINTEXT,
                ),
            ],
            integration_variables={
                'BUCKET_NAME': {
                    'Key': 'BUCKET_NAME',
                    'Value': 'amplify-buckett-1234567890',
                    'IntegrationName': 'uploads',
                    'IntegrationId': 'int-uploads-1',
                },
                'BUCKET_REGION': {
                    'Key': 'BUCKET_REGION',
                    'Value': 'us-east-1',
                    'IntegrationName': 'uploads',
                    'IntegrationId': 'int-uploads-1',
                },
            },
        )
        self.assertEqual(rc, 0)
        # Only the user-set Key remains.
        self.assertEqual(''.join(stdout), 'NODE_ENV=production\n')
        # The filter wire call ran exactly once on the default
        # path -- the filter set is required to know which Keys
        # to drop.
        harness.backend.list_integration_variables.assert_called_once_with(
            'preview',
        )

    def test_default_path_notes_hidden_integration_variables_on_stderr(
        self,
    ):
        # The default view says the environment has integration variables
        # it left out. The note goes to stderr so stdout stays KEY=VALUE
        # lines.
        _, _, stdout, stderr = _run_command_all(
            args=[],
            variables=[_normalized('NODE_ENV', 'production', _PLAINTEXT)],
            integration_variables={
                'BUCKET_NAME': {
                    'Key': 'BUCKET_NAME',
                    'Value': 'b',
                    'IntegrationName': 'uploads',
                    'IntegrationId': '',
                },
                'BUCKET_REGION': {
                    'Key': 'BUCKET_REGION',
                    'Value': 'us-east-1',
                    'IntegrationName': 'uploads',
                    'IntegrationId': '',
                },
            },
        )
        self.assertEqual(''.join(stdout), 'NODE_ENV=production\n')
        self.assertEqual(
            ''.join(stderr),
            '2 variables provided by connected integrations not shown. '
            'Pass --all to list them.\n',
        )

    def test_default_path_count_includes_a_key_the_user_also_set(self):
        # A user-set key that an integration also provides is hidden by
        # default and listed (with the user's value) under --all, so it
        # counts toward the note.
        integration_variables = {
            'BUCKET_NAME': {
                'Key': 'BUCKET_NAME',
                'Value': 'b',
                'IntegrationName': 'uploads',
                'IntegrationId': '',
            },
            'BUCKET_REGION': {
                'Key': 'BUCKET_REGION',
                'Value': 'us-east-1',
                'IntegrationName': 'uploads',
                'IntegrationId': '',
            },
        }
        variables = [
            _normalized('BUCKET_NAME', 'my-own-bucket', _PLAINTEXT),
            _normalized('NODE_ENV', 'production', _PLAINTEXT),
        ]
        _, _, stdout, stderr = _run_command_all(
            args=[],
            variables=list(variables),
            integration_variables=integration_variables,
        )
        self.assertEqual(''.join(stdout), 'NODE_ENV=production\n')
        self.assertIn(
            '2 variables provided by connected integrations',
            ''.join(stderr),
        )
        _, _, all_stdout, _ = _run_command_all(
            args=['--all'],
            variables=list(variables),
            integration_variables=integration_variables,
        )
        self.assertEqual(
            ''.join(all_stdout),
            'BUCKET_NAME=my-own-bucket\n'
            'BUCKET_REGION=us-east-1  # integration: uploads\n'
            'NODE_ENV=production\n',
        )

    def test_default_path_note_is_singular_for_one_variable(self):
        _, _, _, stderr = _run_command_all(
            args=[],
            variables=[],
            integration_variables={
                'BEDROCK_REGION': {
                    'Key': 'BEDROCK_REGION',
                    'Value': 'us-east-1',
                    'IntegrationName': 'ai',
                    'IntegrationId': '',
                },
            },
        )
        self.assertIn('1 variable provided by', ''.join(stderr))

    def test_default_path_with_no_integrations_lists_every_user_key(
        self,
    ):
        # When nothing is connected, the filter is empty and every
        # Key flows through. Pinning so the filter does not
        # accidentally drop user-set Keys.
        rc, harness, stdout, stderr = _run_command_all(
            args=[],
            variables=[
                _normalized('NODE_ENV', 'production', _PLAINTEXT),
                _normalized('PORT', '8080', _PLAINTEXT),
            ],
            integration_variables={},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            ''.join(stdout),
            'NODE_ENV=production\nPORT=8080\n',
        )
        # Nothing hidden, so no note.
        self.assertEqual(''.join(stderr), '')
        harness.backend.list_integration_variables.assert_called_once_with(
            'preview',
        )


class TestAllFlagMergesIntegrationVariables(unittest.TestCase):
    """``--all`` merges integration-contributed Keys into the
    listing with the resolved Value the service stamped onto
    the contributing ``IntegrationConfiguration``.
    """

    def test_all_merges_integration_keys_with_resolved_values(self):
        rc, harness, stdout, _ = _run_command_all(
            args=['--all'],
            variables=[
                _normalized('NODE_ENV', 'production', _PLAINTEXT),
                _normalized('API_KEY', None, _SENSITIVE),
            ],
            integration_variables={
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
            },
        )
        self.assertEqual(rc, 0)
        # User-set + integration-contributed Keys, sorted by Key.
        # User SENSITIVE Keys still mask through ``mask_value``.
        # Integration rows name their integration.
        self.assertEqual(
            ''.join(stdout),
            'API_KEY=******\n'
            'BUCKET_NAME=amplify-buckett-1234567890  # integration: uploads\n'
            'DATABASE_HOST=db.local  # integration: database\n'
            'NODE_ENV=production\n',
        )
        # The merge wire call ran exactly once on ``--all``.
        harness.backend.list_integration_variables.assert_called_once_with(
            'preview',
        )

    def test_user_set_key_takes_precedence_on_conflict(self):
        # When a user-set Key collides with an integration Key,
        # the user value wins -- mirrors the merge rule used by
        # ``amplifygen3 var download``. Mismatched IDs / values from the
        # integration must NOT leak into the listing.
        rc, _, stdout, _ = _run_command_all(
            args=['--all'],
            variables=[
                _normalized(
                    'BUCKET_NAME',
                    'user-override-bucket',
                    _PLAINTEXT,
                ),
            ],
            integration_variables={
                'BUCKET_NAME': {
                    'Key': 'BUCKET_NAME',
                    'Value': 'integration-bucket',
                    'IntegrationName': 'uploads',
                    'IntegrationId': 'int-uploads-1',
                },
            },
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            ''.join(stdout),
            'BUCKET_NAME=user-override-bucket\n',
        )

    def test_integration_key_with_no_resolved_value_renders_empty(
        self,
    ):
        # A stored integration record may have no ``Value`` field.
        # The merge must not raise
        # and the line format must stay uniform -- ``KEY=`` rather
        # than a Python repr or a dropped row.
        rc, _, stdout, _ = _run_command_all(
            args=['--all'],
            variables=[],
            integration_variables={
                'LEGACY_KEY': {
                    'Key': 'LEGACY_KEY',
                    'Value': None,
                    'IntegrationName': 'legacy',
                    'IntegrationId': '',
                },
            },
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            ''.join(stdout),
            'LEGACY_KEY=  # integration: legacy\n',
        )

    def test_user_override_row_is_not_attributed_to_the_integration(self):
        # The user's value wins the merge, so the row is theirs.
        _, _, stdout, _ = _run_command_all(
            args=['--all'],
            variables=[
                _normalized('BUCKET_NAME', 'mine', _PLAINTEXT),
            ],
            integration_variables={
                'BUCKET_NAME': {
                    'Key': 'BUCKET_NAME',
                    'Value': 'integration-bucket',
                    'IntegrationName': 'uploads',
                    'IntegrationId': 'int-uploads-1',
                },
            },
        )
        self.assertEqual(''.join(stdout), 'BUCKET_NAME=mine\n')

    def test_sensitive_integration_row_is_masked(self):
        # A custom integration may contribute a SENSITIVE variable; when
        # the configuration carries its Type the row masks like a user secret.
        _, _, stdout, _ = _run_command_all(
            args=['--all'],
            variables=[],
            integration_variables={
                'API_TOKEN': {
                    'Key': 'API_TOKEN',
                    'Value': 'should-not-print',
                    'Type': _SENSITIVE,
                    'IntegrationName': 'payments',
                    'IntegrationId': '',
                },
            },
        )
        self.assertEqual(
            ''.join(stdout),
            'API_TOKEN=******  # integration: payments\n',
        )

    def test_all_writes_no_hidden_variables_note(self):
        _, _, _, stderr = _run_command_all(
            args=['--all'],
            variables=[],
            integration_variables={
                'BUCKET_NAME': {
                    'Key': 'BUCKET_NAME',
                    'Value': 'b',
                    'IntegrationName': 'uploads',
                    'IntegrationId': '',
                },
            },
        )
        self.assertEqual(''.join(stderr), '')

    def test_all_with_no_integrations_emits_user_keys_only(self):
        # ``--all`` is harmless when nothing is connected -- the
        # listing matches the default-path output. Pinning this
        # so the merge code does not accidentally drop or
        # reorder user-set Keys.
        rc, _, stdout, _ = _run_command_all(
            args=['--all'],
            variables=[
                _normalized('NODE_ENV', 'production', _PLAINTEXT),
                _normalized('API_KEY', None, _SENSITIVE),
            ],
            integration_variables={},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            ''.join(stdout),
            'API_KEY=******\nNODE_ENV=production\n',
        )


class TestAllFlagShortForm(unittest.TestCase):
    """The ``--all`` flag is a ``store_true`` with no short-form
    binding (matches the surface declared in ``ARG_TABLE``).
    A ``-a`` invocation is rejected by the argparse dispatcher
    rather than silently activating the merge.
    """

    def test_short_dash_a_requires_a_value(self):
        cmd = VarListCommand(_make_session())
        parsed_globals = _make_parsed_globals()
        mock_backend = MagicMock(spec=VariableBackend)
        with (
            patch(
                'awscli.customizations.amplifygen3.var.list.AmplifyApiClient',
            ),
            patch(
                'awscli.customizations.amplifygen3.var.list.VariableBackend',
                return_value=mock_backend,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.list.resolve_app_name',
                return_value=_APP,
            ),
            patch(
                'awscli.customizations.amplifygen3.var.list.'
                'validate_aws_credentials',
            ),
        ):
            with self.assertRaises(ArgParseException) as ctx:
                cmd(['-a'], parsed_globals)
        # The dispatcher names the rejected token verbatim so the
        # user can attribute the failure.
        self.assertIn('-a', str(ctx.exception))
        # No backend method was invoked.
        self.assertEqual(mock_backend.method_calls, [])

    def test_short_dash_a_binds_to_app_not_all(self):
        cmd = VarListCommand(_make_session())
        parser = ArgTableArgParser(cmd.arg_table)
        parsed, _remaining = parser.parse_known_args(['-a', 'other-app'])
        self.assertEqual(parsed.app, 'other-app')
        self.assertFalse(parsed.all)


def _run_structured(
    variables,
    args=None,
    output='json',
    query=None,
    integration_variables=None,
):
    """Drive ``VarListCommand`` with ``--output`` / ``--query`` set.

    ``sys.stdout`` is patched with a real ``StringIO`` (not a
    ``MagicMock``) because the structured path writes through
    ``awscli.formatter``, which needs a genuine text stream. Returns
    ``(rc, stdout_str)``.
    """
    session = _make_session()
    # With no --output flag, resolve_output_format consults the session's
    # ``output`` config variable; a bare Mock there is not a valid format.
    # None makes it fall through to the JSON default, as a real session
    # with nothing configured does.
    session.get_config_variable.return_value = None
    cmd = VarListCommand(session)
    parsed_globals = _make_parsed_globals(output=output)
    parsed_globals.query = query
    stdout, stderr = io.StringIO(), io.StringIO()
    with (
        _ListHarness(variables) as harness,
        patch('sys.stdout', stdout),
        patch('sys.stderr', stderr),
    ):
        if integration_variables is not None:
            harness.backend.list_integration_variables.return_value = dict(
                integration_variables
            )
        rc = cmd(args or [], parsed_globals)
    return rc, stdout.getvalue()


class TestStructuredOutput(unittest.TestCase):
    """``--output`` emits the listing as machine-readable data instead of
    the ``KEY=VALUE`` lines, with masking preserved.
    """

    def test_json_emits_key_value_type_entries(self):
        rc, stdout = _run_structured(
            [
                _normalized('NODE_ENV', 'production', _PLAINTEXT),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout),
            {
                'Variables': [
                    {
                        'Key': 'NODE_ENV',
                        'Value': 'production',
                        'Type': _PLAINTEXT,
                        'Scope': 'ALL',
                    },
                ]
            },
        )

    def test_json_is_sorted_by_key(self):
        _, stdout = _run_structured(
            [
                _normalized('ZED', '1', _PLAINTEXT),
                _normalized('ALPHA', '2', _PLAINTEXT),
            ]
        )
        keys = [e['Key'] for e in json.loads(stdout)['Variables']]
        self.assertEqual(keys, ['ALPHA', 'ZED'])

    def test_json_masks_sensitive_values(self):
        _, stdout = _run_structured(
            [
                _normalized('API_KEY', 'unused', _SENSITIVE),
            ]
        )
        entry = json.loads(stdout)['Variables'][0]
        self.assertEqual(entry['Value'], MASK_TOKEN)
        # Type travels alongside so a caller can tell a masked secret
        # from a literal value that happens to be asterisks.
        self.assertEqual(entry['Type'], _SENSITIVE)

    def test_secret_value_does_not_leak_into_structured_output(self):
        # The load-bearing property: even if the wire starts populating
        # Value for a SENSITIVE entry, it must not reach --output.
        secret = 'super-secret-do-not-emit'
        leaky = {
            'Key': 'API_KEY',
            'Value': secret,
            'Type': _SENSITIVE,
            'Comment': None,
        }
        _, stdout = _run_structured([leaky])
        self.assertNotIn(secret, stdout)
        self.assertEqual(
            json.loads(stdout)['Variables'][0]['Value'],
            MASK_TOKEN,
        )

    def test_json_omits_the_text_key_equals_value_lines(self):
        _, stdout = _run_structured(
            [
                _normalized('NODE_ENV', 'production', _PLAINTEXT),
            ]
        )
        self.assertNotIn('NODE_ENV=production', stdout)

    def test_json_attributes_integration_rows_with_all(self):
        # Structured --all output names each integration row's source;
        # user rows carry no such field.
        _, stdout = _run_structured(
            [_normalized('NODE_ENV', 'production', _PLAINTEXT)],
            args=['--all'],
            integration_variables={
                'BUCKET_NAME': {
                    'Key': 'BUCKET_NAME',
                    'Value': 'b',
                    'IntegrationName': 'uploads',
                    'IntegrationId': '',
                },
            },
        )
        self.assertEqual(
            json.loads(stdout)['Variables'],
            [
                {
                    'Key': 'BUCKET_NAME',
                    'Value': 'b',
                    'Type': _PLAINTEXT,
                    'Scope': 'ALL',
                    'SourceIntegrationName': 'uploads',
                },
                {
                    'Key': 'NODE_ENV',
                    'Value': 'production',
                    'Type': _PLAINTEXT,
                    'Scope': 'ALL',
                },
            ],
        )

    def test_empty_environment_emits_an_empty_list(self):
        # Stable shape for scripted callers rather than no output at all.
        rc, stdout = _run_structured([])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout), {'Variables': []})

    def test_query_alone_selects_structured_output(self):
        # --query only has meaning against the structured payload, so it
        # routes there even without --output.
        rc, stdout = _run_structured(
            [_normalized('NODE_ENV', 'production', _PLAINTEXT)],
            output=None,
            query=jmespath.compile('Variables[0].Key'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout), 'NODE_ENV')


class TestCommentShown(unittest.TestCase):
    """A comment set with ``var set --comment`` follows the value after ``#``."""

    def _text(self, variables):
        rc, _, stdout, _ = _run_command([], variables)
        self.assertEqual(rc, 0)
        return ''.join(stdout)

    def test_the_comment_follows_the_value(self):
        text = self._text([dict(_normalized('CMT_VAR', 'VAR_VALUE', 'PLAINTEXT'), Comment='the comment')])
        self.assertEqual(text, 'CMT_VAR=VAR_VALUE  # the comment\n')

    def test_a_variable_with_no_comment_is_as_before(self):
        text = self._text([_normalized('A', 'a', 'PLAINTEXT'), dict(_normalized('B', 'b', 'PLAINTEXT'), Comment='')])
        self.assertEqual(text, 'A=a\nB=b\n')

    def test_the_scope_comes_first_then_the_comment(self):
        variable = dict(_normalized('B', 'b', 'PLAINTEXT'), Scope='BACKEND', Comment='for auth')
        self.assertEqual(self._text([variable]), 'B=b  (BACKEND)  # for auth\n')

    def test_a_secret_stays_masked_and_keeps_its_comment(self):
        variable = dict(_normalized('S', 'x', _SENSITIVE), Comment='rotate in March')
        self.assertEqual(self._text([variable]), 'S=******  # rotate in March\n')

    def test_a_comment_cannot_start_another_line(self):
        # `var list > .env` is read as one KEY=VALUE per line: a line break in
        # a comment must not let it add a variable.
        hostile = 'harmless\nINJECTED=1\r\nOTHER=2\u2028THIRD=3\u0085FOURTH=4\x00\x1b[31m'
        text = self._text([dict(_normalized('K', 'v', 'PLAINTEXT'), Comment=hostile)])
        self.assertEqual(len(text.splitlines()), 1)
        self.assertTrue(text.startswith('K=v  # harmless INJECTED=1 OTHER=2 THIRD=3 FOURTH=4'))
        self.assertNotIn('\x1b', text)

    def test_a_comment_of_only_breaks_and_spaces_is_none(self):
        variable = dict(_normalized('K', 'v', 'PLAINTEXT'), Comment=' \n\t \r\n ')
        self.assertEqual(self._text([variable]), 'K=v\n')

    def test_one_line_per_variable_whatever_the_comments(self):
        variables = [
            dict(_normalized('A', 'a', 'PLAINTEXT'), Comment='x\ny'),
            dict(_normalized('B', 'b', 'PLAINTEXT'), Comment='z'),
            _normalized('C', 'c', 'PLAINTEXT'),
        ]
        self.assertEqual(self._text(variables).splitlines(), ['A=a  # x y', 'B=b  # z', 'C=c'])

    def test_an_integration_row_keeps_its_own_note(self):
        rc, _, stdout, _ = _run_command_all(
            ['--all'], [dict(_normalized('A', 'a', 'PLAINTEXT'), Comment='mine')],
            integration_variables={'BUCKET': {'Value': 'b', 'Type': 'PLAINTEXT', 'IntegrationName': 'files'}},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(''.join(stdout).splitlines(), ['A=a  # mine', 'BUCKET=b  # integration: files'])

    def test_json_carries_the_comment_as_stored_and_omits_a_missing_one(self):
        variables = [
            dict(_normalized('A', 'a', 'PLAINTEXT'), Comment='line one\nline two'),
            _normalized('B', 'b', 'PLAINTEXT'),
        ]
        rc, out = _run_structured(variables)
        self.assertEqual(rc, 0)
        entries = {e['Key']: e for e in json.loads(out)['Variables']}
        self.assertEqual(entries['A']['Comment'], 'line one\nline two')
        self.assertNotIn('Comment', entries['B'])


if __name__ == '__main__':
    unittest.main()


class TestScopeShown(unittest.TestCase):
    """A non-default scope follows the value in text output."""

    def test_backend_scope_follows_the_value(self):
        variables = [
            dict(_normalized('A', 'a', 'PLAINTEXT'), Scope='ALL'),
            dict(_normalized('B', 'b', 'PLAINTEXT'), Scope='BACKEND'),
            _normalized('C', 'c', 'PLAINTEXT'),
        ]
        rc, _, stdout, _ = _run_command([], variables)
        self.assertEqual(rc, 0)
        self.assertEqual(''.join(stdout), 'A=a\nB=b  (BACKEND)\nC=c\n')
