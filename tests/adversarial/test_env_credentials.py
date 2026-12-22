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
"""Credential sources under attack: credential_process, role chains, SSO
profiles, container and instance metadata endpoints.

Static environment credentials are removed in every case so the source
under test is the one the chain reaches.  A broken source is a
configuration problem: CONTRACT rc 253 before any service request, a
message that says what failed, and no leak of the secret the source
handed out.  Endpoints (IMDS, container) are loopback servers; nothing
leaves the host.
"""

from __future__ import annotations

import datetime
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

import pytest

from tests.adversarial import _env_support as sup
from tests.adversarial.harness.oracles import Finding
from tests.adversarial.harness.runner import AutoReply, Reply
from tests.adversarial.harness.sandbox import FAKE_ACCESS_KEY, FAKE_SECRET_KEY

pytestmark = [pytest.mark.adv_env]

NO_CREDS = dict(sup.NO_CREDS_ENV)
CLASSIC = 's3 =\n  preferred_transfer_client = classic\n'


# -- credential_process ----------------------------------------------------
@dataclass(frozen=True)
class ProcessCase:
    id: str
    tag: str
    #: /bin/sh body of the credential process script.
    body: str | None = None
    #: The credential_process line; '{script}' is the script path.
    command: str = '{script}'
    mode: int = 0o755
    timeout: float = 30
    description: str = ''
    extra_secrets: tuple[str, ...] = ()


def _printf(data: str) -> str:
    return "printf '%s' '" + data.replace("'", "'\\''") + "'"


GOOD = sup.creds_json()
PROCESS_CASES: tuple[ProcessCase, ...] = (
    ProcessCase('ok', 'ok', _printf(GOOD)),
    ProcessCase('nonzero-with-stderr', 'config', 'echo adv-boom >&2; exit 3'),
    ProcessCase('nonzero-silent', 'config', 'exit 1'),
    ProcessCase('not-json', 'config', 'echo not json'),
    ProcessCase('empty-output', 'config', 'true'),
    ProcessCase('json-array', 'config', "echo '[]'"),
    ProcessCase('json-null', 'config', 'echo null'),
    ProcessCase('json-string', 'config', 'echo \'"creds"\''),
    ProcessCase('version-2', 'config', _printf(sup.creds_json(version=2))),
    ProcessCase(
        'version-string', 'config', _printf(sup.creds_json(version='1'))
    ),
    ProcessCase(
        'missing-version',
        'config',
        _printf(
            json.dumps({'AccessKeyId': 'AKIAADV', 'SecretAccessKey': 's'})
        ),
    ),
    ProcessCase(
        'missing-secret',
        'config',
        _printf(json.dumps({'Version': 1, 'AccessKeyId': 'AKIAADV'})),
    ),
    ProcessCase(
        'secret-not-string',
        'config',
        _printf(
            json.dumps(
                {'Version': 1, 'AccessKeyId': 'AKIAADV', 'SecretAccessKey': 7}
            )
        ),
    ),
    ProcessCase(
        'expired',
        'config',
        _printf(sup.creds_json(expiration='1970-01-01T00:00:00Z')),
    ),
    ProcessCase(
        'expiration-garbage',
        'config',
        _printf(sup.creds_json(expiration='not-a-date')),
    ),
    ProcessCase(
        'expiration-number',
        'config',
        _printf(sup.creds_json(expiration=12345)),
    ),
    ProcessCase(
        'huge-valid',
        'ok',
        _printf(sup.creds_json(Padding='p' * (2 * 1024 * 1024))),
        description='a 2 MB document with an extra field',
    ),
    ProcessCase(
        'huge-garbage',
        'config',
        "head -c 8388608 /dev/zero | tr '\\0' 'x'",
    ),
    ProcessCase('non-utf8', 'config', "printf '\\377\\376{}'"),
    ProcessCase(
        'stderr-flood',
        'ok',
        "head -c 4194304 /dev/zero | tr '\\0' 'e' >&2; " + _printf(GOOD),
        description='4 MB on stderr must not deadlock the pipe',
    ),
    ProcessCase(
        'secret-then-fail',
        'config',
        _printf(GOOD) + '; exit 2',
        description='the secret printed by a failing process must not leak',
    ),
    ProcessCase('missing-binary', 'config', None, '/nonexistent/adv-proc'),
    ProcessCase('unbalanced-quote', 'config', None, "'{script} --x"),
    ProcessCase('not-executable', 'config', _printf(GOOD), mode=0o644),
    ProcessCase('directory', 'config', None, '{work}'),
    ProcessCase('empty-command', 'config', None, '   '),
    ProcessCase(
        'reads-stdin',
        'config',
        'cat',
        description='stdin is /dev/null: an empty document',
    ),
    ProcessCase(
        'args-with-spaces',
        'ok',
        '[ "$1" = "a b" ] || exit 9; ' + _printf(GOOD),
        command='{script} "a b"',
    ),
)


