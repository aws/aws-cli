# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import socket
import threading

import pytest

if not hasattr(socket, 'AF_UNIX'):
    pytest.skip(
        'The credential daemon uses Unix sockets', allow_module_level=True
    )

from awscli.customizations.credential_daemon.client import (
    CredentialDaemonClient,
)
from awscli.customizations.exceptions import ConfigurationError
from tests.functional.credential_daemon.login_helpers import (
    login,
    read_config,
    write_config,
)
from tests.utils.credential_daemon import (
    DEFAULT_PRINCIPAL,
    NO_SESSION,
    FakeCredentialDaemon,
    identity_credential_name,
)

# Both terminals sign in as alice on Admin, so the credential daemon names
# both sessions this.
SHARED = identity_credential_name('login.', DEFAULT_PRINCIPAL)
BOB = 'arn:aws:sts::123456789012:assumed-role/ReadOnly/bob'
BOB_NAME = 'login.123456789012-role-ReadOnly'
WAIT = 10


class SecondTerminalDaemon(FakeCredentialDaemon):
    """Holds the first browser sign-in until the test lets it go, as a
    customer who takes a while in the browser. Later sign-ins (the second
    terminal's) go straight through. Nothing in the CLI is patched: the
    second terminal's aws login runs fully while the first one is waiting
    on its credential/bootstrap reply."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.first_in_browser = threading.Event()
        self.release_first = threading.Event()
        self._sign_ins = 0

    def _sign_in(self, name, region, provider, interaction):
        with self._lock:
            self._sign_ins += 1
            first = self._sign_ins == 1
        if first:
            self.first_in_browser.set()
            if not self.release_first.wait(WAIT):
                raise AssertionError('the test never released sign-in A')
        return super()._sign_in(name, region, provider, interaction)


@pytest.fixture
def fake():
    with SecondTerminalDaemon() as fake:
        yield fake


def run_two_terminals(fake, aws_dir, before_release=None, **a_kwargs):
    """Terminal A runs aws login --profile a and waits in the browser
    (after it listed the credential daemon's rows); terminal B runs aws
    login --profile b to the end; then A finishes. Returns A's error."""
    errors = []

    def terminal_a():
        try:
            login(fake, **a_kwargs)
        except BaseException as e:
            errors.append(e)

    a = threading.Thread(target=terminal_a, daemon=True)
    a.start()
    assert fake.first_in_browser.wait(WAIT), 'A never reached the browser'
    # A listed rows before the browser: SHARED wasn't there.
    assert fake.credential(SHARED) is None
    login(fake, profile='b', storage_answer=True)
    assert f'credential_daemon = {SHARED}' in read_config(aws_dir)
    assert fake.credential(SHARED).status != NO_SESSION
    if before_release is not None:
        before_release()
    fake.release_first.set()
    a.join(WAIT)
    assert not a.is_alive(), 'aws login in terminal A hung'
    return errors[0] if errors else None


def assert_b_still_signed_in(fake, aws_dir):
    config = read_config(aws_dir)
    assert (
        f'[profile b]\ncredential_storage = daemon\n'
        f'credential_daemon = {SHARED}\n'
    ) in config, config
    credential = fake.credential(SHARED)
    logouts = [p for m, p in fake.calls if m == 'credential/logout']
    assert credential.status != NO_SESSION and credential.secrets, (
        f'[profile b] names {SHARED!r}, which terminal B signed in, but '
        f"terminal A's failed sign-in signed it out "
        f'(status {credential.status!r}, credential/logout calls {logouts})'
    )
    # B's next command gets credentials.
    CredentialDaemonClient(socket_path=fake.socket_path).get_credentials(
        SHARED
    )


def test_failed_credential_check_keeps_other_terminals_session(
    fake, aws_dir, browser
):
    # A: a new profile. The check that the credential daemon hands out
    # the new credential fails, after B signed it in for 'b'.
    error = run_two_terminals(
        fake,
        aws_dir,
        before_release=lambda: fake.fail_next(
            'credential/get', 'REAUTH_REQUIRED'
        ),
        profile='a',
        storage_answer=True,
    )
    assert isinstance(error, ConfigurationError), error
    assert_b_still_signed_in(fake, aws_dir)


def test_refused_identity_change_keeps_other_terminals_session(
    fake, aws_dir, browser
):
    # A: a script (no terminal) on a profile signed in as bob; signing in
    # as alice is refused.
    fake.seed(BOB_NAME, principal=BOB)
    write_config(
        aws_dir,
        f'''
        [profile a]
        credential_daemon = {BOB_NAME}
        ''',
    )
    error = run_two_terminals(fake, aws_dir, profile='a', tty=False)
    assert isinstance(error, ConfigurationError), error
    assert_b_still_signed_in(fake, aws_dir)


def test_declined_identity_change_keeps_other_terminals_session(
    fake, aws_dir, browser
):
    # A: the customer answers no to the identity change.
    fake.seed(BOB_NAME, principal=BOB)
    write_config(
        aws_dir,
        f'''
        [profile a]
        credential_daemon = {BOB_NAME}
        ''',
    )
    error = run_two_terminals(fake, aws_dir, profile='a', replace=False)
    assert error is None, error
    assert_b_still_signed_in(fake, aws_dir)
