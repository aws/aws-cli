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
"""Unit tests for ``NetworkDeleteCommand`` (``aws amplifygen3 network delete``).

Coverage:

* Success path -- ``delete_network_connector`` is called with the
  connector name, the connector's ``DELETING`` status is reported, and the
  command exits RC 0.
* Idempotent no-op -- ``AmplifyResourceNotFoundError`` from the client is
  swallowed, a "nothing to delete" message is printed, and the command
  exits RC 0.
* Attached conflict -- the service's ``ResourceConflictException`` (surfaced by
  the API client as an ``AmplifyError``) reaches stderr with the
  "run amplifygen3 network disconnect first" guidance, nothing on stdout, RC 1.
* Attachment enumeration -- an ``AmplifyResourceConflictError`` triggers the
  ``GetEnvironmentsForNetworkConnector`` reverse lookup and the blocking
  environments (name + app + the stage(s) involved, named in the
  ``--stage`` vocabulary) are listed on stderr; when the
  lookup itself fails or reports nothing the generic service conflict reason is
  preserved unchanged. RC 1 either way.
* ``amplify.jsonc`` is left untouched.
* Arg-table structure -- ``-n``/``--name`` only.
"""

import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    SERVICE_CONFLICT_RC,
)
from awscli.customizations.amplifygen3.network.delete import (
    NetworkDeleteCommand,
)
from awscli.customizations.amplifygen3.network.utils import Stage

_MODULE = 'awscli.customizations.amplifygen3.network.delete'

# The stage tokens the enumerated conflict speaks: the message tells the
# user which stages block the delete, in the same vocabulary
# ``network disconnect --stage`` accepts.
_BUILD = Stage.BUILD.value
_RUNTIME = Stage.RUNTIME.value

# The exact conflict message the API client raises for the service's
# ResourceConflictException on DeleteNetworkConnector (api.py
# delete_network_connector). Pinned here so the command-layer tests assert
# on the guidance the user actually sees.
_CONFLICT_MESSAGE = (
    "Network connector 'my-connector' is still attached to one or more "
    "environments. Run 'aws amplifygen3 network disconnect' first."
)

# Sentinel to distinguish "use the default" from "pass this value".
_DEFAULT = object()


def _make_command():
    return NetworkDeleteCommand(MagicMock())


def _make_parsed_args(name='my-connector', yes=True):
    args = MagicMock()
    args.name = name
    # Defaults to True (--yes) so every pre-existing test below drives
    # the confirmed delete path without having to know about the
    # confirmation gate; see TestConfirmation for the gate itself.
    args.yes = yes
    return args


def _make_parsed_globals(region='us-west-2', endpoint_url=None, output=None):
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    pg.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    pg.query = None
    pg.color = 'off'
    return pg


def _run(
    cmd,
    parsed_args=None,
    parsed_globals=None,
    *,
    delete_result=_DEFAULT,
    delete_side_effect=None,
    attachments=_DEFAULT,
    attachments_side_effect=None,
    environ=None,
):
    """Drive ``cmd._run_main`` with patched collaborators.

    Returns ``(rc, stdout_str, stderr_str, mock_api_cls)``.

    Patches applied (in the delete module namespace):
    * ``AmplifyApiClient`` -- the service client (``delete_network_connector``).
    * ``validate_aws_credentials`` -- no-op credential check.

    The real name validator, prompting helper and renderers run unpatched
    so the tests exercise the actual delete-path integration. ``environ``
    defaults to ``{'CI': ''}`` (interactive) for determinism regardless of
    the ambient environment.
    """
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with contextlib.ExitStack() as stack:
        mock_api_cls = stack.enter_context(
            patch(f'{_MODULE}.AmplifyApiClient')
        )
        stack.enter_context(patch(f'{_MODULE}.validate_aws_credentials'))

        api = mock_api_cls.return_value
        if delete_side_effect is not None:
            api.delete_network_connector.side_effect = delete_side_effect
        elif delete_result is _DEFAULT:
            api.delete_network_connector.return_value = {'Status': 'DELETING'}
        else:
            api.delete_network_connector.return_value = delete_result

        # Reverse lookup used only on the conflict path.
        lookup = api.get_environments_for_network_connector
        if attachments_side_effect is not None:
            lookup.side_effect = attachments_side_effect
        else:
            lookup.return_value = (
                [] if attachments is _DEFAULT else attachments
            )

        stack.enter_context(
            patch.dict(
                os.environ,
                environ if environ is not None else {'CI': ''},
                clear=False,
            )
        )

        stdout, stderr = io.StringIO(), io.StringIO()
        stack.enter_context(patch('sys.stdout', stdout))
        stack.enter_context(patch('sys.stderr', stderr))

        rc = cmd._run_main(parsed_args, parsed_globals)

    return rc, stdout.getvalue(), stderr.getvalue(), mock_api_cls


