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
"""The process environment: HOME, TMPDIR, cwd, stdio, locale, argv bytes,
pagers and signals.

stdio shapes the runner's pipes cannot express (closed descriptors,
/dev/full, a pipe closed early) run the CLI under a bash wrapper
(``_env_support.shell_command``); pager cases run it on a pseudo-terminal
(``_env_support.PTY_WRAPPER``).  Signals are delivered by the stub when
the CLI's request arrives, while a byte-offset-free ``delay`` fault keeps
the reply pending, so the CLI is provably mid-request.
"""

from __future__ import annotations

import datetime
import os
from dataclasses import dataclass, field
from typing import Any

import pytest

from tests.adversarial import _env_support as sup
from tests.adversarial.harness import faults
from tests.adversarial.harness.oracles import Finding
from tests.adversarial.harness.runner import AutoReply, Reply

pytestmark = [pytest.mark.adv_env]

UNICODE_IDENTITY = Reply(
    {
        'UserId': 'AIDA-ünïcödé-☃-𝄞',
        'Account': sup.ACCOUNT,
        'Arn': f'arn:aws:iam::{sup.ACCOUNT}:user/ünï',
    }
)


def _users(count: int) -> Reply:
    created = datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)
    return Reply(
        {
            'Users': [
                {
                    'Path': '/',
                    'UserName': f'adv-user-{i:05d}',
                    'UserId': f'AIDAADV{i:013d}',
                    'Arn': f'arn:aws:iam::{sup.ACCOUNT}:user/adv-{i:05d}',
                    'CreateDate': created,
                }
                for i in range(count)
            ],
            'IsTruncated': False,
        }
    )


# -- HOME / TMPDIR / cwd ---------------------------------------------------
def _ro_dir(sandbox: Any, rel: str) -> str:
    path = sandbox.fs / rel
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o500)
    return str(path)


def _file(sandbox: Any, rel: str) -> str:
    return str(sandbox.write(rel, 'not a directory'))


HOME_CASES = {
    'unset': lambda s: None,
    'empty': lambda s: '',
    'nonexistent': lambda s: str(s.fs / 'no-such-home'),
    'unwritable': lambda s: _ro_dir(s, 'ro-home'),
    'is-a-file': lambda s: _file(s, 'home-file'),
    'relative': lambda s: 'relative/home',
    'root': lambda s: '/',
}


@pytest.mark.parametrize('name', sorted(HOME_CASES))
def test_home_variants(name, adv_run, adv_sandbox, adv_signature):
    """AWS_CONFIG_FILE/AWS_SHARED_CREDENTIALS_FILE stay pinned, so only
    HOME-derived paths (cache, history, session id) move."""
    adv_signature(f'env/process/home/{name}')
    try:
        result = adv_run(
            list(sup.STS_ARGV),
            env={'HOME': HOME_CASES[name](adv_sandbox)},
            replies=sup.STS_REPLY,
        )
    finally:
        sup.restore_modes(adv_sandbox.fs)
    sup.verdict(result, sup.expect_for('ok'))


def test_home_unwritable_with_session_id_cache(
    adv_run, adv_sandbox, adv_signature
):
    adv_signature('env/process/home/unwritable-session-id')
    try:
        result = adv_run(
            list(sup.STS_ARGV),
            env={
                'HOME': _ro_dir(adv_sandbox, 'ro-home'),
                'AWS_CLI_SESSION_ID_DISABLED': None,
            },
            replies=sup.STS_REPLY,
        )
    finally:
        sup.restore_modes(adv_sandbox.fs)
    sup.verdict(result, sup.expect_for('ok'))


TMPDIR_CASES = {
    'nonexistent': lambda s: str(s.fs / 'no-such-tmp'),
    'unwritable': lambda s: _ro_dir(s, 'ro-tmp'),
    'is-a-file': lambda s: _file(s, 'tmp-file'),
    'empty': lambda s: '',
}


@pytest.mark.parametrize('name', sorted(TMPDIR_CASES))
def test_tmpdir_variants(name, adv_run, adv_sandbox, adv_signature):
    adv_signature(f'env/process/tmpdir/{name}')
    value = TMPDIR_CASES[name](adv_sandbox)
    try:
        result = adv_run(
            list(sup.STS_ARGV),
            env={'TMPDIR': value, 'TMP': value, 'TEMP': value},
            replies=sup.STS_REPLY,
        )
    finally:
        sup.restore_modes(adv_sandbox.fs)
    sup.verdict(result, sup.expect_for('ok'))


