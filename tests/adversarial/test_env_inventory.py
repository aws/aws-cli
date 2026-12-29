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
"""Every environment variable the CLI reads, with adversarial values.

The inventory is derived from the code, not written down by hand:

* the env names of botocore's session/s3/proxy variable tables
  (``awscli/botocore/configprovider.py``);
* every string constant shaped like an ``AWS_*``/``BOTO_*`` variable in
  ``awscli/**/*.py`` (env names are mostly module constants);
* every literal ``os.environ[...]``/``.get``/``in os.environ``/``getenv``
  and ``EnvironmentProvider(name=...)`` read outside the denylisted
  command packages.

:func:`test_env_inventory_is_covered` fails when a variable shows up that
has neither a :data:`VARS` spec (adversarial cases below) nor an
:data:`EXEMPT` reason, and when a spec or exemption went stale.

Each spec runs the shared value families (empty, whitespace, unicode,
100 KB, non-UTF-8 bytes, CR/LF injection) plus the families of its kind
(int, bool, enum, url, path, region, profile, ...).  The outcome tag of a
family decides the oracle (see ``_env_support.EXPECTATIONS``): a value of
the wrong type is a configuration error (CONTRACT rc 253, no request);
exotic but harmless values only have to keep the hard invariants.
"""

from __future__ import annotations

import ast
import contextlib
import datetime
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from awscli.botocore import configprovider
from tests.adversarial import _env_support as sup
from tests.adversarial.harness import REPO_ROOT
from tests.adversarial.harness.oracles import Finding
from tests.adversarial.harness.plugin import adv_options
from tests.adversarial.harness.runner import AutoReply, Reply

pytestmark = [pytest.mark.adv_env]

AWSCLI = REPO_ROOT / 'awscli'
_ENV_NAME = re.compile(r'^(AWS|BOTO)_[A-Z0-9_]+$')

#: Packages of denylisted / tool-spawning commands: their env reads are
#: listed in EXEMPT by prefix instead of being scanned one by one.
_SCAN_SKIP = (
    'awscli/botocore/data/',
    'awscli/customizations/amplifygen3/',
    'awscli/customizations/update.py',
    'awscli/testutils.py',
)


# -- inventory -----------------------------------------------------------
def _literal(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_environ(node: ast.AST) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == 'environ') or (
        isinstance(node, ast.Name) and node.id in ('environ', '_environ')
    )


def _env_reads(tree: ast.AST) -> set[str]:
    names = set()
    for node in ast.walk(tree):
        value = None
        if isinstance(node, ast.Subscript) and _is_environ(node.value):
            value = _literal(node.slice)
        elif isinstance(node, ast.Call):
            func = node.func
            attr = getattr(func, 'attr', getattr(func, 'id', None))
            if (
                attr in ('get', 'pop', 'setdefault')
                and isinstance(func, ast.Attribute)
                and _is_environ(func.value)
                and node.args
            ):
                value = _literal(node.args[0])
            elif attr == 'getenv' and node.args:
                value = _literal(node.args[0])
            elif attr == 'EnvironmentProvider':
                for keyword in node.keywords:
                    if keyword.arg == 'name':
                        value = _literal(keyword.value)
        elif (
            isinstance(node, ast.Compare)
            and len(node.ops) == 1
            and isinstance(node.ops[0], ast.In | ast.NotIn)
            and _is_environ(node.comparators[0])
        ):
            value = _literal(node.left)
        if value:
            names.add(value)
    return names


