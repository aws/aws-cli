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
import os

import pytest
from botocore.httpsession import URLLib3Session

_CLEARED_VARIABLES = (
    'AWS_PROFILE',
    'AWS_DEFAULT_PROFILE',
    'AWS_CA_BUNDLE',
    'AWS_REGION',
    'AWS_DEFAULT_REGION',
    'AWS_IGNORE_CONFIGURED_ENDPOINT_URLS',
    'AWS_ACCESS_KEY_ID',
    'AWS_SECRET_ACCESS_KEY',
    'AWS_SESSION_TOKEN',
    'AWS_ROLE_ARN',
    'AWS_WEB_IDENTITY_TOKEN_FILE',
)


def _fail_on_send(self, request):
    pytest.fail(f'sent a request to {request.url}')


@pytest.fixture
def isolated_aws_env(tmp_path, monkeypatch):
    for name in _CLEARED_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    for name in list(os.environ):
        if name.startswith(('AWS_ENDPOINT_URL', 'AWS_CONTAINER_')):
            monkeypatch.delenv(name)
    # Real clients resolve the credential chain; never reach IMDS.
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')
    # API calls are stubbed, so any request that is sent would hit the network
    monkeypatch.setattr(URLLib3Session, 'send', _fail_on_send)
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    # Windows expands ~ from USERPROFILE instead of HOME
    monkeypatch.setenv('USERPROFILE', str(home))
    monkeypatch.setenv('AWS_CONFIG_FILE', str(home / 'config'))
    monkeypatch.setenv(
        'AWS_SHARED_CREDENTIALS_FILE', str(home / 'credentials')
    )
    return home


@pytest.fixture
def parsed_globals():
    return argparse.Namespace(verify_ssl=None)
