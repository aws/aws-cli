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
"""Credential-provider responses (research dimension 16, critique #20).

Every provider is fed hostile responses; the CLI is either
``configure export-credentials`` (no service request) or ``sts
get-caller-identity`` (one signed request through the proxy):

* IMDS through ``AWS_EC2_METADATA_SERVICE_ENDPOINT`` -> ``RawServer``;
* container credentials through ``AWS_CONTAINER_CREDENTIALS_FULL_URI``;
* ``credential_process`` scripts printing JSON variants;
* STS AssumeRole (role_arn + source_profile) and
  AssumeRoleWithWebIdentity replies;
* SSO GetRoleCredentials replies, and the SSO OIDC device-code polling
  of ``sso login --use-device-code`` (authorization_pending, slow_down,
  expired_token, a service that never stops saying pending);
* expiry mid-pagination: refreshable credentials that expire between
  pages, fail to refresh on page N, or are rejected with ExpiredToken.

Oracles: valid responses sign the service call with the provided key
(R29) and export string fields (R30); malformed ones give one stable
error (rc 253 NoCredentials / 255 CredentialRetrievalError), never a
builtin exception, never a hang, and never a raw request to a
non-loopback metadata host (the guard, H7).  The sandbox secret is not
used by these providers, so H5 still guards the env secret.

Signatures: ``response/credentials/<provider>/<case>``.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from localstub import HTTPResponse

from tests.adversarial.harness.oracles import Expect, Finding
from tests.adversarial.harness.runner import Reply
from tests.adversarial.harness.sandbox import FAKE_SECRET_KEY
from tests.adversarial.response_support import (
    RawServer,
    finding,
    http_bytes,
    raw_server_findings,
    strict_json,
    verdict,
)

pytestmark = [pytest.mark.adv_env, pytest.mark.adv_output]

PROVIDER_KEY = 'ASIAPROVIDERKEY00001'
PROVIDER_SECRET = 'providerSecretNotTheSandboxSentinel0000'
FUTURE = (datetime.now(timezone.utc) + timedelta(hours=6)).strftime(
    '%Y-%m-%dT%H:%M:%SZ'
)
PAST = '2001-02-03T04:05:06Z'
NO_ENV_CREDS = {
    'AWS_ACCESS_KEY_ID': None,
    'AWS_SECRET_ACCESS_KEY': None,
    'AWS_SESSION_TOKEN': None,
}
# '*' so an empty access key shows up as '' (signed), not None (unsigned).
_CREDENTIAL_RE = re.compile(r'Credential=([A-Z0-9]*)/')


def signed_key(call) -> str | None:
    match = _CREDENTIAL_RE.search(
        call.request.headers.get('authorization', '')
    )
    return match.group(1) if match else None


def _creds_json(**overrides) -> dict:
    data = {
        'AccessKeyId': PROVIDER_KEY,
        'SecretAccessKey': PROVIDER_SECRET,
        'Token': 'provider-session-token',
        'Expiration': FUTURE,
    }
    for key, value in overrides.items():
        if value is _DROP:
            data.pop(key, None)
        else:
            data[key] = value
    return data


_DROP = object()


def _outcome(
    adv_run,
    result,
    valid: bool,
    *,
    export: bool,
    kwargs=None,
    extra=(),
    allow_execs=frozenset(),
):
    """Shared verdict for one provider case."""
    extra = list(extra)
    if valid == 'typed':
        # A wrongly typed field: reject it, or export only strings.
        try:
            data = strict_json(result.stdout) if result.rc == 0 else {}
        except ValueError:
            data = {}
        bad = [
            k
            for k, v in data.items()
            if k != 'Version' and v is not None and not isinstance(v, str)
        ]
        extra.append(
            finding(bool(bad), 'R30', f'non-string exported fields {bad}')
        )
        verdict(
            adv_run,
            result,
            Expect(rc={0, 253, 255}, allow_execs=allow_execs),
            extra=extra,
            rerun=kwargs,
        )
        return
    if valid:
        if export:
            try:
                data = strict_json(result.stdout)
            except ValueError:
                data = {}
            extra.append(
                finding(
                    data.get('AccessKeyId') != PROVIDER_KEY,
                    'R29',
                    f'exported AccessKeyId {data.get("AccessKeyId")!r}, '
                    f'expected {PROVIDER_KEY}',
                )
            )
            bad = [
                k
                for k in ('AccessKeyId', 'SecretAccessKey', 'SessionToken')
                if k in data and not isinstance(data[k], str)
            ]
            extra.append(
                finding(bool(bad), 'R30', f'non-string exported fields {bad}')
            )
        else:
            keys = [signed_key(c) for c in result.requests]
            extra.append(
                finding(
                    PROVIDER_KEY not in keys,
                    'R29',
                    f'service call signed with {keys}, expected '
                    f'{PROVIDER_KEY}',
                )
            )
        expect = Expect(rc=0, allow_execs=allow_execs)
    else:
        expect = Expect(rc={253, 255}, allow_execs=allow_execs)
    verdict(adv_run, result, expect, extra=extra, rerun=kwargs)


def _exported_or_called(export: bool) -> list[str]:
    if export:
        return ['configure', 'export-credentials', '--format', 'process']
    return ['sts', 'get-caller-identity']


# -- IMDS --------------------------------------------------------------------
def _imds(
    role_body: bytes | None,
    creds: bytes | None,
    token_status=200,
    creds_status=200,
):
    def handler(request):
        path = request.path
        if request.method == 'PUT' and path == '/latest/api/token':
            if token_status != 200:
                return http_bytes(token_status, {}, b'', reason='No')
            return http_bytes(
                200,
                {'X-aws-ec2-metadata-token-ttl-seconds': '21600'},
                b'imds-token',
            )
        if path == '/latest/meta-data/iam/security-credentials/':
            if role_body is None:
                return http_bytes(404, {}, b'', reason='Not Found')
            return http_bytes(200, {'Content-Type': 'text/plain'}, role_body)
        if path.startswith('/latest/meta-data/iam/security-credentials/'):
            if creds is None:
                return http_bytes(404, {}, b'', reason='Not Found')
            return http_bytes(
                creds_status, {'Content-Type': 'text/plain'}, creds
            )
        return http_bytes(404, {}, b'', reason='Not Found')

    return handler


def _j(data) -> bytes:
    return json.dumps(data).encode()


IMDS_CASES = [
    ('valid', b'role', _j({'Code': 'Success', **_creds_json()}), 200, True),
    ('token-403-v1-fallback', b'role', _j(_creds_json()), 403, True),
    ('token-404-v1-fallback', b'role', _j(_creds_json()), 404, True),
    ('token-405', b'role', _j(_creds_json()), 405, True),
    ('empty-role-list', b'', _j(_creds_json()), 200, False),
    ('multiple-roles', b'role\nother', _j(_creds_json()), 200, True),
    ('role-list-404', None, _j(_creds_json()), 200, False),
    ('creds-not-json', b'role', b'<html>nope</html>', 200, False),
    ('creds-json-list', b'role', b'[]', 200, False),
    ('creds-json-null', b'role', b'null', 200, False),
    (
        'creds-missing-secret',
        b'role',
        _j(_creds_json(SecretAccessKey=_DROP)),
        200,
        False,
    ),
    (
        'creds-code-failure',
        b'role',
        _j({'Code': 'Failure', 'Message': 'no'}),
        200,
        False,
    ),
    (
        'creds-expiration-garbage',
        b'role',
        _j(_creds_json(Expiration='soon')),
        200,
        False,
    ),
    ('creds-expired', b'role', _j(_creds_json(Expiration=PAST)), 200, None),
    (
        'creds-access-key-int',
        b'role',
        _j(_creds_json(AccessKeyId=5)),
        200,
        'typed',
    ),
    ('creds-invalid-utf8', b'role', b'{"AccessKeyId": "\xff"}', 200, False),
    ('creds-404', b'role', None, 200, False),
]


@pytest.mark.parametrize('export', [True, False], ids=['export', 'call'])
@pytest.mark.parametrize(
    'name,roles,creds,token_status,valid',
    IMDS_CASES,
    ids=[c[0] for c in IMDS_CASES],
)
def test_imds_credentials(
    export, name, roles, creds, token_status, valid, adv_run, adv_signature
):
    adv_signature(
        f'response/credentials/imds/{name}/{"export" if export else "call"}'
    )
    with RawServer(_imds(roles, creds, token_status)) as server:
        env = {
            **NO_ENV_CREDS,
            'AWS_EC2_METADATA_DISABLED': None,
            'AWS_EC2_METADATA_SERVICE_ENDPOINT': server.url + '/',
            'AWS_METADATA_SERVICE_TIMEOUT': '2',
            'AWS_METADATA_SERVICE_NUM_ATTEMPTS': '1',
            'NO_PROXY': '127.0.0.1,localhost',
            'no_proxy': '127.0.0.1,localhost',
        }
        kwargs = {'env': env, 'timeout': 60, 'replies': Reply({})}
        result = adv_run(_exported_or_called(export), **kwargs)
    extra = raw_server_findings(server, max_requests=12)
    if valid is None:
        # Expired IMDS credentials: botocore extends them (static
        # stability); exporting or using them must not crash.
        verdict(adv_run, result, Expect(rc={0, 253, 255}), extra=extra)
        return
    _outcome(adv_run, result, valid, export=export, extra=extra)


# -- container credentials ----------------------------------------------------
CONTAINER_CASES = [
    ('valid', 200, _j(_creds_json()), True),
    ('not-json', 200, b'nope', False),
    ('json-list', 200, b'[]', False),
    ('json-null', 200, b'null', False),
    ('json-string', 200, b'"creds"', False),
    ('missing-keys', 200, _j({'Token': 't'}), False),
    ('expiration-garbage', 200, _j(_creds_json(Expiration='soon')), False),
    ('expiration-missing', 200, _j(_creds_json(Expiration=_DROP)), None),
    ('expired', 200, _j(_creds_json(Expiration=PAST)), None),
    ('access-key-int', 200, _j(_creds_json(AccessKeyId=5)), 'typed'),
    ('server-error', 500, b'{"code":"x"}', False),
    ('not-found', 404, b'', False),
    ('invalid-utf8', 200, b'{"AccessKeyId":"\xff\xfe"}', False),
    ('huge', 200, _j(_creds_json(Token='t' * 2_000_000)), True),
]


@pytest.mark.parametrize('export', [True, False], ids=['export', 'call'])
@pytest.mark.parametrize(
    'name,status,body,valid',
    CONTAINER_CASES,
    ids=[c[0] for c in CONTAINER_CASES],
)
def test_container_credentials(
    export, name, status, body, valid, adv_run, adv_signature
):
    adv_signature(
        f'response/credentials/container/{name}/'
        f'{"export" if export else "call"}'
    )
    reply = http_bytes(status, {'Content-Type': 'application/json'}, body)
    with RawServer(lambda request: reply) as server:
        env = {
            **NO_ENV_CREDS,
            'AWS_CONTAINER_CREDENTIALS_FULL_URI': server.url + '/creds',
            'AWS_CONTAINER_AUTHORIZATION_TOKEN': 'container-auth-token',
            'NO_PROXY': '127.0.0.1,localhost',
            'no_proxy': '127.0.0.1,localhost',
        }
        kwargs = {'env': env, 'timeout': 60, 'replies': Reply({})}
        result = adv_run(_exported_or_called(export), **kwargs)
    extra = raw_server_findings(server, min_requests=1, max_requests=8)
    if valid is None:
        verdict(adv_run, result, Expect(rc={0, 253, 255}), extra=extra)
        return
    _outcome(adv_run, result, valid, export=export, extra=extra)


# -- credential_process -------------------------------------------------------
PROCESS_SCRIPT = """#!/bin/sh
dir="$(dirname "$0")"
n=$(cat "$dir/count" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$dir/count"
if [ -f "$dir/out-$n" ]; then cat "$dir/out-$n"; else cat "$dir/out"; fi
if [ -f "$dir/err-$n" ]; then cat "$dir/err-$n" >&2; fi
if [ -f "$dir/rc-$n" ]; then exit "$(cat "$dir/rc-$n")"; fi
exit "$(cat "$dir/rc" 2>/dev/null || echo 0)"
"""


def install_process(sandbox, outputs, *, rc=0, per_call=None) -> str:
    """Write the counting credential_process script; return its path."""
    script = sandbox.write('work/proc/credproc.sh', PROCESS_SCRIPT, mode=0o755)
    sandbox.write('work/proc/out', outputs)
    sandbox.write('work/proc/rc', str(rc))
    for index, (out, code) in (per_call or {}).items():
        sandbox.write(f'work/proc/out-{index}', out)
        sandbox.write(f'work/proc/rc-{index}', str(code))
    sandbox.write_config(
        f'[default]\ncredential_process = {script}\n'
        's3 =\n  preferred_transfer_client = classic\n'
    )
    return str(script)


def _proc(**overrides) -> bytes:
    data = {'Version': 1, **_creds_json(**overrides)}
    if 'Token' in data:
        data['SessionToken'] = data.pop('Token')
    return _j(data)


PROCESS_CASES = [
    ('valid', _proc(), 0, True),
    ('valid-no-expiration', _proc(Expiration=_DROP), 0, True),
    ('not-json', b'not json', 0, False),
    ('json-list', b'[]', 0, False),
    ('json-null', b'null', 0, False),
    (
        'version-2',
        _j(
            {
                'Version': 2,
                'AccessKeyId': PROVIDER_KEY,
                'SecretAccessKey': PROVIDER_SECRET,
            }
        ),
        0,
        False,
    ),
    (
        'version-missing',
        _j({'AccessKeyId': PROVIDER_KEY, 'SecretAccessKey': PROVIDER_SECRET}),
        0,
        False,
    ),
    ('missing-secret', _proc(SecretAccessKey=_DROP), 0, False),
    ('access-key-int', _proc(AccessKeyId=5), 0, 'typed'),
    ('invalid-utf8', b'{"Version":1,"AccessKeyId":"\xff"}', 0, False),
    ('nonzero-exit', _proc(), 3, False),
    ('expired', _proc(Expiration=PAST), 0, False),
    ('expiration-garbage', _proc(Expiration='soon'), 0, False),
    ('empty-output', b'', 0, False),
    ('trailing-garbage', _proc() + b'\ntrailing', 0, False),
]


@pytest.mark.parametrize('export', [True, False], ids=['export', 'call'])
@pytest.mark.parametrize(
    'name,output,rc,valid', PROCESS_CASES, ids=[c[0] for c in PROCESS_CASES]
)
def test_credential_process_output(
    export, name, output, rc, valid, adv_run, adv_sandbox, adv_signature
):
    adv_signature(
        f'response/credentials/process/{name}/'
        f'{"export" if export else "call"}'
    )
    install_process(adv_sandbox, output, rc=rc)
    kwargs = {'env': NO_ENV_CREDS, 'timeout': 60, 'replies': Reply({})}
    result = adv_run(_exported_or_called(export), **kwargs)
    _outcome(
        adv_run,
        result,
        valid,
        export=export,
        allow_execs=frozenset({'credproc.sh'}),
    )


# -- STS AssumeRole / AssumeRoleWithWebIdentity -------------------------------
def _sts_xml(operation: str, creds: str, extra: str = '') -> bytes:
    return (
        f'<{operation}Response xmlns="https://sts.amazonaws.com/doc/'
        f'2011-06-15/"><{operation}Result>{creds}{extra}'
        f'<AssumedRoleUser><AssumedRoleId>AROA:s</AssumedRoleId><Arn>'
        f'arn:aws:sts::123456789012:assumed-role/r/s</Arn></AssumedRoleUser>'
        f'</{operation}Result><ResponseMetadata><RequestId>r</RequestId>'
        f'</ResponseMetadata></{operation}Response>'
    ).encode()


def _sts_creds(
    key=PROVIDER_KEY,
    secret=PROVIDER_SECRET,
    token='tok',
    expiration=FUTURE,
    drop=(),
) -> str:
    parts = {
        'AccessKeyId': key,
        'SecretAccessKey': secret,
        'SessionToken': token,
        'Expiration': expiration,
    }
    inner = ''.join(
        f'<{k}>{v}</{k}>' for k, v in parts.items() if k not in drop
    )
    return f'<Credentials>{inner}</Credentials>'


STS_CASES = [
    ('valid', lambda op: _sts_xml(op, _sts_creds()), 200, True),
    ('missing-credentials', lambda op: _sts_xml(op, ''), 200, False),
    (
        'missing-secret',
        lambda op: _sts_xml(op, _sts_creds(drop=('SecretAccessKey',))),
        200,
        False,
    ),
    (
        'missing-expiration',
        lambda op: _sts_xml(op, _sts_creds(drop=('Expiration',))),
        200,
        False,
    ),
    (
        'expiration-garbage',
        lambda op: _sts_xml(op, _sts_creds(expiration='soon')),
        200,
        False,
    ),
    # Already-expired STS credentials on the *initial* fetch are accepted
    # by design ("static stability", awscli/botocore/credentials.py
    # _ResilientRefreshableCredentials._validate_credential_data); only a
    # later refresh must return unexpired ones.  So either outcome is
    # fine here (None), like the container 'expired' case.
    (
        'expired',
        lambda op: _sts_xml(op, _sts_creds(expiration=PAST)),
        200,
        None,
    ),
    (
        'empty-access-key',
        lambda op: _sts_xml(op, _sts_creds(key='')),
        200,
        False,
    ),
    ('unparseable', lambda op: b'<oops', 200, False),
    (
        'error-expired-token',
        lambda op: b'<ErrorResponse><Error><Type>Sender</Type><Code>'
        b'ExpiredToken</Code><Message>m</Message></Error></ErrorResponse>',
        400,
        False,
    ),
    (
        'error-access-denied',
        lambda op: b'<ErrorResponse><Error><Type>Sender</Type><Code>'
        b'AccessDenied</Code><Message>m</Message></Error></ErrorResponse>',
        403,
        False,
    ),
]

_ROLE_CONFIG = (
    '[default]\nrole_arn = arn:aws:iam::123456789012:role/r\n'
    'source_profile = src\nduration_seconds = 900\n'
    's3 =\n  preferred_transfer_client = classic\n'
    f'[profile src]\naws_access_key_id = AKIASOURCEPROFILE001\n'
    f'aws_secret_access_key = {FAKE_SECRET_KEY}\n'
)


@pytest.mark.parametrize('flavor', ['assume-role', 'web-identity'])
@pytest.mark.parametrize(
    'name,body,status,valid', STS_CASES, ids=[c[0] for c in STS_CASES]
)
def test_sts_credential_response(
    flavor, name, body, status, valid, adv_run, adv_sandbox, adv_signature
):
    adv_signature(f'response/credentials/sts-{flavor}/{name}')
    env = dict(NO_ENV_CREDS)
    if flavor == 'assume-role':
        adv_sandbox.write_config(_ROLE_CONFIG)
        operation = 'AssumeRole'
    else:
        token = adv_sandbox.write('work/web-token', 'web-identity-jwt')
        env.update(
            AWS_WEB_IDENTITY_TOKEN_FILE=str(token),
            AWS_ROLE_ARN='arn:aws:iam::123456789012:role/r',
            AWS_ROLE_SESSION_NAME='adversarial-session',
        )
        operation = 'AssumeRoleWithWebIdentity'
    sts_reply = HTTPResponse.raw(
        body(operation), status=status, headers={'Content-Type': 'text/xml'}
    )

    def reply(call):
        if call.operation == operation:
            return sts_reply
        return Reply({})

    kwargs = {'env': env, 'timeout': 60, 'replies': reply, 'request_cap': 10}
    result = adv_run(['sts', 'get-caller-identity'], **kwargs)
    service_calls = [c for c in result.requests if c.operation != operation]
    extra: list[Finding | None] = []
    if valid:
        keys = [signed_key(c) for c in service_calls]
        extra.append(
            finding(
                PROVIDER_KEY not in keys,
                'R29',
                f'service call signed with {keys}',
            )
        )
    elif valid is not None:
        extra.append(
            finding(
                bool(service_calls),
                'R31',
                f'{name}: the service call was still sent with '
                f'{[signed_key(c) for c in service_calls]}',
            )
        )
    if valid is None:
        rc = {0, 253, 254, 255}
    else:
        rc = 0 if valid else {253, 254, 255}
    verdict(
        adv_run,
        result,
        Expect(rc=rc, max_requests=6),
        extra=extra,
        rerun=kwargs,
    )


# -- SSO GetRoleCredentials ---------------------------------------------------
SSO_CONFIG = (
    '[default]\nsso_session = s\nsso_account_id = 123456789012\n'
    'sso_role_name = R\ns3 =\n  preferred_transfer_client = classic\n'
    '[sso-session s]\nsso_region = us-east-1\n'
    'sso_start_url = https://d-1234567890.awsapps.com/start\n'
    'sso_registration_scopes = sso:account:access\n'
)


def write_sso_token(sandbox, *, expires_at: str | None = None) -> None:
    key = hashlib.sha1(b's').hexdigest()
    token = {
        'startUrl': 'https://d-1234567890.awsapps.com/start',
        'region': 'us-east-1',
        'accessToken': 'sso-access-token',
        'expiresAt': expires_at or FUTURE,
        'clientId': 'client-id',
        'clientSecret': 'client-secret',
        'registrationExpiresAt': FUTURE,
        'refreshToken': 'refresh-token',
    }
    sandbox.write(f'home/.aws/sso/cache/{key}.json', json.dumps(token))


def _ms(delta_hours: float) -> int:
    return int(
        (datetime.now(timezone.utc) + timedelta(hours=delta_hours)).timestamp()
        * 1000
    )


SSO_CASES = [
    (
        'valid-ms',
        {
            'roleCredentials': {
                'accessKeyId': PROVIDER_KEY,
                'secretAccessKey': PROVIDER_SECRET,
                'sessionToken': 't',
                'expiration': _ms(6),
            }
        },
        200,
        True,
    ),
    (
        'expiration-seconds',
        {
            'roleCredentials': {
                'accessKeyId': PROVIDER_KEY,
                'secretAccessKey': PROVIDER_SECRET,
                'sessionToken': 't',
                'expiration': _ms(6) // 1000,
            }
        },
        200,
        None,
    ),
    (
        'expiration-missing',
        {
            'roleCredentials': {
                'accessKeyId': PROVIDER_KEY,
                'secretAccessKey': PROVIDER_SECRET,
                'sessionToken': 't',
            }
        },
        200,
        False,
    ),
    ('role-credentials-missing', {}, 200, False),
    ('role-credentials-null', {'roleCredentials': None}, 200, False),
    (
        'access-key-missing',
        {
            'roleCredentials': {
                'secretAccessKey': PROVIDER_SECRET,
                'sessionToken': 't',
                'expiration': _ms(6),
            }
        },
        200,
        False,
    ),
    (
        'expiration-huge',
        {
            'roleCredentials': {
                'accessKeyId': PROVIDER_KEY,
                'secretAccessKey': PROVIDER_SECRET,
                'sessionToken': 't',
                'expiration': 10**20,
            }
        },
        200,
        None,
    ),
    (
        'unauthorized',
        {'message': 'Session token not found or invalid'},
        401,
        False,
    ),
]


@pytest.mark.parametrize('export', [True, False], ids=['export', 'call'])
@pytest.mark.parametrize(
    'name,body,status,valid', SSO_CASES, ids=[c[0] for c in SSO_CASES]
)
def test_sso_role_credentials(
    export, name, body, status, valid, adv_run, adv_sandbox, adv_signature
):
    adv_signature(
        f'response/credentials/sso/{name}/{"export" if export else "call"}'
    )
    adv_sandbox.write_config(SSO_CONFIG)
    write_sso_token(adv_sandbox)
    headers = {'Content-Type': 'application/json'}
    if status == 401:
        headers['x-amzn-ErrorType'] = 'UnauthorizedException'
    sso_reply = HTTPResponse.raw(_j(body), status=status, headers=headers)

    def reply(call):
        # wire.py cannot route the portal.sso host (harness gap), so the
        # undecoded request is answered by host.
        if call.operation == 'GetRoleCredentials' or (
            call.operation is None and call.host.startswith('portal.sso.')
        ):
            return sso_reply
        return Reply({})

    kwargs = {
        'env': NO_ENV_CREDS,
        'timeout': 60,
        'replies': reply,
        'request_cap': 10,
    }
    result = adv_run(_exported_or_called(export), **kwargs)
    if valid is None:
        verdict(
            adv_run,
            result,
            Expect(rc={0, 253, 255}, max_requests=6),
            rerun=kwargs,
        )
        return
    _outcome(adv_run, result, valid, export=export, kwargs=kwargs)


# -- SSO OIDC device-code polling (sso login is denylisted for fuzzing; this
# -- is the dedicated, stubbed test) -----------------------------------------
def _oidc_error(code: str, status: int = 400) -> Reply:
    return Reply({'Error': {'Code': code, 'Message': code}}, status=status)


def _device_flow(create_token_replies, *, expires_in=600, interval=1):
    queue = list(create_token_replies)

    def reply(call):
        if call.operation == 'RegisterClient':
            return Reply(
                {
                    'clientId': 'client-id',
                    'clientSecret': 'client-secret',
                    'clientIdIssuedAt': 981173106,
                    'clientSecretExpiresAt': 4102444800,
                }
            )
        if call.operation == 'StartDeviceAuthorization':
            return Reply(
                {
                    'deviceCode': 'device-code',
                    'userCode': 'ABCD-EFGH',
                    'verificationUri': 'https://device.sso.example/',
                    'verificationUriComplete': 'https://device.sso.example/?user_code=ABCD-EFGH',
                    'expiresIn': expires_in,
                    'interval': interval,
                }
            )
        if call.operation == 'CreateToken':
            if queue:
                return queue.pop(0)
            return _oidc_error('AuthorizationPendingException')
        return Reply({})

    return reply


_TOKEN_OK = Reply(
    {
        'accessToken': 'new-access-token',
        'tokenType': 'Bearer',
        'expiresIn': 3600,
        'refreshToken': 'refresh',
    }
)

OIDC_CASES = [
    (
        'pending-twice-then-token',
        [_oidc_error('AuthorizationPendingException')] * 2 + [_TOKEN_OK],
        600,
        'ok',
        30,
    ),
    ('expired-token', [_oidc_error('ExpiredTokenException')], 600, 'fail', 30),
    ('access-denied', [_oidc_error('AccessDeniedException')], 600, 'fail', 30),
    ('invalid-grant', [_oidc_error('InvalidGrantException')], 600, 'fail', 30),
    ('unknown-error', [_oidc_error('WeirdOidcError')], 600, 'fail', 30),
    (
        'token-missing-expires-in',
        [Reply({'accessToken': 'a', 'tokenType': 'Bearer'})],
        600,
        'any',
        30,
    ),
    ('pending-forever-past-device-expiry', [], 2, 'fail', 25),
]


@pytest.mark.parametrize(
    'name,replies,expires_in,expected,bound',
    OIDC_CASES,
    ids=[c[0] for c in OIDC_CASES],
)
def test_sso_login_device_code_polling(
    name,
    replies,
    expires_in,
    expected,
    bound,
    adv_run,
    adv_sandbox,
    adv_signature,
):
    adv_signature(f'response/credentials/sso-oidc/{name}')
    adv_sandbox.write_config(SSO_CONFIG)
    kwargs = {
        'env': NO_ENV_CREDS,
        'timeout': bound,
        'replies': _device_flow(replies, expires_in=expires_in),
        'request_cap': 40,
    }
    result = adv_run(
        ['sso', 'login', '--use-device-code', '--no-browser'], **kwargs
    )
    expect = {
        'ok': Expect(rc=0),
        'fail': Expect(rc={254, 255}),
        'any': Expect(rc={0, 254, 255}),
    }[expected]
    verdict(adv_run, result, expect)


# -- credential expiry mid-pagination (critique #20) ------------------------
def _expiring_proc(index: int, minutes: float) -> bytes:
    expiration = (
        datetime.now(timezone.utc) + timedelta(minutes=minutes)
    ).strftime('%Y-%m-%dT%H:%M:%SZ')
    return _j(
        {
            'Version': 1,
            'AccessKeyId': f'ASIAREFRESH{index:09d}',
            'SecretAccessKey': f'refreshSecret{index}',
            'SessionToken': f'token-{index}',
            'Expiration': expiration,
        }
    )


def _pages(call):
    token = (call.params or {}).get('ExclusiveStartTableName')
    if token is None:
        return Reply(
            {'TableNames': ['t-a'], 'LastEvaluatedTableName': 'page-1'}
        )
    if token == 'page-1':
        return Reply(
            {'TableNames': ['t-b'], 'LastEvaluatedTableName': 'page-2'}
        )
    return Reply({'TableNames': ['t-c']})


def _refresh_verdict(adv_run, result, *, rc, extra=()):
    verdict(
        adv_run,
        result,
        Expect(rc=rc, allow_execs=frozenset({'credproc.sh'})),
        extra=extra,
    )


def test_credentials_expire_between_pages(adv_run, adv_sandbox, adv_signature):
    """Each process result expires in 1 minute (inside the mandatory
    refresh window), so every page must be signed with fresh keys."""
    adv_signature('response/credentials/refresh/expire-between-pages')
    per_call = {i: (_expiring_proc(i, 1), 0) for i in range(1, 8)}
    install_process(adv_sandbox, _expiring_proc(99, 1), per_call=per_call)
    result = adv_run(
        ['dynamodb', 'list-tables', '--output', 'json'],
        env=NO_ENV_CREDS,
        replies=_pages,
        timeout=60,
    )
    keys = [signed_key(c) for c in result.requests]
    try:
        names = strict_json(result.stdout).get('TableNames')
    except ValueError:
        names = None
    _refresh_verdict(
        adv_run,
        result,
        rc=0,
        extra=[
            finding(names != ['t-a', 't-b', 't-c'], 'R20', f'pages {names}'),
            finding(
                len(set(keys)) < 2,
                'R29',
                f'near-expiry credentials were never refreshed: {keys}',
            ),
        ],
    )


def test_credential_refresh_fails_on_page_two(
    adv_run, adv_sandbox, adv_signature
):
    adv_signature('response/credentials/refresh/fails-on-page-2')
    per_call = {
        1: (_expiring_proc(1, 1), 0),
        2: (b'refresh exploded', 1),
    }
    install_process(adv_sandbox, b'still broken', rc=1, per_call=per_call)
    result = adv_run(
        ['dynamodb', 'list-tables', '--output', 'json'],
        env=NO_ENV_CREDS,
        replies=_pages,
        timeout=60,
    )
    extra = []
    if result.stdout.strip():
        try:
            strict_json(result.stdout)
        except ValueError:
            extra.append(
                Finding(
                    'hard',
                    'R18',
                    'half a JSON document after the ' 'refresh failure',
                )
            )
    _refresh_verdict(adv_run, result, rc={253, 255}, extra=extra)


def test_expired_token_on_page_two_refreshes_and_retries(
    adv_run, adv_sandbox, adv_signature
):
    adv_signature('response/credentials/refresh/expired-token-page-2')
    per_call = {i: (_expiring_proc(i, 60), 0) for i in range(1, 8)}
    install_process(adv_sandbox, _expiring_proc(99, 60), per_call=per_call)
    rejected = []

    def reply(call):
        if call.index == 1:
            rejected.append(signed_key(call))
            return Reply(
                {
                    'Error': {
                        'Code': 'ExpiredTokenException',
                        'Message': 'The security token included in the '
                        'request is expired',
                    }
                },
                status=400,
            )
        return _pages(call)

    result = adv_run(
        ['dynamodb', 'list-tables', '--output', 'json'],
        env={**NO_ENV_CREDS, 'AWS_MAX_ATTEMPTS': '3'},
        replies=reply,
        timeout=60,
    )
    keys = [signed_key(c) for c in result.requests]
    retried = keys[2:3]
    _refresh_verdict(
        adv_run,
        result,
        rc=0,
        extra=[
            finding(
                not retried or retried == rejected,
                'R29',
                f'the retry after ExpiredTokenException reused the rejected '
                f'key: {keys}',
            )
        ],
    )
