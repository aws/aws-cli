# Copyright 2022 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import dateutil.parser
import pytest
from botocore.exceptions import (
    EndpointConnectionError,
    InvalidConfigError,
    ParamValidationError,
    SSOTokenLoadError,
    TokenRetrievalError,
)
from botocore.session import Session
from botocore.tokens import (
    FrozenAuthToken,
    ScopedEnvTokenProvider,
    SSOTokenProvider,
)

from tests import mock


def parametrize(cases):
    return pytest.mark.parametrize(
        "test_case",
        cases,
        ids=[c["documentation"] for c in cases],
    )


sso_provider_resolution_cases = [
    {
        "documentation": "Full valid profile",
        "config": {
            "profiles": {"test": {"sso_session": "admin"}},
            "sso_sessions": {
                "admin": {
                    "sso_region": "us-east-1",
                    "sso_start_url": "https://d-abc123.awsapps.com/start",
                }
            },
        },
        "resolves": True,
    },
    {
        "documentation": "Non-SSO profiles are skipped",
        "config": {"profiles": {"test": {"region": "us-west-2"}}},
        "resolves": False,
    },
    {
        "documentation": "Only start URL is invalid",
        "config": {
            "profiles": {"test": {"sso_session": "admin"}},
            "sso_sessions": {
                "admin": {
                    "sso_start_url": "https://d-abc123.awsapps.com/start"
                }
            },
        },
        "resolves": False,
        "expectedException": InvalidConfigError,
    },
    {
        "documentation": "Only sso_region is invalid",
        "config": {
            "profiles": {"test": {"sso_session": "admin"}},
            "sso_sessions": {"admin": {"sso_region": "us-east-1"}},
        },
        "resolves": False,
        "expectedException": InvalidConfigError,
    },
    {
        "documentation": "Specified sso-session must exist",
        "config": {
            "profiles": {"test": {"sso_session": "dev"}},
            "sso_sessions": {"admin": {"sso_region": "us-east-1"}},
        },
        "resolves": False,
        "expectedException": InvalidConfigError,
    },
    {
        "documentation": "The sso_session must be specified",
        "config": {
            "profiles": {"test": {"region": "us-west-2"}},
            "sso_sessions": {
                "admin": {
                    "sso_region": "us-east-1",
                    "sso_start_url": "https://d-abc123.awsapps.com/start",
                }
            },
        },
        "resolves": False,
    },
]


def _create_mock_session(config):
    mock_session = mock.Mock(spec=Session)
    mock_session.get_config_variable.return_value = "test"
    mock_session.full_config = config
    return mock_session


def _run_token_provider_test_case(provider, test_case):
    expected_exception = test_case.get("expectedException")
    if expected_exception is not None:
        with pytest.raises(expected_exception):
            auth_token = provider.load_token()
        return

    auth_token = provider.load_token()
    if test_case["resolves"]:
        assert auth_token is not None
    else:
        assert auth_token is None


@parametrize(sso_provider_resolution_cases)
def test_sso_token_provider_resolution(test_case):
    mock_session = _create_mock_session(test_case["config"])
    resolver = SSOTokenProvider(mock_session)

    _run_token_provider_test_case(resolver, test_case)


@parametrize(sso_provider_resolution_cases)
def test_sso_token_provider_profile_name_overrides_session_profile(test_case):
    mock_session = _create_mock_session(test_case["config"])
    mock_session.get_config_variable.return_value = "default"
    resolver = SSOTokenProvider(mock_session, profile_name='test')

    _run_token_provider_test_case(resolver, test_case)


