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
from unittest.mock import patch

import pytest

from awscli.customizations.amplifygen3.local import (
    _image,
    _registry,
    _shared,
    _signature,
)
from tests.unit.customizations.amplifygen3.local.signature_fixtures import (
    RELEASE_PROFILE,
)


@pytest.fixture(autouse=True)
def _exact_backoff():
    """Backoff delays without their random part, so a test can assert on them;
    `test_registry.py` checks the jitter itself."""
    with patch.object(_registry, "_random", lambda: 0.0):
        yield


@pytest.fixture(autouse=True)
def _no_registry_retry_delay():
    """Don't make the suite wait out the registry read's retry backoff
    (`_registry.RETRY_DELAY_SECS`); a test that cares patches it itself."""
    with patch.object(_registry.time, "sleep"):
        yield


@pytest.fixture(autouse=True)
def _isolate_stopped_logs(tmp_path):
    """Keep the logs `local stop` saves (`_shared.STOPPED_LOGS_DIR`) out of the
    user's home: each test gets an empty directory of its own."""
    with patch.object(_shared, "STOPPED_LOGS_DIR", tmp_path / "stopped-logs"):
        yield


@pytest.fixture(autouse=True)
def _release_profile():
    """The release trusts `signature_fixtures.RELEASE_PROFILE` alone, so a test
    names no real signing account."""
    with patch.object(
        _image,
        "TRUSTED_SIGNING_PROFILE_SHA256",
        _signature.profile_sha256(RELEASE_PROFILE),
    ):
        yield
