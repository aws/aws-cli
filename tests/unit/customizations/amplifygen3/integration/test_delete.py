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
"""Tests for ``aws amplifygen3 integration delete``.

Confirmation is the shared ``--yes``/``-y`` gate every ``delete`` command
uses (see ``awscli.customizations.amplifygen3.prompts.confirm_deletion``):
``--yes``/``-y`` skips a plain ``y/N`` prompt and proceeds immediately; a
headless (CI) session without it is rejected (RC 252) before any wire
call; declining the prompt (any reply other than ``y``/``yes``) is a
clean no-op, RC 0.
"""

import io
import os
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.customizations.amplifygen3.integration import (
    IntegrationDeleteCommand,
)


def _make_parsed_globals(output=None):
    g = MagicMock()
    g.region = 'us-east-1'
    g.endpoint_url = None
    g.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    g.query = None
    g.color = 'off'
    return g


#: What the wrapper returns for a 200: the parsed (empty) response.
_DELETED = {'ResponseMetadata': {'HTTPStatusCode': 200}}


def _run(
    name='uploads',
    delete_return_value=_DELETED,
    delete_side_effect=None,
    parsed_globals=None,
    yes=True,
    ci=False,
    input_return='y',
    input_side_effect=None,
):
    """Patch AmplifyApiClient, run _run_main, capture stdout/stderr.

    ``yes`` defaults to ``True`` (``--yes``) so tests that are not
    specifically about confirmation drive the confirmed path without
    having to answer a prompt.
    """
    cmd = IntegrationDeleteCommand(MagicMock())
    parsed_args = MagicMock()
    parsed_args.name = name
    parsed_args.yes = yes
    parsed_globals = parsed_globals or _make_parsed_globals()

    if input_side_effect is not None:
        _input = input_side_effect
    else:

        def _input(prompt=''):
            return input_return

    env = {'CI': 'true'} if ci else {'CI': ''}

    with (
        patch(
            'awscli.customizations.amplifygen3.integration.delete.AmplifyApiClient'
        ) as mock_client_cls,
        patch.dict(os.environ, env, clear=False),
    ):
        api = mock_client_cls.return_value
        if delete_side_effect is not None:
            api.delete_integration_configuration.side_effect = (
                delete_side_effect
            )
        else:
            api.delete_integration_configuration.return_value = (
                delete_return_value
            )
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
            patch('builtins.input', side_effect=_input),
        ):
            rc = cmd._run_main(parsed_args, parsed_globals)
        return (
            rc,
            stdout.getvalue(),
            stderr.getvalue(),
            mock_client_cls,
        )


