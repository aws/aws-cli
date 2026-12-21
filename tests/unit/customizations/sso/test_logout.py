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
import json

import pytest
from botocore.session import Session
from botocore.stub import Stubber

from awscli.customizations.sso import logout as sso_logout
from awscli.customizations.sso.logout import (
    BaseCredentialSweeper,
    LogoutCommand,
    SSOCredentialSweeper,
    SSOTokenSweeper,
)

ACCESS_TOKEN = 'foo.token.string'


pytestmark = pytest.mark.usefixtures('isolated_aws_env')


class RecordingSession(Session):
    def __init__(self, token_dir, logout_error=None):
        super().__init__()
        self._token_dir = token_dir
        self._logout_error = logout_error
        self.clients = []
        self.logout_calls = []

    def create_client(self, service_name, **kwargs):
        client = super().create_client(service_name, **kwargs)
        stubber = Stubber(client)
        stubber.activate()
        self.clients.append((service_name, kwargs, stubber))
        if self._logout_error:
            stubber.add_client_error('logout', self._logout_error)
        else:
            stubber.add_response('logout', {})
        client.meta.events.register(
            'before-parameter-build.sso.Logout', self._record_logout
        )
        return client

    def _record_logout(self, params, **kwargs):
        self.logout_calls.append(
            {
                'token': params['accessToken'],
                'files_at_call': sorted(
                    p.name for p in self._token_dir.iterdir()
                ),
            }
        )


def write_json(path, contents):
    path.write_text(json.dumps(contents))
    return path


def token_contents(region='us-west-2'):
    contents = {
        'startUrl': 'https://example.awsapps.com/start',
        'expiresAt': '2030-01-01T00:00:00Z',
        'accessToken': ACCESS_TOKEN,
    }
    if region:
        contents['region'] = region
    return contents


def credential_contents(provider_type='sso'):
    contents = {
        'Credentials': {
            'AccessKeyId': 'access-key',
            'SecretAccessKey': 'secret-key',
            'SessionToken': 'session-token',
            'Expiration': '2030-01-01T00:00:00Z',
        },
    }
    if provider_type:
        contents['ProviderType'] = provider_type
    return contents


@pytest.fixture
def token_dir(tmp_path):
    path = tmp_path / 'sso-cache'
    path.mkdir()
    return path


@pytest.fixture
def creds_dir(tmp_path):
    path = tmp_path / 'cli-cache'
    path.mkdir()
    return path


@pytest.fixture
def parsed_globals():
    return argparse.Namespace(verify_ssl=None)


def test_logout_deletes_sso_tokens_and_sso_credentials(
    token_dir, creds_dir, parsed_globals, monkeypatch
):
    # The command reads its cache locations from module constants
    monkeypatch.setattr(sso_logout, 'SSO_TOKEN_DIR', str(token_dir))
    monkeypatch.setattr(sso_logout, 'AWS_CREDS_CACHE_DIR', str(creds_dir))
    token = write_json(token_dir / 'token.json', token_contents())
    creds = write_json(creds_dir / 'sso-creds.json', credential_contents())
    other_creds = write_json(
        creds_dir / 'assume-role.json', credential_contents(None)
    )
    session = RecordingSession(token_dir)

    command = LogoutCommand(session)
    assert command._run_main(argparse.Namespace(), parsed_globals) == 0

    assert not token.exists()
    assert not creds.exists()
    assert other_creds.exists()


def test_logout_succeeds_when_cache_directories_do_not_exist(
    tmp_path, parsed_globals, monkeypatch
):
    monkeypatch.setattr(sso_logout, 'SSO_TOKEN_DIR', str(tmp_path / 'no-sso'))
    monkeypatch.setattr(
        sso_logout, 'AWS_CREDS_CACHE_DIR', str(tmp_path / 'no-cli')
    )
    command = LogoutCommand(RecordingSession(tmp_path))
    assert command._run_main(argparse.Namespace(), parsed_globals) == 0


