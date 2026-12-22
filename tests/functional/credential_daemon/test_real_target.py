# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import inspect

import pytest
from botocore.credential_daemon.client import (
    CredentialDaemonClient as BotocoreCredentialDaemonClient,
)

from awscli.customizations.credential_daemon.client import (
    CredentialDaemonClient,
)
from tests import mock
from tests.utils.credential_daemon import FakeCredentialDaemon
from tests.utils.credential_daemon.real import (
    TARGET_ENV,
    RealCredentialDaemon,
    keeps_default_timeouts,
    real_target,
)
from tests.utils.credential_daemon.timeouts import SCRIPTED_CALL_TIMEOUT


def test_every_fake_only_name_is_the_fakes():
    fake = FakeCredentialDaemon()
    missing = [
        name
        for name in RealCredentialDaemon.FAKE_ONLY
        if not hasattr(fake, name)
    ]
    assert missing == []


def test_a_fake_only_name_says_to_mark_the_test():
    daemon = RealCredentialDaemon('/nowhere', mock.Mock())
    with pytest.raises(AttributeError, match='mark the test'):
        daemon.calls
    with pytest.raises(AttributeError, match='mark the test'):
        daemon.iam_user_principal = 'arn:aws:iam::123456789012:user/other'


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


@pytest.mark.parametrize(
    'target, fixturenames, keeps',
    [
        ('fake', ['fake'], False),
        ('fake', [], False),
        ('real', ['fake'], True),
        # A scripted server, not the real daemon.
        ('real', [], False),
        ('fake', ['default_client_timeouts'], True),
        ('real', ['default_client_timeouts'], True),
    ],
)
def test_which_tests_keep_the_default_timeouts(
    monkeypatch, target, fixturenames, keeps
):
    monkeypatch.setenv(TARGET_ENV, target)
    assert keeps_default_timeouts(fixturenames) is keeps


@pytest.mark.parametrize(
    'cls',
    [CredentialDaemonClient, BotocoreCredentialDaemonClient],
    ids=['awscli', 'botocore'],
)
def test_a_test_without_the_daemon_gets_the_scripted_timeouts(cls):
    # On either target: this test doesn't use the fake fixture.
    parameters = inspect.signature(cls.__init__).parameters
    timeouts = (
        parameters['timeout'].default,
        parameters['connect_timeout'].default,
    )
    assert timeouts == (SCRIPTED_CALL_TIMEOUT, SCRIPTED_CALL_TIMEOUT)
