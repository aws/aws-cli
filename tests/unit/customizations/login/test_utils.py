# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import base64
import datetime
from unittest import mock

import pytest
from botocore.utils import (
    JSONFileCache,
    LoginCredentialsLoader,
    generate_login_cache_key,
)
from dateutil.tz import tzutc

from awscli.botocore.exceptions import (
    ClientError,
    LoginAuthorizationCodeError,
    LoginInsufficientPermissions,
)
from awscli.customizations.login.utils import (
    BaseLoginTokenFetcher,
    CrossDeviceLoginTokenFetcher,
    SameDeviceLoginTokenFetcher,
    decode_id_token_payload,
)
from tests.unit.customizations.login.helpers import make_id_token

ID_TOKEN = (
    'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJhcm46YXdzOnN0czo6MDEyMzQ1'
    'Njc4OTAxOmFzc3VtZWQtcm9sZS9BZG1pbi9hZG1pbiIsImF1ZCI6ImFybjphd3M6c2lnbmluO'
    'jo6Y2xpL3NhbWUtZGV2aWNlIiwiaXNzIjoiaHR0cHM6Ly9zaWduaW4uYXdzLmFtYXpvbi5jb2'
    '0vc2lnbmluIiwic2Vzc2lvbl9hcm4iOiJhcm46YXdzOnN0czo6MDEyMzQ1Njc4OTAxOmFzc3V'
    'tZWQtcm9sZS9BZG1pbi9hZG1pbiIsImV4cCI6MTc2MTA5OTMxMCwiaWF0IjoxNzYxMDk4NDEw'
    'fQ.kiIJ6sOFm_keeapxWtB6u5oV-sCEoNsA4vortcNW6U4'
)

EXPECTED_DPOP_KEY = (
    '-----BEGIN EC PRIVATE KEY-----\n'
    'MHcCAQEEIHjt7c+VnkIkN6RW7QgZPFNLb/9AZEhqSYYMtwrlLb3WoAoGCCqGSM49\n'
    'AwEHoUQDQgAEv2FjRpMtADMZ4zoZxshV9chEkembgzZnXSUNe+DA8dKqXN/7qTcZ\n'
    'jYJHKIi+Rn88zUGqCJo3DWF/X+ufVfdU2g==\n'
    '-----END EC PRIVATE KEY-----\n'
)

TOKEN_RESPONSE = {
    'tokenOutput': {
        'accessToken': {
            'accessKeyId': 'access_key',
            'secretAccessKey': 'secret_access_key',
            'sessionToken': 'session_token',
        },
        'tokenType': 'aws_sigv4',
        'idToken': ID_TOKEN,
        'refreshToken': 'refresh_token',
        'expiresIn': 3600,
    }
}
UTC_NOW = datetime.datetime(2025, 9, 1, 17, 39, 33, tzinfo=tzutc())

EXPECTED_TOKEN = {
    'accessToken': {
        'accessKeyId': 'access_key',
        'secretAccessKey': 'secret_access_key',
        'sessionToken': 'session_token',
        'expiresAt': '2025-09-01T18:39:33Z',
        'accountId': '012345678901',
    },
    'tokenType': 'aws_sigv4',
    'idToken': ID_TOKEN,
    'clientId': 'arn:aws:signin:::devtools/same-device',
    'refreshToken': 'refresh_token',
    'dpopKey': EXPECTED_DPOP_KEY,
}


def fake_get_base_sign_in_uri(client):
    return 'https://foobar'


@pytest.fixture
def mock_client():
    mock_client = mock.Mock()
    mock_client.create_o_auth2_token.return_value = TOKEN_RESPONSE
    return mock_client


@pytest.fixture
def mock_auth_code_fetcher():
    return mock.Mock()


@pytest.fixture
def mock_on_pending_auth():
    return mock.Mock()


@pytest.fixture
def mock_same_device_fetcher(
    mock_client, mock_auth_code_fetcher, mock_on_pending_auth, private_key
):
    with mock.patch(
        'awscli.customizations.login.utils.secrets.choice', return_value='a'
    ):
        fetcher = SameDeviceLoginTokenFetcher(
            mock_client,
            mock_auth_code_fetcher,
            mock_on_pending_auth,
            private_key,
            base_uri_builder=fake_get_base_sign_in_uri,
        )

    return fetcher


@pytest.fixture
def mock_cross_device_fetcher(mock_client, mock_on_pending_auth, private_key):
    with mock.patch(
        'awscli.customizations.login.utils.secrets.choice', return_value='a'
    ):
        fetcher = CrossDeviceLoginTokenFetcher(
            mock_client,
            mock_on_pending_auth,
            private_key,
            base_uri_builder=fake_get_base_sign_in_uri,
        )

    return fetcher