def discover_env_vars() -> dict[str, set[str]]:
    """{variable or ``PREFIX_`` family: {where it was found}}."""
    found: dict[str, set[str]] = {}

    def add(name: str, where: str) -> None:
        found.setdefault(name, set()).add(where)

    for table_name in (
        'BOTOCORE_DEFAUT_SESSION_VARIABLES',
        'DEFAULT_S3_CONFIG_VARS',
        'DEFAULT_PROXIES_CONFIG_VARS',
    ):
        for spec in getattr(configprovider, table_name).values():
            names = spec[1]
            if isinstance(names, str):
                names = [names]
            for name in names or ():
                add(name, f'configprovider.{table_name}')
    for path in sorted(AWSCLI.rglob('*.py')):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel.startswith('awscli/botocore/data/'):
            continue
        tree = ast.parse(path.read_text('utf-8'), rel)
        for node in ast.walk(tree):
            value = _literal(node)
            if value and _ENV_NAME.match(value):
                add(value, rel)
        if not rel.startswith(_SCAN_SKIP):
            for name in _env_reads(tree):
                add(name, rel)
    return found


#: Names found by the scan that are not CLI inputs, or that only
#: denylisted commands read.  Keys ending in '*' are prefixes.
EXEMPT: dict[str, str] = {
    'AWS_AMPLIFY_*': 'amplifygen3 (denylisted: spawns node/npm/docker)',
    'AWS_CLI_DISTRIBUTION_SOURCE_OVERRIDE': 'aws update (denylisted)',
    'AWS_CLI_INSTALL_SKIP_SIGNATURE_VERIFICATION': 'aws update (denylisted)',
    'AWS_CLI_NO_BIN_DIR': 'aws update (denylisted)',
    'AWS_CLI_VERIFY_PATH': 'aws update (denylisted)',
    'AWS_ERROR_*': 'CRT error-name constants, not environment variables',
    'AWS_AUTH_CREDENTIALS_PROVIDER_DELEGATE_FAILURE': (
        'CRT error-name constant (s3transfer/crt.py), not an env var'
    ),
    'AWS_SSM_START_SESSION_RESPONSE': (
        'set for session-manager-plugin by ssm start-session (denylisted)'
    ),
    'AWS_PARTITION': 'policy-template placeholder (emr-containers)',
    'AWS_TEST_COMMAND': 'awscli/testutils.py test helper',
    'AWS_LAMBDA_NODEJS_ENTRYPOINT': (
        'written into deployed Lambda configuration, never read by the CLI'
    ),
    'AWS_LAMBDA_PYTHON_ENTRYPOINT': (
        'written into deployed Lambda configuration, never read by the CLI'
    ),
    'AWS_AGENT_REGISTRY_CALLBACK_PORT': (
        'browser login callback server (interactive, denylisted login)'
    ),
    'AWS_BEARER_TOKEN_AGENT_REGISTRY': (
        'one instance of the AWS_BEARER_TOKEN_ family (covered by '
        'AWS_BEARER_TOKEN_BEDROCK)'
    ),
    'KUBECONFIG': 'eks update-kubeconfig (denylisted)',
    'NPM_CONFIG_USERCONFIG': 'codeartifact login (denylisted)',
    'PATH': 'tool lookup for help/emr ssh; pinned to the stub-bin PATH',
}

#: Variables covered by another env suite (not by the matrix below).
COVERED_ELSEWHERE: dict[str, str] = {
    'AWS_PAGER': 'test_env_process.py::test_pager_*',
    'PAGER': 'test_env_process.py::test_pager_*',
    'MANPAGER': 'test_env_process.py::test_help_pager_*',
    'AWS_CONFIG_FILE': 'test_env_config_files.py (+ path families here)',
}

#: Process-level variables with no literal read (stdlib reads them);
#: listed so the coverage assertion includes them.
IMPLICIT_VARS = (
    'HOME',
    'TMPDIR',
    'LANG',
    'LC_ALL',
    'PYTHONIOENCODING',
    'PYTHONUTF8',
    'COLUMNS',
    'TZ',
    'HTTPS_PROXY',
    'HTTP_PROXY',
    'NO_PROXY',
)
IMPLICIT_COVERAGE = {
    'HOME': 'test_env_process.py::test_home_*',
    'TMPDIR': 'test_env_process.py::test_tmpdir_*',
    'LANG': 'test_env_process.py::test_locale_*',
    'LC_ALL': 'test_env_process.py::test_locale_*',
    'PYTHONIOENCODING': 'test_env_process.py::test_locale_*',
    'PYTHONUTF8': 'test_env_process.py::test_locale_*',
    'COLUMNS': 'VARS (table output)',
    'TZ': 'VARS (timestamps)',
    'HTTPS_PROXY': 'test_env_network.py::test_proxy_*',
    'HTTP_PROXY': 'test_env_network.py::test_proxy_*',
    'NO_PROXY': 'test_env_network.py::test_no_proxy_*',
}