def test_cwd_unwritable(adv_run, adv_sandbox, adv_signature):
    adv_signature('env/process/cwd/unwritable')
    _ro_dir(adv_sandbox, 'work')
    try:
        result = adv_run(list(sup.STS_ARGV), replies=sup.STS_REPLY)
    finally:
        sup.restore_modes(adv_sandbox.fs)
    sup.verdict(result, sup.expect_for('ok'))


DELETED_CWD = 'mkdir gone && cd gone && rmdir ../gone && exec "$@"'


def test_cwd_deleted(adv_run, adv_signature):
    adv_signature('env/process/cwd/deleted')
    result = adv_run(
        list(sup.STS_ARGV),
        command=sup.shell_command(DELETED_CWD),
        replies=sup.STS_REPLY,
    )
    sup.verdict(result, sup.expect_for('ok'))


def test_cwd_deleted_relative_file_param(adv_run, adv_signature):
    adv_signature('env/process/cwd/deleted-relative-file')
    result = adv_run(
        [*sup.STS_ARGV, '--cli-input-json', 'file://in.json'],
        command=sup.shell_command(DELETED_CWD),
        replies=sup.STS_REPLY,
    )
    sup.verdict(result, sup.expect_for('param'))


# -- stdio -------------------------------------------------------------------
def test_stdout_dev_full(adv_run, adv_signature):
    adv_signature('env/process/stdio/stdout-dev-full')
    result = adv_run(
        list(sup.STS_ARGV),
        command=sup.shell_command('exec "$@" >/dev/full'),
        replies=sup.STS_REPLY,
    )
    sup.verdict(result, sup.expect_for('hard', category='general'))


def test_stdout_closed(adv_run, adv_signature):
    adv_signature('env/process/stdio/stdout-closed')
    result = adv_run(
        list(sup.STS_ARGV),
        command=sup.shell_command('exec "$@" >&-'),
        replies=sup.STS_REPLY,
    )
    sup.verdict(result, sup.expect_for('hard', category='general'))


def test_stdout_closed_on_error(adv_run, adv_signature):
    adv_signature('env/process/stdio/stdout-closed-error')
    result = adv_run(
        [*sup.STS_ARGV, '--region', 'us east 1'],
        command=sup.shell_command('exec "$@" >&-'),
        replies=sup.STS_REPLY,
    )
    sup.verdict(result, sup.expect_for('hard', rc=255))


@pytest.mark.parametrize(
    'argv',
    [
        ('success', sup.STS_ARGV),
        ('region-error', (*sup.STS_ARGV, '--region', 'us east 1')),
        ('param-error', (*sup.STS_ARGV, '--no-such-option')),
        ('client-error', sup.STS_ARGV),
    ],
    ids=lambda a: a[0],
)
def test_stderr_closed_keeps_exit_status(argv, adv_run, adv_signature):
    """Closing stderr must not change the exit status (differential)."""
    name, args = argv
    adv_signature(f'env/process/stdio/stderr-closed/{name}')
    replies = sup.STS_REPLY
    if name == 'client-error':
        replies = Reply({'Error': {'Code': 'AccessDenied', 'Message': 'x'}})
    baseline = adv_run(list(args), replies=replies)
    result = adv_run(
        list(args),
        command=sup.shell_command('exec "$@" 2>&-'),
        replies=replies,
    )
    extra = []
    if result.rc != baseline.rc:
        extra.append(
            Finding(
                'contract',
                'E7',
                f'rc {result.rc} with stderr closed, {baseline.rc} with '
                'stderr open',
            )
        )
    sup.verdict(
        result, sup.expect_for('hard'), extra=extra, stderr_captured=False
    )


def test_stdin_closed(adv_run, adv_signature):
    adv_signature('env/process/stdio/stdin-closed')
    result = adv_run(
        list(sup.STS_ARGV),
        command=sup.shell_command('exec "$@" <&-'),
        replies=sup.STS_REPLY,
    )
    sup.verdict(result, sup.expect_for('ok'))


def test_stdin_closed_reading_stdin_param(adv_run, adv_signature):
    adv_signature('env/process/stdio/stdin-closed-param')
    result = adv_run(
        [*sup.STS_ARGV, '--cli-input-json', 'file:///dev/stdin'],
        command=sup.shell_command('exec "$@" <&-'),
        replies=sup.STS_REPLY,
    )
    sup.verdict(result, sup.expect_for('param'))


@pytest.mark.parametrize('fmt', ['json', 'text', 'table', 'yaml'])
def test_sigpipe_head(fmt, adv_run, adv_signature):
    """``aws ... | head -c 10``: the reader goes away mid-output."""
    adv_signature(f'env/process/stdio/sigpipe/{fmt}')
    result = adv_run(
        ['iam', 'list-users', '--output', fmt, '--no-paginate'],
        command=sup.shell_command(
            '"$@" | head -c 10 >/dev/null; exit "${PIPESTATUS[0]}"'
        ),
        replies=_users(4000),
        timeout=60,
    )
    sup.verdict(result, sup.expect_for('hard', rc={0, 255}))


