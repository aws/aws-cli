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
"""``aws amplifygen3 telemetry enable`` / ``disable``: the text line, and one
document under ``--output`` / ``--query``."""

import io
import json
import unittest
from unittest.mock import MagicMock, patch

import jmespath

from awscli.customizations.amplifygen3.exit_codes import GENERAL_ERROR_RC
from awscli.customizations.amplifygen3.telemetry.command import (
    TelemetryDisableCommand,
    TelemetryEnableCommand,
)

_CONFIG = 'awscli.customizations.amplifygen3.telemetry.command.TelemetryConfig'


def _globals(output=None, query=None):
    g = MagicMock()
    # A bare MagicMock would make `output` and `query` truthy Mocks and
    # select structured output.
    g.output = output
    g.query = query
    g.color = 'off'
    return g


def _run(command_cls, parsed_globals=None, *, override=None, set_error=None):
    session = MagicMock()
    # A real session resolves an unset ``output`` config to None.
    session.get_config_variable.return_value = None
    config = MagicMock()
    config.config_path = '/home/me/.aws/amplify/telemetry.json'
    config.env_override.return_value = override
    if set_error is not None:
        config.set_enabled.side_effect = set_error
    out, err = io.StringIO(), io.StringIO()
    with (
        patch(f'{_CONFIG}.get_instance', return_value=config),
        patch('sys.stdout', out),
        patch('sys.stderr', err),
        patch('awscli.customizations.amplifygen3.base.sys.stderr', err),
    ):
        rc = command_cls(session)._run_main(
            MagicMock(),
            parsed_globals or _globals(),
        )
    return rc, out.getvalue(), err.getvalue(), config


class TestTextOutput(unittest.TestCase):
    def test_enable_says_so(self):
        rc, out, err, config = _run(TelemetryEnableCommand)
        self.assertEqual(rc, 0)
        self.assertEqual(out, 'Amplify telemetry is now enabled.\n')
        self.assertEqual(err, '')
        config.set_enabled.assert_called_once_with(True)

    def test_disable_says_so(self):
        rc, out, _, config = _run(TelemetryDisableCommand)
        self.assertEqual(rc, 0)
        self.assertEqual(out, 'Amplify telemetry is now disabled.\n')
        config.set_enabled.assert_called_once_with(False)


class TestStructuredOutput(unittest.TestCase):
    def test_enable_is_one_document(self):
        rc, out, _, _ = _run(TelemetryEnableCommand, _globals(output='json'))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), {'Enabled': True})

    def test_disable_is_one_document(self):
        rc, out, _, _ = _run(TelemetryDisableCommand, _globals(output='json'))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), {'Enabled': False})

    def test_query_selects_from_the_document(self):
        rc, out, _, _ = _run(
            TelemetryEnableCommand,
            _globals(query=jmespath.compile('Enabled')),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), True)

    def test_override_note_stays_on_stderr(self):
        rc, out, err, _ = _run(
            TelemetryEnableCommand,
            _globals(output='json'),
            override=False,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), {'Enabled': True})
        self.assertIn('takes precedence over this setting', err)

    def test_a_failed_write_prints_no_document(self):
        rc, out, err, _ = _run(
            TelemetryEnableCommand,
            _globals(output='json'),
            set_error=OSError('read-only file system'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(out, '')
        self.assertIn('Could not update the telemetry setting', err)
