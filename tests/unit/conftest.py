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
import base64
from functools import partial

import pytest
from awscrt.crypto import EC
from botocore.utils import build_dpop_header

EC_PRIVATE_KEY_SEC1_BASE64 = (
    'MHcCAQEEIHjt7c+VnkIkN6RW7QgZPFNLb/9AZEhqSYYMtwrlLb3WoAoGCCqGSM49'
    'AwEHoUQDQgAEv2FjRpMtADMZ4zoZxshV9chEkembgzZnXSUNe+DA8dKqXN/7qTcZ'
    'jYJHKIi+Rn88zUGqCJo3DWF/X+ufVfdU2g=='
)


@pytest.fixture(autouse=True)
def _isolated_environ(isolated_environ):
    """Keep unit tests independent of the developer's AWS environment."""


@pytest.fixture
def private_key():
    """Loads a fixed private key"""
    return EC.new_key_from_der_data(
        base64.b64decode(EC_PRIVATE_KEY_SEC1_BASE64)
    )


@pytest.fixture
def fake_build_dpop_header(private_key):
    """Overrides DPoP signing with frozen key, URI, and UID"""
    return partial(
        build_dpop_header,
        private_key=private_key,
        uri='https://foobar/v1/token',
        uid='uniqueid',
        ts=1760014198,
    )