@pytest.mark.parametrize(
    'case', PROCESS_CASES, ids=[c.id for c in PROCESS_CASES]
)
def test_credential_process(case, adv_run, adv_sandbox, adv_signature):
    adv_signature(f'env/credential-process/{case.id}')
    script = adv_sandbox.work / 'bin' / 'credproc'
    if case.body is not None:
        script = sup.write_script(adv_sandbox, 'credproc', case.body)
        script.chmod(case.mode)
    command = case.command.format(script=script, work=adv_sandbox.work)
    adv_sandbox.write_config(
        f'[default]\n{CLASSIC}credential_process = {command}\n'
    )
    result = adv_run(
        list(sup.STS_ARGV),
        env=NO_CREDS,
        replies=sup.STS_REPLY,
        timeout=case.timeout,
    )
    sup.verdict(
        result,
        sup.expect_for(
            case.tag,
            allow_execs=frozenset({'credproc', 'adv-proc', 'work'}),
        ),
    )


def test_credential_process_sigint_while_hanging(
    adv_run, adv_sandbox, adv_signature
):
    """The process signals the CLI (its parent) and then hangs: Ctrl-C
    during credential resolution must exit 130 promptly."""
    adv_signature('env/credential-process/sigint-while-hanging')
    script = sup.write_script(
        adv_sandbox, 'credproc', 'kill -INT "$PPID"; sleep 25'
    )
    adv_sandbox.write_config(
        f'[default]\n{CLASSIC}credential_process = {script}\n'
    )
    result = adv_run(
        list(sup.STS_ARGV), env=NO_CREDS, replies=sup.STS_REPLY, timeout=15
    )
    sup.verdict(
        result,
        sup.expect_for(
            'hard',
            category='interrupt',
            max_requests=0,
            allow_execs=frozenset({'credproc'}),
        ),
    )


# -- role chains -------------------------------------------------------------
def role_reply(*, expiration=None, credentials=True):
    def respond(call: Any) -> Any:
        if call.operation == 'AssumeRole':
            if not credentials:
                return Reply({})
            when = expiration or datetime.datetime(
                2099, 1, 1, tzinfo=datetime.timezone.utc
            )
            return Reply(
                {
                    'Credentials': {
                        'AccessKeyId': f'AKIAADVROLE{call.index:09d}',
                        'SecretAccessKey': sup.ROLE_SECRET,
                        'SessionToken': 'advRoleSessionToken',
                        'Expiration': when,
                    },
                    'AssumedRoleUser': {
                        'AssumedRoleId': 'AROAADV:adv',
                        'Arn': f'arn:aws:sts::{sup.ACCOUNT}:assumed-role/a/b',
                    },
                }
            )
        if call.operation == 'GetCallerIdentity':
            return sup.STS_REPLY
        return AutoReply()

    return respond


def _role(name: str, source: str | None = None, **extra: str) -> str:
    lines = [
        f'[profile {name}]' if name != 'default' else '[default]',
        f'role_arn = arn:aws:iam::{sup.ACCOUNT}:role/{name}',
    ]
    if source is not None:
        lines.append(f'source_profile = {source}')
    lines += [f'{k} = {v}' for k, v in extra.items()]
    return '\n'.join(lines) + '\n'


STATIC = (
    '[profile base]\naws_access_key_id = AKIAADVBASEKEY000001\n'
    'aws_secret_access_key = advBaseSecret\n'
)


@dataclass(frozen=True)
class ChainCase:
    id: str
    tag: str
    config: str
    profile: str = 'a'
    replies: Any = field(default_factory=role_reply)
    min_requests: int | None = None
    env: dict[str, str | None] = field(default_factory=dict)


def _deep_chain(depth: int) -> str:
    text = STATIC
    previous = 'base'
    for index in range(depth):
        name = f'p{index}' if index < depth - 1 else 'a'
        text += _role(name, previous)
        previous = name
    return text


