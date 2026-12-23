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
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import pytest

from awscli.customizations.amplifygen3.telemetry.config import TelemetryConfig

# These test is_enabled itself, so the suite's telemetry guards
# (conftest.py) stay out of the way.
pytestmark = pytest.mark.telemetry_internals


class TestTelemetryConfigEnvVar(unittest.TestCase):
    """Tests for environment variable override behavior."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._config_path = os.path.join(
            self._tmpdir, '.aws', 'amplify', 'telemetry.json'
        )
        # Redirect config_path for the whole test, not just the block that
        # constructs the config. Writes now happen on first use of
        # installation_id, which is often read after the `with patch(...)`
        # block has exited -- unpatched, that lands on the real
        # ~/.aws/amplify/telemetry.json and clobbers the developer's own.
        patcher = patch('os.path.expanduser', return_value=self._config_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        TelemetryConfig._reset()
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write_config(self, data):
        os.makedirs(os.path.dirname(self._config_path), exist_ok=True)
        with open(self._config_path, 'w', encoding='utf-8') as f:
            json.dump(data, f)

    def _env(self, **overrides):
        """An environment with both telemetry switches under test control.

        The CLI-wide opt-out is dropped unless a test sets it: it is consulted
        between the two AWS_AMPLIFY_TELEMETRY checks, so an ambient value would
        decide the outcome of every enable and fall-through case.
        """
        env = os.environ.copy()
        env.pop('AWS_AMPLIFY_TELEMETRY', None)
        env.pop('AWS_CLI_SESSION_ID_DISABLED', None)
        env.update(overrides)
        return env

    def _is_enabled_with(self, env, config):
        self._write_config(config)
        with patch.dict('os.environ', env, clear=True):
            with patch('os.path.expanduser', return_value=self._config_path):
                return TelemetryConfig().is_enabled()

    def test_falsey_env_var_values_disable(self):
        """A word-shaped opt-out disables, not just '0'. Before this was
        handled, AWS_AMPLIFY_TELEMETRY=false fell through to the config
        default and left telemetry on."""
        for value in [
            '0',
            'false',
            'no',
            'off',
            'FALSE',
            'Off',
            '  false  ',
        ]:
            with self.subTest(value=value):
                TelemetryConfig._reset()
                self.assertFalse(
                    self._is_enabled_with(
                        self._env(AWS_AMPLIFY_TELEMETRY=value),
                        {
                            'telemetry_enabled': True,
                            'installation_id': 'test-uuid-falsey',
                        },
                    )
                )

    def test_truthy_env_var_values_enable_over_disabled_config(self):
        """'1' keeps working alongside the word-shaped spellings."""
        for value in ['1', 'true', 'yes', 'on', 'TRUE', ' On ']:
            with self.subTest(value=value):
                TelemetryConfig._reset()
                self.assertTrue(
                    self._is_enabled_with(
                        self._env(AWS_AMPLIFY_TELEMETRY=value),
                        {
                            'telemetry_enabled': False,
                            'installation_id': 'test-uuid-truthy',
                        },
                    )
                )

    def test_unrecognized_env_var_value_defers_to_config(self):
        """A value that is neither an opt-in nor an opt-out expresses no
        preference, so the persisted setting decides -- in both directions.
        A typo must not read as an opt-out, nor override a disabled config."""
        for value in ['maybe', '', '   ', '2']:
            for configured in [True, False]:
                with self.subTest(value=value, configured=configured):
                    TelemetryConfig._reset()
                    self.assertEqual(
                        self._is_enabled_with(
                            self._env(AWS_AMPLIFY_TELEMETRY=value),
                            {
                                'telemetry_enabled': configured,
                                'installation_id': 'test-uuid-unknown',
                            },
                        ),
                        configured,
                    )

    def test_unset_env_var_defers_to_config(self):
        """The absent variable is not an opt-out either."""
        for configured in [True, False]:
            with self.subTest(configured=configured):
                TelemetryConfig._reset()
                self.assertEqual(
                    self._is_enabled_with(
                        self._env(),
                        {
                            'telemetry_enabled': configured,
                            'installation_id': 'test-uuid-unset',
                        },
                    ),
                    configured,
                )

    def _assert_no_config_written(self, env):
        """An opted-out run must leave no trace on disk."""
        self.assertFalse(os.path.exists(self._config_path))
        with patch.dict('os.environ', env, clear=True):
            with patch('os.path.expanduser', return_value=self._config_path):
                config = TelemetryConfig()
                self.assertFalse(config.is_enabled())
        self.assertFalse(
            os.path.exists(self._config_path),
            'an opted-out user must not get a telemetry.json or an '
            'installation_id generated for them',
        )

    def test_amplify_opt_out_writes_no_config_file(self):
        """Opting out via AWS_AMPLIFY_TELEMETRY leaves no file and no
        identifier, so clearing the variable later does not turn telemetry
        back on with an id minted while they were opted out."""
        for value in ['0', 'false', 'off', 'no']:
            with self.subTest(value=value):
                TelemetryConfig._reset()
                self._assert_no_config_written(
                    self._env(AWS_AMPLIFY_TELEMETRY=value)
                )

    def test_cli_wide_opt_out_writes_no_config_file(self):
        """The CLI-wide opt-out leaves no file either."""
        self._assert_no_config_written(
            self._env(AWS_CLI_SESSION_ID_DISABLED='true')
        )

    def test_unexpected_failure_fails_closed(self):
        """A broken consent check must not be read as consent.

        Collecting because the check raised is worse than losing a metric, so
        the unexpected-error path answers no and leaves no file behind."""
        self.assertFalse(os.path.exists(self._config_path))
        with patch.dict('os.environ', self._env(), clear=True):
            with patch(
                'awscli.customizations.amplifygen3.telemetry.config'
                '.is_telemetry_disabled',
                side_effect=RuntimeError('consent check exploded'),
            ):
                config = TelemetryConfig()
                self.assertFalse(config.is_enabled())
        self.assertFalse(os.path.exists(self._config_path))

    def test_cli_opt_out_wins_over_every_amplify_enable_spelling(self):
        """Any opt-out wins: the CLI-wide switch beats each enable token."""
        for value in ['1', 'true', 'yes', 'on']:
            with self.subTest(value=value):
                TelemetryConfig._reset()
                self.assertFalse(
                    self._is_enabled_with(
                        self._env(
                            AWS_AMPLIFY_TELEMETRY=value,
                            AWS_CLI_SESSION_ID_DISABLED='true',
                        ),
                        {
                            'telemetry_enabled': True,
                            'installation_id': 'test-uuid-both',
                        },
                    )
                )

    @patch.dict('os.environ', {'AWS_AMPLIFY_TELEMETRY': '0'}, clear=False)
    def test_env_var_zero_overrides_file_to_disabled(self):
        """Env var '0' disables regardless of config file."""
        self._write_config(
            {
                'telemetry_enabled': True,
                'installation_id': 'test-uuid-1234',
            }
        )
        with patch.object(
            TelemetryConfig,
            'config_path',
            new_callable=lambda: property(lambda self: self._test_path),
        ):
            TelemetryConfig._test_path = self._config_path
            # Directly instantiate to test with our config path
            pass

        # Use a simpler approach: patch expanduser to redirect config path
        with patch('os.path.expanduser', return_value=self._config_path):
            config = TelemetryConfig()
            self.assertFalse(config.is_enabled())

    @patch.dict('os.environ', {'AWS_AMPLIFY_TELEMETRY': '1'}, clear=False)
    def test_env_var_one_overrides_file_to_enabled(self):
        """Env var '1' enables regardless of config file."""
        self._write_config(
            {
                'telemetry_enabled': False,
                'installation_id': 'test-uuid-5678',
            }
        )
        with patch('os.path.expanduser', return_value=self._config_path):
            config = TelemetryConfig()
            self.assertTrue(config.is_enabled())

    @patch.dict(
        'os.environ',
        {'AWS_CLI_SESSION_ID_DISABLED': 'true'},
        clear=False,
    )
    def test_cli_telemetry_opt_out_disables(self):
        """The CLI-wide AWS_CLI_SESSION_ID_DISABLED opt-out silences
        Amplify telemetry too, even when the config file enables it."""
        env = os.environ.copy()
        env.pop('AWS_AMPLIFY_TELEMETRY', None)
        env['AWS_CLI_SESSION_ID_DISABLED'] = 'true'
        self._write_config(
            {
                'telemetry_enabled': True,
                'installation_id': 'test-uuid-9012',
            }
        )
        with patch.dict('os.environ', env, clear=True):
            with patch('os.path.expanduser', return_value=self._config_path):
                config = TelemetryConfig()
                self.assertFalse(config.is_enabled())

    @patch.dict(
        'os.environ',
        {
            'AWS_AMPLIFY_TELEMETRY': '1',
            'AWS_CLI_SESSION_ID_DISABLED': 'true',
        },
        clear=False,
    )
    def test_cli_opt_out_wins_over_amplify_enable(self):
        """An opt-out wins: AWS_CLI_SESSION_ID_DISABLED disables even when
        AWS_AMPLIFY_TELEMETRY=1 tries to enable."""
        self._write_config(
            {
                'telemetry_enabled': True,
                'installation_id': 'test-uuid-3456',
            }
        )
        with patch('os.path.expanduser', return_value=self._config_path):
            config = TelemetryConfig()
            self.assertFalse(config.is_enabled())

    @patch.dict(
        'os.environ',
        {'AWS_CLI_SESSION_ID_DISABLED': 'false'},
        clear=False,
    )
    def test_cli_opt_out_false_leaves_telemetry_enabled(self):
        """A non-truthy opt-out value does not disable telemetry."""
        env = os.environ.copy()
        env.pop('AWS_AMPLIFY_TELEMETRY', None)
        env['AWS_CLI_SESSION_ID_DISABLED'] = 'false'
        self._write_config(
            {
                'telemetry_enabled': True,
                'installation_id': 'test-uuid-7890',
            }
        )
        with patch.dict('os.environ', env, clear=True):
            with patch('os.path.expanduser', return_value=self._config_path):
                config = TelemetryConfig()
                self.assertTrue(config.is_enabled())


class TestTelemetryConfigFile(unittest.TestCase):
    """Tests for config file reading and creation."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._config_path = os.path.join(
            self._tmpdir, '.aws', 'amplify', 'telemetry.json'
        )
        # Redirect config_path for the whole test, not just the block that
        # constructs the config. Writes now happen on first use of
        # installation_id, which is often read after the `with patch(...)`
        # block has exited -- unpatched, that lands on the real
        # ~/.aws/amplify/telemetry.json and clobbers the developer's own.
        patcher = patch('os.path.expanduser', return_value=self._config_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        TelemetryConfig._reset()
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write_config(self, data):
        os.makedirs(os.path.dirname(self._config_path), exist_ok=True)
        with open(self._config_path, 'w', encoding='utf-8') as f:
            json.dump(data, f)

    @patch.dict('os.environ', {}, clear=False)
    def test_reads_telemetry_enabled_from_config_file(self):
        """Reads telemetry_enabled from config file when env var not set."""
        env = os.environ.copy()
        env.pop('AWS_AMPLIFY_TELEMETRY', None)

        self._write_config(
            {
                'telemetry_enabled': False,
                'installation_id': 'existing-uuid-1234',
            }
        )
        with patch.dict('os.environ', env, clear=True):
            with patch('os.path.expanduser', return_value=self._config_path):
                config = TelemetryConfig()
                self.assertFalse(config.is_enabled())

    @patch.dict('os.environ', {}, clear=False)
    def test_reads_installation_id_from_config_file(self):
        """Reuses persisted installation_id."""
        env = os.environ.copy()
        env.pop('AWS_AMPLIFY_TELEMETRY', None)

        self._write_config(
            {
                'telemetry_enabled': True,
                'installation_id': 'persisted-uuid-abcd',
            }
        )
        with patch.dict('os.environ', env, clear=True):
            with patch('os.path.expanduser', return_value=self._config_path):
                config = TelemetryConfig()
                self.assertEqual(config.installation_id, 'persisted-uuid-abcd')

    def test_construction_alone_writes_nothing(self):
        """Constructing the config must not touch disk.

        Every caller builds a TelemetryConfig in order to call is_enabled(),
        including users who have opted out, so creating the file here would
        mint an installation_id for someone who asked for none."""
        self.assertFalse(os.path.exists(self._config_path))

        with patch('os.path.expanduser', return_value=self._config_path):
            config = TelemetryConfig()
            self.assertTrue(config.is_enabled())

        self.assertFalse(os.path.exists(self._config_path))

    def test_first_use_of_installation_id_creates_config_with_defaults(self):
        """The file appears with enabled=True and a new
        UUID when telemetry first needs an identifier."""
        self.assertFalse(os.path.exists(self._config_path))

        with patch('os.path.expanduser', return_value=self._config_path):
            config = TelemetryConfig()
            minted = config.installation_id

        self.assertTrue(os.path.exists(self._config_path))

        with open(self._config_path, 'r', encoding='utf-8') as f:
            data = json.load(f)

        self.assertTrue(data['telemetry_enabled'])
        self.assertEqual(data['installation_id'], minted)
        self.assertTrue(len(data['installation_id']) > 0)

    def test_installation_id_is_stable_within_an_instance(self):
        """A second read returns the id already minted, not a fresh one."""
        with patch('os.path.expanduser', return_value=self._config_path):
            config = TelemetryConfig()
            self.assertEqual(config.installation_id, config.installation_id)


class TestTelemetryConfigCorruptFile(unittest.TestCase):
    """Tests for corrupt file recovery."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._config_path = os.path.join(
            self._tmpdir, '.aws', 'amplify', 'telemetry.json'
        )
        # Redirect config_path for the whole test, not just the block that
        # constructs the config. Writes now happen on first use of
        # installation_id, which is often read after the `with patch(...)`
        # block has exited -- unpatched, that lands on the real
        # ~/.aws/amplify/telemetry.json and clobbers the developer's own.
        patcher = patch('os.path.expanduser', return_value=self._config_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        TelemetryConfig._reset()
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write_raw(self, content):
        os.makedirs(os.path.dirname(self._config_path), exist_ok=True)
        with open(self._config_path, 'w', encoding='utf-8') as f:
            f.write(content)

    def test_corrupt_json_regenerates_valid_config(self):
        """Corrupt file treated as first run, regenerated."""
        self._write_raw('not valid json {{{{')

        with patch('os.path.expanduser', return_value=self._config_path):
            config = TelemetryConfig()

        # Should still be functional with defaults
        self.assertTrue(config.is_enabled())
        self.assertTrue(len(config.installation_id) > 0)

        # File should have been regenerated with valid JSON
        with open(self._config_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        self.assertTrue(data['telemetry_enabled'])
        self.assertIn('installation_id', data)

    def test_missing_installation_id_regenerates_uuid(self):
        """Missing installation_id field gets regenerated."""
        os.makedirs(os.path.dirname(self._config_path), exist_ok=True)
        with open(self._config_path, 'w', encoding='utf-8') as f:
            json.dump({'telemetry_enabled': True}, f)

        with patch('os.path.expanduser', return_value=self._config_path):
            config = TelemetryConfig()

        self.assertTrue(len(config.installation_id) > 0)

    def test_empty_installation_id_regenerates_uuid(self):
        """Empty installation_id gets regenerated."""
        os.makedirs(os.path.dirname(self._config_path), exist_ok=True)
        with open(self._config_path, 'w', encoding='utf-8') as f:
            json.dump({'telemetry_enabled': True, 'installation_id': ''}, f)

        with patch('os.path.expanduser', return_value=self._config_path):
            config = TelemetryConfig()

        self.assertTrue(len(config.installation_id) > 0)


class TestTelemetryConfigDirectoryFailure(unittest.TestCase):
    """Tests for unwritable directory fallback."""

    def setUp(self):
        pass

    def tearDown(self):
        TelemetryConfig._reset()

    def test_unwritable_directory_uses_in_memory_defaults(self):
        """Operates with in-memory defaults without raising."""
        # Point config_path to a non-existent, unwritable location
        fake_path = '/nonexistent/readonly/dir/telemetry.json'

        # Everything stays inside the patches, including the installation_id
        # read: it is what attempts the write, so outside them it would target
        # the real home directory instead of the unwritable path under test.
        with patch('os.path.expanduser', return_value=fake_path):
            with patch(
                'os.makedirs', side_effect=OSError("Permission denied")
            ):
                with patch('os.path.exists', return_value=False):
                    # Should not raise
                    config = TelemetryConfig()

                    # Should operate with in-memory defaults
                    self.assertTrue(config.is_enabled())
                    self.assertTrue(len(config.installation_id) > 0)


class TestTelemetryConfigSingleton(unittest.TestCase):
    """Tests for singleton behavior."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._config_path = os.path.join(
            self._tmpdir, '.aws', 'amplify', 'telemetry.json'
        )
        # Redirect config_path for the whole test, not just the block that
        # constructs the config. Writes now happen on first use of
        # installation_id, which is often read after the `with patch(...)`
        # block has exited -- unpatched, that lands on the real
        # ~/.aws/amplify/telemetry.json and clobbers the developer's own.
        patcher = patch('os.path.expanduser', return_value=self._config_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        TelemetryConfig._reset()
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_get_instance_returns_same_object(self):
        """Singleton returns same instance."""
        with patch('os.path.expanduser', return_value=self._config_path):
            instance1 = TelemetryConfig.get_instance()
            instance2 = TelemetryConfig.get_instance()
            self.assertIs(instance1, instance2)

    def test_reset_clears_singleton(self):
        """_reset() clears singleton so next get_instance creates new."""
        with patch('os.path.expanduser', return_value=self._config_path):
            instance1 = TelemetryConfig.get_instance()
            TelemetryConfig._reset()
            instance2 = TelemetryConfig.get_instance()
            self.assertIsNot(instance1, instance2)


if __name__ == '__main__':
    unittest.main()