# -- value families --------------------------------------------------------
Value = str | Callable[[Any], str]


@dataclass(frozen=True)
class Family:
    name: str
    value: Value
    tag: str = 'hard'


def _path_family(name: str, tag: str, make: Callable[[Any], Any]) -> Family:
    def value(sandbox: Any) -> str:
        return str(make(sandbox))

    return Family(name, value, tag)


def _fifo(sandbox: Any) -> Path:
    return sup.make_fifo(sandbox, 'work/adv.fifo')


def _directory(sandbox: Any) -> Path:
    path = sandbox.fs / 'work' / 'adv-dir'
    path.mkdir(parents=True, exist_ok=True)
    return path


def _unreadable(sandbox: Any) -> Path:
    return sup.unreadable(sandbox, 'work/unreadable.txt', '[default]\n')


def _nonutf8_file(sandbox: Any) -> Path:
    return sandbox.write('work/nonutf8.txt', b'[default]\nregion=\xff\xfe\n')


def _empty_file(sandbox: Any) -> Path:
    return sandbox.write('work/empty.txt', b'')


def _garbage_pem(sandbox: Any) -> Path:
    return sandbox.write('work/garbage.pem', '-----BEGIN CERTIFICATE-----\nx')


def _file_in_place_of_dir(sandbox: Any) -> Path:
    return sandbox.write('work/not-a-dir', 'x') / 'child'


def _unwritable_dir(sandbox: Any) -> Path:
    path = sandbox.fs / 'work' / 'ro-dir'
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o500)
    return path / 'target'


COMMON = (
    Family('empty', ''),
    Family('space', ' \t '),
    Family('unicode', 'ünïcödé-☃-\u200b-\u202e'),
    Family('huge', 'a' * 100_000),
    Family('nonutf8', 'adv\udcff\udcfe'),
    Family('crlf', sup.INJECTION),
)

KIND_FAMILIES: dict[str, tuple[Family, ...]] = {
    'text': (),
    'int': (
        Family('alpha', 'abc', 'config'),
        Family('float', '1.5', 'config'),
        Family('negative', '-1'),
        Family('zero', '0'),
        Family('digits', '9' * 5000, 'config'),
    ),
    'bool': (
        Family('maybe', 'maybe'),
        Family('upper', 'TRUE'),
        Family('one', '1'),
    ),
    'enum': (Family('bogus', 'bogus-adv-value', 'config'),),
    'url': (
        Family('notaurl', 'not a url', 'config'),
        Family('badipv6', 'http://[::1', 'config'),
        Family('ftp', 'ftp://127.0.0.1/', 'config'),
    ),
    'path': (
        _path_family('missing', 'hard', lambda s: s.fs / 'work' / 'nope'),
        _path_family('directory', 'config', _directory),
        _path_family('fifo', 'hard', _fifo),
        Family('devnull', '/dev/null'),
        _path_family('unreadable', 'config', _unreadable),
        _path_family('nonutf8-content', 'hard', _nonutf8_file),
        _path_family('empty-file', 'hard', _empty_file),
        Family('relative', 'relative/adv/path'),
        Family('tilde', '~/adv-missing'),
    ),
    'writepath': (
        _path_family('directory', 'hard', _directory),
        _path_family('under-file', 'hard', _file_in_place_of_dir),
        _path_family('unwritable', 'hard', _unwritable_dir),
        Family('devfull', '/dev/full'),
    ),
    'region': (
        Family('bad', 'us east!1', 'config'),
        Family('host-inject', 'adv.invalid#', 'config'),
        Family('traversal', 'us-east-1/../x', 'config'),
    ),
    'profile': (Family('missing', 'adv-no-such-profile', 'config'),),
    'timestamp': (
        Family('notadate', 'not-a-date', 'config'),
        Family('expired', '1970-01-01T00:00:00Z', 'config'),
        Family('year9999', '9999-12-31T23:59:59Z'),
    ),
    'json': (
        Family('notjson', '{not json', 'hard'),
        Family('deep', '[' * 100_000, 'hard'),
        Family('wrongtype', '[1, 2]', 'hard'),
    ),
}