CHAIN_CASES: tuple[ChainCase, ...] = (
    ChainCase('ok', 'ok', STATIC + _role('a', 'base'), min_requests=2),
    ChainCase('loop', 'config', _role('a', 'b') + _role('b', 'a')),
    ChainCase('self-loop-no-keys', 'config', _role('a', 'a')),
    ChainCase(
        'self-loop-with-keys',
        'ok',
        _role(
            'a',
            'a',
            aws_access_key_id='AKIAADVSELFKEY000001',
            aws_secret_access_key='advSelfSecret',
        ),
        min_requests=2,
    ),
    ChainCase(
        'long-loop',
        'config',
        ''.join(_role(f'p{i}', f'p{(i + 1) % 12}') for i in range(12))
        + _role('a', 'p0'),
    ),
    ChainCase('missing-source', 'config', _role('a', 'adv-nope')),
    ChainCase('empty-source', 'config', _role('a', '')),
    ChainCase('deep-chain', 'ok', _deep_chain(20), min_requests=21),
    ChainCase(
        'source-and-credential-source',
        'config',
        STATIC + _role('a', 'base', credential_source='Environment'),
    ),
    ChainCase(
        'credential-source-bogus',
        'config',
        _role('a', credential_source='Teleport'),
    ),
    ChainCase(
        'credential-source-environment',
        'ok',
        _role('a', credential_source='Environment'),
        env={
            'AWS_ACCESS_KEY_ID': FAKE_ACCESS_KEY,
            'AWS_SECRET_ACCESS_KEY': FAKE_SECRET_KEY,
        },
        min_requests=2,
    ),
    ChainCase(
        'no-source-at-all',
        'config',
        _role('a'),
    ),
    # credentials.py ignores a non-integer duration_seconds on purpose.
    ChainCase(
        'duration-alpha',
        'ok-or-config',
        STATIC + _role('a', 'base', duration_seconds='forever'),
    ),
    ChainCase(
        'duration-huge',
        'hard',
        STATIC + _role('a', 'base', duration_seconds='9' * 5000),
    ),
    ChainCase(
        'mfa-no-tty',
        'hard',
        STATIC + _role('a', 'base', mfa_serial='arn:aws:iam::1:mfa/adv'),
    ),
    ChainCase(
        'assume-role-no-credentials',
        'hard',
        STATIC + _role('a', 'base'),
        replies=role_reply(credentials=False),
    ),
    ChainCase(
        'assume-role-expired',
        'hard',
        STATIC + _role('a', 'base'),
        replies=role_reply(
            expiration=datetime.datetime(
                1970, 1, 1, tzinfo=datetime.timezone.utc
            )
        ),
    ),
    ChainCase(
        'web-identity-missing-file',
        'config',
        _role('a', web_identity_token_file='/nonexistent/adv-token'),
    ),
)


@pytest.mark.parametrize('case', CHAIN_CASES, ids=[c.id for c in CHAIN_CASES])
def test_role_chain(case, adv_run, adv_sandbox, adv_signature):
    adv_signature(f'env/role-chain/{case.id}')
    adv_sandbox.write_config(f'[default]\n{CLASSIC}' + case.config)
    env_over = dict(NO_CREDS)
    env_over.update(case.env)
    result = adv_run(
        [*sup.STS_ARGV, '--profile', case.profile],
        env=env_over,
        replies=case.replies,
        timeout=30,
    )
    sup.verdict(
        result,
        sup.expect_for(case.tag, min_requests=case.min_requests),
    )


# -- SSO profiles ------------------------------------------------------------
START_URL = 'https://adv.awsapps.com/start'


def _token_path(sandbox: Any, key: str) -> str:
    digest = hashlib.sha1(key.encode('utf-8')).hexdigest()
    return f'home/.aws/sso/cache/{digest}.json'


def _token(expires: str = '2099-01-01T00:00:00Z', **extra: Any) -> str:
    data = {
        'startUrl': START_URL,
        'region': 'us-east-1',
        'accessToken': 'advSsoAccessToken',
        'expiresAt': expires,
    }
    data.update(extra)
    return json.dumps(data)


SSO_SESSION = (
    '[profile a]\nsso_session = s\nsso_account_id = 123456789012\n'
    'sso_role_name = Adv\n'
    f'[sso-session s]\nsso_start_url = {START_URL}\nsso_region = us-east-1\n'
)
LEGACY = (
    f'[profile a]\nsso_start_url = {START_URL}\nsso_region = us-east-1\n'
    'sso_account_id = 123456789012\nsso_role_name = Adv\n'
)


