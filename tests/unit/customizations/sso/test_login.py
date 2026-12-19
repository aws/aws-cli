# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import argparse
import hashlib
import json
import os
import re

import pytest
from botocore.exceptions import ClientError
from botocore.session import Session
from botocore.stub import Stubber

from awscli.customizations.exceptions import ParamValidationError
from awscli.customizations.sso import login as sso_login
from awscli.customizations.sso.login import LoginCommand

START_URL = 'https://example.awsapps.com/start'
SSO_REGION = 'us-west-2'
ACCESS_TOKEN = 'foo.token.string'
TIMESTAMP_PATTERN = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$')

LEGACY_CONFIG = (
    '[default]\n'
    f'sso_start_url = {START_URL}\n'
    f'sso_region = {SSO_REGION}\n'
    'sso_account_id = 012345678912\n'
    'sso_role_name = SSORole\n'
)
SESSION_CONFIG = (
    '[profile dev]\n'
    'sso_session = my-session\n'
    'sso_account_id = 012345678912\n'
    'sso_role_name = SSORole\n'
    '\n'
    '[sso-session my-session]\n'
    f'sso_start_url = {START_URL}\n'
    f'sso_region = {SSO_REGION}\n'
    'sso_registration_scopes = sso:account:access, extra:scope\n'
)


pytestmark = pytest.mark.usefixtures('isolated_aws_env')


class StubbedOIDCSession(Session):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.stubbers = []
        self.expected_register_params = None
        self.expected_authorization_url = None
        self.create_token_errors = []

    def create_client(self, *args, **kwargs):
        client = super().create_client(*args, **kwargs)
        stubber = Stubber(client)
        stubber.add_response(
            'register_client',
            {
                'clientId': 'device-client-id',
                'clientSecret': 'device-client-secret',
                'clientSecretExpiresAt': 4102444800,
            },
            expected_params=self.expected_register_params,
        )
        stubber.add_response(
            'start_device_authorization',
            {
                'deviceCode': 'foo-device-code',
                'userCode': 'foo',
                'verificationUri': 'https://sso.fake/device',
                'verificationUriComplete': 'https://sso.verify',
                'expiresIn': 600,
                'interval': 1,
            },
            expected_params=(
                {
                    'clientId': 'device-client-id',
                    'clientSecret': 'device-client-secret',
                    'startUrl': self.expected_authorization_url,
                }
                if self.expected_authorization_url
                else None
            ),
        )
        for error_code in self.create_token_errors:
            stubber.add_client_error('create_token', error_code)
        stubber.add_response(
            'create_token',
            {
                'accessToken': ACCESS_TOKEN,
                'tokenType': 'Bearer',
                'expiresIn': 28800,
            },
        )
        stubber.activate()
        self.stubbers.append(stubber)
        return client


@pytest.fixture
def token_cache_dir(tmp_path, monkeypatch):
    cache_dir = tmp_path / 'sso-cache'
    # do_sso_login builds its default cache from this module constant
    monkeypatch.setattr(
        'awscli.customizations.sso.utils.SSO_TOKEN_DIR', str(cache_dir)
    )
    return cache_dir


@pytest.fixture
def config_file(tmp_path):
    return tmp_path / 'config'


@pytest.fixture
def make_command(config_file, token_cache_dir):
    def _make(config_content, profile=None):
        config_file.write_text(config_content)
        session = StubbedOIDCSession()
        session.set_config_variable('config_file', str(config_file))
        if profile:
            session.set_config_variable('profile', profile)
        return LoginCommand(session)

    return _make


@pytest.fixture
def resolve_to(monkeypatch):
    # LoginCommand has no injection point for the start URL resolver
    calls = []

    def _patch(region=None, url=None):
        def _resolve(start_url, session, **kwargs):
            calls.append(kwargs)
            return url or start_url, region or kwargs['configured_region']

        monkeypatch.setattr(sso_login, 'resolve_start_url', _resolve)
        return calls

    return _patch


def run(command, verify_ssl=None, **overrides):
    parsed_args = argparse.Namespace(
        redirect_port=None,
        sso_session=None,
        no_browser=False,
        use_device_code=True,
    )
    for key, value in overrides.items():
        setattr(parsed_args, key, value)
    parsed_globals = argparse.Namespace(
        verify_ssl=verify_ssl, connect_timeout=None
    )
    return command._run_main(parsed_args, parsed_globals)


def read_cached_token(cache_dir, key):
    cache_name = hashlib.sha1(key.encode('utf-8')).hexdigest() + '.json'
    with open(os.path.join(str(cache_dir), cache_name)) as f:
        return json.load(f)


def test_login_caches_token_under_start_url_for_legacy_profile(
    make_command, token_cache_dir, capsys
):
    command = make_command(LEGACY_CONFIG)
    assert run(command) == 0
    token = read_cached_token(token_cache_dir, START_URL)
    assert token['accessToken'] == ACCESS_TOKEN
    assert token['startUrl'] == START_URL
    assert token['region'] == SSO_REGION
    assert TIMESTAMP_PATTERN.match(token['expiresAt'])
    assert (
        f'Successfully logged into Start URL: {START_URL}\n'
        in capsys.readouterr().out
    )


def test_login_caches_token_under_session_name_for_sso_session(
    make_command, token_cache_dir
):
    command = make_command(SESSION_CONFIG, profile='dev')
    assert run(command) == 0
    token = read_cached_token(token_cache_dir, 'my-session')
    assert token['accessToken'] == ACCESS_TOKEN
    assert token['startUrl'] == START_URL
    assert token['region'] == SSO_REGION
    assert not os.path.exists(
        os.path.join(
            str(token_cache_dir),
            hashlib.sha1(START_URL.encode('utf-8')).hexdigest() + '.json',
        )
    )