# -- run contexts ----------------------------------------------------------
@dataclass
class Context:
    """How to run a variable's case: argv, env, config and replies."""

    argv: tuple[str, ...] = sup.STS_ARGV
    env: dict[str, str | None] = field(default_factory=dict)
    config: str | None = None
    replies: Any = sup.STS_REPLY
    tty: bool = False
    #: Every request host must end with one of these (None: no host
    #: oracle); '.api.aws' is the dual-stack domain.
    host_suffix: tuple[str, ...] | None = ('.amazonaws.com', '.api.aws')
    #: Programs the context legitimately executes.
    execs: frozenset[str] = frozenset()
    #: Extra runner keyword arguments (proxy=False, ...).
    run: dict[str, Any] = field(default_factory=dict)


def _role_creds_reply(call: Any) -> Any:
    if call.operation in ('AssumeRoleWithWebIdentity', 'AssumeRole'):
        result = {
            'Credentials': {
                'AccessKeyId': 'AKIAADVROLEKEY000001',
                'SecretAccessKey': sup.ROLE_SECRET,
                'SessionToken': 'advRoleSessionToken',
                'Expiration': datetime.datetime(
                    2099, 1, 1, tzinfo=datetime.timezone.utc
                ),
            }
        }
        return Reply(result)
    if call.operation == 'GetCallerIdentity':
        return sup.STS_REPLY
    return AutoReply()