sso_provider_refresh_cases = [
    {
        "documentation": "Valid token with all fields",
        "currentTime": "2021-12-25T13:30:00Z",
        "cachedToken": {
            "startUrl": "https://d-123.awsapps.com/start",
            "region": "us-west-2",
            "accessToken": "cachedtoken",
            "expiresAt": "2021-12-25T21:30:00Z",
            "clientId": "clientid",
            "clientSecret": "YSBzZWNyZXQ=",
            "registrationExpiresAt": "2022-12-25T13:30:00Z",
            "refreshToken": "cachedrefreshtoken",
        },
        "expectedToken": {
            "token": "cachedtoken",
            "expiration": "2021-12-25T21:30:00Z",
        },
    },
    {
        "documentation": "Minimal valid cached token",
        "currentTime": "2021-12-25T13:30:00Z",
        "cachedToken": {
            "accessToken": "cachedtoken",
            "expiresAt": "2021-12-25T21:30:00Z",
        },
        "expectedToken": {
            "token": "cachedtoken",
            "expiration": "2021-12-25T21:30:00Z",
        },
    },
    {
        "documentation": "Minimal expired cached token",
        "currentTime": "2021-12-25T13:30:00Z",
        "cachedToken": {
            "accessToken": "cachedtoken",
            "expiresAt": "2021-12-25T13:00:00Z",
        },
        "expectedException": TokenRetrievalError,
    },
    {
        "documentation": "Token missing the expiresAt field",
        "currentTime": "2021-12-25T13:30:00Z",
        "cachedToken": {"accessToken": "cachedtoken"},
        "expectedException": SSOTokenLoadError,
    },
    {
        "documentation": "Token missing the accessToken field",
        "currentTime": "2021-12-25T13:30:00Z",
        "cachedToken": {"expiresAt": "2021-12-25T13:00:00Z"},
        "expectedException": SSOTokenLoadError,
    },
    {
        "documentation": "Expired token refresh with refresh token",
        "currentTime": "2021-12-25T13:30:00Z",
        "cachedToken": {
            "startUrl": "https://d-123.awsapps.com/start",
            "region": "us-west-2",
            "accessToken": "cachedtoken",
            "expiresAt": "2021-12-25T13:00:00Z",
            "clientId": "clientid",
            "clientSecret": "YSBzZWNyZXQ=",
            "registrationExpiresAt": "2022-12-25T13:30:00Z",
            "refreshToken": "cachedrefreshtoken",
        },
        "refreshResponse": {
            "tokenType": "Bearer",
            "accessToken": "newtoken",
            "expiresIn": 28800,
            "refreshToken": "newrefreshtoken",
        },
        "expectedTokenWriteback": {
            "startUrl": "https://d-123.awsapps.com/start",
            "region": "us-west-2",
            "accessToken": "newtoken",
            "expiresAt": "2021-12-25T21:30:00Z",
            "clientId": "clientid",
            "clientSecret": "YSBzZWNyZXQ=",
            "registrationExpiresAt": "2022-12-25T13:30:00Z",
            "refreshToken": "newrefreshtoken",
        },
        "expectedToken": {
            "token": "newtoken",
            "expiration": "2021-12-25T21:30:00Z",
        },
    },
    {
        "documentation": "Expired token refresh without new refresh token",
        "currentTime": "2021-12-25T13:30:00Z",
        "cachedToken": {
            "startUrl": "https://d-123.awsapps.com/start",
            "region": "us-west-2",
            "accessToken": "cachedtoken",
            "expiresAt": "2021-12-25T13:00:00Z",
            "clientId": "clientid",
            "clientSecret": "YSBzZWNyZXQ=",
            "registrationExpiresAt": "2022-12-25T13:30:00Z",
            "refreshToken": "cachedrefreshtoken",
        },
        "refreshResponse": {
            "tokenType": "Bearer",
            "accessToken": "newtoken",
            "expiresIn": 28800,
        },
        "expectedTokenWriteback": {
            "startUrl": "https://d-123.awsapps.com/start",
            "region": "us-west-2",
            "accessToken": "newtoken",
            "expiresAt": "2021-12-25T21:30:00Z",
            "clientId": "clientid",
            "clientSecret": "YSBzZWNyZXQ=",
            "registrationExpiresAt": "2022-12-25T13:30:00Z",
        },
        "expectedToken": {
            "token": "newtoken",
            "expiration": "2021-12-25T21:30:00Z",
        },
    },
    {
        "documentation": "Expired token and expired client registration",
        "currentTime": "2021-12-25T13:30:00Z",
        "cachedToken": {
            "startUrl": "https://d-123.awsapps.com/start",
            "region": "us-west-2",
            "accessToken": "cachedtoken",
            "expiresAt": "2021-10-25T13:00:00Z",
            "clientId": "clientid",
            "clientSecret": "YSBzZWNyZXQ=",
            "registrationExpiresAt": "2021-11-25T13:30:00Z",
            "refreshToken": "cachedrefreshtoken",
        },
        "expectedException": TokenRetrievalError,
    },
]


