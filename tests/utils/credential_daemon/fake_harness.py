# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import contextlib
import secrets

from tests.utils.credential_daemon._protocol import (
    DEFAULT_IAM_USER_PRINCIPAL,
    SEED_REGION,
)
from tests.utils.credential_daemon.server import FakeCredentialDaemon

# How long a sign-in waits for follow(), so a broken follow fails fast.
SIGN_IN_TIMEOUT = 10


class _HarnessedFake(FakeCredentialDaemon):
    """A fake that knows each access key's IAM user, and whose credential
    each handed-out key came from."""

    def __init__(self, key_owners):
        super().__init__(signin='manual', auth_timeout=SIGN_IN_TIMEOUT)
        self._key_owners = key_owners
        self.handed_out = {}

    def _bootstrap_iam_user(self, params, provider):
        with self._lock:
            self.iam_user_principal = self._key_owners.get(
                provider.get('access_key_id'), DEFAULT_IAM_USER_PRINCIPAL
            )
        return super()._bootstrap_iam_user(params, provider)

    def _get(self, params):
        result = super()._get(params)
        credential = self.credential(result['credential'])
        self.handed_out[result['material']['access_key_id']] = (
            credential.principal
        )
        return result


class FakeHarness:
    """The credential_daemon_harness contract (real.py) on the fake. Its
    sign-ins wait until follow() finishes them."""

    def __init__(self):
        self.env = {}
        self.errors = []
        self._key_owners = {}
        self._fake = None

    @property
    def sign_in_origin(self):
        return self._fake.sign_in_origin(SEED_REGION)

    @contextlib.contextmanager
    def daemon(self):
        with _HarnessedFake(self._key_owners) as fake:
            self._fake = fake
            yield fake.socket_path

    def follow(self, url):
        if not self._fake.complete_signin():
            self.errors.append(f'{url}: no sign-in was waiting')

    def set_principal(self, arn):
        self._fake.next_principal = arn

    def iam_keys(self, arn):
        access_key_id = 'AKIA' + secrets.token_hex(8).upper()
        self._key_owners[access_key_id] = arn
        return access_key_id, secrets.token_urlsafe(30)

    def identity(self, access_key_id):
        return self._fake.handed_out.get(access_key_id)