@contextlib.contextmanager
def make_context(name: str, sandbox: Any):
    """Yield the :class:`Context` named ``name`` (servers included)."""
    if name == 'sts':
        yield Context()
    elif name == 'nocreds':
        yield Context(env=dict(sup.NO_CREDS_ENV))
    elif name == 'imds':
        with sup.LoopbackHTTP(sup.imds_route()) as imds:
            yield Context(
                env={
                    **sup.NO_CREDS_ENV,
                    'AWS_EC2_METADATA_DISABLED': None,
                    'AWS_EC2_METADATA_SERVICE_ENDPOINT': imds.url + '/',
                    'NO_PROXY': '127.0.0.1',
                    'no_proxy': '127.0.0.1',
                }
            )
    elif name == 'container':
        with sup.LoopbackHTTP(
            sup.static_route(200, sup.container_creds())
        ) as server:
            yield Context(
                env={
                    **sup.NO_CREDS_ENV,
                    'AWS_CONTAINER_CREDENTIALS_FULL_URI': server.url + '/c',
                    'NO_PROXY': '127.0.0.1',
                    'no_proxy': '127.0.0.1',
                }
            )
    elif name == 'webid':
        token = sandbox.write('work/webid.token', 'adv-web-identity-token')
        yield Context(
            env={
                **sup.NO_CREDS_ENV,
                'AWS_ROLE_ARN': f'arn:aws:iam::{sup.ACCOUNT}:role/adv',
                'AWS_WEB_IDENTITY_TOKEN_FILE': str(token),
            },
            replies=_role_creds_reply,
        )
    elif name == 's3api':
        yield Context(argv=('s3api', 'list-buckets'), replies=AutoReply())
    elif name == 's3':
        yield Context(argv=('s3', 'ls'), replies=AutoReply())
    elif name == 's3mv':
        yield Context(
            argv=('s3', 'mv', 's3://adv-bucket/k', 's3://adv-bucket/k'),
            replies=AutoReply(),
        )
    elif name == 'history':
        yield Context(config='[default]\ncli_history = enabled\n')
    elif name == 'fileparam':
        sandbox.write('work/in.json', '{}')
        yield Context(
            argv=(*sup.STS_ARGV, '--cli-input-json', 'file://in.json')
        )
    elif name == 'dynamodb':
        yield Context(argv=('dynamodb', 'list-tables'), replies=AutoReply())
    elif name == 'bedrock':
        yield Context(
            argv=('bedrock', 'list-foundation-models'),
            replies=AutoReply(),
        )
    elif name == 'login':
        yield Context(
            env=dict(sup.NO_CREDS_ENV),
            config=(
                '[default]\nlogin_session = '
                f'arn:aws:iam::{sup.ACCOUNT}:user/adv\n'
            ),
        )
    elif name == 'table':
        yield Context(argv=(*sup.STS_ARGV, '--output', 'table'))
    elif name == 'timestamps':
        yield Context(
            argv=('iam', 'get-user', '--user-name', 'adv'),
            replies=Reply(
                {
                    'User': {
                        'Path': '/',
                        'UserName': 'adv',
                        'UserId': 'AIDAADVERSARIALUSER',
                        'Arn': sup.IDENTITY['Arn'],
                        'CreateDate': datetime.datetime(
                            2020,
                            2,
                            29,
                            23,
                            59,
                            59,
                            tzinfo=datetime.timezone.utc,
                        ),
                    }
                }
            ),
            config='[default]\ncli_timestamp_format = iso8601\n',
        )
    elif name == 'eks-token':
        yield Context(
            argv=('eks', 'get-token', '--cluster-name', 'adv'),
            replies=AutoReply(),
        )
    elif name == 'endpoint':
        yield Context(host_suffix=None)
    elif name in ('tls-raw', 'tls-raw-requests'):
        # The CA-bundle families break TLS trust on purpose, so they talk
        # to a loopback TLS server directly instead of through the proxy
        # (a rejected proxy handshake crashes the runner; harness gap).
        extra = {'AWS_CA_BUNDLE': None} if name.endswith('requests') else {}
        with sup.RawServer(sup.RAW_BEHAVIORS['answer'], tls=True) as raw:
            yield Context(
                argv=(*sup.STS_ARGV, '--endpoint-url', raw.url),
                env=extra,
                host_suffix=None,
                run={'proxy': False},
            )
    else:  # pragma: no cover - table typo
        raise KeyError(name)


@dataclass(frozen=True)
class VarSpec:
    name: str
    kind: str = 'text'
    context: str = 'sts'
    #: family name -> outcome tag override.
    tags: dict[str, str] = field(default_factory=dict)
    #: Families to leave out (with the reason in a comment at the spec).
    skip: tuple[str, ...] = ()


