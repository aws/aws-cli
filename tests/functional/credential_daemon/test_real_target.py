# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest

from tests.utils.credential_daemon import FakeCredentialDaemon
from tests.utils.credential_daemon.real import (
    TARGET_ENV,
    RealCredentialDaemon,
    real_target,
)


def test_every_fake_only_name_is_the_fakes():
    fake = FakeCredentialDaemon()
    missing = [
        name
        for name in RealCredentialDaemon.FAKE_ONLY
        if not hasattr(fake, name)
    ]
    assert missing == []


def test_a_fake_only_name_says_to_mark_the_test():
    daemon = RealCredentialDaemon('/nowhere')
    with pytest.raises(AttributeError, match='mark the test'):
        daemon.calls


@pytest.mark.parametrize(
    'value, real', [(None, False), ('fake', False), ('real', True)]
)
def test_the_target(monkeypatch, value, real):
    if value is None:
        monkeypatch.delenv(TARGET_ENV, raising=False)
    else:
        monkeypatch.setenv(TARGET_ENV, value)
    assert real_target() is real


def test_an_unknown_target_is_refused(monkeypatch):
    monkeypatch.setenv(TARGET_ENV, 'Real')
    with pytest.raises(ValueError, match='fake or real'):
        real_target()