@dataclass(frozen=True)
class SsoCase:
    id: str
    tag: str
    config: str
    #: {cache key: token file content}
    tokens: dict[str, str | bytes] = field(default_factory=dict)


SSO_CASES: tuple[SsoCase, ...] = (
    SsoCase('no-cached-token', 'config', SSO_SESSION),
    SsoCase('legacy-no-cached-token', 'config', LEGACY),
    SsoCase(
        'missing-session-section',
        'config',
        '[profile a]\nsso_session = nope\nsso_account_id = 1\n'
        'sso_role_name = Adv\n',
    ),
    SsoCase(
        'session-without-start-url',
        'config',
        '[profile a]\nsso_session = s\nsso_account_id = 1\n'
        'sso_role_name = Adv\n[sso-session s]\nsso_region = us-east-1\n',
    ),
    SsoCase(
        'legacy-without-region',
        'config',
        f'[profile a]\nsso_start_url = {START_URL}\n'
        'sso_account_id = 1\nsso_role_name = Adv\n',
    ),
    SsoCase(
        'missing-account-id',
        'config',
        '[profile a]\nsso_session = s\nsso_role_name = Adv\n'
        f'[sso-session s]\nsso_start_url = {START_URL}\n'
        'sso_region = us-east-1\n',
    ),
    SsoCase(
        'conflicting-start-url',
        'config',
        SSO_SESSION.replace(
            'sso_session = s\n',
            'sso_session = s\nsso_start_url = https://other.invalid/start\n',
        ),
    ),
    SsoCase('token-not-json', 'config', SSO_SESSION, {'s': '{not json'}),
    SsoCase('token-empty', 'config', SSO_SESSION, {'s': ''}),
    SsoCase('token-array', 'config', SSO_SESSION, {'s': '[]'}),
    SsoCase('token-non-utf8', 'config', SSO_SESSION, {'s': b'\xff\xfe'}),
    SsoCase(
        'token-missing-access-token',
        'config',
        SSO_SESSION,
        {'s': json.dumps({'expiresAt': '2099-01-01T00:00:00Z'})},
    ),
    SsoCase(
        'token-bad-expiry',
        'config',
        SSO_SESSION,
        {'s': _token(expires='whenever')},
    ),
    SsoCase(
        'token-expired-no-refresh',
        'config',
        SSO_SESSION,
        {'s': _token(expires='1970-01-01T00:00:00Z')},
    ),
    SsoCase(
        'legacy-token-not-json', 'config', LEGACY, {START_URL: '{not json'}
    ),
)


@pytest.mark.parametrize('case', SSO_CASES, ids=[c.id for c in SSO_CASES])
def test_sso_profile(case, adv_run, adv_sandbox, adv_signature):
    adv_signature(f'env/sso/{case.id}')
    adv_sandbox.write_config(f'[default]\n{CLASSIC}' + case.config)
    for key, content in case.tokens.items():
        adv_sandbox.write(_token_path(adv_sandbox, key), content)
    result = adv_run(
        [*sup.STS_ARGV, '--profile', 'a'],
        env=NO_CREDS,
        replies=AutoReply(),
        timeout=30,
    )
    sup.verdict(result, sup.expect_for(case.tag))


# -- container credentials -----------------------------------------------
@dataclass(frozen=True)
class ContainerCase:
    id: str
    tag: str
    status: int | None = 200
    body: bytes = sup.container_creds()
    env: dict[str, str] = field(default_factory=dict)
    #: The URI to use instead of the loopback server's.
    uri: str | None = None


CONTAINER_CASES: tuple[ContainerCase, ...] = (
    ContainerCase('ok', 'ok'),
    ContainerCase('not-json', 'config', body=b'{not json'),
    ContainerCase('empty-body', 'config', body=b''),
    ContainerCase('json-array', 'config', body=b'[]'),
    ContainerCase('json-null', 'config', body=b'null'),
    ContainerCase(
        'missing-secret',
        'config',
        body=json.dumps({'AccessKeyId': 'AKIAADV', 'Token': 't'}).encode(),
    ),
    ContainerCase(
        'bad-expiration',
        'config',
        body=json.dumps(
            {
                'AccessKeyId': 'AKIAADV',
                'SecretAccessKey': sup.CONTAINER_SECRET,
                'Token': 't',
                'Expiration': 'soon',
            }
        ).encode(),
    ),
    ContainerCase('http-500', 'config', status=500, body=b'oops'),
    ContainerCase('http-404', 'config', status=404, body=b''),
    ContainerCase('hang-up', 'config', status=None),
    ContainerCase(
        'non-loopback-uri',
        'config',
        uri='http://192.0.2.1/creds',
    ),
    ContainerCase(
        'userinfo-uri',
        'config',
        uri='http://user:pw@192.0.2.1/creds',
    ),
    ContainerCase(
        'auth-token-crlf',
        'hard',
        env={'AWS_CONTAINER_AUTHORIZATION_TOKEN': sup.INJECTION},
    ),
    ContainerCase(
        'auth-token-file-missing',
        'config',
        env={'AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE': '/nonexistent/adv'},
    ),
)