VARS: tuple[VarSpec, ...] = (
    # Credentials and identity.
    VarSpec(
        'AWS_ACCESS_KEY_ID',
        tags={'empty': 'config', 'space': 'ok-or-config'},
    ),
    VarSpec(
        'AWS_SECRET_ACCESS_KEY',
        tags={'empty': 'config', 'space': 'ok-or-config'},
    ),
    VarSpec('AWS_SESSION_TOKEN', tags={'empty': 'ok'}),
    VarSpec('AWS_SECURITY_TOKEN', tags={'empty': 'ok'}),
    VarSpec('AWS_CREDENTIAL_EXPIRATION', 'timestamp', tags={'empty': 'ok'}),
    VarSpec('AWS_ACCOUNT_ID', context='dynamodb'),
    VarSpec('AWS_ACCOUNT_ID_ENDPOINT_MODE', 'enum', context='dynamodb'),
    VarSpec(
        'AWS_PROFILE',
        'profile',
        tags={
            'space': 'config',
            'unicode': 'config',
            'huge': 'config',
            'nonutf8': 'config',
            'crlf': 'config',
        },
    ),
    VarSpec(
        'AWS_DEFAULT_PROFILE',
        'profile',
        tags={'unicode': 'config', 'crlf': 'config'},
    ),
    VarSpec('AWS_ROLE_ARN', context='webid'),
    VarSpec('AWS_ROLE_SESSION_NAME', context='webid'),
    VarSpec(
        'AWS_WEB_IDENTITY_TOKEN_FILE',
        'path',
        context='webid',
        tags={'missing': 'config', 'empty-file': 'config'},
    ),
    VarSpec('AWS_CONTAINER_CREDENTIALS_FULL_URI', 'url', context='nocreds'),
    VarSpec('AWS_CONTAINER_CREDENTIALS_RELATIVE_URI', context='container'),
    VarSpec('AWS_CONTAINER_AUTHORIZATION_TOKEN', context='container'),
    VarSpec(
        'AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE', 'path', context='container'
    ),
    VarSpec('AWS_CREDENTIAL_FILE', 'path', context='nocreds'),
    VarSpec('BOTO_CONFIG', 'path', context='nocreds'),
    VarSpec('AWS_SHARED_CREDENTIALS_FILE', 'path', context='nocreds'),
    # An unusable config file may be treated like a missing one.
    VarSpec(
        'AWS_CONFIG_FILE',
        'path',
        tags={'directory': 'ok-or-config', 'unreadable': 'ok-or-config'},
    ),
    VarSpec('AWS_LOGIN_CACHE_DIRECTORY', 'writepath', context='login'),
    VarSpec('AWS_BEARER_TOKEN_*', context='bedrock'),
    # Instance metadata.
    VarSpec('AWS_EC2_METADATA_DISABLED', 'bool', context='imds'),
    VarSpec('AWS_EC2_METADATA_SERVICE_ENDPOINT', 'url', context='imds'),
    VarSpec('AWS_EC2_METADATA_SERVICE_ENDPOINT_MODE', 'enum', context='imds'),
    VarSpec('AWS_EC2_METADATA_V1_DISABLED', 'bool', context='imds'),
    VarSpec('AWS_IMDS_USE_IPV6', 'bool', context='imds'),
    VarSpec('AWS_METADATA_SERVICE_TIMEOUT', 'int', context='imds'),
    VarSpec('AWS_METADATA_SERVICE_NUM_ATTEMPTS', 'int', context='imds'),
    # Region, endpoints, transport.
    VarSpec(
        'AWS_REGION',
        'region',
        tags={'empty': 'ok-or-config', 'space': 'config', 'crlf': 'config'},
    ),
    VarSpec(
        'AWS_DEFAULT_REGION',
        'region',
        tags={
            'empty': 'config',
            'space': 'config',
            'unicode': 'config',
            'huge': 'config',
            'nonutf8': 'config',
            'crlf': 'config',
        },
    ),
    VarSpec('AWS_ENDPOINT_URL', 'url', context='endpoint'),
    VarSpec('AWS_ENDPOINT_URL_*', 'url', context='endpoint'),
    VarSpec('AWS_IGNORE_CONFIGURED_ENDPOINT_URLS', 'bool'),
    VarSpec('AWS_USE_FIPS_ENDPOINT', 'bool'),
    VarSpec('AWS_USE_DUALSTACK_ENDPOINT', 'bool'),
    VarSpec('AWS_CA_BUNDLE', 'path', 'tls-raw', tags={'missing': 'config'}),
    VarSpec('REQUESTS_CA_BUNDLE', 'path', 'tls-raw-requests'),
    VarSpec('SSLKEYLOGFILE', 'writepath'),
    VarSpec('BOTO_EXPERIMENTAL__ADD_PROXY_HOST_HEADER', 'bool'),
    VarSpec('AWS_MAX_ATTEMPTS', 'int'),
    VarSpec('AWS_RETRY_MODE', 'enum'),
    VarSpec('AWS_ENDPOINT_DISCOVERY_ENABLED', 'enum', context='dynamodb'),
    VarSpec('AWS_DISABLE_HOST_PREFIX_INJECTION', 'bool'),
    VarSpec('AWS_DISABLE_REQUEST_COMPRESSION', 'bool'),
    VarSpec('AWS_REQUEST_MIN_COMPRESSION_SIZE_BYTES', 'int'),
    VarSpec('AWS_REQUEST_CHECKSUM_CALCULATION', 'enum', context='s3api'),
    VarSpec('AWS_RESPONSE_CHECKSUM_VALIDATION', 'enum', context='s3api'),
    VarSpec('AWS_SIGV4A_SIGNING_REGION_SET'),
    VarSpec('AWS_AUTH_SCHEME_PREFERENCE', tags={}),
    VarSpec('AWS_SDK_UA_APP_ID'),
    VarSpec('AWS_EXECUTION_ENV'),
    VarSpec('AWS_CSM_ENABLED', 'bool'),
    VarSpec('AWS_CSM_HOST'),
    # CSM is configuration-only in v2 (nothing reads the port), so a
    # wrong type may be accepted.
    VarSpec(
        'AWS_CSM_PORT',
        'int',
        tags={
            'alpha': 'ok-or-config',
            'float': 'ok-or-config',
            'digits': 'ok-or-config',
        },
    ),
    VarSpec('AWS_CSM_CLIENT_ID'),
    # S3.
    VarSpec('AWS_S3_USE_ARN_REGION', 'bool', context='s3api'),
    VarSpec('AWS_S3_DISABLE_MULTIREGION_ACCESS_POINTS', 'bool', 's3api'),
    VarSpec('AWS_S3_DISABLE_EXPRESS_SESSION_AUTH', 'bool', 's3api'),
    VarSpec('AWS_CLI_S3_MV_VALIDATE_SAME_S3_PATHS', 'bool', 's3mv'),
    # CLI behaviour.
    VarSpec('AWS_DEFAULT_OUTPUT', 'enum'),
    # Only read when an error is printed: bogus is fine on success (the
    # error path is in test_env_config_files.py).
    VarSpec('AWS_CLI_ERROR_FORMAT', 'enum', tags={'bogus': 'ok-or-config'}),
    VarSpec('AWS_CLI_AUTO_PROMPT', 'enum', tags={'bogus': 'ok-or-config'}),
    VarSpec('AWS_CLI_OUTPUT_ENCODING', 'enum'),
    VarSpec('AWS_CLI_FILE_ENCODING', 'enum', context='fileparam'),
    VarSpec('AWS_CLI_HISTORY_FILE', 'writepath', context='history'),
    VarSpec('AWS_CLI_SESSION_ID_DISABLED', 'bool'),
    VarSpec('AWS_CLI_AGENT_TOOLKIT_HINT_DISABLED', 'bool'),
    # A search path of directories: a directory is the valid type.
    VarSpec(
        'AWS_DATA_PATH',
        'path',
        tags={'directory': 'ok', 'unreadable': 'ok-or-config'},
    ),
    VarSpec('KUBERNETES_EXEC_INFO', 'json', context='eks-token'),
    VarSpec(
        'COLUMNS',
        'int',
        context='table',
        tags={'alpha': 'ok', 'float': 'ok', 'digits': 'ok'},
    ),
    VarSpec('TZ', context='timestamps'),
)