# -- locale / encodings --------------------------------------------------
LOCALES = {
    'lang-c': {'LANG': 'C', 'LC_ALL': 'C'},
    'posix': {'LANG': 'POSIX', 'LC_ALL': 'POSIX'},
    'unset': {'LANG': None, 'LC_ALL': None},
    'bogus': {'LANG': 'xx_YY.BOGUS', 'LC_ALL': 'xx_YY.BOGUS'},
    'latin1': {'LANG': 'en_US.ISO-8859-1', 'LC_ALL': 'en_US.ISO-8859-1'},
    'pythonioencoding-ascii': {'PYTHONIOENCODING': 'ascii'},
    'pythonioencoding-bogus': {'PYTHONIOENCODING': 'adv-bogus'},
    'pythonutf8-off-c': {'PYTHONUTF8': '0', 'LANG': 'C', 'LC_ALL': 'C'},
    'output-encoding-ascii': {'AWS_CLI_OUTPUT_ENCODING': 'ascii'},
}


@pytest.mark.parametrize('name', sorted(LOCALES))
@pytest.mark.parametrize('fmt', ['json', 'text'])
def test_locale_unicode_output(name, fmt, adv_run, adv_signature):
    adv_signature(f'env/process/locale/{name}/{fmt}')
    result = adv_run(
        [*sup.STS_ARGV, '--output', fmt],
        env=LOCALES[name],
        replies=UNICODE_IDENTITY,
    )
    sup.verdict(result, sup.expect_for('hard'))


@pytest.mark.parametrize('name', ['lang-c', 'pythonioencoding-ascii'])
def test_locale_unicode_argv(name, adv_run, adv_signature):
    adv_signature(f'env/process/locale/{name}/argv')
    result = adv_run(
        [
            'sts',
            'assume-role',
            '--role-arn',
            f'arn:aws:iam::{sup.ACCOUNT}:role/adv',
            '--role-session-name',
            'ünïcödé',
        ],
        env=LOCALES[name],
        replies=AutoReply(),
    )
    sup.verdict(result, sup.expect_for('hard'))


NON_UTF8_ARGV = {
    'operation-param': (
        'sts',
        'assume-role',
        '--role-arn',
        f'arn:aws:iam::{sup.ACCOUNT}:role/adv',
        '--role-session-name',
        'adv\udcff\udcfe',
    ),
    'query': (*sup.STS_ARGV, '--query', 'Account\udcff'),
    'json-param': (
        'iam',
        'list-users',
        '--cli-input-json',
        '{"PathPrefix": "/\udcff/"}',
    ),
    'option-name': (*sup.STS_ARGV, '--\udcffoutput', 'json'),
    'command-name': ('st\udcffs', 'get-caller-identity'),
}


@pytest.mark.parametrize('name', sorted(NON_UTF8_ARGV))
def test_non_utf8_argv(name, adv_run, adv_signature):
    """Undecodable argv bytes are a parameter problem (252), rejected
    before anything is sent."""
    adv_signature(f'env/process/argv-bytes/{name}')
    result = adv_run(list(NON_UTF8_ARGV[name]), replies=AutoReply())
    sup.verdict(result, sup.expect_for('param'))


# -- pagers ------------------------------------------------------------------
@dataclass(frozen=True)
class PagerCase:
    id: str
    tag: str
    env: dict[str, str | None]
    argv: tuple[str, ...] = sup.STS_ARGV
    execs: frozenset[str] = field(default_factory=frozenset)
    #: rc 0 must mean the output reached the terminal (False when the
    #: pager itself legitimately shows nothing).
    output_expected: bool = True


PAGER_CASES = (
    PagerCase(
        'pager-missing',
        'config',
        {'AWS_PAGER': None, 'PAGER': '/nonexistent/adv-pager'},
        execs=frozenset({'adv-pager'}),
    ),
    PagerCase(
        'aws-pager-missing',
        'config',
        {'AWS_PAGER': '/nonexistent/adv-pager'},
        execs=frozenset({'adv-pager'}),
    ),
    PagerCase(
        'pager-unbalanced-quote',
        'config',
        {'AWS_PAGER': 'less "-R'},
    ),
    PagerCase(
        'pager-fails',
        'hard',
        {'AWS_PAGER': 'false'},
        execs=frozenset({'false'}),
        output_expected=False,
    ),
    PagerCase(
        'pager-exits-early',
        'hard',
        {'AWS_PAGER': 'head -c 1'},
        argv=('iam', 'list-users', '--no-paginate'),
        execs=frozenset({'head'}),
    ),
    PagerCase(
        'pager-is-directory',
        'config',
        {'AWS_PAGER': '/tmp'},
        execs=frozenset({'tmp'}),
    ),
    PagerCase('pager-empty-disables', 'ok', {'AWS_PAGER': ''}),
    PagerCase('pager-whitespace', 'ok-or-config', {'AWS_PAGER': '   '}),
)


