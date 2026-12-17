# Copyright 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import argparse
import os
import stat
import tempfile
from unittest import mock

import pytest

from awscli.customizations.ec2instanceconnect.ssh import SshCommand
from awscli.customizations.exceptions import ConfigurationError
from tests.markers import skip_if_windows

INSTANCE_ID = 'i-0123456789abcdef0'
PRIVATE_KEY_BYTES = b'private-key-contents'


def _create_parsed_args(**overrides):
    parsed_args = argparse.Namespace(
        instance_id=INSTANCE_ID,
        instance_ip=None,
        private_key_file=None,
        os_user='ec2-user',
        ssh_port='22',
        local_forwarding=None,
        connection_type='direct',
        eice_options=None,
    )
    for key, value in overrides.items():
        setattr(parsed_args, key, value)
    return parsed_args


def _create_parsed_globals():
    return argparse.Namespace(
        region='us-west-2',
        verify_ssl=False,
        endpoint_url=None,
        profile=None,
        debug=False,
    )


@pytest.fixture
def session():
    session = mock.Mock()
    ec2_client = session.create_client.return_value
    ec2_client.describe_instances.return_value = {
        'Reservations': [
            {'Instances': [{'PrivateIpAddress': '10.0.0.1'}]},
        ],
    }
    return session


@pytest.fixture
def ssh_command(session):
    command = SshCommand(session)
    command._generate_and_upload_ssh_key = mock.Mock(
        return_value=PRIVATE_KEY_BYTES
    )
    command._ssh = mock.Mock(return_value=0)
    return command


def _capture_key_file_state(ssh_command, ssh_error=None):
    """Record the key file contents and permissions when ssh is invoked."""
    captured = {}

    def record_key_file(*args, **kwargs):
        key_file = args[5]
        captured['key_file'] = key_file
        captured['mode'] = stat.S_IMODE(os.stat(key_file).st_mode)
        with open(key_file, 'rb') as key_fd:
            captured['contents'] = key_fd.read()
        if ssh_error is not None:
            raise ssh_error
        return 0

    ssh_command._ssh.side_effect = record_key_file
    return captured


class TestSshCommand:
    def test_run_main_uses_mkstemp_for_generated_key_file(self, ssh_command):
        real_mkstemp = tempfile.mkstemp
        with mock.patch(
            'tempfile.mkstemp', side_effect=real_mkstemp
        ) as mock_mkstemp:
            with mock.patch('tempfile.TemporaryDirectory') as mock_tmp_dir:
                ssh_command._run_main(
                    _create_parsed_args(), _create_parsed_globals()
                )

        mock_mkstemp.assert_called_once_with()
        assert not mock_tmp_dir.called

    def test_run_main_generated_key_file_has_restrictive_permissions(
        self, ssh_command
    ):
        captured = _capture_key_file_state(ssh_command)

        ssh_command._run_main(_create_parsed_args(), _create_parsed_globals())

        assert captured['contents'] == PRIVATE_KEY_BYTES
        # The generated private key file must not be writable by anyone.
        assert captured['mode'] & 0o222 == 0
        assert not os.path.exists(captured['key_file'])

    @skip_if_windows
    def test_run_main_generated_key_file_owner_read_only(self, ssh_command):
        captured = _capture_key_file_state(ssh_command)

        ssh_command._run_main(_create_parsed_args(), _create_parsed_globals())

        assert captured['mode'] == 0o400

    def test_run_main_removes_generated_key_file_when_ssh_fails(
        self, ssh_command
    ):
        captured = _capture_key_file_state(
            ssh_command, ConfigurationError('ssh failed')
        )

        with pytest.raises(ConfigurationError):
            ssh_command._run_main(
                _create_parsed_args(), _create_parsed_globals()
            )

        assert not os.path.exists(captured['key_file'])

    def test_run_main_uses_provided_private_key_file(
        self, ssh_command, tmp_path
    ):
        provided_key_file = tmp_path / 'my-key.pem'
        provided_key_file.write_bytes(b'provided-key-contents')

        with mock.patch('tempfile.mkstemp') as mock_mkstemp:
            ssh_command._run_main(
                _create_parsed_args(private_key_file=str(provided_key_file)),
                _create_parsed_globals(),
            )

        mock_mkstemp.assert_not_called()
        assert not ssh_command._generate_and_upload_ssh_key.called
        assert ssh_command._ssh.call_args.args[5] == str(provided_key_file)
        assert provided_key_file.exists()

    def test_run_main_passes_expected_arguments_to_ssh(self, ssh_command):
        parsed_globals = _create_parsed_globals()

        ssh_command._run_main(_create_parsed_args(), parsed_globals)

        call_args = ssh_command._ssh.call_args.args
        assert call_args[:5] == (False, INSTANCE_ID, '22', 'ec2-user', None)
        # The generated key file is passed in the same position as before.
        assert os.path.isabs(call_args[5])
        assert call_args[6:] == (
            '10.0.0.1',
            None,
            None,
            None,
            parsed_globals,
        )