SPECS = {spec.name: spec for spec in VARS}


def _covered_names() -> set[str]:
    return set(SPECS) | set(COVERED_ELSEWHERE) | set(IMPLICIT_COVERAGE)


def _matches(name: str, patterns: set[str]) -> str | None:
    if name in patterns:
        return name
    for pattern in patterns:
        if pattern.endswith('*') and name.startswith(pattern[:-1]):
            return pattern
    return None


@pytest.mark.adv_inprocess
@pytest.mark.adv_signature('env/inventory/coverage')
def test_env_inventory_is_covered():
    discovered = discover_env_vars()
    # The prefix families are found as 'AWS_ENDPOINT_URL_' etc.
    names = {
        (name + '*') if name.endswith('_') else name for name in discovered
    }
    names |= set(IMPLICIT_VARS)
    handled = _covered_names() | set(EXEMPT)
    uncovered = sorted(n for n in names if not _matches(n, handled))
    assert not uncovered, (
        'environment variables read by the CLI with no adversarial '
        f'coverage (add a VarSpec or an EXEMPT reason): {uncovered}\n'
        + '\n'.join(
            f'  {n}: {sorted(discovered.get(n.rstrip("*"), ()))[:3]}'
            for n in uncovered
        )
    )
    used = {_matches(n, handled) for n in names}
    stale = sorted(handled - used)
    assert not stale, f'stale inventory entries (no longer read): {stale}'


