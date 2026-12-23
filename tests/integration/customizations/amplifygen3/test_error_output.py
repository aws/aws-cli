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
"""Integration tests for how AmplifyGen3 renders errors.

``base.write_amplify_error`` has two renderings of the same payload, chosen by
``--cli-error-format``: a machine-readable one (``json``, ``yaml``, ``text``,
``table``) and a human one (``enhanced``, the default, and ``legacy``). Only
the human rendering had any coverage, and only incidentally -- the negative
tests elsewhere assert an exit code, never the error body.

Both renderings are driven from the same payload
(``build_amplify_error_payload``), so one client-side error exercises the whole
path. ``logs get --since invalid`` raises ``ValidationError`` inside the
command's own ``_execute``, before credential resolution or any API client, so
these tests need no credentials and make no outbound call -- which is why they
are unmarked and always run.

Errors are written to stderr; ``--output`` governs successful output only.
"""

import json
import os

from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.testutils import aws, unittest

#: A command that fails locally, in the command's own validation.
FAILING_COMMAND = 'amplifygen3 logs get --since invalid'

#: Fragment of the message that failure produces, used to prove the rendered
#: body is the real error and not an unrelated one.
EXPECTED_MESSAGE_FRAGMENT = 'Could not parse --since value'


def _build_env(**overrides):
    """Return a copy of os.environ with overrides applied.

    The aws() helper replaces the entire environment when env_vars is
    provided, so we must include PATH and other essentials. Telemetry is
    disabled to keep these tests fully offline.
    """
    env = os.environ.copy()
    env['AWS_AMPLIFY_TELEMETRY'] = '0'
    env.update(overrides)
    return env


def _extract_json_object(text):
    """Return the first ``{...}`` object in ``text``, parsed.

    Slicing brace-to-brace keeps the assertion about the payload rather than
    about how clean stderr is -- an interpreter warning lands there too and
    would break a bare ``json.loads``.
    """
    start = text.find('{')
    end = text.rfind('}')
    if start == -1 or end == -1 or end < start:
        raise AssertionError(f'no JSON object found in: {text!r}')
    return json.loads(text[start : end + 1])


class TestStructuredErrorFormat(unittest.TestCase):
    """``--cli-error-format json`` emits the machine-readable envelope."""

    def _run_with_format(self, error_format):
        p = aws(
            f'{FAILING_COMMAND} --cli-error-format {error_format}',
            env_vars=_build_env(),
        )
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        # The payload belongs on stderr; stdout is for successful output.
        self.assertEqual(p.stdout, '', f'{error_format} wrote to stdout')
        return p

    def test_json_error_is_parseable(self):
        p = self._run_with_format('json')
        payload = _extract_json_object(p.stderr)
        self.assertIsInstance(payload, dict)

    def test_json_error_carries_code_and_message(self):
        # Same shape as every other AWS CLI error under --cli-error-format.
        p = self._run_with_format('json')
        payload = _extract_json_object(p.stderr)
        self.assertIn('Code', payload)
        self.assertIn('Message', payload)
        self.assertIn(EXPECTED_MESSAGE_FRAGMENT, payload['Message'])

    def test_json_error_code_names_the_error(self):
        # _error_code falls back to the class name for an off-wire error.
        p = self._run_with_format('json')
        payload = _extract_json_object(p.stderr)
        self.assertEqual(payload['Code'], 'ValidationError')

    def test_json_error_reports_not_retryable(self):
        # ValidationError declares `retryable = False` (exceptions.py) -- a
        # real answer, not an unknown one. `Retryable` is omitted only when
        # retryability is unknown (`retryable = None`), which needs a bare
        # AmplifyError and is not reachable from the CLI.
        p = self._run_with_format('json')
        payload = _extract_json_object(p.stderr)
        self.assertIs(payload.get('Retryable'), False)

    def test_yaml_error_is_also_structured(self):
        # yaml is one of the structured formats, so the payload keys are
        # rendered as fields rather than as a prose sentence.
        p = self._run_with_format('yaml')
        self.assertIn('Code:', p.stderr)
        self.assertIn('Message:', p.stderr)

    def test_text_error_is_also_structured(self):
        # text renders the payload as tab-separated values, so the error
        # class leads the line rather than the prose message.
        p = self._run_with_format('text')
        self.assertIn('ValidationError', p.stderr)
        self.assertIn(EXPECTED_MESSAGE_FRAGMENT, p.stderr)

    def test_table_error_is_also_structured(self):
        # table builds an ASCII table rather than serializing, so it is a
        # separate rendering path from json/yaml/text and can regress alone.
        p = self._run_with_format('table')
        for field in ('Code', 'Message', 'Retryable'):
            with self.subTest(field=field):
                self.assertIn(field, p.stderr)
        self.assertIn('ValidationError', p.stderr)


class TestHumanErrorFormat(unittest.TestCase):
    """The default rendering stays prose, not a serialized payload."""

    def test_default_error_is_not_structured(self):
        p = aws(FAILING_COMMAND, env_vars=_build_env())
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn(EXPECTED_MESSAGE_FRAGMENT, p.stderr)
        # Assert the class name is absent, not a JSON fragment like '"Code"':
        # only json quotes its keys, so text or table would slip past. Every
        # structured format names the class; the human rendering never does.
        self.assertNotIn('ValidationError', p.stderr)

    def test_legacy_format_is_also_human(self):
        # legacy is the other human rendering, so it stays prose too -- a
        # caller pinned to it must not start receiving a payload.
        p = aws(
            f'{FAILING_COMMAND} --cli-error-format legacy',
            env_vars=_build_env(),
        )
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn(EXPECTED_MESSAGE_FRAGMENT, p.stderr)
        self.assertNotIn('ValidationError', p.stderr)

    def test_default_error_does_not_invite_a_retry(self):
        # The retry line appears only when Retryable is True. Suggesting a
        # retry for a validation error loops the user over their own input.
        p = aws(FAILING_COMMAND, env_vars=_build_env())
        self.assertNotIn('retrying the command may succeed', p.stderr)

    def test_enhanced_format_matches_the_default(self):
        # `enhanced` is the documented default, so naming it explicitly must
        # not change the rendering.
        default = aws(FAILING_COMMAND, env_vars=_build_env())
        explicit = aws(
            f'{FAILING_COMMAND} --cli-error-format enhanced',
            env_vars=_build_env(),
        )
        self.assertEqual(default.rc, explicit.rc)
        self.assertEqual(default.stderr, explicit.stderr)

    def test_output_flag_does_not_control_error_rendering(self):
        # --output governs successful output only; an error stays human
        # unless --cli-error-format says otherwise.
        p = aws(f'{FAILING_COMMAND} --output json', env_vars=_build_env())
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn(EXPECTED_MESSAGE_FRAGMENT, p.stderr)
        self.assertNotIn('ValidationError', p.stderr)
        # --output json invites piping stdout, so a failure must leave it
        # empty rather than emit a partial payload.
        self.assertEqual(p.stdout, '')
