# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import dataclasses
import os
import threading

import pytest
from botocore.credential_daemon.transport import _Connection

from tests import mock
from tests.utils.credential_daemon._protocol import (
    ACTIVE,
    DEFAULT_PRINCIPAL,
    DEFAULT_START_URL,
    KIND_IAM_USER,
    KIND_LOGIN,
    KIND_SSO,
    NO_SESSION,
    SEED_REGION,
)
from tests.utils.credential_daemon.rawclient import RawClient, RawRpcError

# CREDSD_TEST_TARGET=real runs the tests against a real credential daemon:
# a fresh one per test from the harness fixture, which a plugin provides.
TARGET_ENV = 'CREDSD_TEST_TARGET'
# What a real credential daemon needs from outside it, and the fake does
# itself. The plugin's fixture of this name returns an object with:
# - daemon(): a context manager that starts a credential daemon with no
#   credentials and yields its socket path;
# - follow(url): finish a sign-in's browser step, as a person would;
# - set_principal(arn): who the next aws login signs in as;
# - iam_keys(arn): (access_key_id, secret_access_key) that map back to arn;
# - identity(access_key_id): who handed-out keys belong to, or None;
# - sign_in_origin: where aws login's sign-in pages start;
# - env: variables the CLI needs, such as AWS_CA_BUNDLE;
# - errors: sign-in pages that failed to load.
HARNESS_FIXTURE = 'credential_daemon_harness'
SEED_SSO_REGION = 'us-east-1'
NO_MATERIAL_CODES = ('REAUTH_REQUIRED', 'CREDENTIAL_NOT_FOUND')


def real_target():
    """Whether this run is against a real credential daemon."""
    target = os.environ.get(TARGET_ENV) or 'fake'
    if target not in ('fake', 'real'):
        raise ValueError(f'{TARGET_ENV} must be fake or real, not {target}')
    return target == 'real'


def assert_no_approval_requests(fake):
    """No approval is pending, as far as the target shows it."""
    # A real credential daemon's requests go to the box's approver; a
    # pending one there fails the call itself, which the test checks.
    if not real_target():
        assert fake.approval_requests() == []


def keeps_default_timeouts(fixturenames):
    """Whether a test's clients keep their own default timeouts instead of
    the scripted ones: a test about the defaults, or one that talks to a
    real credential daemon."""
    # A real credential daemon slower than the shipped 1-second connect and
    # 5-second call timeouts should fail the run, not pass under 30 seconds.
    # A test on a scripted server still gets 30, so a stalled runner
    # doesn't fail it.
    if 'default_client_timeouts' in fixturenames:
        return True
    return real_target() and 'fake' in fixturenames


@dataclasses.dataclass(frozen=True)
class RealCredential:
    """A credential as ``fake.credential(name)`` returns it, read through
    ``credential/list`` and ``credential/get``."""

    daemon: object
    name: str
    kind: object
    status: object
    tags: dict

    @property
    def secrets(self):
        return self.daemon.get_material(self.name)

    @property
    def principal(self):
        material = self.secrets
        if not material:
            return None
        return self.daemon.identity(material.get('access_key_id'))


def _pick_first(client, progress):
    """Answer an SSO sign-in's account or role question with the first
    one, as the CLI's pickers send it (no request_id)."""
    kind = progress.get('type')
    if kind == 'select_account':
        selection = progress['accounts'][0]['id']
    elif kind == 'select_role':
        role = progress['roles'][0]
        selection = role['role_name'] if isinstance(role, dict) else role
    else:
        return
    client.send(
        {
            'jsonrpc': '2.0',
            'method': 'credential/bootstrap/respond',
            'params': {'selection': selection},
        }
    )


def _fake_only(name):
    return AttributeError(
        f'fake.{name} is fake-only: mark the test @pytest.mark.fake_only'
    )


