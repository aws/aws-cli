# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import json
import os
from datetime import datetime, timedelta, timezone

import botocore.credentials
import pytest
from botocore.credentials import (
    CredentialDaemonFetcher,
    CredentialDaemonProvider,
    invalidate_rejected_credentials,
)
from botocore.exceptions import RefreshNonRecoverableError

from tests import mock
from tests.utils.credential_daemon._protocol import DomainError

CASES_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    os.pardir,
    os.pardir,
    'unit',
    'botocore',
    'credential_refresh',
    'credential-refresh-tests.json',
)
# The SEP's nonRecoverableError: each daemon error that ends a
# credential until the customer acts.
NON_RECOVERABLE = [
    'REAUTH_REQUIRED',
    'CREDENTIAL_NOT_FOUND',
    'UNSUPPORTED_MATERIAL',
]
SEED_EXPIRES_IN = {
    'valid': timedelta(minutes=20),
    'advisory': timedelta(minutes=4),
    'mandatory': timedelta(seconds=30),
    'expired': timedelta(seconds=-30),
}


def _iso(value):
    return value.strftime('%Y-%m-%dT%H:%M:%SZ')


class Clock:
    def __init__(self):
        self.now = datetime(2021, 12, 10, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


class DaemonSourceHarness:
    def __init__(self, test_case, non_recoverable, fake, monkeypatch):
        self._test_case = test_case
        self._non_recoverable = non_recoverable
        self._fake = fake
        self._monkeypatch = monkeypatch
        self._clock = Clock()
        self._refresh_backoff_seconds = test_case['given'].get(
            'refreshBackoffSeconds', 75
        )
        self._response = None
        self._lifetime_seconds = 3600
        self._fetch_count = 0
        self._dead_socket = os.path.join(
            os.path.dirname(fake.socket_path), 'not-running.sock'
        )
        monkeypatch.setattr(botocore.credentials, '_local_now', self._clock)
        fetch = CredentialDaemonFetcher.fetch_credentials

        def counting_fetch(fetcher):
            self._fetch_count += 1
            return fetch(fetcher)

        monkeypatch.setattr(
            CredentialDaemonFetcher, 'fetch_credentials', counting_fetch
        )
        fake.seed('dev')
        self._get = fake._methods['credential/get']
        fake._methods['credential/get'] = self._credential_get
        self._provider = CredentialDaemonProvider(
            load_config=lambda: {
                'profiles': {'dev': {'credential_daemon': 'dev'}}
            },
            profile_name='dev',
        )
        self._creds = None
        if test_case['given']['cachedCredentials'] != 'none':
            self._arm({'response': 'seed'})
            self._creds = self._provider.load()
            self._response = None

    def uniform_random(self, low, high):
        if low == 60 and 90 <= high <= 600:
            assert low <= self._refresh_backoff_seconds <= high
            return self._refresh_backoff_seconds
        if (low, high) == (1, 5):
            return 5
        raise AssertionError(
            f"Unexpected random.uniform call with bounds {(low, high)}"
        )

    def run_step(self, step):
        step_type = step['type']
        if step_type == 'advanceTime':
            self._clock.advance(step['seconds'])
            return None
        if step_type == 'invalidate':
            # The path the client takes when a service says ExpiredToken.
            if self._creds is not None:
                invalidate_rejected_credentials(
                    self._creds,
                    'ExpiredToken',
                    None,
                    step['rejectedAccessKeyId'],
                )
            return None
        if step_type != 'getCredentials':
            raise AssertionError(f"Unknown step type: {step_type}")

        self._arm(step)
        rate_limited = self._creds is not None and bool(
            self._creds._in_refresh_backoff()
        )
        previous_access_key = self._current_access_key()
        had_cached_credentials = previous_access_key is not None
        fetch_count = self._fetch_count
        try:
            if self._creds is None:
                # The provider fetches in load(); what it got is the result.
                self._creds = self._provider.load()
                frozen = self._creds._frozen_credentials
            else:
                frozen = self._creds.get_frozen_credentials()
        except Exception as error:
            return {
                'result': self._result_from_error(
                    error, had_cached_credentials
                ),
                'sourceContacted': self._fetch_count != fetch_count,
                'rateLimited': rate_limited,
            }
        finally:
            self._response = None

        result = 'cachedCredentials'
        if previous_access_key != frozen.access_key:
            result = 'newCredentials'
        actual = {
            'result': result,
            'sourceContacted': self._fetch_count != fetch_count,
            'rateLimited': rate_limited,
        }
        if result == 'newCredentials':
            actual['advisoryWindowSeconds'] = (
                self._creds._advisory_refresh_timeout
            )
        return actual

    def _arm(self, step):
        self._lifetime_seconds = step.get('lifetimeSeconds', 3600)
        self._response = step.get('response')
        socket_path = self._fake.socket_path
        if self._response == 'error':
            # NOT_RUNNING: nothing listens on the socket.
            socket_path = self._dead_socket
        elif self._response == 'nonRecoverableError':
            self._response = self._non_recoverable
        self._monkeypatch.setenv('AWS_CREDENTIAL_DAEMON_SOCKET', socket_path)

    def _credential_get(self, params):
        response = self._response
        if response is None:
            raise AssertionError(
                "Credential source was contacted unexpectedly"
            )
        if response in ('REAUTH_REQUIRED', 'CREDENTIAL_NOT_FOUND'):
            raise DomainError(response, f'Injected {response}')
        result = self._get(params)
        material = result['material']
        now = self._clock()
        lifetime = timedelta(seconds=self._lifetime_seconds)
        if response == 'seed':
            given = self._test_case['given']
            material['access_key_id'] = given.get(
                'accessKeyId', 'ORIGINAL-ACCESS'
            )
            expires_at = now + SEED_EXPIRES_IN[given['cachedCredentials']]
        elif response == 'freshCredentials':
            material['access_key_id'] = f'NEW-ACCESS-{self._fetch_count}'
            expires_at = now + lifetime
        elif response == 'staleCredentials':
            material['access_key_id'] = f'STALE-ACCESS-{self._fetch_count}'
            expires_at = now
        elif response == 'sameCredentials':
            material['access_key_id'] = self._current_access_key()
            expires_at = now + lifetime
        elif response == 'UNSUPPORTED_MATERIAL':
            material['type'] = 'bearer'
            expires_at = now + lifetime
        else:
            raise AssertionError(f"Unknown refresh response: {response}")
        result['expires_at'] = _iso(expires_at)
        return result

    def _current_access_key(self):
        if self._creds is None or self._creds._frozen_credentials is None:
            return None
        return self._creds._frozen_credentials.access_key

    def _result_from_error(self, error, had_cached_credentials):
        if isinstance(error, RefreshNonRecoverableError):
            return 'nonRecoverableError'
        if not had_cached_credentials:
            return 'noCredentialsError'
        raise AssertionError(
            f"Unexpected exception for modeled lifecycle case: {error!r}"
        )


def _load_cases():
    with open(CASES_FILE, encoding='utf-8') as f:
        test_cases = json.load(f)
    params = []
    for test_case in test_cases:
        uses_non_recoverable = any(
            step.get('response') == 'nonRecoverableError'
            for step in test_case['steps']
        )
        if not uses_non_recoverable:
            params.append(pytest.param(test_case, None, id=test_case['id']))
            continue
        for code in NON_RECOVERABLE:
            params.append(
                pytest.param(test_case, code, id=f"{test_case['id']}[{code}]")
            )
    return params


@pytest.mark.fake_only
@pytest.mark.parametrize('test_case,non_recoverable', _load_cases())
def test_credential_refresh_lifecycle(
    test_case, non_recoverable, fake, monkeypatch
):
    if 'configuredAdvisoryWindowSeconds' in test_case['given']:
        pytest.skip(
            "Botocore does not support customer configuration of refresh "
            "windows."
        )
    harness = DaemonSourceHarness(
        test_case, non_recoverable, fake, monkeypatch
    )
    with mock.patch(
        'botocore.credentials.random.uniform',
        side_effect=harness.uniform_random,
    ):
        for step in test_case['steps']:
            actual = harness.run_step(step)
            if actual is None:
                continue
            for key, expected in step['expected'].items():
                assert actual[key] == expected, key
