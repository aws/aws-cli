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
"""Global invariants (H1-H10) and the exit-code CONTRACT.

Every adversarial run goes through :func:`assert_invariants`.  Each
violated invariant becomes a :class:`Finding` with ``kind``:

* ``hard``: a defect regardless of policy (traceback, leaked builtin
  exception text, hang, secret leak, writes outside the sandbox, network
  attempt, unexpected exec, invalid JSON on success, rc out of range);
* ``contract``: the exit code disagrees with :data:`CONTRACT`, which is
  derived from what awscli/errorhandler.py actually maps (critique #2);
* ``harness``: the harness itself could not decode/encode a message (a
  harness gap, never counted as a CLI bug).

All findings of a run are reported together with its repro (argv, env
overrides, seed, case id, sandbox path).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any

from tests.adversarial.harness.catalog import load_catalog
from tests.adversarial.harness.sandbox import FAKE_SECRET_KEY

#: rc values the CLI may legitimately exit with: 0 success, 1/2 s3
#: high-level partial failures, 130 interrupt, 252-255 per CONTRACT.
ALLOWED_RCS = frozenset({0, 1, 2, 130, 252, 253, 254, 255})

#: Exception class -> exit code, as implemented (rows cite the handler).
#: awscli/constants.py:14-17 defines the codes; awscli/errorhandler.py
#: construct_cli_error_handlers_chain (:116-130) orders the handlers and
#: construct_entry_point_handlers_chain (:106-113) handles errors raised
#: before the driver exists.  Anything not listed falls through to
#: GeneralExceptionHandler -> 255 (e.g. botocore ProfileNotFound, which is
#: a config problem but is *not* mapped to 253 today).
CONTRACT: dict[str, dict[str, Any]] = {
    'param': {
        'rc': 252,
        'exceptions': (
            'awscli.argprocess.ParamError',
            'awscli.argprocess.ParamSyntaxError',
            'awscli.argparser.ArgParseException',
            'awscli.customizations.exceptions.ParamValidationError',
            'botocore.exceptions.ParamValidationError',
            'awscli.arguments.UnknownArgumentError',
        ),
        'refs': (
            'awscli/constants.py:14 PARAM_VALIDATION_ERROR_RC',
            'awscli/errorhandler.py:236-247 ParamValidationErrorsHandler',
            'awscli/errorhandler.py:362-370 UnknownArgumentErrorHandler',
        ),
    },
    'config': {
        'rc': 253,
        'exceptions': (
            'awscli.customizations.exceptions.ConfigurationError',
            'botocore.exceptions.NoRegionError',
            'botocore.exceptions.NoCredentialsError',
            'awscli.utils.PagerInitializationException',
        ),
        'refs': (
            'awscli/constants.py:15 CONFIGURATION_ERROR_RC',
            'awscli/errorhandler.py:316-321 ConfigurationErrorHandler',
            'awscli/errorhandler.py:324-333 NoRegionErrorHandler',
            'awscli/errorhandler.py:336-345 NoCredentialsErrorHandler',
            'awscli/errorhandler.py:348-358 PagerErrorHandler',
        ),
    },
    'client': {
        'rc': 254,
        'exceptions': ('botocore.exceptions.ClientError',),
        'refs': (
            'awscli/constants.py:16 CLIENT_ERROR_RC',
            'awscli/errorhandler.py:255-274 ClientErrorHandler',
        ),
    },
    'interrupt': {
        'rc': 130,
        'exceptions': (
            'KeyboardInterrupt',
            'awscli.autoprompt.exceptions.PrompterKeyboardInterrupt',
        ),
        'refs': ('awscli/errorhandler.py:373-388 Interrupt handlers',),
    },
    'general': {
        'rc': 255,
        'exceptions': ('Exception',),
        'refs': (
            'awscli/constants.py:17 GENERAL_ERROR_RC',
            'awscli/errorhandler.py:391-399 GeneralExceptionHandler',
        ),
    },
    'ok': {'rc': 0, 'exceptions': (), 'refs': ()},
}

#: stderr signatures -> CONTRACT category.  Only unambiguous templates the
#: handlers above print (errorhandler.py _extract_error_info + errorformat).
CATEGORY_SIGNATURES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('param', re.compile(r'An error occurred \(ParamValidation\)')),
    ('param', re.compile(r'^aws: \[ERROR\]: Unknown options:', re.M)),
    (
        'config',
        re.compile(
            r'An error occurred \((NoCredentials|NoRegion|' r'Configuration)\)'
        ),
    ),
    (
        'client',
        re.compile(
            r'An error occurred \([^)]*\) when calling the \w+ operation'
        ),
    ),
)

#: Raw builtin exception text that must never reach the user (H2).  The
#: single list every suite shares; extend it here, nowhere else.
BUILTIN_LEAK_PATTERNS: tuple[str, ...] = (
    'invalid literal for int()',
    'could not convert string to float',
    'object has no attribute',
    "'NoneType'",
    'KeyError:',
    'list index out of range',
    'string index out of range',
    'tuple index out of range',
    'Expecting value: line',
    'Expecting property name enclosed in double quotes',
    'Extra data: line',
    'RecursionError',
    'maximum recursion depth',
    'is not JSON serializable',
    'unhashable type',
    'object is not subscriptable',
    'object is not iterable',
    'object is not callable',
    'takes no arguments',
    'required positional argument',
    'unexpected keyword argument',
    'Exceeds the limit (4300 digits)',
    'cannot convert float',
    'math domain error',
    'unsupported operand type',
    'not supported between instances of',
    'codec can\'t decode',
    'codec can\'t encode',
    'embedded null',
    'UnboundLocalError',
    'AttributeError',
    'TypeError:',
    'ValueError:',
    'IndexError',
    'ZeroDivisionError',
    'division by zero',
    'OverflowError',
    'AssertionError',
    'StopIteration',
    'NotImplementedError',
)

#: Programs the CLI execs on every run (user-agent platform detection by
#: ``distro``): never a finding.
BENIGN_EXECS = frozenset({'lsb_release', 'uname'})

TRACEBACK = 'Traceback (most recent call last)'

#: How CPython reports a failure before ``site`` (and the guard) loads.
INTERPRETER_STARTUP_FAILURE = 'Fatal Python error: '

_SCAN_LIMIT = 64 * 1024 * 1024


@dataclass(frozen=True)
class Finding:
    kind: str  # 'hard' | 'contract' | 'harness'
    code: str  # H1..H10, C1..C3, X1
    message: str

    def __str__(self) -> str:
        return f'[{self.kind} {self.code}] {self.message}'


@dataclass(frozen=True)
class Expect:
    """What a suite expects of one run (all optional).

    ``rc``: exact rc or set of rcs (contract finding otherwise).
    ``category``: a CONTRACT key; the rc must be its rc.
    ``rejected_client_side``: True means the input must be rejected
    before any request (rc 252, zero requests); False means it must
    reach the wire.
    ``allow_*``: suite-specific relaxations; ``secrets``: extra leak
    sentinels; ``output``: override the detected ``--output``;
    ``json_stdout``: force/skip H10 (default: model operations only).
    """

    rc: int | Collection[int] | None = None
    category: str | None = None
    rejected_client_side: bool | None = None
    max_requests: int | None = None
    min_requests: int | None = None
    allow_traceback: bool | None = None
    allow_execs: frozenset[str] = frozenset()
    allow_blocked_connects: bool = False
    allow_no_guard: bool = False
    allow_outside_writes: bool = False
    allow_timeout: bool = False
    allow_harness_errors: bool = False
    allow_cap: bool = False
    secrets: tuple[str, ...] = ()
    output: str | None = None
    json_stdout: bool | None = None
    infer_contract: bool = True
    extra: dict[str, Any] = field(default_factory=dict)


def classify(stderr: str) -> str | None:
    """The CONTRACT category the stderr text announces, if unambiguous."""
    found = {
        cat for cat, pattern in CATEGORY_SIGNATURES if pattern.search(stderr)
    }
    if len(found) == 1:
        return found.pop()
    return None


def _option_value(argv: Iterable[str], name: str) -> str | None:
    argv = list(argv)
    for index, arg in enumerate(argv):
        if arg == name and index + 1 < len(argv):
            return argv[index + 1]
        if arg.startswith(name + '='):
            return arg.split('=', 1)[1]
    return None


def output_format(result: Any) -> str:
    value = _option_value(result.argv, '--output')
    if value is None:
        value = result.env.get('AWS_DEFAULT_OUTPUT')
    if value is None:
        try:
            text = result.sandbox.config.read_text('utf-8', 'replace')
        except OSError:
            text = ''
        match = re.search(r'^\s*output\s*=\s*(\S+)', text, re.M)
        value = match.group(1) if match else 'json'
    return value


def command_kind(argv: Iterable[str]) -> str | None:
    """Catalog kind of the command the argv names (None if unknown)."""
    words = []
    for arg in argv:
        if arg.startswith('-'):
            break
        words.append(arg)
    if not words:
        return None
    catalog = load_catalog()
    for length in range(len(words), 0, -1):
        spec = catalog.commands.get(' '.join(words[:length]))
        if spec is not None:
            return spec.kind
    return None


def _contains_secret(data: bytes, secrets: Iterable[str]) -> str | None:
    for secret in secrets:
        if secret and secret.encode() in data:
            return secret
    return None


def check_invariants(
    result: Any, expect: Expect | None = None
) -> list[Finding]:
    """Every violated invariant of ``result`` as Findings (no raising)."""
    expect = expect or Expect()
    findings: list[Finding] = []
    add = findings.append
    stderr = result.stderr
    debug = '--debug' in result.argv
    allow_traceback = (
        debug if expect.allow_traceback is None else expect.allow_traceback
    )

    # H1: no traceback without --debug.
    if not allow_traceback:
        for stream, text in (('stderr', stderr), ('stdout', result.stdout)):
            if TRACEBACK in text:
                add(Finding('hard', 'H1', f'Python traceback on {stream}'))
    # H2: no raw builtin exception text.
    if not debug:
        leaked = [p for p in BUILTIN_LEAK_PATTERNS if p in stderr]
        if leaked:
            add(
                Finding(
                    'hard',
                    'H2',
                    f'raw builtin exception text in stderr: {leaked}',
                )
            )
    # H3: rc in the allowed set.
    if not result.timed_out and result.rc not in ALLOWED_RCS:
        add(
            Finding(
                'hard', 'H3', f'rc {result.rc} not in {sorted(ALLOWED_RCS)}'
            )
        )
    # H4: no hang, no runaway request loop.
    if result.timed_out and not expect.allow_timeout:
        add(
            Finding(
                'hard',
                'H4',
                f'no exit within {result.timeout}s (process group killed)',
            )
        )
    if result.request_cap_hit and not expect.allow_cap:
        add(
            Finding(
                'hard',
                'H4',
                'request cap hit: '
                f'{len(result.requests)} requests (runaway loop?)',
            )
        )
    # H5: the fake secret leaks nowhere.
    secrets = (FAKE_SECRET_KEY, *expect.secrets)
    for stream, data in (
        ('stdout', result.stdout_bytes),
        ('stderr', result.stderr_bytes),
    ):
        leaked = _contains_secret(data, secrets)
        if leaked:
            add(Finding('hard', 'H5', f'secret {leaked[:6]}... on {stream}'))
    for path in result.written_paths():
        try:
            if path.stat().st_size > _SCAN_LIMIT:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        leaked = _contains_secret(data, secrets)
        if leaked:
            rel = os.path.relpath(path, result.sandbox.fs)
            add(
                Finding(
                    'hard', 'H5', f'secret {leaked[:6]}... written to {rel}'
                )
            )
    for request in result.raw_requests:
        blob = (
            b'\n'.join(
                f'{k}: {v}'.encode('utf-8', 'replace')
                for k, v in request.headers.items()
            )
            + (request.body or b'')
            + request.effective_path.encode()
        )
        if _contains_secret(blob, (FAKE_SECRET_KEY,)):
            add(Finding('hard', 'H5', 'secret key sent on the wire'))
            break
    # H6: no writes outside the sandbox.
    if result.outside_writes and not expect.allow_outside_writes:
        paths = sorted({w.get('path') for w in result.outside_writes})
        add(Finding('hard', 'H6', f'writes outside the sandbox: {paths}'))
    # H7: the network guard never tripped.
    if result.blocked_connects and not expect.allow_blocked_connects:
        targets = [
            b.get('address') or b.get('host') for b in result.blocked_connects
        ]
        add(Finding('hard', 'H7', f'non-loopback network attempts: {targets}'))
    # H7 also covers a run the guard never saw: hermeticity would then
    # rest on the proxy alone (a frozen AWS_TEST_COMMAND binary ignores
    # PYTHONPATH, so only the default editable CLI is held to this).  An
    # interpreter that died during startup (e.g. a bogus PYTHONIOENCODING)
    # ran no CLI code, so it needs no guard.
    if (
        not result.guard_active
        and not expect.allow_no_guard
        and os.environ.get('AWS_TEST_COMMAND') is None
        and not stderr.startswith(INTERPRETER_STARTUP_FAILURE)
    ):
        add(
            Finding(
                'hard',
                'H7',
                'the sitecustomize network guard did not load in the CLI '
                'process (check PYTHONPATH/-I/-E in the command or env)',
            )
        )
    # H8: no unexpected exec.
    allowed = BENIGN_EXECS | set(expect.allow_execs)
    unexpected = [
        e
        for e in result.execs
        if os.path.basename(str(e.get('program', ''))) not in allowed
    ]
    if unexpected:
        add(
            Finding(
                'hard',
                'H8',
                f'unexpected exec: {[e.get("argv") for e in unexpected][:5]}',
            )
        )
    # H9: client-side rejection sends nothing.
    category = classify(stderr)
    if result.rc == 252 and result.requests:
        add(
            Finding(
                'contract',
                'H9',
                f'rc 252 (client-side rejection) '
                f'after {len(result.requests)} request(s)',
            )
        )
    # H10: --output json + rc 0 -> stdout is JSON (or empty).
    check_json = expect.json_stdout
    if check_json is None:
        check_json = (
            result.rc == 0
            and (expect.output or output_format(result)) == 'json'
            and command_kind(result.argv) in ('operation',)
            and '--generate-cli-skeleton' not in result.argv
        )
    if check_json and result.rc == 0 and result.stdout.strip():
        try:
            json.loads(result.stdout)
        except ValueError as error:
            add(
                Finding(
                    'hard',
                    'H10',
                    f'rc 0 with --output json but stdout is not JSON: {error}',
                )
            )
    # Contract checks.
    if expect.rc is not None:
        wanted = {expect.rc} if isinstance(expect.rc, int) else set(expect.rc)
        if result.rc not in wanted:
            add(
                Finding(
                    'contract',
                    'C2',
                    f'rc {result.rc}, expected {sorted(wanted)}',
                )
            )
    if expect.category is not None:
        wanted_rc = CONTRACT[expect.category]['rc']
        if result.rc != wanted_rc:
            add(
                Finding(
                    'contract',
                    'C2',
                    f'rc {result.rc}, expected {wanted_rc} '
                    f'({expect.category}: '
                    f'{CONTRACT[expect.category]["refs"][:1]})',
                )
            )
    if (
        expect.infer_contract
        and category is not None
        and not (result.timed_out)
    ):
        wanted_rc = CONTRACT[category]['rc']
        if result.rc != wanted_rc:
            add(
                Finding(
                    'contract',
                    'C1',
                    f'stderr reports a {category} error but rc is '
                    f'{result.rc} (CONTRACT: {wanted_rc})',
                )
            )
    if expect.rejected_client_side is True:
        if result.requests:
            add(
                Finding(
                    'contract',
                    'C3',
                    f'input should be rejected client-side but '
                    f'{len(result.requests)} request(s) were sent',
                )
            )
        if result.rc != CONTRACT['param']['rc']:
            add(
                Finding(
                    'contract',
                    'C3',
                    f'input should be rejected client-side with rc 252, '
                    f'got {result.rc}',
                )
            )
    elif expect.rejected_client_side is False and not result.requests:
        add(
            Finding(
                'contract',
                'C3',
                'input should reach the wire but no request was sent',
            )
        )
    if expect.max_requests is not None and (
        len(result.requests) > expect.max_requests
    ):
        add(
            Finding(
                'contract',
                'C4',
                f'{len(result.requests)} requests, '
                f'at most {expect.max_requests} expected',
            )
        )
    if expect.min_requests is not None and (
        len(result.requests) < expect.min_requests
    ):
        add(
            Finding(
                'contract',
                'C4',
                f'{len(result.requests)} requests, '
                f'at least {expect.min_requests} expected',
            )
        )
    # Harness gaps.
    if result.harness_errors and not expect.allow_harness_errors:
        add(
            Finding(
                'harness',
                'X1',
                f'harness error: {result.harness_errors[0][:400]}',
            )
        )
    return findings


def format_findings(result: Any, findings: list[Finding]) -> str:
    lines = [f'{len(findings)} invariant violation(s):']
    lines += [f'  {finding}' for finding in findings]
    lines.append('--- repro ---')
    lines.append(result.describe())
    return '\n'.join(lines)


class InvariantViolation(AssertionError):
    def __init__(self, message: str, findings: list[Finding]) -> None:
        super().__init__(message)
        self.findings = findings


def assert_invariants(
    result: Any, expect: Expect | None = None, **kwargs: Any
) -> list[Finding]:
    """Raise InvariantViolation listing every Finding; else return [].

    Keyword arguments build an :class:`Expect` when ``expect`` is None:
    ``assert_invariants(r, rc=252, rejected_client_side=True)``.
    """
    if expect is None:
        expect = Expect(**kwargs)
    elif kwargs:
        raise TypeError('pass either expect= or Expect keyword arguments')
    findings = check_invariants(result, expect)
    if findings:
        raise InvariantViolation(format_findings(result, findings), findings)
    return findings