def test_token_sweeper_calls_logout_api_before_deleting_the_token(
    token_dir, parsed_globals
):
    token = write_json(token_dir / 'token.json', token_contents('eu-west-1'))
    session = RecordingSession(token_dir)

    SSOTokenSweeper(session, parsed_globals).delete_credentials(str(token_dir))

    assert session.logout_calls == [
        {'token': ACCESS_TOKEN, 'files_at_call': ['token.json']}
    ]
    [(service, kwargs, stubber)] = session.clients
    assert service == 'sso'
    assert kwargs['region_name'] == 'eu-west-1'
    assert kwargs['verify'] is None
    stubber.assert_no_pending_responses()
    assert not token.exists()


def test_token_sweeper_passes_verify_ssl_to_the_client(token_dir):
    write_json(token_dir / 'token.json', token_contents())
    session = RecordingSession(token_dir)
    parsed_globals = argparse.Namespace(verify_ssl=False)
    SSOTokenSweeper(session, parsed_globals).delete_credentials(str(token_dir))
    assert session.clients[0][1]['verify'] is False


def test_token_sweeper_deletes_token_without_region_without_api_call(
    token_dir, parsed_globals
):
    token = write_json(token_dir / 'token.json', token_contents(region=None))
    session = RecordingSession(token_dir)
    SSOTokenSweeper(session, parsed_globals).delete_credentials(str(token_dir))
    assert session.clients == []
    assert not token.exists()


def test_token_sweeper_deletes_token_when_logout_api_fails(
    token_dir, parsed_globals
):
    token = write_json(token_dir / 'token.json', token_contents())
    session = RecordingSession(token_dir, logout_error='UnauthorizedException')
    SSOTokenSweeper(session, parsed_globals).delete_credentials(str(token_dir))
    assert not token.exists()
    assert len(session.logout_calls) == 1
    session.clients[0][2].assert_no_pending_responses()


def test_token_sweeper_keeps_files_that_are_not_sso_tokens(
    token_dir, parsed_globals
):
    registration = write_json(
        token_dir / 'registration.json',
        {'clientId': 'id', 'clientSecret': 'secret', 'region': 'us-west-2'},
    )
    not_json = token_dir / 'notes.json'
    not_json.write_text('{not json')
    empty = token_dir / 'empty.json'
    empty.write_text('')
    token = write_json(token_dir / 'token.json', token_contents())
    session = RecordingSession(token_dir)

    SSOTokenSweeper(session, parsed_globals).delete_credentials(str(token_dir))

    assert not token.exists()
    assert registration.exists()
    assert not_json.read_text() == '{not json'
    assert empty.exists()
    assert len(session.logout_calls) == 1


def test_token_sweeper_ignores_missing_directory(tmp_path, parsed_globals):
    session = RecordingSession(tmp_path)
    SSOTokenSweeper(session, parsed_globals).delete_credentials(
        str(tmp_path / 'missing')
    )
    assert session.clients == []


def test_credential_sweeper_deletes_only_sso_provider_credentials(creds_dir):
    sso = write_json(creds_dir / 'sso.json', credential_contents('sso'))
    other_provider = write_json(
        creds_dir / 'other.json', credential_contents('assume-role')
    )
    no_provider = write_json(
        creds_dir / 'none.json', credential_contents(None)
    )
    invalid = creds_dir / 'invalid.json'
    invalid.write_text('not json')

    SSOCredentialSweeper().delete_credentials(str(creds_dir))

    assert not sso.exists()
    assert other_provider.exists()
    assert no_provider.exists()
    assert invalid.exists()


def test_credential_sweeper_does_not_treat_sso_tokens_as_credentials(
    creds_dir,
):
    token = write_json(creds_dir / 'token.json', token_contents())
    SSOCredentialSweeper().delete_credentials(str(creds_dir))
    assert token.exists()


def test_base_sweeper_requires_subclass_to_decide_what_to_delete(creds_dir):
    write_json(creds_dir / 'file.json', {'a': 'b'})
    with pytest.raises(NotImplementedError):
        BaseCredentialSweeper().delete_credentials(str(creds_dir))


def test_base_sweeper_deletes_nothing_when_subclass_declines(creds_dir):
    class KeepAll(BaseCredentialSweeper):
        def _should_delete(self, contents):
            return False

    path = write_json(creds_dir / 'file.json', {'a': 'b'})
    KeepAll().delete_credentials(str(creds_dir))
    assert path.exists()
