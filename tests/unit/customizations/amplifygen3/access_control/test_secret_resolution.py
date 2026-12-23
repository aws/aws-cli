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
import logging
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from awscli.customizations.amplifygen3.access_control import utils
from awscli.customizations.amplifygen3.exceptions import AmplifyError

_ARN = 'arn:aws:secretsmanager:us-west-2:123456789012:secret:amplify/idp-secret-Ab'
_SECRET_VALUE = 'super-secret-oidc-client-value'


def _session_returning(secretsmanager_client):
    """Build a mock session whose create_client returns the given client."""
    session = MagicMock()
    session.create_client.return_value = secretsmanager_client
    return session


def _client_error(code):
    return ClientError(
        {'Error': {'Code': code, 'Message': f'{code} happened'}},
        'GetSecretValue',
    )


# --- success path --------------------------------------------------------


def test_resolve_returns_secret_string():
    sm = MagicMock()
    sm.get_secret_value.return_value = {'SecretString': _SECRET_VALUE}
    session = _session_returning(sm)

    result = utils.resolve_client_secret(session, _ARN)

    assert result == _SECRET_VALUE
    sm.get_secret_value.assert_called_once_with(SecretId=_ARN)


def test_resolve_creates_secretsmanager_client_from_session():
    sm = MagicMock()
    sm.get_secret_value.return_value = {'SecretString': _SECRET_VALUE}
    session = _session_returning(sm)

    utils.resolve_client_secret(session, _ARN)

    args, kwargs = session.create_client.call_args
    assert args[0] == 'secretsmanager'
    # Region parsed from the ARN when no explicit region is supplied.
    assert kwargs['region_name'] == 'us-west-2'


def test_resolve_prefers_explicit_region():
    sm = MagicMock()
    sm.get_secret_value.return_value = {'SecretString': _SECRET_VALUE}
    session = _session_returning(sm)

    utils.resolve_client_secret(session, _ARN, region_name='eu-central-1')

    _, kwargs = session.create_client.call_args
    assert kwargs['region_name'] == 'eu-central-1'


def test_resolve_leaves_the_region_to_the_session_for_bad_arn():
    sm = MagicMock()
    sm.get_secret_value.return_value = {'SecretString': _SECRET_VALUE}
    session = _session_returning(sm)

    utils.resolve_client_secret(session, 'not-an-arn')

    _, kwargs = session.create_client.call_args
    # No region from the caller or the ARN: the client takes the configured one.
    assert kwargs['region_name'] is None


def test_resolve_never_logs_secret_value(caplog):
    sm = MagicMock()
    sm.get_secret_value.return_value = {'SecretString': _SECRET_VALUE}
    session = _session_returning(sm)

    with caplog.at_level(logging.DEBUG):
        utils.resolve_client_secret(session, _ARN)

    assert _SECRET_VALUE not in caplog.text


# --- client-error paths --------------------------------------------------


def test_resource_not_found_raises_attributable_amplify_error():
    sm = MagicMock()
    sm.get_secret_value.side_effect = _client_error(
        'ResourceNotFoundException'
    )
    session = _session_returning(sm)

    with pytest.raises(AmplifyError) as exc:
        utils.resolve_client_secret(session, _ARN)

    message = str(exc.value)
    assert _ARN in message
    assert 'does not exist' in message
    assert _SECRET_VALUE not in message


def test_access_denied_raises_attributable_amplify_error():
    sm = MagicMock()
    sm.get_secret_value.side_effect = _client_error('AccessDeniedException')
    session = _session_returning(sm)

    with pytest.raises(AmplifyError) as exc:
        utils.resolve_client_secret(session, _ARN)

    message = str(exc.value)
    assert 'secretsmanager:GetSecretValue' in message
    assert _ARN in message


def test_generic_client_error_raises_amplify_error():
    sm = MagicMock()
    sm.get_secret_value.side_effect = _client_error('InternalServiceError')
    session = _session_returning(sm)

    with pytest.raises(AmplifyError) as exc:
        utils.resolve_client_secret(session, _ARN)

    assert _ARN in str(exc.value)


def test_missing_secret_string_raises_amplify_error():
    # A binary-only secret has no SecretString.
    sm = MagicMock()
    sm.get_secret_value.return_value = {'SecretBinary': b'\x00\x01'}
    session = _session_returning(sm)

    with pytest.raises(AmplifyError) as exc:
        utils.resolve_client_secret(session, _ARN)

    assert 'SecretString' in str(exc.value)


def test_client_error_raised_before_returning_value():
    # The helper raises rather than returning None so callers never reach
    # a Put with an unresolved secret.
    sm = MagicMock()
    sm.get_secret_value.side_effect = _client_error(
        'ResourceNotFoundException'
    )
    session = _session_returning(sm)

    with pytest.raises(AmplifyError):
        utils.resolve_client_secret(session, _ARN)