@parametrize(sso_provider_refresh_cases)
def test_sso_token_provider_refresh(test_case):
    config = {
        "profiles": {"test": {"sso_session": "admin"}},
        "sso_sessions": {
            "admin": {
                "sso_region": "us-west-2",
                "sso_start_url": "https://d-123.awsapps.com/start",
            }
        },
    }
    cache_key = "d033e22ae348aeb5660fc2140aec35850c4da997"
    token_cache = {}

    # Prepopulate the token cache
    cached_token = test_case.pop("cachedToken", None)
    if cached_token:
        token_cache[cache_key] = cached_token

    mock_session = _create_mock_session(config)
    mock_sso_oidc = mock.Mock()
    mock_session.create_client.return_value = mock_sso_oidc

    refresh_response = test_case.pop("refreshResponse", None)
    mock_sso_oidc.create_token.return_value = refresh_response

    current_time = dateutil.parser.parse(test_case.pop("currentTime"))

    def _time_fetcher():
        return current_time

    resolver = SSOTokenProvider(
        mock_session,
        token_cache,
        time_fetcher=_time_fetcher,
    )

    auth_token = resolver.load_token()

    actual_exception = None
    try:
        actual_token = auth_token.get_frozen_token()
    except Exception as e:
        actual_exception = e

    expected_exception = test_case.pop("expectedException", None)
    if expected_exception is not None:
        assert isinstance(actual_exception, expected_exception)
    elif actual_exception is not None:
        raise actual_exception

    expected_token = test_case.pop("expectedToken", {})
    raw_token = expected_token.get("token")
    if raw_token is not None:
        assert actual_token.token == raw_token

    raw_expiration = expected_token.get("expiration")
    if raw_expiration is not None:
        expected_expiration = dateutil.parser.parse(raw_expiration)
        assert actual_token.expiration == expected_expiration

    expected_token_write_back = test_case.pop("expectedTokenWriteback", None)
    if expected_token_write_back:
        mock_sso_oidc.create_token.assert_called_with(
            grantType="refresh_token",
            clientId=cached_token["clientId"],
            clientSecret=cached_token["clientSecret"],
            refreshToken=cached_token["refreshToken"],
        )
        raw_expiration = expected_token_write_back["expiresAt"]
        # The in-memory cache doesn't serialize to JSON so expect a datetime
        expected_expiration = dateutil.parser.parse(raw_expiration)
        expected_token_write_back["expiresAt"] = expected_expiration
        assert expected_token_write_back == token_cache[cache_key]

    # Pop the documentation to ensure all test fields are handled
    test_case.pop("documentation")
    assert not test_case.keys(), "All fields of test case should be handled"