def test_same_device_fetch_token_success(
    mock_auth_code_fetcher,
    mock_same_device_fetcher,
    mock_on_pending_auth,
    mock_client,
    fake_build_dpop_header,
):
    mock_auth_code_fetcher.redirect_uri_with_port.return_value = (
        'http://localhost:8080'
    )
    mock_auth_code_fetcher.get_auth_code_and_state.return_value = (
        'auth_code',
        str(mock_same_device_fetcher._expected_state),
    )

    with mock.patch(
        'awscli.botocore.utils.build_dpop_header',
        side_effect=fake_build_dpop_header,
    ):
        with mock.patch('datetime.datetime') as mock_dt:
            mock_dt.now.return_value = UTC_NOW
            token, session_id = mock_same_device_fetcher.fetch_token()

    assert token == EXPECTED_TOKEN
    assert session_id == 'arn:aws:sts::012345678901:assumed-role/Admin/admin'
    mock_on_pending_auth.assert_called_once()
    mock_auth_code_fetcher.get_auth_code_and_state.assert_called_once_with(
        expected_state=str(mock_same_device_fetcher._expected_state)
    )
    mock_client.create_o_auth2_token.assert_called_with(
        tokenInput={
            'clientId': 'arn:aws:signin:::devtools/same-device',
            'grantType': 'authorization_code',
            'code': 'auth_code',
            'codeVerifier': 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
            'redirectUri': 'http://localhost:8080',
        },
    )


def test_same_device_fetch_token_no_auth_code(
    mock_auth_code_fetcher, mock_same_device_fetcher
):
    mock_auth_code_fetcher.get_auth_code_and_state.return_value = (
        None,
        'state',
    )

    with pytest.raises(LoginAuthorizationCodeError):
        mock_same_device_fetcher.fetch_token()


def test_same_device_fetch_token_state_mismatch(
    mock_auth_code_fetcher, mock_same_device_fetcher
):
    mock_auth_code_fetcher.get_auth_code_and_state.return_value = (
        'auth_code',
        'wrong_state',
    )

    with pytest.raises(LoginAuthorizationCodeError):
        mock_same_device_fetcher.fetch_token()


@mock.patch(
    'awscli.customizations.login.utils.CrossDeviceLoginTokenFetcher._prompt'
)
def test_cross_device_fetch_token_success(
    mock_prompt,
    mock_cross_device_fetcher,
    mock_on_pending_auth,
    mock_client,
    fake_build_dpop_header,
):
    unencoded_verification_code = (
        f'state={mock_cross_device_fetcher._expected_state}&code=auth_code'
    )
    mock_prompt.return_value = base64.b64encode(
        unencoded_verification_code.encode('utf-8')
    )

    with mock.patch(
        'awscli.botocore.utils.build_dpop_header',
        side_effect=fake_build_dpop_header,
    ):
        with mock.patch('datetime.datetime') as mock_dt:
            mock_dt.now.return_value = UTC_NOW
            token, session_id = mock_cross_device_fetcher.fetch_token()

    expected_token = EXPECTED_TOKEN.copy()
    expected_token['clientId'] = 'arn:aws:signin:::devtools/cross-device'

    assert token == expected_token
    assert session_id == 'arn:aws:sts::012345678901:assumed-role/Admin/admin'
    mock_on_pending_auth.assert_called_once()
    mock_client.create_o_auth2_token.assert_called_with(
        tokenInput={
            'clientId': 'arn:aws:signin:::devtools/cross-device',
            'grantType': 'authorization_code',
            'code': 'auth_code',
            'codeVerifier': 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
            'redirectUri': 'https://foobar/v1/sessions/confirmation',
        },
    )


@mock.patch(
    'awscli.customizations.login.utils.CrossDeviceLoginTokenFetcher._prompt'
)
def test_cross_device_fetch_token_state_mismatch(
    mock_prompt,
    mock_cross_device_fetcher,
    fake_build_dpop_header,
):
    unencoded_verification_code = 'state=wrong_state&code=auth_code'
    mock_prompt.return_value = base64.b64encode(
        unencoded_verification_code.encode('utf-8')
    )

    with mock.patch(
        'awscli.botocore.utils.build_dpop_header',
        side_effect=fake_build_dpop_header,
    ):
        with mock.patch('datetime.datetime') as mock_dt:
            mock_dt.now.return_value = UTC_NOW
            with pytest.raises(LoginAuthorizationCodeError):
                mock_cross_device_fetcher.fetch_token()