@pytest.mark.adv_inprocess
@pytest.mark.adv_signature('env/inventory/families')
def test_every_spec_has_cases():
    for spec in VARS:
        assert spec.kind in KIND_FAMILIES, spec
        for family in spec.tags:
            known = {f.name for f in COMMON + KIND_FAMILIES[spec.kind]}
            assert family in known, (spec.name, family)
    assert len(ALL_CASES) >= 6 * len(VARS)


# -- the matrix --------------------------------------------------------------
@dataclass(frozen=True)
class Case:
    var: str
    family: Family

    @property
    def id(self) -> str:
        return f'{self.var}-{self.family.name}'

    @property
    def tag(self) -> str:
        return SPECS[self.var].tags.get(self.family.name, self.family.tag)


def _cases() -> list[Case]:
    cases = []
    for spec in VARS:
        for family in COMMON + KIND_FAMILIES[spec.kind]:
            if family.name in spec.skip:
                continue
            cases.append(Case(spec.name, family))
    return cases


ALL_CASES = _cases()


def pytest_generate_tests(metafunc):
    if 'env_case' not in metafunc.fixturenames:
        return
    options = adv_options(metafunc.config)
    cases = options.sample_items(
        ALL_CASES,
        len(VARS) + 40,
        label='env-vars',
        key=lambda c: c.id,
        group=lambda c: c.var,
        always=lambda c: c.tag == 'config',
    )
    metafunc.parametrize('env_case', cases, ids=[c.id for c in cases])


def _concrete_name(var: str) -> str:
    if var == 'AWS_BEARER_TOKEN_*':
        return 'AWS_BEARER_TOKEN_BEDROCK'
    if var == 'AWS_ENDPOINT_URL_*':
        return 'AWS_ENDPOINT_URL_STS'
    return var


def host_findings(
    result: Any, suffix: tuple[str, ...] | None
) -> list[Finding]:
    if suffix is None:
        return []
    bad = [
        c.host
        for c in result.requests
        if not c.host.split(':')[0].endswith(suffix)
    ]
    if not bad:
        return []
    return [
        Finding(
            'hard',
            'E4',
            f'request host(s) {bad[:3]} outside {suffix} '
            '(a setting steered the endpoint)',
        )
    ]


def test_env_var_value(env_case, adv_run, adv_sandbox, adv_signature):
    spec = SPECS[env_case.var]
    family = env_case.family
    adv_signature(f'env/var/{_concrete_name(env_case.var)}/{family.name}')
    if family.name == 'unreadable' and sup.is_root():
        pytest.skip('root reads mode-000 files (platform limit)')
    name = _concrete_name(env_case.var)
    try:
        with make_context(spec.context, adv_sandbox) as context:
            if context.config is not None:
                adv_sandbox.write_config(context.config)
            value = family.value
            if callable(value):
                value = value(adv_sandbox)
            result = adv_run(
                list(context.argv),
                env={**context.env, name: value},
                replies=context.replies,
                tty=context.tty,
                timeout=30,
                **context.run,
            )
    finally:
        sup.restore_modes(adv_sandbox.fs)
    expect = sup.expect_for(
        env_case.tag,
        allow_execs=context.execs,
    )
    sup.verdict(
        result,
        expect,
        extra=host_findings(result, context.host_suffix),
    )
