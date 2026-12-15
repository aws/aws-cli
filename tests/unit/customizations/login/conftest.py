# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from argparse import Namespace
from unittest import mock

import botocore.session
import pytest
from botocore.utils import JSONFileCache, LoginCredentialsLoader

from awscli.customizations.login.login import LoginCommand
from awscli.customizations.login.utils import (
    CrossDeviceLoginTokenFetcher,
    SameDeviceLoginTokenFetcher,
)
from tests.unit.customizations.login.helpers import (
    LOGIN_MODULE,
    SESSION_ARN,
    make_access_token,
)

CONFIG_ENV_VARS = [
    'AWS_PROFILE',
    'AWS_DEFAULT_PROFILE',
    'AWS_REGION',
    'AWS_DEFAULT_REGION',
    'AWS_ENDPOINT_URL',
    'AWS_ENDPOINT_URL_SIGNIN',
    'AWS_IGNORE_CONFIGURED_ENDPOINT_URLS',
    'AWS_CA_BUNDLE',
    'AWS_ACCESS_KEY_ID',
    'AWS_SECRET_ACCESS_KEY',
    'AWS_SESSION_TOKEN',
]


@pytest.fixture
def aws_dir(tmp_path, monkeypatch):
    for name in CONFIG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    # The agent toolkit hint runs after a successful login
    monkeypatch.setenv('AWS_CLI_AGENT_TOOLKIT_HINT_DISABLED', 'true')
    # Never reach IMDS if a test resolves the credential chain
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')
    monkeypatch.setenv('HOME', str(tmp_path))
    # Windows expands ~ from USERPROFILE instead of HOME
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.setenv('AWS_CONFIG_FILE', str(tmp_path / 'config'))
    monkeypatch.setenv(
        'AWS_SHARED_CREDENTIALS_FILE', str(tmp_path / 'credentials')
    )
    return tmp_path


@pytest.fixture
def config_path(aws_dir):
    return aws_dir / 'config'


@pytest.fixture
def write_config(config_path):
    def write(content):
        config_path.write_text(content)

    return write


@pytest.fixture
def make_session(aws_dir, monkeypatch):
    def make(profile=None):
        if profile is not None:
            monkeypatch.setenv('AWS_PROFILE', profile)
        return botocore.session.get_session()

    return make


@pytest.fixture
def cache_dir(aws_dir):
    path = aws_dir / 'login-cache'
    path.mkdir()
    return path


@pytest.fixture
def tty():
    # is_stdin_a_tty has no injection point
    with mock.patch(f'{LOGIN_MODULE}.is_stdin_a_tty', return_value=True):
        yield


@pytest.fixture
def no_tty():
    with mock.patch(f'{LOGIN_MODULE}.is_stdin_a_tty', return_value=False):
        yield


@pytest.fixture
def no_callback_server():
    # Same-device login binds a local callback server, which can stall on a
    # reverse DNS lookup. fetch_token is faked, so the server is never used.
    with mock.patch(f'{LOGIN_MODULE}.AuthCodeFetcher'):
        yield


@pytest.fixture
def fetch_token(no_callback_server):
    # The token fetchers are built inside the command, so patch the method.
    # autospec passes the fetcher in, so tests can inspect how it was built.
    with mock.patch.object(
        SameDeviceLoginTokenFetcher, 'fetch_token', autospec=True
    ) as same_device:
        with mock.patch.object(
            CrossDeviceLoginTokenFetcher, 'fetch_token', autospec=True
        ) as cross_device:
            same_device.return_value = (make_access_token(), SESSION_ARN)
            cross_device.return_value = (make_access_token(), SESSION_ARN)
            yield Namespace(same_device=same_device, cross_device=cross_device)


@pytest.fixture
def home_region_token(fetch_token):
    fetch_token.same_device.return_value = (
        make_access_token(home_region='eu-north-1'),
        SESSION_ARN,
    )


@pytest.fixture
def run_login(make_session, cache_dir):
    def run(
        profile='mine',
        region='us-west-2',
        endpoint_url=None,
        remote=False,
        redirect_port=None,
        command_class=LoginCommand,
    ):
        token_loader = LoginCredentialsLoader(JSONFileCache(str(cache_dir)))
        command = command_class(make_session(profile), token_loader)
        parsed_args = Namespace(remote=remote, redirect_port=redirect_port)
        parsed_globals = Namespace(
            region=region, endpoint_url=endpoint_url, verify_ssl=None
        )
        return command._run_main(parsed_args, parsed_globals)

    return run
