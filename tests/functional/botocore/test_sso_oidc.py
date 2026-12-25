# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import json

import pytest

from tests import ClientHTTPStubber


@pytest.fixture
def sso_oidc_client(patched_session):
    return patched_session.create_client('sso-oidc', region_name='us-east-1')


def test_oauth2_error_description_used_as_error_message(sso_oidc_client):
    body = {
        'error': 'invalid_grant',
        'error_description': 'Token is expired',
    }
    with ClientHTTPStubber(sso_oidc_client) as stubber:
        stubber.add_response(
            status=400,
            headers={'x-amzn-ErrorType': 'InvalidGrantException'},
            body=json.dumps(body).encode('utf-8'),
        )
        with pytest.raises(
            sso_oidc_client.exceptions.InvalidGrantException
        ) as exc_info:
            sso_oidc_client.create_token(
                clientId='client-id',
                clientSecret='client-secret',
                grantType='refresh_token',
                refreshToken='refresh-token',
            )
    error = exc_info.value.response['Error']
    assert error['Code'] == 'InvalidGrantException'
    assert error['Message'] == 'Token is expired'
    assert str(exc_info.value).endswith(': Token is expired')
    assert exc_info.value.response['error'] == 'invalid_grant'
    assert exc_info.value.response['error_description'] == 'Token is expired'