def test_base_fetcher_requires_subclass_to_implement_fetch_token(
    mock_client, mock_on_pending_auth
):
    fetcher = BaseLoginTokenFetcher(
        mock_client,
        mock_on_pending_auth,
        base_uri_builder=fake_get_base_sign_in_uri,
    )

    with pytest.raises(NotImplementedError):
        fetcher.fetch_token()


def test_exchange_includes_a_generated_dpop_key_when_none_is_given(
    mock_client, mock_auth_code_fetcher, mock_on_pending_auth
):
    fetcher = SameDeviceLoginTokenFetcher(
        mock_client,
        mock_auth_code_fetcher,
        mock_on_pending_auth,
        base_uri_builder=fake_get_base_sign_in_uri,
    )

    token, _ = fetcher._exchange_auth_code_for_access_token(
        'client-id', 'auth_code'
    )

    assert token['dpopKey'].startswith('-----BEGIN EC PRIVATE KEY-----\n')
    assert token['dpopKey'].endswith('-----END EC PRIVATE KEY-----\n')
    assert token['dpopKey'] != EXPECTED_DPOP_KEY


def test_exchange_omits_redirect_uri_when_none_is_given(
    mock_same_device_fetcher, mock_client
):
    mock_same_device_fetcher._exchange_auth_code_for_access_token(
        'client-id', 'auth_code'
    )

    token_input = mock_client.create_o_auth2_token.call_args[1]['tokenInput']
    assert 'redirectUri' not in token_input


def test_authorization_uri_omits_redirect_uri_when_none_is_given(
    mock_same_device_fetcher,
):
    uri = mock_same_device_fetcher._get_authorization_uri(
        client_id='client-id',
        expected_state='state',
        code_challenge='challenge=',
        redirect_uri=None,
    )

    assert 'redirect_uri' not in uri


def test_exchange_raises_insufficient_permissions_error(
    mock_same_device_fetcher, mock_client
):
    mock_client.exceptions.AccessDeniedException = ClientError
    mock_client.create_o_auth2_token.side_effect = ClientError(
        {
            'Error': {'Code': 'AccessDeniedException'},
            'error': 'INSUFFICIENT_PERMISSIONS',
        },
        'CreateOAuth2Token',
    )

    with pytest.raises(LoginInsufficientPermissions):
        mock_same_device_fetcher._exchange_auth_code_for_access_token(
            'client-id', 'auth_code'
        )


def test_exchange_reraises_other_access_denied_errors(
    mock_same_device_fetcher, mock_client
):
    mock_client.exceptions.AccessDeniedException = ClientError
    mock_client.create_o_auth2_token.side_effect = ClientError(
        {'Error': {'Code': 'AccessDeniedException'}, 'error': 'OTHER'},
        'CreateOAuth2Token',
    )

    with pytest.raises(ClientError):
        mock_same_device_fetcher._exchange_auth_code_for_access_token(
            'client-id', 'auth_code'
        )


@pytest.mark.parametrize('response', [None, {}])
def test_exchange_raises_when_response_has_no_token_output(
    mock_same_device_fetcher, mock_client, response
):
    mock_client.create_o_auth2_token.return_value = response

    with pytest.raises(
        LoginAuthorizationCodeError, match='Failed to retrieve an access token'
    ):
        mock_same_device_fetcher._exchange_auth_code_for_access_token(
            'client-id', 'auth_code'
        )


def test_extract_login_session_requires_sub_claim():
    id_token = make_id_token(aud='x')

    with pytest.raises(ValueError, match='missing sub'):
        BaseLoginTokenFetcher._extract_login_session_from_id_token(id_token)


@pytest.mark.parametrize('id_token', ['', 'only.two', 'a.b.c.d'])
def test_decode_id_token_payload_rejects_malformed_token(id_token):
    with pytest.raises(ValueError, match='cannot extract payload'):
        decode_id_token_payload(id_token)


def test_parse_verification_code_rejects_undecodable_code():
    with pytest.raises(ValueError, match='Failed to decode'):
        CrossDeviceLoginTokenFetcher.parse_verification_code(
            base64.b64encode(b'\xff\xfe')
        )


@pytest.mark.parametrize('query', ['state=abc', 'code=abc', 'foo=bar'])
def test_parse_verification_code_requires_state_and_code(query):
    code = base64.b64encode(query.encode('utf-8'))

    with pytest.raises(ValueError, match='auth_code or state'):
        CrossDeviceLoginTokenFetcher.parse_verification_code(code)


@pytest.mark.parametrize(
    'response, expected', [('pasted-code', 'pasted-code'), ('', None)]
)
def test_cross_device_prompt_returns_none_for_empty_input(response, expected):
    # compat_input is the only way the prompt reads input
    with mock.patch(
        'awscli.customizations.login.utils.compat_input',
        return_value=response,
    ) as compat_input:
        result = CrossDeviceLoginTokenFetcher._prompt('Enter code')

    compat_input.assert_called_once_with('Enter code: ')
    assert result == expected