def test_login_with_explicit_sso_session_ignores_profile_session(
    make_command, token_cache_dir
):
    config = SESSION_CONFIG + (
        '\n[sso-session other]\n'
        'sso_start_url = https://other.awsapps.com/start\n'
        f'sso_region = {SSO_REGION}\n'
    )
    command = make_command(config, profile='dev')
    run(command, sso_session='other')
    token = read_cached_token(token_cache_dir, 'other')
    assert token['startUrl'] == 'https://other.awsapps.com/start'


def test_login_does_not_rewrite_config_when_region_is_unchanged(
    make_command, config_file, capsys
):
    command = make_command(LEGACY_CONFIG)
    run(command)
    assert config_file.read_text() == LEGACY_CONFIG
    assert 'SSO region updated' not in capsys.readouterr().out


def test_login_reports_region_update(make_command, resolve_to, capsys):
    resolve_to('eu-west-1')
    command = make_command(
        LEGACY_CONFIG.replace('[default]', '[profile p]'), profile='p'
    )
    run(command)
    assert 'SSO region updated to eu-west-1\n' in capsys.readouterr().out


def test_login_updates_sso_region_of_the_named_legacy_profile(
    make_command, config_file, resolve_to
):
    resolve_to('eu-west-1')
    config = LEGACY_CONFIG.replace('[default]', '[profile legacy]')
    command = make_command(config, profile='legacy')
    run(command)
    assert config_file.read_text() == config.replace(
        f'sso_region = {SSO_REGION}', 'sso_region = eu-west-1'
    )


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason='aws sso login writes sso_region to a new [profile default] that '
    'hides [default]; see https://github.com/aws/aws-cli/issues/11195',
)
def test_login_without_profile_updates_sso_region_in_default(
    make_command, config_file, resolve_to
):
    resolve_to('eu-west-1')
    command = make_command(LEGACY_CONFIG)
    run(command)
    assert '[profile default]' not in config_file.read_text()
    session = Session()
    session.set_config_variable('config_file', str(config_file))
    config = session.get_scoped_config()
    assert config['sso_region'] == 'eu-west-1'
    assert config['sso_start_url'] == START_URL


def test_login_updates_sso_region_of_the_sso_session_section(
    make_command, config_file, resolve_to
):
    resolve_to('eu-west-1')
    command = make_command(SESSION_CONFIG, profile='dev')
    run(command)
    assert config_file.read_text() == SESSION_CONFIG.replace(
        f'sso_region = {SSO_REGION}', 'sso_region = eu-west-1'
    )


def test_login_does_not_write_region_when_login_fails(
    make_command, config_file, resolve_to
):
    resolve_to('eu-west-1')
    command = make_command(LEGACY_CONFIG)
    command._session.create_token_errors = ['AccessDeniedException']
    with pytest.raises(ClientError):
        run(command)
    assert config_file.read_text() == LEGACY_CONFIG


def test_login_registers_client_with_configured_scopes_and_name(
    make_command,
):
    command = make_command(SESSION_CONFIG, profile='dev')
    command._session.expected_register_params = {
        'clientName': 'botocore-client-my-session',
        'clientType': 'public',
        'scopes': ['sso:account:access', 'extra:scope'],
    }
    run(command)
    command._session.stubbers[0].assert_no_pending_responses()


def test_login_uses_ca_bundle_from_config_when_verify_ssl_is_unset(
    make_command, resolve_to
):
    calls = resolve_to()
    command = make_command(LEGACY_CONFIG + 'ca_bundle = /path/to/bundle\n')
    run(command)
    assert calls[0]['verify'] == '/path/to/bundle'


def test_login_prefers_verify_ssl_from_command_line(make_command, resolve_to):
    calls = resolve_to()
    command = make_command(LEGACY_CONFIG + 'ca_bundle = /path/to/bundle\n')
    run(command, verify_ssl=False)
    assert calls[0]['verify'] is False


def test_login_with_no_browser_prints_url_and_caches_token(
    make_command, token_cache_dir, capsys
):
    command = make_command(LEGACY_CONFIG)
    command._session.create_token_errors = ['AuthorizationPendingException']
    assert run(command, no_browser=True) == 0
    out = capsys.readouterr().out
    assert 'Browser will not be automatically opened.' in out
    assert 'https://sso.fake/device' in out
    assert read_cached_token(token_cache_dir, START_URL)['accessToken']


def test_login_rejects_invalid_redirect_port_before_reading_config(
    make_command,
):
    command = make_command('')
    with pytest.raises(ParamValidationError, match='--redirect-port'):
        run(command, redirect_port=70000)


def test_login_authorizes_resolved_url_but_caches_under_configured_url(
    make_command, token_cache_dir, resolve_to
):
    vanity_url = 'https://corp.example.com/start'
    resolved = 'https://d-123.awsapps.com/start'
    resolve_to(SSO_REGION, url=resolved)
    command = make_command(LEGACY_CONFIG.replace(START_URL, vanity_url))
    command._session.expected_authorization_url = resolved
    run(command)
    command._session.stubbers[0].assert_no_pending_responses()
    token = read_cached_token(token_cache_dir, vanity_url)
    assert token['startUrl'] == vanity_url