class TestIntegrationDeleteCommand(unittest.TestCase):
    """End-to-end tests for IntegrationDeleteCommand._run_main.

    Mocks AmplifyApiClient at the module import site and asserts on
    return codes, stdout/stderr content, and the arguments passed to
    the wrapper. The wrapper already maps 404 \u2192 None and 409 \u2192
    AmplifyError with the pointer-to-`get` message, so the command only
    has to catch AmplifyError and emit success or JSON output.

    Every test below passes ``--yes`` (the default) so the confirmed
    delete path is exercised without a prompt; see
    ``TestIntegrationDeleteConfirmation`` for the confirmation gate
    itself.
    """

    def _make_parsed_globals(self, output=None):
        return _make_parsed_globals(output=output)

    def _run(self, **kwargs):
        return _run(**kwargs)

    # ------------------------------------------------------------------
    # Happy path (200 OK)
    # ------------------------------------------------------------------

    def test_happy_path_returns_rc_0(self):
        rc, _, stderr, _ = self._run(
            delete_return_value={'IntegrationName': 'uploads'},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')

    def test_happy_path_emits_success_line(self):
        _, stdout, _, _ = self._run(
            delete_return_value={'IntegrationName': 'uploads'},
        )
        # Exact success format.
        self.assertEqual(
            stdout,
            "\u2713 Deleted integration 'uploads'\n",
        )

    def test_happy_path_passes_name_to_wrapper(self):
        _, _, _, mock_client_cls = self._run(
            name='uploads',
            delete_return_value={'IntegrationName': 'uploads'},
        )
        api = mock_client_cls.return_value
        api.delete_integration_configuration.assert_called_once_with(
            'uploads',
        )

    def test_happy_path_instantiates_client_with_session_and_globals(self):
        globals_ = self._make_parsed_globals()
        globals_.region = 'us-west-2'
        globals_.endpoint_url = 'https://example.invalid'
        _, _, _, mock_client_cls = self._run(
            delete_return_value={'IntegrationName': 'uploads'},
            parsed_globals=globals_,
        )
        _, kwargs = mock_client_cls.call_args
        self.assertEqual(kwargs.get('region_name'), 'us-west-2')
        self.assertEqual(
            kwargs.get('endpoint_url'),
            'https://example.invalid',
        )

    # ------------------------------------------------------------------
    # 404 idempotent path (wrapper returns None)
    # ------------------------------------------------------------------

    def test_not_found_returns_rc_0(self):
        """404 \u2192 RC 0 (idempotent)."""
        rc, _, stderr, _ = self._run(delete_return_value=None)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')

    def test_not_found_says_nothing_to_do(self):
        """A 404 stays RC 0 but must not print a success headline, since
        nothing was deleted -- including when the name exists only in
        another account."""
        _, stdout, _, _ = self._run(delete_return_value=None)
        self.assertEqual(
            stdout,
            "Integration 'uploads' does not exist in this account and "
            "region. Nothing to do.\n",
        )
        self.assertNotIn('\u2713', stdout)
        self.assertNotIn('Deleted', stdout)

    def test_not_found_still_calls_wrapper(self):
        """The command issues the delete and only then learns, from the
        wrapper's None, that there was nothing to delete."""
        _, _, _, mock_client_cls = self._run(
            name='missing',
            delete_return_value=None,
        )
        api = mock_client_cls.return_value
        api.delete_integration_configuration.assert_called_once_with(
            'missing',
        )

    # ------------------------------------------------------------------
    # 409 in-use path (wrapper raises AmplifyError)
    # ------------------------------------------------------------------

    #: The message the API client raises for a 409 (see
    #: ``AmplifyApiClient.delete_integration_configuration``). Duplicated
    #: here as the injected side effect; the wording itself is asserted in
    #: ``test_api.py``, this file only checks the command surfaces it.
    _IN_USE_MESSAGE = (
        "Integration 'uploads' is still connected to one or more app "
        "environments and cannot be deleted.\n"
        "\n"
        "Disconnect it from each environment first, then retry the "
        "delete:\n"
        "  aws amplifygen3 integ disconnect --name uploads -e <env>\n"
        "\n"
        "To see which apps and environments are still using it, run:\n"
        "  aws amplifygen3 integ list"
    )

    def test_in_use_returns_rc_1(self):
        rc, _, _, _ = self._run(
            delete_side_effect=AmplifyError(self._IN_USE_MESSAGE),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)

    def test_in_use_writes_pointer_message_to_stderr(self):
        _, stdout, stderr, _ = self._run(
            delete_side_effect=AmplifyError(self._IN_USE_MESSAGE),
        )
        self.assertIn('still connected', stderr)
        # The remediation reaches the user, not just the diagnosis.
        self.assertIn(
            'aws amplifygen3 integ disconnect --name uploads -e <env>',
            stderr,
        )
        # Nothing goes to stdout on the error path.
        self.assertEqual(stdout, '')

    # ------------------------------------------------------------------
    # Auth error path
    # ------------------------------------------------------------------

    def test_auth_error_returns_rc_1(self):
        rc, stdout, stderr, _ = self._run(
            delete_side_effect=AmplifyError(
                'Authentication failed: bad creds'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Authentication failed: bad creds', stderr)
        self.assertEqual(stdout, '')

    # ------------------------------------------------------------------
    # --json output
    # ------------------------------------------------------------------

    def test_json_output_emits_structured_result(self):
        import json as _json

        rc, stdout, _, _ = self._run(
            delete_return_value={'IntegrationName': 'uploads'},
            parsed_globals=self._make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        parsed = _json.loads(stdout)
        # Exact shape.
        self.assertEqual(
            parsed,
            {'IntegrationName': 'uploads', 'deleted': True},
        )

    def test_json_output_on_not_found_path(self):
        """A 404 with --json reports deleted: false and why."""
        import json as _json

        rc, stdout, _, _ = self._run(
            delete_return_value=None,
            parsed_globals=self._make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            _json.loads(stdout),
            {
                'IntegrationName': 'uploads',
                'deleted': False,
                'message': (
                    "Integration 'uploads' does not exist in this account "
                    "and region. Nothing to do."
                ),
            },
        )


class TestIntegrationDeleteConfirmation(unittest.TestCase):
    """Confirmation-gate tests for ``IntegrationDeleteCommand``.

    Shared confirm_deletion() gate: --yes/-y skips the prompt; without
    it, an interactive session is asked a plain y/N question naming the
    integration; a headless (CI) session is rejected. No wire call is
    issued unless confirmation succeeds.
    """

    def _run(self, **kwargs):
        return _run(**kwargs)

    # ------------------------------------------------------------------
    # --yes / -y skips the prompt
    # ------------------------------------------------------------------

    def test_yes_flag_skips_prompt_and_deletes(self):
        with patch('builtins.input') as mock_input:
            rc, stdout, _, mock_client_cls = self._run(
                name='uploads',
                yes=True,
                delete_return_value={'IntegrationName': 'uploads'},
            )
        mock_input.assert_not_called()
        self.assertEqual(rc, 0)
        mock_client_cls.return_value.delete_integration_configuration.assert_called_once_with(
            'uploads'
        )
        self.assertIn("Deleted integration 'uploads'", stdout)

    # ------------------------------------------------------------------
    # Interactive flow (no --yes, not headless)
    # ------------------------------------------------------------------

    def test_interactive_yes_reply_proceeds_and_deletes(self):
        for reply in ('y', 'Y', 'yes', 'YES'):
            with self.subTest(reply=reply):
                rc, stdout, _, mock_client_cls = self._run(
                    name='uploads',
                    yes=False,
                    input_return=reply,
                    delete_return_value={'IntegrationName': 'uploads'},
                )
                self.assertEqual(rc, 0)
                mock_client_cls.return_value.delete_integration_configuration.assert_called_once_with(
                    'uploads',
                )
                self.assertIn("Deleted integration 'uploads'", stdout)

    def test_interactive_prompts_naming_the_integration(self):
        _, _, stderr, _ = self._run(
            name='uploads',
            yes=False,
            input_return='n',
        )
        self.assertIn('uploads', stderr)
        self.assertIn('[y/N]', stderr)
        self.assertIn('cannot be undone', stderr)

    def test_interactive_declined_cancels_with_rc_0(self):
        for reply in ('n', 'no', '', 'nope'):
            with self.subTest(reply=reply):
                rc, stdout, stderr, mock_client_cls = self._run(
                    name='uploads',
                    yes=False,
                    input_return=reply,
                )
                self.assertEqual(rc, 0)
                mock_client_cls.return_value.delete_integration_configuration.assert_not_called()
                self.assertIn('was not deleted', stdout)

    def test_interactive_eof_cancels_with_rc_0(self):
        rc, stdout, stderr, mock_client_cls = self._run(
            name='uploads',
            yes=False,
            input_side_effect=EOFError(),
        )
        self.assertEqual(rc, 0)
        mock_client_cls.return_value.delete_integration_configuration.assert_not_called()
        self.assertIn('was not deleted', stdout)

    def test_declining_with_json_output_emits_structured_document(self):
        # The decline notice must stay inside the JSON-only stdout
        # contract: --output json / --query expect exactly one JSON
        # document on stdout, not a plain-text notice.
        import json as _json

        rc, stdout, stderr, mock_client_cls = self._run(
            name='uploads',
            yes=False,
            input_return='n',
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        payload = _json.loads(stdout)
        self.assertEqual(payload['IntegrationName'], 'uploads')
        self.assertIs(payload['deleted'], False)
        mock_client_cls.return_value.delete_integration_configuration.assert_not_called()

    # ------------------------------------------------------------------
    # Headless (CI) session
    # ------------------------------------------------------------------

    def test_ci_mode_without_yes_returns_rc_252(self):
        with patch('builtins.input') as mock_input:
            rc, stdout, stderr, mock_client_cls = self._run(
                name='uploads',
                yes=False,
                ci=True,
            )
        mock_input.assert_not_called()
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--yes', stderr)
        self.assertEqual(stdout, '')
        mock_client_cls.return_value.delete_integration_configuration.assert_not_called()

    def test_ci_mode_with_yes_proceeds_without_prompting(self):
        with patch('builtins.input') as mock_input:
            rc, stdout, stderr, mock_client_cls = self._run(
                name='uploads',
                yes=True,
                ci=True,
                delete_return_value={'IntegrationName': 'uploads'},
            )
        mock_input.assert_not_called()
        self.assertEqual(rc, 0)
        mock_client_cls.return_value.delete_integration_configuration.assert_called_once_with(
            'uploads'
        )


if __name__ == '__main__':
    unittest.main()