class TestLoginCredentialsLoader:
    def test_save_and_load_token(self):
        loader = LoginCredentialsLoader()
        token = {'access_token': 'token_123'}
        session_name = 'login_test'

        loader.save_token(session_name, token)

        loaded = loader.load_token(session_name)
        assert loaded == token

    def test_load_token_not_exists(self):
        loader = LoginCredentialsLoader()
        assert loader.load_token('nonexistant_session') is None

    @pytest.mark.parametrize(
        'content',
        [b'', b'\x00' * 64, b'{"accessToken": "tok'],
        ids=['empty', 'nul_bytes', 'truncated_json'],
    )
    def test_load_token_unreadable_cache_file(self, tmp_path, content):
        loader = LoginCredentialsLoader(JSONFileCache(str(tmp_path)))
        session_name = 'login_test'
        cache_key = generate_login_cache_key(session_name)
        (tmp_path / f'{cache_key}.json').write_bytes(content)

        assert loader.load_token(session_name) is None


@mock.patch('awscli.customizations.login.utils.register_feature_id')
def test_same_device_fetcher_registers_login_same_device(
    mock_register, mock_auth_code_fetcher, mock_same_device_fetcher
):
    mock_auth_code_fetcher.redirect_uri_with_port.return_value = (
        'http://localhost:8080'
    )
    mock_auth_code_fetcher.get_auth_code_and_state.return_value = (
        'auth_code',
        str(mock_same_device_fetcher._expected_state),
    )

    with mock.patch.object(
        mock_same_device_fetcher, '_exchange_auth_code_for_access_token'
    ):
        mock_same_device_fetcher.fetch_token()

    mock_register.assert_called_with('LOGIN_SAME_DEVICE')


@mock.patch('awscli.customizations.login.utils.register_feature_id')
@mock.patch(
    'awscli.customizations.login.utils.CrossDeviceLoginTokenFetcher._prompt'
)
def test_cross_device_fetcher_registers_login_cross_device(
    mock_prompt, mock_register, mock_cross_device_fetcher
):
    import base64

    unencoded = (
        f'state={mock_cross_device_fetcher._expected_state}&code=auth_code'
    )
    mock_prompt.return_value = base64.b64encode(unencoded.encode('utf-8'))

    with mock.patch.object(
        mock_cross_device_fetcher, '_exchange_auth_code_for_access_token'
    ):
        mock_cross_device_fetcher.fetch_token()

    mock_register.assert_called_with('LOGIN_CROSS_DEVICE')


def test_same_device_fetch_token_expired_auth_code(
    mock_auth_code_fetcher, mock_same_device_fetcher
):
    mock_auth_code_fetcher.redirect_uri_with_port.return_value = (
        'http://localhost:8080'
    )
    mock_auth_code_fetcher.get_auth_code_and_state.return_value = (
        'expired_code',
        str(mock_same_device_fetcher._expected_state),
    )

    error_response = {
        'Error': {'Code': 'AccessDeniedException'},
        'error': 'AUTHCODE_EXPIRED',
    }
    mock_same_device_fetcher._client.create_o_auth2_token.side_effect = (
        ClientError(error_response, 'CreateOAuth2Token')
    )
    mock_same_device_fetcher._client.exceptions.AccessDeniedException = (
        ClientError
    )

    with pytest.raises(
        LoginAuthorizationCodeError, match="expired authorization code"
    ):
        mock_same_device_fetcher.fetch_token()


@pytest.mark.parametrize(
    'prompt,expected_prompt_param',
    [(None, ''), ('create', '&prompt=create')],
)
def test_authorization_uri_prompt(prompt, expected_prompt_param):
    fetcher = SameDeviceLoginTokenFetcher(
        client=mock.Mock(),
        auth_code_fetcher=mock.Mock(),
        on_pending_authorization=mock.Mock(),
        base_uri_builder=lambda client: 'https://signin.example.com',
        prompt=prompt,
    )

    uri = fetcher._get_authorization_uri(
        client_id='client-id',
        expected_state='state',
        code_challenge='challenge=',
        redirect_uri='http://127.0.0.1:8080/oauth/callback',
    )

    assert uri == (
        'https://signin.example.com/v1/authorize?response_type=code'
        '&client_id=client-id&state=state&code_challenge_method=SHA-256'
        '&scope=openid'
        '&redirect_uri=http%3A%2F%2F127.0.0.1%3A8080%2Foauth%2Fcallback'
        f'{expected_prompt_param}&code_challenge=challenge'
    )
