# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import json

import botocore.session
import pytest
from botocore.config import Config

from tests import ClientHTTPStubber


def _signing_access_key(request):
    authorization = request.headers['Authorization']
    return authorization.split(b'Credential=')[1].split(b'/')[0]


@pytest.fixture
def no_aws_endpoints(monkeypatch):
    monkeypatch.delenv('AWS_ENDPOINT_URL', raising=False)
    monkeypatch.setenv('AWS_ENDPOINT_URL_STS', 'https://sts.invalid')
    monkeypatch.setenv('AWS_ENDPOINT_URL_SSO', 'https://sso.invalid')
    monkeypatch.setenv('AWS_ENDPOINT_URL_SSO_OIDC', 'https://oidc.invalid')


@pytest.mark.fake_only
@pytest.mark.parametrize(
    'fake', [{'credential_lifetime': 3600}], indirect=True
)
@pytest.mark.parametrize('code', ['ExpiredToken', 'ExpiredTokenException'])
def test_expired_token_retry_is_signed_with_new_daemon_credentials(
    code, fake, daemon_env, aws_dir, no_aws_endpoints
):
    fake.seed('dev')
    (aws_dir / 'config').write_text(
        '[profile dev]\ncredential_daemon = dev\nregion = us-west-2\n'
    )
    session = botocore.session.Session(profile='dev')
    client = session.create_client(
        'dynamodb',
        endpoint_url='https://dynamodb.invalid',
        config=Config(retries={'mode': 'standard', 'max_attempts': 2}),
    )
    with ClientHTTPStubber(client) as http:
        http.add_response(
            status=400,
            body=json.dumps({'__type': code, 'message': 'expired'}).encode(),
        )
        http.add_response(status=200, body=b'{"TableNames":[]}')
        response = client.list_tables()

    assert response['ResponseMetadata']['RetryAttempts'] == 1
    gets = [method for method, _ in fake.calls if method == 'credential/get']
    assert len(gets) == 2
    first, retry = http.requests
    assert _signing_access_key(first) != _signing_access_key(retry)
