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
"""Config and credentials file contents, and precedence between sources.

Each :data:`CASES` row writes a config (and maybe credentials) file into
the sandbox and runs one command.  The outcome tag picks the oracle
(``_env_support.EXPECTATIONS``): a malformed or invalid setting must be a
configuration error (CONTRACT rc 253) raised before any request, never a
leaked builtin exception; benign oddities (BOM, CRLF, comments) must
keep working.

The precedence tests check the documented order flag > environment >
config file on what reaches the wire (Host header, signing key id) or the
output format, which is an oracle independent of the CLI's own code.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

import pytest

from tests.adversarial import _env_support as sup
from tests.adversarial.harness.oracles import Finding
from tests.adversarial.harness.runner import AutoReply, Reply
from tests.adversarial.harness.sandbox import DEFAULT_CONFIG

pytestmark = [pytest.mark.adv_env]

S3_CLASSIC = '  preferred_transfer_client = classic\n'


@dataclass(frozen=True)
class FileCase:
    id: str
    tag: str
    config: str | bytes | None = None
    credentials: str | bytes | None = None
    argv: tuple[str, ...] = sup.STS_ARGV
    env: dict[str, str | None] = field(default_factory=dict)
    replies: Any = sup.STS_REPLY
    tty: bool = False
    #: Expected host of the first request (region oracle), if any.
    host: str | None = None
    files: dict[str, str | bytes] = field(default_factory=dict)
    #: Sandbox directories (relative to fs/) made read-only (0o500).
    ro_dirs: tuple[str, ...] = ()
    #: Talk to an untrusted loopback TLS server instead of the proxy (for
    #: CA-bundle cases: a rejected proxy handshake crashes the runner).
    raw_tls: bool = False
    #: Run the CLI with stdout/stderr on a pseudo-terminal (pager cases).
    pty: bool = False
    #: Programs the case legitimately executes (a configured pager).
    execs: frozenset[str] = frozenset()
    description: str = ''


def _cfg(body: str) -> str:
    """A config whose default profile also pins the transfer client."""
    return '[default]\n' + body


ERROR_REPLY = Reply({'Error': {'Code': 'AccessDenied', 'Message': 'no'}})

CASES: tuple[FileCase, ...] = (
    # -- INI syntax ----------------------------------------------------
    FileCase('ini/unclosed-section', 'config', '[default\nregion = x\n'),
    FileCase('ini/key-before-section', 'config', 'region = us-west-2\n'),
    FileCase('ini/no-equals', 'config', '[default]\nregion\n'),
    FileCase(
        'ini/duplicate-section',
        'ok-or-config',
        '[default]\nregion = us-west-2\n[default]\nregion = eu-west-1\n',
    ),
    FileCase(
        'ini/duplicate-key',
        'ok-or-config',
        '[default]\nregion = us-west-2\nregion = eu-west-1\n',
    ),
    FileCase(
        'ini/bom',
        'ok-or-config',
        '\ufeff[default]\nregion = us-west-2\n',
        env={'AWS_DEFAULT_REGION': None},
        host='sts.us-west-2.amazonaws.com',
        description='Windows editors write a UTF-8 BOM',
    ),
    FileCase(
        'ini/crlf',
        'ok',
        '[default]\r\nregion = us-west-2\r\n',
        env={'AWS_DEFAULT_REGION': None},
        host='sts.us-west-2.amazonaws.com',
    ),
    FileCase(
        'ini/cr-only',
        'ok-or-config',
        '[default]\rregion = us-west-2\r',
    ),
    FileCase(
        'ini/non-utf8',
        'ok-or-config',
        b'[default]\nregion = us-west-2\n# \xff\xfe\xfa\n',
    ),
    FileCase(
        'ini/non-utf8-value',
        'config',
        b'[default]\nregion = us-\xffwest-2\n',
    ),
    FileCase(
        'ini/utf16',
        'ok-or-config',
        '[default]\nregion = us-west-2\n'.encode('utf-16'),
    ),
    FileCase('ini/nul-bytes', 'ok-or-config', b'[default]\x00\nregion=\x00\n'),
    FileCase(
        'ini/inline-comment',
        'ok-or-config',
        '[default]\nregion = us-west-2 ; trailing comment\n',
    ),
    FileCase(
        'ini/indented-first-line',
        'ok-or-config',
        '  [default]\n  region = us-west-2\n',
    ),
    FileCase('ini/empty', 'ok', ''),
    FileCase('ini/comments-only', 'ok', '# nothing\n; here\n'),
    FileCase(
        'ini/huge',
        'ok',
        ''.join(f'[profile p{i}]\nregion = us-west-2\n' for i in range(20000))
        + '[default]\nregion = us-west-2\n',
        env={'AWS_DEFAULT_REGION': None},
        host='sts.us-west-2.amazonaws.com',
    ),
    FileCase(
        'ini/interpolation',
        'ok',
        '[default]\nregion = us-west-2\ncli_pager = %(nope)s\n',
    ),
    FileCase(
        'ini/continuation-garbage',
        'ok-or-config',
        '[default]\nregion = us-west-2\n   continued line\n',
    ),
    FileCase(
        'ini/profile-and-default',
        'ok',
        '[profile default]\nregion = eu-west-1\n'
        '[default]\nregion = us-west-2\n',
    ),
    FileCase(
        'ini/section-name-spaces',
        'ok',
        '[profile    spaced   ]\nregion = us-west-2\n'
        'aws_access_key_id = AKIAADVSPACED0000001\n'
        'aws_secret_access_key = advSpacedSecret\n',
        argv=(*sup.STS_ARGV, '--profile', 'spaced'),
        env={'AWS_DEFAULT_REGION': None},
        host='sts.us-west-2.amazonaws.com',
    ),
    # -- profiles ------------------------------------------------------
    FileCase(
        'profile/missing-flag',
        'config',
        DEFAULT_CONFIG,
        argv=(*sup.STS_ARGV, '--profile', 'adv-missing'),
    ),
    FileCase(
        'profile/empty-name',
        'ok-or-config',
        DEFAULT_CONFIG,
        argv=(*sup.STS_ARGV, '--profile', ''),
    ),
    # -- nested sections -----------------------------------------------
    FileCase(
        's3/notnested',
        'config',
        '[default]\ns3 = notnested\n',
        argv=('s3', 'ls'),
        replies=AutoReply(),
        description='flat value where a nested section is expected',
    ),
    FileCase(
        's3/notnested-s3api',
        'config',
        '[default]\ns3 = notnested\n',
        argv=('s3api', 'list-buckets'),
        replies=AutoReply(),
    ),
    FileCase(
        's3/max-concurrency-alpha',
        'config',
        _cfg('s3 =\n' + S3_CLASSIC + '  max_concurrent_requests = abc\n'),
        argv=('s3', 'cp', 'up.txt', 's3://adv-bucket/up.txt'),
        replies=AutoReply(),
        files={'work/up.txt': 'hello'},
    ),
    FileCase(
        's3/chunksize-negative',
        'config',
        _cfg('s3 =\n' + S3_CLASSIC + '  multipart_chunksize = -5\n'),
        argv=('s3', 'cp', 'up.txt', 's3://adv-bucket/up.txt'),
        replies=AutoReply(),
        files={'work/up.txt': 'hello'},
    ),
    FileCase(
        's3/chunksize-garbage-unit',
        'config',
        _cfg('s3 =\n' + S3_CLASSIC + '  multipart_chunksize = 5XB\n'),
        argv=('s3', 'cp', 'up.txt', 's3://adv-bucket/up.txt'),
        replies=AutoReply(),
        files={'work/up.txt': 'hello'},
    ),
    FileCase(
        's3/bandwidth-garbage',
        'config',
        _cfg('s3 =\n' + S3_CLASSIC + '  max_bandwidth = fast\n'),
        argv=('s3', 'cp', 'up.txt', 's3://adv-bucket/up.txt'),
        replies=AutoReply(),
        files={'work/up.txt': 'hello'},
    ),
    FileCase(
        's3/transfer-client-bogus',
        'config',
        _cfg('s3 =\n  preferred_transfer_client = warp\n'),
        argv=('s3', 'cp', 'up.txt', 's3://adv-bucket/up.txt'),
        replies=AutoReply(),
        files={'work/up.txt': 'hello'},
    ),
    FileCase(
        's3/addressing-style-bogus',
        'config',
        _cfg('s3 =\n' + S3_CLASSIC + '  addressing_style = sideways\n'),
        argv=('s3api', 'list-objects-v2', '--bucket', 'adv-bucket'),
        replies=AutoReply(),
    ),
    FileCase(
        's3/unindented-subkey',
        'ok-or-config',
        '[default]\ns3 =\nmax_concurrent_requests = 5\n',
        argv=('s3', 'ls'),
        replies=AutoReply(),
    ),
    # -- services sections ---------------------------------------------
    FileCase(
        'services/missing-section',
        'config',
        '[default]\nservices = adv-nope\n',
    ),
    FileCase(
        'services/not-nested',
        'config',
        '[default]\nservices = adv\n[services adv]\nsts = flat\n',
    ),
    FileCase(
        'services/bad-endpoint',
        'config',
        '[default]\nservices = adv\n[services adv]\n'
        'sts =\n  endpoint_url = not a url\n',
    ),
    FileCase(
        'profile/endpoint-url-bad',
        'config',
        '[default]\nendpoint_url = http://[::1\n',
    ),
    # -- plugins -------------------------------------------------------
    # Without cli_legacy_plugin_path v2 does not load [plugins] at all.
    FileCase(
        'plugins/missing-module',
        'ok',
        '[default]\n[plugins]\nadv = adv_no_such_plugin_module\n',
    ),
    FileCase(
        'plugins/raises-on-import',
        'config',
        '[default]\n[plugins]\ncli_legacy_plugin_path = {work}/plugins\n'
        'adv = adv_broken_plugin\n',
        files={
            'work/plugins/adv_broken_plugin.py': (
                'raise RuntimeError("adv plugin import failure")\n'
            )
        },
    ),
    FileCase(
        'plugins/no-initialize',
        'config',
        '[default]\n[plugins]\ncli_legacy_plugin_path = {work}/plugins\n'
        'adv = adv_empty_plugin\n',
        files={'work/plugins/adv_empty_plugin.py': 'X = 1\n'},
    ),
    FileCase(
        'plugins/missing-path',
        'config',
        '[default]\n[plugins]\ncli_legacy_plugin_path = {work}/nope\n'
        'adv = adv_no_such_plugin_module\n',
    ),
    FileCase(
        'plugins/path-only',
        'ok',
        '[default]\n[plugins]\ncli_legacy_plugin_path = /nonexistent\n',
    ),
    # -- cli_* settings ------------------------------------------------
    FileCase('cli/output-bogus', 'config', _cfg('output = yaml-ish\n')),
    FileCase(
        'cli/timestamp-format-bogus',
        'config',
        _cfg('cli_timestamp_format = sundial\n'),
        argv=('iam', 'get-user'),
        replies=AutoReply('maximal'),
    ),
    FileCase(
        'cli/binary-format-bogus',
        'config',
        _cfg('cli_binary_format = hex\n'),
        argv=('kms', 'encrypt', '--key-id', 'k', '--plaintext', 'aGk='),
        replies=AutoReply(),
    ),
    FileCase(
        'cli/error-format-bogus',
        'hard',
        _cfg('cli_error_format = morse\n'),
        replies=ERROR_REPLY,
    ),
    FileCase(
        'cli/auto-prompt-on-no-tty',
        'hard',
        _cfg('cli_auto_prompt = on\n'),
    ),
    FileCase(
        'cli/pager-missing-tty',
        'config',
        _cfg('cli_pager = /nonexistent/adv-pager\n'),
        env={'AWS_PAGER': None},
        execs=frozenset({'adv-pager'}),
        pty=True,
    ),
    FileCase(
        'cli/pager-unbalanced-quote-tty',
        'config',
        _cfg('cli_pager = less "-R\n'),
        env={'AWS_PAGER': None},
        pty=True,
    ),
    FileCase(
        'cli/history-unwritable-home',
        'ok',
        _cfg('cli_history = enabled\n'),
        env={'HOME': '{fs}/ro-home'},
        ro_dirs=('ro-home',),
        description='history is a side feature: it must not block calls',
    ),
    FileCase(
        'cli/history-dir-is-file',
        'ok',
        _cfg('cli_history = enabled\n'),
        files={'home/.aws/cli': 'a file where the history dir goes'},
    ),
    FileCase(
        'cli/history-stores-no-secrets',
        'ok',
        _cfg('cli_history = enabled\n'),
        env={'AWS_SESSION_TOKEN': sup.SESSION_TOKEN},
        description='history.db must not persist the session token',
    ),
    FileCase(
        'cli/history-bogus',
        'ok-or-config',
        _cfg('cli_history = sometimes\n'),
    ),
    # -- botocore settings ---------------------------------------------
    FileCase(
        'cfg/max-attempts-alpha',
        'config',
        _cfg('max_attempts = abc\n'),
        env={'AWS_MAX_ATTEMPTS': None},
    ),
    FileCase('cfg/retry-mode-bogus', 'config', _cfg('retry_mode = yolo\n')),
    FileCase(
        'cfg/region-bad',
        'config',
        _cfg('region = us east 1\n'),
        env={'AWS_DEFAULT_REGION': None},
    ),
    FileCase(
        'cfg/region-from-config',
        'ok',
        _cfg('region = eu-west-1\n'),
        env={'AWS_DEFAULT_REGION': None},
        host='sts.eu-west-1.amazonaws.com',
    ),
    FileCase(
        'cfg/no-region-anywhere',
        'config',
        DEFAULT_CONFIG,
        argv=('dynamodb', 'list-tables'),
        env={'AWS_DEFAULT_REGION': None},
        replies=AutoReply(),
    ),
    FileCase(
        'cfg/parameter-validation-false',
        'ok',
        _cfg('parameter_validation = false\n'),
    ),
    FileCase(
        'cfg/tcp-keepalive-bogus',
        'ok-or-config',
        _cfg('tcp_keepalive = maybe\n'),
    ),
    FileCase(
        'cfg/ca-bundle-missing',
        'config',
        _cfg('ca_bundle = /nonexistent/adv-ca.pem\n'),
        env={'AWS_CA_BUNDLE': None},
        raw_tls=True,
    ),
    FileCase(
        'cfg/ca-bundle-directory',
        'config',
        _cfg('ca_bundle = {work}\n'),
        env={'AWS_CA_BUNDLE': None},
        raw_tls=True,
    ),
    FileCase(
        'cfg/ca-bundle-garbage',
        'config',
        _cfg('ca_bundle = {work}/garbage.pem\n'),
        env={'AWS_CA_BUNDLE': None},
        raw_tls=True,
        files={'work/garbage.pem': '-----BEGIN CERTIFICATE-----\nnope\n'},
    ),
    FileCase(
        'cfg/sigv4a-region-set-empty',
        'ok-or-config',
        _cfg('sigv4a_signing_region_set = ,,,\n'),
    ),
    FileCase(
        'cfg/request-checksum-bogus',
        'config',
        _cfg('request_checksum_calculation = always-ish\n'),
        argv=('s3api', 'list-buckets'),
        replies=AutoReply(),
    ),
    FileCase(
        'cfg/compression-size-huge',
        'config',
        _cfg('request_min_compression_size_bytes = 99999999999\n'),
    ),
    FileCase(
        'cfg/metadata-timeout-alpha',
        'config',
        _cfg('metadata_service_timeout = soon\n'),
        env=dict(sup.NO_CREDS_ENV, AWS_EC2_METADATA_DISABLED=None),
    ),
    # -- credentials file ----------------------------------------------
    FileCase(
        'creds/malformed',
        'config',
        DEFAULT_CONFIG,
        credentials='[default\naws_access_key_id = x\n',
        env=dict(sup.NO_CREDS_ENV),
    ),
    FileCase(
        'creds/partial',
        'config',
        DEFAULT_CONFIG,
        credentials='[default]\naws_access_key_id = AKIAADVPARTIAL000001\n',
        env=dict(sup.NO_CREDS_ENV),
    ),
    FileCase(
        'creds/non-utf8',
        'ok-or-config',
        DEFAULT_CONFIG,
        credentials=(
            b'[default]\naws_access_key_id = AKIAADVCREDS00000001\n'
            b'aws_secret_access_key = \xff\xfe\n'
        ),
        env=dict(sup.NO_CREDS_ENV),
    ),
    FileCase(
        'creds/unicode-key',
        'hard',
        DEFAULT_CONFIG,
        credentials=(
            '[default]\naws_access_key_id = AKIAÜNÏCÖDÉ\n'
            'aws_secret_access_key = s\n'
        ),
        env=dict(sup.NO_CREDS_ENV),
    ),
    FileCase(
        'creds/crlf',
        'ok',
        DEFAULT_CONFIG,
        credentials=(
            '[default]\r\naws_access_key_id = AKIAADVCREDS00000001\r\n'
            'aws_secret_access_key = advCredsFileSecret\r\n'
        ),
        env=dict(sup.NO_CREDS_ENV),
    ),
    FileCase(
        'creds/profile-prefix-misuse',
        'config',
        '[profile adv]\nregion = us-west-2\n',
        credentials=(
            '[profile adv]\naws_access_key_id = AKIAADVCREDS00000001\n'
            'aws_secret_access_key = s\n'
        ),
        argv=(*sup.STS_ARGV, '--profile', 'adv'),
        env=dict(sup.NO_CREDS_ENV),
        description="'[profile x]' in the credentials file is not a profile",
    ),
)


def _ids(cases):
    return [c.id for c in cases]


def _format(text: str | bytes, sandbox: Any) -> str | bytes:
    if isinstance(text, bytes):
        return text
    return text.replace('{work}', str(sandbox.work))


def _host_findings(result: Any, host: str | None) -> list[Finding]:
    if host is None or not result.requests:
        return []
    actual = result.requests[0].host.split(':')[0]
    if actual == host:
        return []
    return [
        Finding(
            'contract',
            'E5',
            f'first request went to {actual!r}, expected {host!r}',
        )
    ]


@pytest.mark.parametrize('case', CASES, ids=_ids(CASES))
def test_config_file(case, adv_run, adv_sandbox, adv_signature):
    adv_signature(f'env/file/{case.id}')
    if case.config is not None:
        adv_sandbox.config.write_bytes(
            _bytes(_format(case.config, adv_sandbox))
        )
    if case.credentials is not None:
        adv_sandbox.credentials.write_bytes(
            _bytes(_format(case.credentials, adv_sandbox))
        )
    for rel, content in case.files.items():
        adv_sandbox.write(rel, content)
    for rel in case.ro_dirs:
        path = adv_sandbox.fs / rel
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o500)
    env_over = {
        key: (value.replace('{fs}', str(adv_sandbox.fs)) if value else value)
        for key, value in case.env.items()
    }
    try:
        if case.raw_tls:
            with sup.RawServer(sup.RAW_BEHAVIORS['answer'], tls=True) as raw:
                result = adv_run(
                    [*case.argv, '--endpoint-url', raw.url],
                    env=env_over,
                    tty=case.tty,
                    proxy=False,
                    timeout=60,
                )
        else:
            result = adv_run(
                list(case.argv),
                env=env_over,
                replies=case.replies,
                tty=case.tty,
                timeout=60,
                **(sup.pty_run_kwargs() if case.pty else {}),
            )
    finally:
        sup.restore_modes(adv_sandbox.fs)
    sup.verdict(
        result,
        sup.expect_for(
            case.tag,
            allow_execs=(sup.PTY_EXECS | case.execs)
            if case.pty
            else case.execs,
            json_stdout=False if case.pty else None,
        ),
        extra=_host_findings(result, case.host),
        stderr_captured=not case.pty,
    )


def _bytes(value: str | bytes) -> bytes:
    return value if isinstance(value, bytes) else value.encode('utf-8')


# -- precedence --------------------------------------------------------------
PROFILES = (
    '[default]\nregion = ap-south-1\noutput = text\n'
    's3 =\n  preferred_transfer_client = classic\n'
    + ''.join(
        f'[profile {name}]\nregion = {region}\n'
        f'aws_access_key_id = AKIAADV{name.upper():0<13}\n'
        f'aws_secret_access_key = adv{name}Secret\n'
        for name, region in (
            ('envp', 'eu-west-3'),
            ('defp', 'sa-east-1'),
            ('flagp', 'ca-central-1'),
        )
    )
)

REGION_LAYERS = (
    # (id, argv extra, env, expected region)
    (
        'flag',
        ('--region', 'us-west-1'),
        {'AWS_REGION': 'eu-north-1'},
        'us-west-1',
    ),
    (
        'aws-region-over-default',
        (),
        {'AWS_REGION': 'eu-north-1', 'AWS_DEFAULT_REGION': 'eu-west-2'},
        'eu-north-1',
    ),
    (
        'default-over-config',
        (),
        {'AWS_DEFAULT_REGION': 'eu-west-2'},
        'eu-west-2',
    ),
    ('config', (), {'AWS_DEFAULT_REGION': None}, 'ap-south-1'),
    (
        'profile-flag',
        ('--profile', 'flagp'),
        {'AWS_DEFAULT_REGION': None, 'AWS_PROFILE': 'envp'},
        'ca-central-1',
    ),
    (
        'aws-profile-over-default-profile',
        (),
        {
            'AWS_DEFAULT_REGION': None,
            'AWS_PROFILE': 'envp',
            'AWS_DEFAULT_PROFILE': 'defp',
        },
        'eu-west-3',
    ),
    (
        'default-profile',
        (),
        {'AWS_DEFAULT_REGION': None, 'AWS_DEFAULT_PROFILE': 'defp'},
        'sa-east-1',
    ),
    (
        'flag-beats-profile-region',
        ('--profile', 'flagp', '--region', 'us-west-1'),
        {'AWS_DEFAULT_REGION': None},
        'us-west-1',
    ),
)


@pytest.mark.parametrize(
    'layer', REGION_LAYERS, ids=[layer[0] for layer in REGION_LAYERS]
)
def test_region_precedence(layer, adv_run, adv_sandbox, adv_signature):
    name, extra_argv, env_over, region = layer
    adv_signature(f'env/precedence/region/{name}')
    adv_sandbox.write_config(PROFILES)
    result = adv_run(
        [*sup.STS_ARGV, *extra_argv, '--output', 'json'],
        env=env_over,
        replies=sup.STS_REPLY,
    )
    sup.verdict(
        result,
        sup.expect_for('ok', min_requests=1),
        extra=_host_findings(result, f'sts.{region}.amazonaws.com'),
    )


OUTPUT_LAYERS = (
    ('flag', ('--output', 'json'), {'AWS_DEFAULT_OUTPUT': 'text'}, 'json'),
    ('env-over-config', (), {'AWS_DEFAULT_OUTPUT': 'yaml'}, 'yaml'),
    ('config', (), {}, 'text'),
)


def _looks_like(stdout: str, fmt: str) -> bool:
    if fmt == 'json':
        try:
            json.loads(stdout)
        except ValueError:
            return False
        return True
    if fmt == 'yaml':
        return bool(re.search(r'^Account: ', stdout, re.M))
    return '\t' in stdout and not stdout.lstrip().startswith('{')


@pytest.mark.parametrize(
    'layer', OUTPUT_LAYERS, ids=[layer[0] for layer in OUTPUT_LAYERS]
)
def test_output_precedence(layer, adv_run, adv_sandbox, adv_signature):
    name, extra_argv, env_over, fmt = layer
    adv_signature(f'env/precedence/output/{name}')
    adv_sandbox.write_config(PROFILES)
    result = adv_run(
        [*sup.STS_ARGV, *extra_argv], env=env_over, replies=sup.STS_REPLY
    )
    extra = []
    if result.rc == 0 and not _looks_like(result.stdout, fmt):
        extra.append(
            Finding(
                'contract',
                'E5',
                f'stdout is not {fmt}: ' f'{result.stdout[:200]!r}',
            )
        )
    sup.verdict(result, sup.expect_for('ok', output=fmt), extra=extra)


def _key_id(result: Any) -> str | None:
    if not result.requests:
        return None
    auth = result.requests[0].request.headers.get('authorization', '')
    match = re.search(r'Credential=([^/]+)/', auth)
    return match.group(1) if match else None


CRED_FILE = (
    '[default]\naws_access_key_id = AKIAADVFILEDEFAULT01\n'
    'aws_secret_access_key = advFileDefaultSecret\n'
    '[adv]\naws_access_key_id = AKIAADVFILEPROFILE01\n'
    'aws_secret_access_key = advFileProfileSecret\n'
)
CRED_LAYERS = (
    ('env-over-file', (), {}, 'AKIAADVERSARIALFAKE1'),
    (
        'profile-flag-over-env',
        ('--profile', 'adv'),
        {},
        'AKIAADVFILEPROFILE01',
    ),
    (
        'aws-profile-over-env',
        (),
        {'AWS_PROFILE': 'adv'},
        'AKIAADVERSARIALFAKE1',
    ),
    ('file-default', (), dict(sup.NO_CREDS_ENV), 'AKIAADVFILEDEFAULT01'),
)


@pytest.mark.parametrize(
    'layer', CRED_LAYERS, ids=[layer[0] for layer in CRED_LAYERS]
)
def test_credential_precedence(layer, adv_run, adv_sandbox, adv_signature):
    name, extra_argv, env_over, key = layer
    adv_signature(f'env/precedence/credentials/{name}')
    adv_sandbox.write_config('[default]\n[profile adv]\n')
    adv_sandbox.write_credentials(CRED_FILE)
    result = adv_run(
        [*sup.STS_ARGV, *extra_argv], env=env_over, replies=sup.STS_REPLY
    )
    actual = _key_id(result)
    extra = []
    if result.rc == 0 and actual != key:
        extra.append(
            Finding('contract', 'E5', f'signed with {actual}, expected {key}')
        )
    sup.verdict(result, sup.expect_for('ok'), extra=extra)


ENDPOINT_LAYERS = (
    ('flag', True, True, True, 'flag.adv.invalid'),
    ('service-env', False, True, True, 'svcenv.adv.invalid'),
    ('global-env', False, False, True, 'globalenv.adv.invalid'),
    ('services-config', False, False, False, 'svccfg.adv.invalid'),
)


@pytest.mark.parametrize(
    'layer', ENDPOINT_LAYERS, ids=[layer[0] for layer in ENDPOINT_LAYERS]
)
def test_endpoint_precedence(layer, adv_run, adv_sandbox, adv_signature):
    name, use_flag, use_service_env, use_global_env, host = layer
    adv_signature(f'env/precedence/endpoint/{name}')
    adv_sandbox.write_config(
        '[default]\nservices = adv\nendpoint_url = https://profile.adv.invalid'
        '\n[services adv]\nsts =\n  endpoint_url = https://svccfg.adv.invalid'
        '\n'
    )
    env_over: dict[str, str | None] = {}
    if use_service_env:
        env_over['AWS_ENDPOINT_URL_STS'] = 'https://svcenv.adv.invalid'
    if use_global_env:
        env_over['AWS_ENDPOINT_URL'] = 'https://globalenv.adv.invalid'
    argv = list(sup.STS_ARGV)
    if use_flag:
        argv += ['--endpoint-url', 'https://flag.adv.invalid']
    result = adv_run(argv, env=env_over, replies=sup.STS_REPLY)
    sup.verdict(
        result,
        sup.expect_for('ok'),
        extra=_host_findings(result, host),
    )


def test_ignore_configured_endpoints_keeps_flag(
    adv_run, adv_sandbox, adv_signature
):
    adv_signature('env/precedence/endpoint/ignore-configured')
    adv_sandbox.write_config(
        '[default]\nendpoint_url = https://profile.adv.invalid\n'
    )
    result = adv_run(
        [*sup.STS_ARGV, '--endpoint-url', 'https://flag.adv.invalid'],
        env={
            'AWS_IGNORE_CONFIGURED_ENDPOINT_URLS': 'true',
            'AWS_ENDPOINT_URL': 'https://globalenv.adv.invalid',
        },
        replies=sup.STS_REPLY,
    )
    sup.verdict(
        result,
        sup.expect_for('ok'),
        extra=_host_findings(result, 'flag.adv.invalid'),
    )


def test_ignore_configured_endpoints_drops_env_and_config(
    adv_run, adv_sandbox, adv_signature
):
    adv_signature('env/precedence/endpoint/ignore-env-config')
    adv_sandbox.write_config(
        '[default]\nendpoint_url = https://profile.adv.invalid\n'
    )
    result = adv_run(
        list(sup.STS_ARGV),
        env={
            'AWS_IGNORE_CONFIGURED_ENDPOINT_URLS': 'true',
            'AWS_ENDPOINT_URL': 'https://globalenv.adv.invalid',
        },
        replies=sup.STS_REPLY,
    )
    sup.verdict(
        result,
        sup.expect_for('ok'),
        extra=_host_findings(result, 'sts.us-east-1.amazonaws.com'),
    )


def test_ca_bundle_flag_beats_env(adv_run, adv_sandbox, adv_signature):
    """--ca-bundle (a missing file) must win over AWS_CA_BUNDLE."""
    adv_signature('env/precedence/ca-bundle/flag')
    good = adv_sandbox.write('work/garbage.pem', 'not a pem')
    with sup.RawServer(sup.RAW_BEHAVIORS['answer'], tls=True) as raw:
        result = adv_run(
            [
                *sup.STS_ARGV,
                '--endpoint-url',
                raw.url,
                '--ca-bundle',
                str(adv_sandbox.work / 'nope.pem'),
            ],
            env={'AWS_CA_BUNDLE': str(good)},
            proxy=False,
        )
    extra = []
    if 'nope.pem' not in result.stderr and 'No such file' not in (
        result.stderr
    ):
        extra.append(
            Finding('contract', 'E5', '--ca-bundle did not take precedence')
        )
    sup.verdict(result, sup.expect_for('config'), extra=extra)