@pytest.mark.parametrize(
    "current_time,expected_exception",
    [
        # Token still valid, but inside its refresh window.
        ("2021-12-25T12:50:00Z", None),
        # Token expired.
        ("2021-12-25T13:30:00Z", TokenRetrievalError),
    ],
)
def test_sso_token_provider_refresh_connection_error(
    current_time, expected_exception
):
    config = {
        "profiles": {"test": {"sso_session": "admin"}},
        "sso_sessions": {
            "admin": {
                "sso_region": "us-west-2",
                "sso_start_url": "https://d-123.awsapps.com/start",
            }
        },
    }
    cache_key = "d033e22ae348aeb5660fc2140aec35850c4da997"
    token_cache = {
        cache_key: {
            "startUrl": "https://d-123.awsapps.com/start",
            "region": "us-west-2",
            "accessToken": "cachedtoken",
            "expiresAt": "2021-12-25T13:00:00Z",
            "clientId": "clientid",
            "clientSecret": "YSBzZWNyZXQ=",
            "registrationExpiresAt": "2022-12-25T13:30:00Z",
            "refreshToken": "cachedrefreshtoken",
        }
    }
    mock_session = _create_mock_session(config)
    mock_sso_oidc = mock.Mock()
    mock_sso_oidc.create_token.side_effect = EndpointConnectionError(
        endpoint_url="https://oidc.us-west-2.amazonaws.com"
    )
    mock_session.create_client.return_value = mock_sso_oidc
    now = dateutil.parser.parse(current_time)
    resolver = SSOTokenProvider(
        mock_session, token_cache, time_fetcher=lambda: now
    )

    auth_token = resolver.load_token()

    if expected_exception is not None:
        with pytest.raises(expected_exception):
            auth_token.get_frozen_token()
        # Refresh attempts are throttled, but the token must not be returned.
        with pytest.raises(expected_exception):
            auth_token.get_frozen_token()
    else:
        assert auth_token.get_frozen_token().token == "cachedtoken"
    mock_sso_oidc.create_token.assert_called_once()


def test_sso_token_provider_refresh_propagates_non_connection_errors():
    config = {
        "profiles": {"test": {"sso_session": "admin"}},
        "sso_sessions": {
            "admin": {
                "sso_region": "us-west-2",
                "sso_start_url": "https://d-123.awsapps.com/start",
            }
        },
    }
    cache_key = "d033e22ae348aeb5660fc2140aec35850c4da997"
    token_cache = {
        cache_key: {
            "startUrl": "https://d-123.awsapps.com/start",
            "region": "us-west-2",
            "accessToken": "cachedtoken",
            "expiresAt": "2021-12-25T13:00:00Z",
            "clientId": "clientid",
            "clientSecret": "YSBzZWNyZXQ=",
            "registrationExpiresAt": "2022-12-25T13:30:00Z",
            "refreshToken": "cachedrefreshtoken",
        }
    }
    mock_session = _create_mock_session(config)
    mock_sso_oidc = mock.Mock()
    mock_sso_oidc.create_token.side_effect = ParamValidationError(
        report="Invalid type for parameter clientSecret"
    )
    mock_session.create_client.return_value = mock_sso_oidc
    now = dateutil.parser.parse("2021-12-25T12:50:00Z")
    resolver = SSOTokenProvider(
        mock_session, token_cache, time_fetcher=lambda: now
    )

    with pytest.raises(ParamValidationError):
        resolver.load_token().get_frozen_token()


def test_scoped_env_token_provider_returns_token_when_present(monkeypatch):
    signing_name = 'my-service'
    token_env_var = 'AWS_BEARER_TOKEN_MY_SERVICE'
    monkeypatch.setenv(token_env_var, 'env-token-value')

    provider = ScopedEnvTokenProvider(session=mock.Mock())
    auth_token = provider.load_token(signing_name=signing_name)

    assert isinstance(auth_token, FrozenAuthToken)
    assert auth_token.token == 'env-token-value'


def test_scoped_env_token_provider_returns_none_when_not_found(monkeypatch):
    signing_name = 'my-service'
    token_env_var = 'AWS_BEARER_TOKEN_MY_SERVICE'
    monkeypatch.delenv(token_env_var, raising=False)

    provider = ScopedEnvTokenProvider(session=mock.Mock())
    auth_token = provider.load_token(signing_name=signing_name)

    assert auth_token is None


