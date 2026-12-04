# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import re
import urllib.parse
from pathlib import Path

import pytest

from tests.utils.credential_daemon import (
    KIND_SSO,
    LOGIN_METHOD,
    NO_SESSION,
    RawClient,
)

FAKE_DIR = Path(__file__).resolve().parents[2] / 'utils' / 'credential_daemon'
# What a real AWS sign-in or endpoint URL has in it.
REAL_HOST_LITERALS = ('amazonaws.com', 'aws.amazon.com', 'signin.aws')
LOOPBACK = ('127.0.0.1', '::1')
URL_RE = re.compile(r'[a-z][a-z0-9+.-]*://[^\s\'"]+', re.IGNORECASE)

LOGIN = {'type': 'aws_login', 'region': 'us-west-2'}
SSO = {
    'type': 'sso',
    'start_url': 'https://acme.awsapps.com/start',
    'sso_region': 'us-east-1',
}


def bootstrap(provider, name='dev'):
    params = {'provider': provider, 'creator': 'aws-cli'}
    if name is not None:
        params['credential'] = name
    return 'credential/bootstrap', params


# Every sign-in the fake runs: (method, params, credential to seed first).
SIGN_INS = {
    'aws login': (*bootstrap(LOGIN), None),
    'aws login by name_prefix': (
        'credential/bootstrap',
        {'name_prefix': 'login.', 'provider': LOGIN, 'creator': 'aws-cli'},
        None,
    ),
    'aws login --remote': (*bootstrap(dict(LOGIN, remote=True)), None),
    'aws login multi-role': (
        *bootstrap({'type': 'aws_login', 'multi_role': True}, name=None),
        None,
    ),
    'sso auth code': (*bootstrap(SSO), None),
    'sso device code': (*bootstrap(dict(SSO, use_device_code=True)), None),
    'aws login again': (LOGIN_METHOD, {'credential': 'dev'}, {}),
    'sso again after sign-out': (
        LOGIN_METHOD,
        {'credential': 'dev'},
        {'kind': KIND_SSO, 'principal': None, 'status': NO_SESSION},
    ),
}


def answer(client, notification):
    """Answer each prompt as a customer would, picking the first role."""
    kind = notification['type']
    request_id = notification['request_id']
    if kind == 'authorize_code':
        client.respond(request_id, selection='abc123')
    elif kind == 'select_role':
        role = notification['roles'][0]
        client.respond(
            request_id,
            roles=[
                {
                    'account_id': role['account_id'],
                    'role_name': role['role_name'],
                }
            ],
        )


def urls_in(value):
    """Every URL in a JSON value, and every URL in their query strings."""
    if isinstance(value, dict):
        return [url for v in value.values() for url in urls_in(v)]
    if isinstance(value, list):
        return [url for v in value for url in urls_in(v)]
    if not isinstance(value, str):
        return []
    found = []
    for url in URL_RE.findall(value):
        found.append(url)
        query = urllib.parse.urlsplit(url).query
        for _, v in urllib.parse.parse_qsl(query):
            found.extend(urls_in(v))
    return found


def is_safe(url):
    host = urllib.parse.urlsplit(url).hostname or ''
    return host.endswith('.invalid') or host in LOOPBACK


@pytest.mark.parametrize(
    'method, params, seed', SIGN_INS.values(), ids=list(SIGN_INS)
)
def test_sign_in_urls_never_reach_aws(fake, method, params, seed):
    if seed is not None:
        fake.seed('dev', **seed)
    with RawClient(fake.socket_path) as client:
        result = client.call(method, params, on_notification=answer)
        urls = urls_in(client.notifications) + urls_in(result)
    assert urls, 'this sign-in sent no URL; is the path still covered?'
    assert [url for url in urls if not is_safe(url)] == []


@pytest.mark.parametrize(
    'url',
    [
        'https://us-east-1.signin.aws.amazon.com/v1/authorize',
        'https://oidc.us-east-1.amazonaws.com/authorize',
        'https://invalid.example.com/',
    ],
)
def test_a_real_host_fails_the_check(url):
    assert not is_safe(url)


def test_a_real_host_in_a_redirect_is_found():
    redirect = urllib.parse.quote('https://signin.aws.amazon.com/x', safe='')
    url = f'https://us-east-1.signin.credential-daemon.invalid/?r={redirect}'
    assert [u for u in urls_in(url) if not is_safe(u)] == [
        'https://signin.aws.amazon.com/x'
    ]


def test_the_fake_names_no_real_aws_host():
    files = sorted(FAKE_DIR.rglob('*.py'))
    assert files
    found = [
        f'{path.name}:{number}: {line.strip()}'
        for path in files
        for number, line in enumerate(
            path.read_text(encoding='utf-8').splitlines(), 1
        )
        if any(lit in line.lower() for lit in REAL_HOST_LITERALS)
    ]
    assert found == []
