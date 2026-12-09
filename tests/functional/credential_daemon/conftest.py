# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fixtures shared by the credential daemon functional tests."""

import os

import pytest
from botocore.credential_daemon.transport import _Connection

from awscli.compat import is_windows
from tests import mock
from tests.functional.credential_daemon.login_helpers import HANDLER
from tests.utils.credential_daemon import FakeCredentialDaemon, RawClient
from tests.utils.credential_daemon.pauses import PauseWatch
from tests.utils.credential_daemon.real import (
    HARNESS_FIXTURE,
    SOCKET_ENV,
    RealCredentialDaemon,
    keeps_default_timeouts,
    real_target,
)
from tests.utils.credential_daemon.timeouts import scripted_client_timeouts

# What a developer's own shell or ~/.aws could otherwise feed into a test.
CLEARED_ENV_VARS = (
    'AWS_PROFILE',
    'AWS_DEFAULT_PROFILE',
    'AWS_ACCESS_KEY_ID',
    'AWS_SECRET_ACCESS_KEY',
    'AWS_SESSION_TOKEN',
    'AWS_CREDENTIAL_STORAGE',
    'AWS_CREDENTIAL_DAEMON_SOCKET',
    'AWS_ROLE_ARN',
    'AWS_WEB_IDENTITY_TOKEN_FILE',
    'AWS_CONTAINER_CREDENTIALS_RELATIVE_URI',
    'AWS_CONTAINER_CREDENTIALS_FULL_URI',
    'AWS_REGION',
    'AWS_DEFAULT_REGION',
    'AWS_CONFIG_FILE',
    'AWS_SHARED_CREDENTIALS_FILE',
    'AWS_LOGIN_CACHE_DIRECTORY',
)

PAUSES = PauseWatch()


def pytest_runtest_setup(item):
    PAUSES.reset()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    # A failed test's report says how long the process was kept from
    # running, so a CI timeout shows whether the code was slow.
    report = (yield).get_result()
    if report.failed:
        report.sections.append(('Pauses', PAUSES.describe()))


@pytest.fixture
def pauses():
    return PAUSES


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path_factory):
    """No developer environment, and no real ~/.aws, in any test."""
    for name in CLEARED_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    set_home(monkeypatch, tmp_path_factory.mktemp('home'))


def set_home(monkeypatch, path):
    monkeypatch.setenv('HOME', str(path))
    # Windows finds ~ from USERPROFILE, not HOME.
    monkeypatch.setenv('USERPROFILE', str(path))


@pytest.fixture(autouse=True)
def scripted_timeouts(request):
    """Clients wait generously on the fake and the scripted daemons, so a
    stalled CI runner doesn't trip the 5-second call timeout. A test about
    the default timeouts asks for ``default_client_timeouts`` instead, and
    one on a real credential daemon keeps the defaults too."""
    if keeps_default_timeouts(request.fixturenames):
        yield
        return
    with scripted_client_timeouts():
        yield


@pytest.fixture
def default_client_timeouts():
    """The client's own default timeouts, for a test about them."""


def pytest_collection_modifyitems(config, items):
    if not real_target():
        return
    skip = pytest.mark.skip(reason='needs the fake credential daemon')
    for item in items:
        if 'fake_only' in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def fake(request, monkeypatch):
    """A fake credential daemon. Parametrize it indirectly to pass
    FakeCredentialDaemon's options, or override it as ``fake(fake)`` to seed
    it.

    With CREDSD_TEST_TARGET=real it's a RealCredentialDaemon instead: a
    fresh real credential daemon from the credential_daemon_harness fixture
    when a plugin provides one, else the one on CREDSD_TEST_SOCKET. Tests
    that pass FakeCredentialDaemon options are fake_only.

    Windows has no Unix sockets, so every test that uses the fake skips
    there; the tests that don't need it still run.
    """
    if is_windows:
        pytest.skip('The fake credential daemon needs Unix sockets')
    if real_target():
        yield from _real_daemon(request, monkeypatch)
        return
    with FakeCredentialDaemon(**getattr(request, 'param', {})) as fake:
        yield fake


def _real_daemon(request, monkeypatch):
    if getattr(request, 'param', None):
        pytest.skip('FakeCredentialDaemon options are fake-only')
    try:
        harness = request.getfixturevalue(HARNESS_FIXTURE)
    except pytest.FixtureLookupError:
        harness = None
    if harness is None:
        path = os.environ.get(SOCKET_ENV)
        if not path:
            pytest.fail(f'CREDSD_TEST_TARGET=real needs {SOCKET_ENV}')
        yield RealCredentialDaemon(path)
        return
    for name, value in harness.env.items():
        monkeypatch.setenv(name, value)
    with harness.daemon() as path:
        daemon = RealCredentialDaemon(path, harness)
        # Each sign-in page the daemon sends is followed as a person would,
        # as the fake finishes its own sign-ins: on the CLI's connections
        # and on a test's RawClient, whether or not a browser opens. No
        # real browser opens.
        monkeypatch.setattr(
            _Connection, '_receive', daemon.following(_Connection._receive)
        )
        monkeypatch.setattr(
            RawClient, 'read', daemon.following(RawClient.read)
        )
        monkeypatch.setattr(
            RawClient, 'call', daemon.reconnecting(RawClient.call)
        )
        monkeypatch.setattr('webbrowser.open_new_tab', mock.Mock())
        monkeypatch.setattr('webbrowser.open', mock.Mock())
        yield daemon
        daemon.join()
    if harness.errors:
        pytest.fail(f'A sign-in page failed: {harness.errors}')


@pytest.fixture
def aws_dir(tmp_path, monkeypatch):
    # No real ~/.aws. HOME is a folder of its own, so the paths the
    # messages show are the full ones.
    (tmp_path / 'home').mkdir()
    set_home(monkeypatch, tmp_path / 'home')
    monkeypatch.setenv('AWS_CONFIG_FILE', str(tmp_path / 'config'))
    monkeypatch.setenv(
        'AWS_SHARED_CREDENTIALS_FILE', str(tmp_path / 'credentials')
    )
    monkeypatch.setenv('AWS_LOGIN_CACHE_DIRECTORY', str(tmp_path / 'cache'))
    (tmp_path / 'config').write_text('')
    return tmp_path


@pytest.fixture
def home_aws_dir(tmp_path, monkeypatch):
    """~/.aws, with the files named the way a customer writes them, so the
    messages show them with ~."""
    set_home(monkeypatch, tmp_path)
    monkeypatch.setenv('AWS_CONFIG_FILE', '~/.aws/config')
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', '~/.aws/credentials')
    home_aws_dir = tmp_path / '.aws'
    home_aws_dir.mkdir()
    (home_aws_dir / 'config').write_text('')
    (home_aws_dir / 'credentials').write_text('')
    return home_aws_dir


@pytest.fixture
def daemon_env(fake, monkeypatch):
    """Point AWS_CREDENTIAL_DAEMON_SOCKET at the fake."""
    monkeypatch.setenv('AWS_CREDENTIAL_DAEMON_SOCKET', fake.socket_path)


@pytest.fixture
def browser():
    with mock.patch(f'{HANDLER}.open_browser_with_original_ld_path') as open_:
        yield open_
