# Copyright 2015 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.

import stat
import subprocess
from argparse import Namespace

from awscli.customizations.codedeploy.systems import RHEL, Ubuntu, Windows
from awscli.testutils import mock, unittest


class _FakeProcess:
    """Popen stand-in that mimics the real text versus bytes behaviour."""

    def __init__(self, returncode, stdout, stderr, text_mode):
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self._text_mode = text_mode

    def communicate(self):
        if self._text_mode:
            return self._stdout, self._stderr
        return self._stdout.encode(), self._stderr.encode()


def _popen_side_effect(*results):
    """Return a Popen replacement that yields the given (rc, out, err)."""
    pending = list(results)

    def popen(*args, **kwargs):
        returncode, stdout, stderr = pending.pop(0)
        text_mode = bool(
            kwargs.get('text') or kwargs.get('universal_newlines')
        )
        return _FakeProcess(returncode, stdout, stderr, text_mode)

    return popen


class TestWindows(unittest.TestCase):
    def setUp(self):
        self.popen_patcher = mock.patch('subprocess.Popen')
        self.popen = self.popen_patcher.start()

        self.check_call_patcher = mock.patch('subprocess.check_call')
        self.check_call = self.check_call_patcher.start()

        self.open_patcher = mock.patch(
            'awscli.customizations.codedeploy.systems.open',
            mock.mock_open(),
            create=True,
        )
        self.open = self.open_patcher.start()

        self.config_dir = r'C:\ProgramData\Amazon\CodeDeploy'
        self.parent_dir = r'C:\ProgramData\Amazon'
        self.config_file = 'conf.onpremises.yml'
        self.config_path = rf'{self.config_dir}\{self.config_file}'
        self.installer = 'codedeploy-agent.msi'
        self.bucket = 'bucket'
        self.key = 'key'
        self.region = 'us-east-1'

        self.body = 'install-script'
        self.reader = mock.MagicMock()
        self.reader.read.return_value = self.body
        self.s3 = mock.MagicMock()
        self.s3.get_object.return_value = {'Body': self.reader}

        self.session = mock.MagicMock()
        self.session.create_client.return_value = self.s3

        self.params = Namespace()
        self.params.session = self.session
        self.params.region = self.region
        self.params.bucket = self.bucket
        self.params.key = self.key

        self.windows = Windows(self.params)

    def tearDown(self):
        self.popen_patcher.stop()
        self.check_call_patcher.stop()
        self.open_patcher.stop()

    def test_config_dir(self):
        self.assertEqual(self.config_dir, self.windows.CONFIG_DIR)

    def test_config_file(self):
        self.assertEqual(self.config_file, self.windows.CONFIG_FILE)

    def test_config_path(self):
        self.assertEqual(self.config_path, self.windows.CONFIG_PATH)

    def test_installer(self):
        self.assertEqual(self.installer, self.windows.INSTALLER)

    def test_recreates_config_file(self):
        self.assertTrue(self.windows.RECREATE_CONFIG_FILE)

    def _patch_create(self):
        module = 'awscli.customizations.codedeploy.systems.'
        patchers = {
            'secure': mock.patch.object(Windows, '_secure_config_dir'),
            'chmod': mock.patch(module + 'os.chmod'),
            'remove': mock.patch(module + 'os.remove'),
            'create': mock.patch(
                module + '_create_windows_file', return_value=4
            ),
        }
        mocks = {}
        for name, patcher in patchers.items():
            mocks[name] = patcher.start()
            self.addCleanup(patcher.stop)
        return mocks

    def test_create_config_file_replaces_existing_file(self):
        mocks = self._patch_create()
        calls = mock.Mock()
        for name, m in mocks.items():
            calls.attach_mock(m, name)
        self.assertEqual(self.windows.create_config_file(), 4)
        self.assertEqual(
            calls.mock_calls,
            [
                mock.call.secure(),
                mock.call.chmod(self.config_path, stat.S_IWRITE),
                mock.call.remove(self.config_path),
                mock.call.create(
                    self.config_path, 'D:P(A;;FA;;;SY)(A;;FA;;;BA)'
                ),
            ],
        )

    def test_create_config_file_handles_missing_file(self):
        mocks = self._patch_create()
        mocks['chmod'].side_effect = FileNotFoundError()
        self.assertEqual(self.windows.create_config_file(), 4)
        self.assertFalse(mocks['remove'].called)
        self.assertTrue(mocks['create'].called)

    def test_create_config_file_explains_file_in_use(self):
        mocks = self._patch_create()
        mocks['remove'].side_effect = PermissionError(
            13, 'The process cannot access the file'
        )
        with self.assertRaisesRegex(
            RuntimeError, 'Make sure no other process has the file open'
        ):
            self.windows.create_config_file()
        self.assertFalse(mocks['create'].called)

    def test_create_config_file_raises_on_create_failure(self):
        mocks = self._patch_create()
        mocks['create'].side_effect = OSError(80, 'The file exists')
        with self.assertRaisesRegex(RuntimeError, 'Failed to create'):
            self.windows.create_config_file()

    def _patch_secure(self, created=False, reparse_tag=0, owners=None):
        module = 'awscli.customizations.codedeploy.systems.'
        # The user running install, as returned by _get_windows_user_sid.
        self.user_sid = 'S-1-5-21-1-2-3-500'
        owners = owners or {}
        patchers = {
            'makedirs': mock.patch(module + '_makedirs'),
            'reparse_tag': mock.patch(
                module + '_get_windows_reparse_tag', return_value=reparse_tag
            ),
            'owner': mock.patch(
                module + '_get_windows_owner_sid',
                side_effect=lambda path: owners.get(path, 'S-1-5-32-544'),
            ),
            'user': mock.patch(
                module + '_get_windows_user_sid', return_value=self.user_sid
            ),
            'create': mock.patch(
                module + '_create_windows_directory', return_value=created
            ),
            'set': mock.patch(module + '_set_windows_security_descriptor'),
        }
        mocks = {}
        for name, patcher in patchers.items():
            mocks[name] = patcher.start()
            self.addCleanup(patcher.stop)
        return mocks

    def test_secure_config_dir_creates_a_new_dir_with_its_acl(self):
        mocks = self._patch_secure(created=True)
        self.windows._secure_config_dir()
        mocks['makedirs'].assert_called_with(self.parent_dir)
        mocks['owner'].assert_called_once_with(self.parent_dir)
        mocks['create'].assert_called_with(
            self.config_dir, 'O:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)'
        )
        # A new directory already has the descriptor, so it is not set again.
        self.assertFalse(mocks['set'].called)

    def test_secure_config_dir_restricts_an_existing_dir(self):
        mocks = self._patch_secure()
        self.windows._secure_config_dir()
        mocks['owner'].assert_called_with(self.config_dir)
        mocks['set'].assert_called_with(
            self.config_dir, 'O:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)'
        )

    def test_secure_config_dir_accepts_trusted_owners(self):
        for owner in ('S-1-5-18', 'S-1-5-32-544', 'S-1-5-21-1-2-3-500'):
            with self.subTest(owner=owner):
                mocks = self._patch_secure(
                    owners={self.parent_dir: owner, self.config_dir: owner}
                )
                self.windows._secure_config_dir()
                self.assertTrue(mocks['set'].called)

    def test_secure_config_dir_rejects_a_dir_another_user_owns(self):
        # A user who created the directory keeps a handle's access after its
        # owner and ACL change, so it is not restricted in place.
        mocks = self._patch_secure(
            owners={self.config_dir: 'S-1-5-21-1-2-3-1001'}
        )
        with self.assertRaisesRegex(
            RuntimeError, 'is owned by S-1-5-21-1-2-3-1001'
        ):
            self.windows._secure_config_dir()
        self.assertFalse(mocks['set'].called)

    def test_secure_config_dir_rejects_a_parent_another_user_owns(self):
        mocks = self._patch_secure(
            owners={self.parent_dir: 'S-1-5-21-1-2-3-1001'}
        )
        with self.assertRaisesRegex(
            RuntimeError, 'is owned by S-1-5-21-1-2-3-1001'
        ):
            self.windows._secure_config_dir()
        self.assertFalse(mocks['create'].called)
        self.assertFalse(mocks['set'].called)

    def test_secure_config_dir_rejects_a_link(self):
        # IO_REPARSE_TAG_MOUNT_POINT, the tag of a directory junction.
        mocks = self._patch_secure(reparse_tag=0xA0000003)
        with self.assertRaisesRegex(
            RuntimeError, 'is a link to another location'
        ):
            self.windows._secure_config_dir()
        self.assertFalse(mocks['create'].called)
        self.assertFalse(mocks['set'].called)

    def test_secure_config_dir_raises_on_failure(self):
        mocks = self._patch_secure()
        mocks['set'].side_effect = OSError(5, 'Access is denied')
        with self.assertRaisesRegex(
            RuntimeError, 'Failed to restrict permissions'
        ):
            self.windows._secure_config_dir()

    def test_secure_config_dir_raises_if_dir_cannot_be_created(self):
        mocks = self._patch_secure()
        mocks['create'].side_effect = OSError(5, 'Access is denied')
        with self.assertRaisesRegex(
            RuntimeError, 'Failed to restrict permissions'
        ):
            self.windows._secure_config_dir()
        self.assertFalse(mocks['set'].called)

    def test_install(self):
        process = mock.MagicMock()
        process.communicate.side_effect = [('', ''), ('Running', '')]
        process.returncode = 0
        self.popen.return_value = process
        self.windows.install(self.params)
        self.popen.assert_has_calls(
            [
                mock.call(
                    [
                        'powershell.exe',
                        '-Command',
                        'Stop-Service',
                        '-Name',
                        'codedeployagent',
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ),
                mock.call().communicate(),
                mock.call(
                    [
                        'powershell.exe',
                        '-Command',
                        'Get-Service',
                        '-Name',
                        'codedeployagent',
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ),
                mock.call().communicate(),
            ]
        )
        self.check_call.assert_has_calls(
            [
                mock.call(
                    [
                        rf'.\{self.installer}',
                        '/quiet',
                        '/l',
                        r'.\codedeploy-agent-install-log.txt',
                    ],
                    shell=True,
                ),
                mock.call(
                    [
                        'powershell.exe',
                        '-Command',
                        'Restart-Service',
                        '-Name',
                        'codedeployagent',
                    ]
                ),
            ]
        )
        self.open.assert_called_with(self.installer, 'wb')
        self.open().write.assert_called_with(self.body)

    def test_uninstall(self):
        process = mock.MagicMock()
        process.communicate.side_effect = [('', ''), ('', '')]
        process.returncode = 0
        self.popen.return_value = process
        self.windows.uninstall(self.params)
        self.popen.assert_has_calls(
            [
                mock.call(
                    [
                        'powershell.exe',
                        '-Command',
                        'Stop-Service',
                        '-Name',
                        'codedeployagent',
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ),
                mock.call().communicate(),
                mock.call(
                    [
                        'wmic',
                        'product',
                        'where',
                        'name="CodeDeploy Host Agent"',
                        'call',
                        'uninstall',
                        '/nointeractive',
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ),
                mock.call().communicate(),
            ]
        )

    def test_install_tolerates_missing_service(self):
        self.popen.side_effect = _popen_side_effect(
            (
                1,
                '',
                "Cannot find any service with service name 'codedeployagent'",
            ),
            (0, 'Running  codedeployagent', ''),
        )

        self.windows.install(self.params)

        self.assertEqual(self.popen.call_count, 2)

    def test_install_fails_when_agent_is_not_running(self):
        self.popen.side_effect = _popen_side_effect(
            (0, '', ''),
            (0, 'Stopped  codedeployagent', ''),
        )

        with self.assertRaisesRegex(
            RuntimeError, 'did not start after installation'
        ):
            self.windows.install(self.params)

    def test_uninstall_tolerates_missing_service(self):
        self.popen.side_effect = _popen_side_effect(
            (
                1,
                '',
                "Cannot find any service with service name 'codedeployagent'",
            ),
        )

        self.windows.uninstall(self.params)

        # The agent was never installed, so there is nothing to remove.
        self.assertEqual(self.popen.call_count, 1)


class TestLinux(unittest.TestCase):
    def setUp(self):
        self.popen_patcher = mock.patch('subprocess.Popen')
        self.popen = self.popen_patcher.start()

        self.check_call_patcher = mock.patch('subprocess.check_call')
        self.check_call = self.check_call_patcher.start()

        self.open_patcher = mock.patch(
            'awscli.customizations.codedeploy.systems.open',
            mock.mock_open(),
            create=True,
        )
        self.open = self.open_patcher.start()

        self.environ_patcher = mock.patch('os.environ')
        self.environ = self.environ_patcher.start()
        self.environ.copy.return_value = dict()

        self.config_dir = '/etc/codedeploy-agent/conf'
        self.config_file = 'codedeploy.onpremises.yml'
        self.config_path = f'{self.config_dir}/{self.config_file}'
        self.installer = 'install'
        self.bucket = 'bucket'
        self.key = 'key'
        self.region = 'us-east-1'

        self.access_key_id = 'ACCESSKEYID'
        self.secret_access_key = 'SECRETACCESSKEY'
        self.session_token = 'SESSION_TOKEN'
        self.credentials = mock.MagicMock()
        self.credentials.access_key = self.access_key_id
        self.credentials.secret_key = self.secret_access_key
        self.credentials.token = self.session_token

        self.environment = dict(
            {
                'AWS_REGION': self.region,
                'AWS_ACCESS_KEY_ID': self.access_key_id,
                'AWS_SECRET_ACCESS_KEY': self.secret_access_key,
                'AWS_SESSION_TOKEN': self.session_token,
            }
        )

        self.body = 'install-script'
        self.reader = mock.MagicMock()
        self.reader.read.return_value = self.body
        self.s3 = mock.MagicMock()
        self.s3.get_object.return_value = {'Body': self.reader}

        self.session = mock.MagicMock()
        self.session.create_client.return_value = self.s3
        self.session.get_credentials.return_value = self.credentials

        self.params = Namespace()
        self.params.session = self.session
        self.params.region = self.region
        self.params.bucket = self.bucket
        self.params.key = self.key

    def tearDown(self):
        self.popen_patcher.stop()
        self.check_call_patcher.stop()
        self.open_patcher.stop()
        self.environ_patcher.stop()


class TestUbuntu(TestLinux):
    def setUp(self):
        super(self.__class__, self).setUp()
        self.ubuntu = Ubuntu(self.params)

    def test_config_dir(self):
        self.assertEqual(self.config_dir, self.ubuntu.CONFIG_DIR)

    def test_config_file(self):
        self.assertEqual(self.config_file, self.ubuntu.CONFIG_FILE)

    def test_config_path(self):
        self.assertEqual(self.config_path, self.ubuntu.CONFIG_PATH)

    def test_installer(self):
        self.assertEqual(self.installer, self.ubuntu.INSTALLER)

    def test_does_not_recreate_config_file(self):
        self.assertFalse(self.ubuntu.RECREATE_CONFIG_FILE)

    @mock.patch('os.geteuid', create=True)
    def test_validate_administrator_throws(self, geteuid):
        geteuid.return_value = 1
        with self.assertRaisesRegex(
            RuntimeError, 'You must run this command as sudo.'
        ):
            self.ubuntu.validate_administrator()

    def test_install(self):
        process = mock.MagicMock()
        process.communicate.return_value = ('', '')
        process.returncode = 0
        self.popen.return_value = process
        self.ubuntu.install(self.params)
        self.popen.assert_has_calls(
            [
                mock.call(
                    ['service', 'codedeploy-agent', 'stop'],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ),
                mock.call().communicate(),
            ]
        )
        self.check_call.assert_has_calls(
            [
                mock.call(['apt-get', '-y', 'update']),
                mock.call(['apt-get', '-y', 'install', 'ruby2.0']),
                mock.call(['chmod', '+x', f'./{self.installer}']),
                mock.call(
                    [f'./{self.installer}', 'auto'], env=self.environment
                ),
            ]
        )
        self.open.assert_called_with(self.installer, 'wb')
        self.open().write.assert_called_with(self.body)

    def test_uninstall(self):
        process = mock.MagicMock()
        process.communicate.return_value = ('', '')
        process.returncode = 0
        self.popen.return_value = process
        self.ubuntu.uninstall(self.params)
        self.popen.assert_has_calls(
            [
                mock.call(
                    ['service', 'codedeploy-agent', 'stop'],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ),
                mock.call().communicate(),
            ]
        )
        self.check_call.assert_has_calls(
            [mock.call(['dpkg', '-r', 'codedeploy-agent'])]
        )

    def test_stop_agent_tolerates_missing_service(self):
        self.popen.side_effect = _popen_side_effect(
            (1, '', 'codedeploy-agent: unrecognized service'),
        )

        process = self.ubuntu._stop_agent(self.params)

        self.assertEqual(process.returncode, 1)
        self.popen.assert_called_once_with(
            ['service', 'codedeploy-agent', 'stop'],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def test_stop_agent_raises_on_other_failure(self):
        self.popen.side_effect = _popen_side_effect(
            (1, '', 'Failed to stop codedeploy-agent: Access denied'),
        )

        with self.assertRaisesRegex(
            RuntimeError, 'Failed to stop the AWS CodeDeploy Agent'
        ):
            self.ubuntu._stop_agent(self.params)


class TestRHEL(TestLinux):
    def setUp(self):
        super(self.__class__, self).setUp()
        self.rhel = RHEL(self.params)

    def test_config_dir(self):
        self.assertEqual(self.config_dir, self.rhel.CONFIG_DIR)

    def test_config_file(self):
        self.assertEqual(self.config_file, self.rhel.CONFIG_FILE)

    def test_config_path(self):
        self.assertEqual(self.config_path, self.rhel.CONFIG_PATH)

    def test_installer(self):
        self.assertEqual(self.installer, self.rhel.INSTALLER)

    @mock.patch('os.geteuid', create=True)
    def test_validate_administrator_throws(self, geteuid):
        geteuid.return_value = 1
        with self.assertRaisesRegex(
            RuntimeError, 'You must run this command as sudo.'
        ):
            self.rhel.validate_administrator()

    def test_install(self):
        process = mock.MagicMock()
        process.communicate.return_value = ('', '')
        process.returncode = 0
        self.popen.return_value = process
        self.rhel.install(self.params)
        self.popen.assert_has_calls(
            [
                mock.call(
                    ['service', 'codedeploy-agent', 'stop'],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ),
                mock.call().communicate(),
            ]
        )
        self.check_call.assert_has_calls(
            [
                mock.call(['yum', '-y', 'install', 'ruby']),
                mock.call(['chmod', '+x', f'./{self.installer}']),
                mock.call(
                    [f'./{self.installer}', 'auto'], env=self.environment
                ),
            ]
        )
        self.open.assert_called_with(self.installer, 'wb')
        self.open().write.assert_called_with(self.body)

    def test_uninstall(self):
        process = mock.MagicMock()
        process.communicate.return_value = ('', '')
        process.returncode = 0
        self.popen.return_value = process
        self.rhel.uninstall(self.params)
        self.popen.assert_has_calls(
            [
                mock.call(
                    ['service', 'codedeploy-agent', 'stop'],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ),
                mock.call().communicate(),
            ]
        )
        self.check_call.assert_has_calls(
            [mock.call(['yum', '-y', 'erase', 'codedeploy-agent'])]
        )

    def test_stop_agent_tolerates_missing_service(self):
        self.popen.side_effect = _popen_side_effect(
            (
                1,
                '',
                'Redirecting to /bin/systemctl stop  codedeploy-agent.service',
            ),
        )

        process = self.rhel._stop_agent(self.params)

        self.assertEqual(process.returncode, 1)


if __name__ == "__main__":
    unittest.main()