# ---------------------------------------------------------------------------
# Success path
# ---------------------------------------------------------------------------


class TestDeleteSuccess(unittest.TestCase):
    """DeleteNetworkConnector accepted -> DELETING, RC 0."""

    def test_delete_called_once_with_connector_name(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls = _run(cmd)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        mock_api_cls.return_value.delete_network_connector.assert_called_once_with(
            'my-connector'
        )

    def test_success_summary_reports_deleting(self):
        cmd = _make_command()
        rc, stdout, _, _ = _run(cmd)
        self.assertEqual(rc, 0)
        self.assertIn('my-connector', stdout)
        self.assertIn('deleting', stdout)

    def test_status_defaults_to_deleting_when_response_omits_it(self):
        # The delete response carries only a status; if it is absent the
        # command still reports the connector as deleting.
        cmd = _make_command()
        rc, stdout, _, _ = _run(cmd, delete_result={})
        self.assertEqual(rc, 0)
        self.assertIn('deleting', stdout)

    def test_json_output_includes_name_and_status(self):
        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd, parsed_globals=_make_parsed_globals(output='json')
        )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload['NetworkConnectorName'], 'my-connector')
        self.assertEqual(payload['Status'], 'DELETING')


# ---------------------------------------------------------------------------
# Idempotent no-op on an unknown connector
# ---------------------------------------------------------------------------