@pytest.mark.parametrize('case', PAGER_CASES, ids=[c.id for c in PAGER_CASES])
def test_pager(case, adv_run, adv_signature):
    adv_signature(f'env/process/pager/{case.id}')
    replies = sup.STS_REPLY if case.argv == sup.STS_ARGV else _users(2000)
    result = adv_run(
        list(case.argv),
        env=case.env,
        replies=replies,
        timeout=60,
        **sup.pty_run_kwargs(),
    )
    extra = []
    if (
        result.rc == 0
        and case.output_expected
        and case.argv == sup.STS_ARGV
        and sup.ACCOUNT not in result.stdout
    ):
        extra.append(
            Finding(
                'hard',
                'E9',
                'rc 0 but the command output never reached the terminal',
            )
        )
    sup.verdict(
        result,
        sup.expect_for(
            case.tag,
            allow_execs=sup.PTY_EXECS | case.execs,
            json_stdout=False,
        ),
        extra=extra,
        stderr_captured=False,
    )


HELP_TOOLS = frozenset(
    {'groff', 'mandoc', 'nroff', 'less', 'more', 'adv-manpager', 'false'}
)


@pytest.mark.parametrize(
    'manpager',
    ['/nonexistent/adv-manpager', 'false'],
    ids=['missing', 'fails'],
)
def test_help_pager_broken(manpager, adv_run, adv_signature):
    adv_signature(f'env/process/help-pager/{os.path.basename(manpager)}')
    result = adv_run(
        ['sts', 'get-caller-identity', 'help'],
        env={'MANPAGER': manpager, 'PAGER': manpager},
        timeout=60,
        **sup.pty_run_kwargs(),
    )
    sup.verdict(
        result,
        sup.expect_for(
            'hard',
            allow_execs=sup.PTY_EXECS | HELP_TOOLS,
            json_stdout=False,
        ),
        stderr_captured=False,
    )


# -- signals -----------------------------------------------------------------
@dataclass(frozen=True)
class SignalCase:
    id: str
    argv: tuple[str, ...]
    reply: Any = sup.STS_REPLY
    files: dict[str, str] = field(default_factory=dict)


SIGNAL_CASES = (
    SignalCase('sts', sup.STS_ARGV),
    SignalCase(
        's3-download',
        ('s3', 'cp', 's3://adv-bucket/key.txt', 'out.txt'),
        AutoReply(),
    ),
    SignalCase(
        's3-upload',
        ('s3', 'cp', 'up.txt', 's3://adv-bucket/up.txt'),
        AutoReply(),
        files={'work/up.txt': 'payload' * 1000},
    ),
    SignalCase(
        'waiter',
        ('ec2', 'wait', 'instance-running', '--instance-ids', 'i-0adv'),
        AutoReply(),
    ),
    SignalCase(
        'paginated',
        ('iam', 'list-users'),
        AutoReply(pagination_token='adv-next'),
    ),
)


@pytest.mark.parametrize(
    'case', SIGNAL_CASES, ids=[c.id for c in SIGNAL_CASES]
)
def test_sigint_mid_request(case, adv_run, adv_sandbox, adv_signature):
    """Ctrl-C while a reply is pending: rc 130 (CONTRACT interrupt), no
    traceback, no hang (transfer threads included)."""
    adv_signature(f'env/process/signal/sigint/{case.id}')
    for rel, content in case.files.items():
        adv_sandbox.write(rel, content)
    responder = sup.interrupt_on_request(adv_sandbox, case.reply)
    result = adv_run(
        list(case.argv),
        replies=responder,
        fault=faults.delay(8),
        timeout=30,
    )
    extra = []
    if not responder.sent:
        extra.append(
            Finding('harness', 'X2', 'the CLI pid was not found to signal')
        )
    if result.elapsed > 7:
        extra.append(
            Finding(
                'hard',
                'E8',
                f'exit took {result.elapsed:.1f}s after SIGINT (waited for '
                'the pending reply instead of stopping)',
            )
        )
    sup.verdict(
        result,
        sup.expect_for('hard', category='interrupt'),
        extra=extra,
    )