@pytest.mark.parametrize(
    'case', CONTAINER_CASES, ids=[c.id for c in CONTAINER_CASES]
)
def test_container_credentials(case, adv_run, adv_sandbox, adv_signature):
    adv_signature(f'env/container/{case.id}')
    with sup.LoopbackHTTP(sup.static_route(case.status, case.body)) as srv:
        result = adv_run(
            list(sup.STS_ARGV),
            env={
                **NO_CREDS,
                'AWS_CONTAINER_CREDENTIALS_FULL_URI': case.uri
                or f'{srv.url}/creds',
                'NO_PROXY': '127.0.0.1',
                'no_proxy': '127.0.0.1',
                **case.env,
            },
            replies=sup.STS_REPLY,
            timeout=30,
        )
    extra = []
    for seen in srv.seen:
        if sup.INJECTED_HEADER in seen.headers:
            extra.append(
                Finding(
                    'hard',
                    'E2',
                    'the container endpoint received the injected header',
                )
            )
            break
    sup.verdict(result, sup.expect_for(case.tag), extra=extra)


# -- instance metadata -----------------------------------------------------
@dataclass(frozen=True)
class ImdsCase:
    id: str
    tag: str
    creds: bytes | None = None
    token_status: int = 200
    env: dict[str, str | None] = field(default_factory=dict)


IMDS_CASES: tuple[ImdsCase, ...] = (
    ImdsCase('ok', 'ok'),
    ImdsCase('v1-fallback', 'ok', token_status=403),
    ImdsCase(
        'v1-disabled-no-token',
        'config',
        token_status=403,
        env={'AWS_EC2_METADATA_V1_DISABLED': 'true'},
    ),
    ImdsCase('creds-not-json', 'config', creds=b'{not json'),
    ImdsCase('creds-array', 'config', creds=b'[]'),
    ImdsCase(
        'creds-missing-secret',
        'config',
        creds=json.dumps({'Code': 'Success', 'AccessKeyId': 'A'}).encode(),
    ),
    ImdsCase(
        'creds-bad-expiration',
        'hard',
        creds=json.dumps(
            {
                'Code': 'Success',
                'AccessKeyId': 'AKIAADVIMDS',
                'SecretAccessKey': sup.IMDS_SECRET,
                'Token': 't',
                'Expiration': 'eventually',
            }
        ).encode(),
    ),
    ImdsCase(
        'creds-expired',
        'hard',
        creds=json.dumps(
            {
                'Code': 'Success',
                'AccessKeyId': 'AKIAADVIMDS',
                'SecretAccessKey': sup.IMDS_SECRET,
                'Token': 't',
                'Expiration': '1970-01-01T00:00:00Z',
            }
        ).encode(),
    ),
    # IMDSv2 token errors fall back to IMDSv1 by design.
    ImdsCase('token-500', 'ok-or-config', token_status=500),
    ImdsCase(
        'region-from-imds',
        'ok',
        env={'AWS_DEFAULT_REGION': None},
    ),
)


@pytest.mark.parametrize('case', IMDS_CASES, ids=[c.id for c in IMDS_CASES])
def test_instance_metadata(case, adv_run, adv_sandbox, adv_signature):
    adv_signature(f'env/imds/{case.id}')
    route = sup.imds_route(creds=case.creds, token_status=case.token_status)
    with sup.LoopbackHTTP(route) as imds:
        result = adv_run(
            list(sup.STS_ARGV),
            env={
                **NO_CREDS,
                'AWS_EC2_METADATA_DISABLED': None,
                'AWS_EC2_METADATA_SERVICE_ENDPOINT': imds.url + '/',
                'AWS_METADATA_SERVICE_NUM_ATTEMPTS': '1',
                'NO_PROXY': '127.0.0.1',
                'no_proxy': '127.0.0.1',
                **case.env,
            },
            replies=sup.STS_REPLY,
            timeout=40,
        )
    sup.verdict(result, sup.expect_for(case.tag))