class TestIdempotentNotFound(unittest.TestCase):
    """Deleting an absent connector succeeds (RC 0)."""

    def test_not_found_is_success_with_noop_message(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            delete_side_effect=AmplifyResourceNotFoundError(
                "Network connector 'my-connector' not found."
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertIn('my-connector', stdout)
        self.assertIn('nothing to delete', stdout)
        mock_api_cls.return_value.delete_network_connector.assert_called_once_with(
            'my-connector'
        )

    def test_not_found_message_is_marked_with_cross_mark(self):
        cmd = _make_command()
        rc, stdout, _stderr, _mock_api_cls = _run(
            cmd,
            delete_side_effect=AmplifyResourceNotFoundError(
                "Network connector 'my-connector' not found."
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            stdout,
            "\u2717 Network connector 'my-connector' does not exist; "
            "nothing to delete.\n",
        )

    def test_not_found_json_output_reports_not_found_status(self):
        # Scripted callers need to tell the no-op apart from a real
        # DELETING acceptance.
        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd,
            parsed_globals=_make_parsed_globals(output='json'),
            delete_side_effect=AmplifyResourceNotFoundError('not found'),
        )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload['NetworkConnectorName'], 'my-connector')
        self.assertEqual(payload['Status'], 'not_found')

    def test_not_found_error_is_swallowed_not_surfaced(self):
        # The AmplifyResourceNotFoundError must not reach the base command
        # envelope (which would print it and return RC 1).
        cmd = _make_command()
        rc, _, stderr, _ = _run(
            cmd,
            delete_side_effect=AmplifyResourceNotFoundError(
                "Network connector 'my-connector' not found."
            ),
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('not found', stderr)


# ---------------------------------------------------------------------------
# Attached conflict
# ---------------------------------------------------------------------------


class TestAttachedConflict(unittest.TestCase):
    """Still attached -> conflict + disconnect guidance, RC 1."""

    def test_conflict_returns_rc1_with_disconnect_guidance(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd, delete_side_effect=AmplifyError(_CONFLICT_MESSAGE)
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('still attached', stderr)
        self.assertIn('network disconnect', stderr)
        self.assertEqual(stdout, '')
        mock_api_cls.return_value.delete_network_connector.assert_called_once_with(
            'my-connector'
        )

    def test_conflict_does_not_report_deleting(self):
        # A refused delete must not claim the connector is deleting.
        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd, delete_side_effect=AmplifyError(_CONFLICT_MESSAGE)
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertNotIn('deleting', stdout)

    def test_not_found_error_is_an_amplify_error_subclass(self):
        # The idempotent catch is on the narrower subclass, so a plain
        # conflict AmplifyError still reaches the envelope (RC 1).
        self.assertTrue(issubclass(AmplifyResourceNotFoundError, AmplifyError))

    def test_plain_conflict_error_skips_the_reverse_lookup(self):
        # Only AmplifyResourceConflictError triggers the enumeration; a bare
        # AmplifyError propagates untouched.
        cmd = _make_command()
        rc, _, stderr, mock_api_cls = _run(
            cmd, delete_side_effect=AmplifyError(_CONFLICT_MESSAGE)
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn(_CONFLICT_MESSAGE, stderr)
        mock_api_cls.return_value.get_environments_for_network_connector.assert_not_called()


# ---------------------------------------------------------------------------
# Attachment enumeration on conflict
# ---------------------------------------------------------------------------

_ATTACHMENTS = [
    {
        'EnvironmentName': 'prod',
        'AppName': 'my-app',
        'ConnectionTypes': ['BUILD', 'COMPUTE'],
    },
    {
        'EnvironmentName': 'dev',
        'AppName': 'other-app',
        'ConnectionTypes': ['COMPUTE'],
    },
]


class TestConflictEnumeratesEnvironments(unittest.TestCase):
    """The conflict names the environments blocking the delete."""

    def test_conflict_lists_each_environment_with_app_and_usage(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            delete_side_effect=AmplifyResourceConflictError(_CONFLICT_MESSAGE),
            attachments=_ATTACHMENTS,
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertEqual(stdout, '')
        self.assertIn('still attached to 2 environments', stderr)
        self.assertIn(f'my-app (env prod) -- {_BUILD}, {_RUNTIME}', stderr)
        self.assertIn(f'other-app (env dev) -- {_RUNTIME}', stderr)
        mock_api_cls.return_value.get_environments_for_network_connector.assert_called_once_with(
            'my-connector'
        )

    def test_conflict_names_stages_in_the_stage_vocabulary(self):
        """The remedy is a ``--stage`` token the user can
        pass straight to ``network disconnect``, not a wire spelling."""
        cmd = _make_command()
        rc, _, stderr, _ = _run(
            cmd,
            delete_side_effect=AmplifyResourceConflictError(_CONFLICT_MESSAGE),
            attachments=_ATTACHMENTS,
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        for stage in Stage:
            self.assertNotIn(stage.connection_type, stderr)

    def test_enumerated_conflict_still_advises_disconnect(self):
        cmd = _make_command()
        rc, _, stderr, _ = _run(
            cmd,
            delete_side_effect=AmplifyResourceConflictError(_CONFLICT_MESSAGE),
            attachments=_ATTACHMENTS,
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertIn('network disconnect', stderr)

    def test_reverse_lookup_failure_preserves_generic_conflict(self):
        # A failed enumeration must not mask or replace the real conflict.
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            delete_side_effect=AmplifyResourceConflictError(_CONFLICT_MESSAGE),
            attachments_side_effect=AmplifyError('Throttled: slow down.'),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertEqual(stdout, '')
        self.assertIn(_CONFLICT_MESSAGE, stderr)
        self.assertNotIn('Throttled', stderr)

    def test_empty_reverse_lookup_preserves_generic_conflict(self):
        # Nothing to enumerate (detached between the two calls, or the
        # conflict has another cause): surface the service reason as-is.
        cmd = _make_command()
        rc, _, stderr, _ = _run(
            cmd,
            delete_side_effect=AmplifyResourceConflictError(_CONFLICT_MESSAGE),
            attachments=[],
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertIn(_CONFLICT_MESSAGE, stderr)

    def test_single_attachment_message_is_singular(self):
        cmd = _make_command()
        rc, _, stderr, _ = _run(
            cmd,
            delete_side_effect=AmplifyResourceConflictError(_CONFLICT_MESSAGE),
            attachments=[_ATTACHMENTS[0]],
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertIn('still attached to 1 environment:', stderr)


# ---------------------------------------------------------------------------
# amplify.jsonc is untouched
# ---------------------------------------------------------------------------


class TestConfigUntouched(unittest.TestCase):
    """Delete is server-side only; no app config write."""

    def test_amplify_jsonc_unchanged_after_delete(self):
        original = '{\n  "app": "my-app"\n}\n'
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = os.path.join(tmpdir, 'amplify.jsonc')
            with open(config_path, 'w', encoding='utf-8') as f:
                f.write(original)
            try:
                os.chdir(tmpdir)
                cmd = _make_command()
                rc, _, _, _ = _run(cmd)
            finally:
                os.chdir(cwd)
            self.assertEqual(rc, 0)
            with open(config_path, encoding='utf-8') as f:
                self.assertEqual(f.read(), original)


# ---------------------------------------------------------------------------
# Confirmation (--yes/-y, y/N prompt)
# ---------------------------------------------------------------------------


class TestConfirmation(unittest.TestCase):
    """Shared confirm_deletion() gate: --yes/-y skips the prompt; without
    it, an interactive session is asked a plain y/N question and a
    headless (CI) session is rejected."""

    def test_yes_flag_skips_prompt_and_deletes(self):
        cmd = _make_command()
        with patch('builtins.input') as mock_input:
            rc, _, stderr, mock_api_cls = _run(
                cmd,
                parsed_args=_make_parsed_args(yes=True),
            )
        mock_input.assert_not_called()
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        mock_api_cls.return_value.delete_network_connector.assert_called_once_with(
            'my-connector'
        )

    def test_interactive_yes_reply_deletes(self):
        cmd = _make_command()
        with patch('builtins.input', return_value='y'):
            rc, _, _, mock_api_cls = _run(
                cmd,
                parsed_args=_make_parsed_args(yes=False),
            )
        self.assertEqual(rc, 0)
        mock_api_cls.return_value.delete_network_connector.assert_called_once_with(
            'my-connector'
        )

    def test_interactive_no_reply_declines_without_wire_call(self):
        cmd = _make_command()
        with patch('builtins.input', return_value='n'):
            rc, stdout, stderr, mock_api_cls = _run(
                cmd,
                parsed_args=_make_parsed_args(yes=False),
            )
        self.assertEqual(rc, 0)
        self.assertIn('was not deleted', stdout)
        mock_api_cls.return_value.delete_network_connector.assert_not_called()

    def test_declining_with_json_output_emits_structured_document(self):
        # The decline notice must stay inside the JSON-only stdout
        # contract: --output json / --query expect exactly one JSON
        # document on stdout, not a plain-text notice.
        cmd = _make_command()
        with patch('builtins.input', return_value='n'):
            rc, stdout, stderr, mock_api_cls = _run(
                cmd,
                parsed_args=_make_parsed_args(yes=False),
                parsed_globals=_make_parsed_globals(output='json'),
            )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload['NetworkConnectorName'], 'my-connector')
        self.assertIs(payload['deleted'], False)
        mock_api_cls.return_value.delete_network_connector.assert_not_called()

    def test_interactive_blank_reply_declines(self):
        cmd = _make_command()
        with patch('builtins.input', return_value=''):
            rc, _, _, mock_api_cls = _run(
                cmd,
                parsed_args=_make_parsed_args(yes=False),
            )
        self.assertEqual(rc, 0)
        mock_api_cls.return_value.delete_network_connector.assert_not_called()

    def test_prompt_names_the_connector(self):
        cmd = _make_command()
        with patch('builtins.input', return_value='n'):
            _rc, _out, stderr, _api = _run(
                cmd,
                parsed_args=_make_parsed_args(yes=False),
            )
        self.assertIn('my-connector', stderr)
        self.assertIn('[y/N]', stderr)

    def test_headless_without_yes_returns_rc_252(self):
        cmd = _make_command()
        with patch('builtins.input') as mock_input:
            rc, stdout, stderr, mock_api_cls = _run(
                cmd,
                parsed_args=_make_parsed_args(yes=False),
                environ={'CI': 'true'},
            )
        mock_input.assert_not_called()
        self.assertEqual(rc, 252)
        self.assertIn('--yes', stderr)
        self.assertEqual(stdout, '')
        mock_api_cls.return_value.delete_network_connector.assert_not_called()

    def test_headless_with_yes_deletes_without_prompting(self):
        cmd = _make_command()
        with patch('builtins.input') as mock_input:
            rc, _, _, mock_api_cls = _run(
                cmd,
                parsed_args=_make_parsed_args(yes=True),
                environ={'CI': 'true'},
            )
        mock_input.assert_not_called()
        self.assertEqual(rc, 0)
        mock_api_cls.return_value.delete_network_connector.assert_called_once_with(
            'my-connector'
        )


# ---------------------------------------------------------------------------
# Arg-table structure
# ---------------------------------------------------------------------------


class TestArgTable(unittest.TestCase):
    """Options are -n/--name and -y/--yes."""

    def setUp(self):
        self.arg_table = _make_command().arg_table

    def test_expected_options_present(self):
        self.assertEqual(list(self.arg_table), ['name', 'yes'])

    def test_name_has_short_alias(self):
        self.assertEqual(self.arg_table['name']._short_name, '-n')

    def test_name_not_required_at_argparse_layer(self):
        # The value is resolved in _execute (prompt / headless fail-fast),
        # so argparse must not abort first.
        self.assertFalse(self.arg_table['name'].required)

    def test_yes_has_short_alias(self):
        self.assertEqual(self.arg_table['yes']._short_name, '-y')

    def test_yes_is_store_true_defaulting_false(self):
        self.assertEqual(self.arg_table['yes']._action, 'store_true')
        self.assertEqual(self.arg_table['yes']._default, False)


if __name__ == '__main__':
    unittest.main()