def test_scoped_env_token_provider_returns_none_when_signing_name_missing():
    provider = ScopedEnvTokenProvider(session=mock.Mock())
    auth_token = provider.load_token()

    assert auth_token is None


_DAEMON_SSO_CACHE_KEY = "d033e22ae348aeb5660fc2140aec35850c4da997"


def _daemon_sso_config(profile):
    return {
        "profiles": {"test": dict(profile, sso_session="admin")},
        "sso_sessions": {
            "admin": {
                "sso_region": "us-west-2",
                "sso_start_url": "https://d-123.awsapps.com/start",
            }
        },
    }


def _daemon_sso_session(config, tmp_path, credentials_file_text=""):
    credentials_file = tmp_path / "credentials"
    credentials_file.write_text(credentials_file_text)
    mock_session = mock.Mock(spec=Session)
    mock_session.full_config = config
    variables = {
        "profile": "test",
        "credentials_file": str(credentials_file),
        "config_file": str(tmp_path / "config"),
    }
    mock_session.get_config_variable.side_effect = variables.get
    return mock_session


def _cached_sso_token():
    return {
        "accessToken": "cachedtoken",
        "expiresAt": "2021-12-25T21:30:00Z",
    }


def _sso_now():
    return dateutil.parser.parse("2021-12-25T13:30:00Z")


def test_sso_token_provider_daemon_profile_with_role_reads_no_token(
    tmp_path,
):
    # SEP rule 4. The sso-session doesn't even need to exist: it isn't
    # looked at.
    config = _daemon_sso_config(
        {
            "credential_daemon": "sso.admin",
            "sso_account_id": "123456789012",
            "sso_role_name": "Admin",
        }
    )
    del config["sso_sessions"]["admin"]
    token_cache = mock.MagicMock()
    provider = SSOTokenProvider(
        _daemon_sso_session(config, tmp_path),
        token_cache,
        time_fetcher=_sso_now,
    )

    auth_token = provider.load_token()

    with pytest.raises(TokenRetrievalError) as error:
        auth_token.get_frozen_token()
    message = str(error.value)
    assert '"test" uses the credential daemon' in message
    assert 'SSO session "admin"' in message
    assert "need an SSO session stored in files" in message
    assert token_cache.mock_calls == []


def test_sso_token_provider_daemon_profile_without_role_reads_token(
    tmp_path,
):
    config = _daemon_sso_config({"credential_daemon": "sso.admin"})
    token_cache = {_DAEMON_SSO_CACHE_KEY: _cached_sso_token()}
    provider = SSOTokenProvider(
        _daemon_sso_session(config, tmp_path),
        token_cache,
        time_fetcher=_sso_now,
    )

    assert provider.load_token().get_frozen_token().token == "cachedtoken"


def test_sso_token_provider_profile_with_role_reads_token(tmp_path):
    config = _daemon_sso_config(
        {"sso_account_id": "123456789012", "sso_role_name": "Admin"}
    )
    token_cache = {_DAEMON_SSO_CACHE_KEY: _cached_sso_token()}
    provider = SSOTokenProvider(
        _daemon_sso_session(config, tmp_path),
        token_cache,
        time_fetcher=_sso_now,
    )

    assert provider.load_token().get_frozen_token().token == "cachedtoken"


def test_sso_token_provider_doesnt_read_the_files_again(tmp_path):
    # credential_daemon comes from the profile's merged config (both
    # files), as for the credential provider; the files aren't read again.
    config = _daemon_sso_config(
        {"sso_account_id": "123456789012", "sso_role_name": "Admin"}
    )
    token_cache = {_DAEMON_SSO_CACHE_KEY: _cached_sso_token()}
    session = _daemon_sso_session(
        config, tmp_path, "[test]\ncredential_daemon = sso.admin\n"
    )
    provider = SSOTokenProvider(session, token_cache, time_fetcher=_sso_now)

    assert provider.load_token().get_frozen_token().token == "cachedtoken"