class RealCredentialDaemon:
    """A real credential daemon, with the parts of the fake's Python API a
    test can use against any credential daemon.

    Tests that need the rest (fault injection, recorded calls, sign-ins
    held open) are marked ``fake_only`` and skipped here. Reading or setting
    a fake-only name raises AttributeError, so a test that needs one fails
    until it's marked.
    """

    FAKE_ONLY = {
        'calls',
        'fail_next',
        'refuse_caller_identity',
        'set_config_invalid',
        'need_approval_next',
        'expire',
        'set_sso_logout',
        'protocol_version',
        'waiting_signins',
        'complete_signin',
        'reset',
        'stop',
        'serve_forever',
        'roles',
        'iam_user_principal',
        'next_home_region',
        'fail_after_sign_in',
    }

    def __init__(self, socket_path, harness):
        self._socket_path = socket_path
        self._harness = harness
        self._principal = DEFAULT_PRINCIPAL
        self._threads = []
        harness.set_principal(DEFAULT_PRINCIPAL)

    def __getattr__(self, name):
        if name in self.FAKE_ONLY:
            raise _fake_only(name)
        raise AttributeError(name)

    def __setattr__(self, name, value):
        # Setting one, such as fake.iam_user_principal, would otherwise
        # pass silently and change nothing in the real credential daemon.
        if name in self.FAKE_ONLY:
            raise _fake_only(name)
        super().__setattr__(name, value)

    @property
    def socket_path(self):
        return self._socket_path

    @property
    def next_principal(self):
        return self._principal

    @next_principal.setter
    def next_principal(self, arn):
        self._principal = arn
        self._harness.set_principal(arn)

    def _call(self, method, params=None, on_notification=None):
        with RawClient(self._socket_path, timeout=60) as client:
            return client.call(method, params, on_notification)

    def list_rows(self):
        return self._call('credential/list', {})['credentials']

    def credential(self, name):
        for row in self.list_rows():
            if row.get('credential') == name:
                return RealCredential(
                    self,
                    name,
                    row.get('source'),
                    row.get('status'),
                    row.get('tags') or {},
                )
        return None

    def get_material(self, name):
        try:
            result = self._call('credential/get', {'credential': name})
        except RawRpcError as e:
            # Signed out or gone, as the fake's empty secrets; any other
            # error is the daemon's own and fails the test.
            if e.data_code in NO_MATERIAL_CODES:
                return None
            raise
        return result.get('material')

    def sign_in_origin(self, region):
        """Where the sign-in pages start: the harness's stub, any region."""
        return self._harness.sign_in_origin

    def identity(self, access_key_id):
        if not access_key_id:
            return None
        return self._harness.identity(access_key_id)

    @staticmethod
    def reconnecting(call):
        """Wrap RawClient.call to open a new connection first, as the CLI
        does for each call. credsd answers a connection opened before the
        caller's first credential as if the caller had none, even after a
        sign-in on it creates one; the fake has no such state."""

        def call_on_a_new_connection(client, *args, **kwargs):
            client.reconnect()
            return call(client, *args, **kwargs)

        return call_on_a_new_connection

    def follow(self, url):
        """Finish a sign-in's browser step on a thread, as $BROWSER does."""
        thread = threading.Thread(
            target=self._harness.follow, args=(url,), daemon=True
        )
        thread.start()
        self._threads.append(thread)

    def following(self, read):
        """Wrap a connection's read (RawClient.read, the CLI's
        _Connection._receive) so each sign-in page a progress message names
        is followed."""

        def read_and_follow(connection, *args):
            message = read(connection, *args)
            progress = message.get('params') if 'id' not in message else None
            if isinstance(progress, dict):
                # credsd's device code page is the bare verification_uri.
                url = (
                    progress.get('url')
                    or progress.get('verification_uri_complete')
                    or progress.get('verification_uri')
                )
                if url and progress.get('type') != 'authorize_code':
                    self.follow(url)
            return message

        return read_and_follow

    def seed(
        self,
        name,
        kind=KIND_LOGIN,
        principal=DEFAULT_PRINCIPAL,
        status=ACTIVE,
        account_id=None,
        mfa_serial=None,
        tags=None,
    ):
        """Create a credential the way a customer would, through the real
        credential daemon: a sign-in or stored keys, then tags, then a
        sign-out for ``NO_SESSION``."""
        if mfa_serial is not None or account_id is not None:
            pytest.skip('seeding mfa_serial or account_id is fake-only')
        if not principal or not principal.startswith('arn:'):
            pytest.skip(
                'seeding a credential with no readable ARN is fake-only'
            )
        if status not in (ACTIVE, NO_SESSION):
            pytest.skip(f'seeding a {status} credential is fake-only')
        if kind == KIND_LOGIN:
            self._harness.set_principal(principal)
            try:
                self._bootstrap(
                    name, {'type': KIND_LOGIN, 'region': SEED_REGION}
                )
            finally:
                self._harness.set_principal(self._principal)
        elif kind == KIND_IAM_USER:
            if status != ACTIVE:
                pytest.skip('stored keys have no session to sign out of')
            access_key_id, secret = self._harness.iam_keys(principal)
            self._bootstrap(
                name,
                {
                    'type': KIND_IAM_USER,
                    'access_key_id': access_key_id,
                    'secret_access_key': secret,
                    'region': SEED_REGION,
                },
            )
        elif kind == KIND_SSO:
            self._bootstrap(
                name,
                {
                    'type': KIND_SSO,
                    'start_url': DEFAULT_START_URL,
                    'sso_region': SEED_SSO_REGION,
                },
                on_notification=_pick_first,
            )
        else:
            pytest.skip(f'seeding a {kind} credential is fake-only')
        if tags:
            self._call('credential/tag', {'credential': name, 'set': tags})
        if status == NO_SESSION:
            self._call('credential/logout', {'credential': name})
        return self.credential(name)

    def _bootstrap(self, name, provider, on_notification=None):
        self._call(
            'credential/bootstrap',
            {'credential': name, 'provider': provider},
            on_notification,
        )

    def approval_requests(self):
        pytest.skip(
            'approvals need the box\'s root approver, which approves only '
            'names that carry a run tag'
        )

    def approve(self, request_id=None):
        self.approval_requests()

    def join(self, timeout=30):
        """Wait for the sign-in pages; one still loading is an error."""
        for thread in self._threads:
            thread.join(timeout)
            if thread.is_alive():
                self._harness.errors.append('a sign-in page never finished')


def real_daemon(request, monkeypatch):
    """The ``fake`` fixture's body on the real target: a fresh credential
    daemon from the harness fixture, as a RealCredentialDaemon."""
    if getattr(request, 'param', None):
        pytest.skip('FakeCredentialDaemon options are fake-only')
    try:
        harness = request.getfixturevalue(HARNESS_FIXTURE)
    except pytest.FixtureLookupError:
        pytest.fail(
            f'CREDSD_TEST_TARGET=real needs the {HARNESS_FIXTURE} fixture, '
            'from a pytest plugin (-p)'
        )
    for name, value in harness.env.items():
        monkeypatch.setenv(name, value)
    with harness.daemon() as path:
        daemon = RealCredentialDaemon(path, harness)
        # Follow each sign-in page, as a person would, on the CLI's
        # connections and a test's RawClient. No real browser opens.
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
