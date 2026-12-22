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
"""Shared helpers of the adversarial *input* suites (test_input_*.py).

Everything here sits on top of the core harness API:

* :func:`verdict` is the single per-case oracle call.  It runs
  ``oracles.check_invariants`` plus two input-suite checks the core does
  not make (research_input "Global invariants" I7 and the rc-0 fall-through
  note):

  * ``IN1`` (contract): a failing run prints ``aws: [ERROR]:`` with an
    empty message;
  * ``IN2`` (contract): rc 0 although stderr reports ``aws: [ERROR]:``.

* :func:`auto_reply` is the default responder.  It is ``AutoReply()``
  except for ec2/query operations without an output shape, for which the
  wire encoder emits an empty body the CLI cannot parse (a harness gap,
  see ``EMPTY_XML_OUTPUT_GAP``); those get a minimal ``<OpResponse/>``.
* :data:`STRICT_EXPECT` strengthens registry mutations whose expectation
  is ``either`` but whose input research oracle is explicit ("unparseable
  values must exit 252 ... and send zero requests").
* Golden-wire decoding helpers that do *not* use the botocore models
  (critique P0.3): form bodies via ``urllib.parse``, JSON via ``json``,
  CBOR via the generic codec.
"""

from __future__ import annotations

import json
import os
import struct
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from localstub import HTTPResponse

from tests.adversarial.harness import oracles
from tests.adversarial.harness.runner import (
    AutoReply,
    aws_command,
    default_protocol,
)

#: Recorded in the suite report: ec2/query operations without an output
#: shape get an empty 200 body from wire.serialize_parsed_response, which
#: the CLI rejects with "Unable to parse response ... invalid XML".
EMPTY_XML_OUTPUT_GAP = (
    'wire.serialize_parsed_response emits an empty body for ec2/query '
    'operations without an output shape'
)

#: Mutation id -> expectation for the input suites, where the registry
#: says 'either' but research_input.json gives an explicit oracle.
#: 'reject' = client-side rejection (rc 252, zero requests).
STRICT_EXPECT: dict[str, str] = {
    # "Unparseable values must exit 252 with 'Error parsing parameter'
    # naming the CLI flag, and send zero requests."
    **{
        f'{kind}.{suffix}': 'reject'
        for kind in ('integer', 'long')
        for suffix in (
            'alpha',
            'empty',
            'exponent',
            'fraction',
            'hex',
            'huge-digits',
        )
    },
    # " 5 ", "1_000" are accepted by int(); the request must carry the
    # canonical value (checked by the golden suite).
    'integer.padded': 'accept',
    'integer.underscore': 'accept',
    'long.padded': 'accept',
    'long.underscore': 'accept',
    'float.alpha': 'reject',
    'float.empty': 'reject',
    'double.alpha': 'reject',
    'double.empty': 'reject',
    'float.hexfloat': 'reject',
    'double.hexfloat': 'reject',
    # Timestamps: "Invalid inputs exit 252 ... No request on failure."
    'timestamp.alpha': 'reject',
    'timestamp.word': 'reject',
    'timestamp.feb-30': 'reject',
    'timestamp.empty': 'reject',
    'timestamp.bad-offset': 'reject',
    'timestamp.huge-epoch': 'reject',
    # Blobs: "Invalid base64 must exit 252."
    'blob.invalid-base64': 'reject',
    'blob.bad-padding': 'reject',
    'blob.fileb-missing': 'reject',
    # A boolean argument is a flag; a value after it is an unknown
    # positional (argparse -> 252).
    'boolean.word': 'reject',
    'boolean.one': 'reject',
    'boolean.upper': 'reject',
    # A 1 MiB string is valid input: it must reach the wire.
    'string.huge': 'accept',
    # research_input: "Either a parsed dict that round-trips into a
    # request matching the model, or exit 252" - '=v' parses as {'': 'v'}.
    'shorthand.empty-key': 'either',
}

#: Execs help rendering legitimately performs (groff + the pager).
HELP_EXECS = frozenset({'groff', 'cat', 'less', 'true', 'false', 'more'})


def expectation(mutation: Any) -> str:
    """'reject' | 'accept' | 'either' for a registry mutation."""
    return STRICT_EXPECT.get(mutation.id, mutation.expect)


def rejected_for(expect: str) -> bool | None:
    return {'reject': True, 'accept': False}.get(expect)


# -- the per-case verdict ------------------------------------------------
_ERROR_PREFIX = 'aws: [ERROR]:'


def suite_findings(result: Any) -> list[oracles.Finding]:
    findings = []
    stderr = result.stderr
    if result.timed_out:
        return findings
    for line in stderr.splitlines():
        if line.startswith(_ERROR_PREFIX):
            message = line[len(_ERROR_PREFIX) :].strip()
            if not message and result.rc != 0:
                findings.append(
                    oracles.Finding(
                        'contract',
                        'IN1',
                        f'rc {result.rc} with an empty error message '
                        f'({_ERROR_PREFIX!r} and nothing else)',
                    )
                )
                break
    if result.rc == 0 and _ERROR_PREFIX in stderr:
        findings.append(
            oracles.Finding(
                'contract',
                'IN2',
                f'rc 0 although stderr reports an error: '
                f'{stderr.strip()[:200]!r}',
            )
        )
    return findings


_JSON_DECODER_PHRASES = (
    'Expecting value: line',
    'Expecting property name enclosed in double quotes',
    'Extra data: line',
)


def _wrapped_json_error(finding: oracles.Finding, result: Any) -> bool:
    """H2 on the CLI's own ``Error parsing parameter ...: Invalid JSON:
    <decoder message>`` text (rc 252) is the intended message, not a
    leak: the decoder detail is quoted inside a proper ParamError."""
    if finding.code != 'H2' or result.rc != 252:
        return False
    stderr = result.stderr
    if 'Error parsing parameter' not in stderr:
        return False
    if 'Invalid JSON' not in stderr:
        return False
    leaked = [p for p in oracles.BUILTIN_LEAK_PATTERNS if p in stderr]
    return all(p in _JSON_DECODER_PHRASES for p in leaked)


def verdict(
    result: Any,
    expect: oracles.Expect | None = None,
    *,
    extra: list[oracles.Finding] | None = None,
    **kwargs: Any,
) -> None:
    """The single oracle call of an input case (raises on any finding).

    ``extra`` carries case-specific findings (golden wire mismatches) so
    that every problem of the run is reported together with its repro.
    """
    if expect is None:
        expect = oracles.Expect(**kwargs)
    elif kwargs:
        raise TypeError('pass either expect= or Expect keyword arguments')
    findings = [
        f
        for f in oracles.check_invariants(result, expect)
        if not _wrapped_json_error(f, result)
    ]
    findings += suite_findings(result)
    findings += list(extra or ())
    if findings:
        message = oracles.format_findings(result, findings)
        # Reports cross the xdist channel, which needs encodable text
        # (argv may carry surrogate-escaped bytes on purpose).
        message = message.encode('utf-8', 'backslashreplace').decode()
        raise oracles.InvariantViolation(message, findings)


def same(got: Any, want: Any) -> bool:
    """Equality modulo representation differences of the wire decoder
    (query/ec2 timestamps and uri integers stay strings, payload strings
    come back as bytes)."""
    if isinstance(want, float) and isinstance(got, str):
        try:
            parsed = datetime.fromisoformat(got.replace('Z', '+00:00'))
        except ValueError:
            parsed = None
        if parsed is not None:
            return same(normalize(parsed), want)
        try:
            return float(got) == want
        except ValueError:
            return False
    if isinstance(want, bool) or isinstance(got, bool):
        return got == want
    if isinstance(want, int) and isinstance(got, str):
        return got.strip() == str(want)
    if isinstance(want, str) and isinstance(got, bytes):
        return got == want.encode('utf-8')
    if isinstance(want, dict) and isinstance(got, dict):
        return set(want) == set(got) and all(
            same(got[k], want[k]) for k in want
        )
    if isinstance(want, list) and isinstance(got, list):
        return len(want) == len(got) and all(
            same(g, w) for g, w in zip(got, want)
        )
    if isinstance(want, float) and isinstance(got, int | float):
        return abs(got - want) < 1e-3
    return got == want


def mismatch(code: str, what: str, got: Any, want: Any) -> list:
    """A one-element finding list unless ``same(got, want)``."""
    if same(got, want):
        return []
    return [
        oracles.Finding(
            'contract', code, f'{what}: got {got!r}, expected {want!r}'
        )
    ]


# -- replies --------------------------------------------------------------
_XMLNS = {
    'ec2': 'http://ec2.amazonaws.com/doc/{version}/',
    'query': 'https://{prefix}.amazonaws.com/doc/{version}/',
}


def auto_reply(call: Any) -> Any:
    """Default responder: AutoReply, except the empty-XML harness gap."""
    if call.service is None or call.operation is None:
        return AutoReply()
    try:
        operation = default_protocol().operation_model(
            call.service, call.operation
        )
    except Exception:  # noqa: BLE001 - let the runner report it
        return AutoReply()
    model = operation.service_model
    protocol = model.resolved_protocol
    if operation.output_shape is None and protocol in _XMLNS:
        xmlns = _XMLNS[protocol].format(
            version=model.api_version, prefix=model.endpoint_prefix
        )
        body = (
            f'<{call.operation}Response xmlns="{xmlns}">'
            '<requestId>adv-request</requestId>'
            f'</{call.operation}Response>'
        ).encode()
        return HTTPResponse.raw(
            body, status=200, headers={'Content-Type': 'text/xml'}
        )
    return AutoReply()


def _tolerant_reply(call: Any) -> Any:
    if call.operation is None:
        return HTTPResponse.raw(
            b'{}', status=200, headers={'Content-Type': 'application/json'}
        )
    return auto_reply(call)


def run(adv_run: Any, argv: list[str], **kwargs: Any) -> Any:
    """``adv_run`` with :func:`auto_reply` as the default responder."""
    kwargs.setdefault('replies', auto_reply)
    return adv_run(argv, **kwargs)


# -- commands -------------------------------------------------------------
def aws_path() -> str:
    return aws_command()[0]


def completer_path() -> str | None:
    candidate = Path(aws_path()).with_name('aws_completer')
    return str(candidate) if candidate.exists() else None


def shell_wrapped(script: str, argv: list[str]) -> dict[str, Any]:
    """Run ``aws <argv>`` through ``/bin/sh -c script`` (for redirections
    such as ``>&-``); ``script`` refers to the CLI as ``"$0" "$@"``.

    Returns ``adv_run`` keyword arguments (``argv`` and ``command``).
    """
    return {
        'argv': ['-c', script, aws_path(), *argv],
        'command': ('/bin/sh',),
    }


# -- golden-wire decoding (model independent) ----------------------------
def split_target(call: Any) -> tuple[str, dict[str, list[str]]]:
    """(unquoted path, query dict) of the request target."""
    split = urlsplit(call.request.effective_path)
    return unquote(split.path), parse_qs(split.query, keep_blank_values=True)


def raw_path(call: Any) -> str:
    return urlsplit(call.request.effective_path).path


def form_body(call: Any) -> dict[str, str]:
    """An x-www-form-urlencoded body as a flat dict (keys must be unique)."""
    body = (call.request.body or b'').decode('utf-8')
    parsed = parse_qs(body, keep_blank_values=True)
    return {key: values[-1] for key, values in parsed.items()}


def json_body(call: Any) -> Any:
    return json.loads(call.request.body or b'{}')


class CborTag(tuple):
    """A decoded CBOR tag: ``CborTag((tag, value))``."""


def _cbor_item(data: bytes, offset: int) -> tuple[Any, int]:
    head = data[offset]
    major, info = head >> 5, head & 0x1F
    offset += 1
    if info < 24:
        argument = info
    elif info in (24, 25, 26, 27):
        size = 1 << (info - 24)
        argument = int.from_bytes(data[offset : offset + size], 'big')
        offset += size
    elif info == 31:
        argument = None  # indefinite length
    else:
        raise ValueError(f'reserved CBOR additional info {info}')
    if major == 0:
        return argument, offset
    if major == 1:
        return -1 - argument, offset
    if major in (2, 3):
        if argument is None:
            chunks = []
            while data[offset] != 0xFF:
                chunk, offset = _cbor_item(data, offset)
                chunks.append(chunk)
            joined = (b'' if major == 2 else '').join(chunks)
            return joined, offset + 1
        raw = data[offset : offset + argument]
        offset += argument
        return (bytes(raw) if major == 2 else raw.decode('utf-8')), offset
    if major in (4, 5):
        items: list[Any] = []
        count = argument
        while (count is None and data[offset] != 0xFF) or (
            count is not None and len(items) < count * (2 if major == 5 else 1)
        ):
            item, offset = _cbor_item(data, offset)
            items.append(item)
        if count is None:
            offset += 1
        if major == 4:
            return items, offset
        return dict(zip(items[::2], items[1::2])), offset
    if major == 6:
        value, offset = _cbor_item(data, offset)
        return CborTag((argument, value)), offset
    simple = {20: False, 21: True, 22: None}
    if info in simple:
        return simple[info], offset
    if info in (25, 26, 27):
        size = 1 << (info - 24)
        raw = argument.to_bytes(size, 'big')
        fmt = {2: '>e', 4: '>f', 8: '>d'}[size]
        return struct.unpack(fmt, raw)[0], offset
    raise ValueError(f'unsupported CBOR simple value {info}')


def cbor_body(call: Any) -> Any:
    """Decode a CBOR body with a minimal independent decoder (not
    botocore's parser), so the golden suite does not trust the SDK."""
    value, offset = _cbor_item(call.request.body or b'', 0)
    if offset != len(call.request.body or b''):
        raise ValueError('trailing bytes after the CBOR item')
    return value


def header(call: Any, name: str) -> str | None:
    return call.request.headers.get(name)


def signing_scope(call: Any) -> str | None:
    """``<region>/<service>`` from the SigV4 Authorization header."""
    auth = header(call, 'authorization') or ''
    marker = 'Credential='
    if marker not in auth:
        return None
    credential = auth.split(marker, 1)[1].split(',', 1)[0]
    parts = credential.split('/')
    if len(parts) < 5:
        return None
    return f'{parts[2]}/{parts[3]}'


def normalize(value: Any) -> Any:
    """Comparable form of decoded params (datetimes -> UTC epoch)."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return round(value.timestamp(), 3)
    if isinstance(value, Mapping):
        return {str(k): normalize(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [normalize(v) for v in value]
    if isinstance(value, bytearray | memoryview):
        return bytes(value)
    return value


# -- declarative cases -----------------------------------------------------
@dataclass(frozen=True)
class Case:
    """One hand-written input case.

    ``argv`` tokens may contain ``{fs}``, ``{home}``, ``{work}`` and
    ``{tmp}`` placeholders (sandbox paths).  ``files`` maps paths
    relative to ``fs/`` to contents written before the run (``bytes`` or
    ``str``); ``fifos`` lists FIFOs to create; ``config`` /
    ``credentials`` replace the sandbox files (``None`` keeps them).

    ``expect``:

    * ``reject``: rc 252 and no request (client-side rejection);
    * ``accept``: reaches the wire, rc 0;
    * ``sent``: reaches the wire, any rc;
    * ``local``: no request, rc in ``rc`` (default any) - e.g. config
      problems whose exit code CONTRACT leaves at 255;
    * ``either``: only the global invariants.

    ``want`` maps decoded param paths (``Filters.0.Name``) to the value
    the first request must carry.
    """

    sig: str
    argv: tuple[str, ...]
    expect: str = 'either'
    env: Mapping[str, str | None] = field(default_factory=dict)
    files: Mapping[str, Any] = field(default_factory=dict)
    fifos: tuple[str, ...] = ()
    config: str | None = None
    credentials: str | None = None
    stdin: bytes | None = None
    tty: bool = False
    timeout: float = 30.0
    rc: Any = None
    want: Mapping[str, Any] = field(default_factory=dict)
    allow_execs: frozenset[str] = frozenset()
    #: Text that must not appear in stderr (internal names, misleading
    #: flag references): reported as contract finding IN7.
    forbid_stderr: tuple[str, ...] = ()
    #: Expected Host header, raw request path and SigV4 scope
    #: (``region/service``) of the first request.
    host: str | None = None
    path: str | None = None
    scope: str | None = None
    #: Headers the first request must not carry.
    absent_headers: tuple[str, ...] = ()
    #: Extra leak sentinels (H5).
    secrets: tuple[str, ...] = ()
    #: Force/skip the H10 JSON-stdout check (default: oracles decide).
    json_stdout: bool | None = None
    #: Answer requests wire.py cannot decode (custom endpoint paths) with
    #: an empty 200 instead of reporting a harness gap; the case checks
    #: host/path itself.
    undecodable_ok: bool = False
    note: str = ''

    @property
    def id(self) -> str:
        return self.sig.split('/', 2)[-1]


def _fill(token: str, sandbox: Any) -> str:
    return (
        token.replace('{fs}', str(sandbox.fs))
        .replace('{home}', str(sandbox.home))
        .replace('{work}', str(sandbox.work))
        .replace('{tmp}', str(sandbox.tmp))
    )


def prepare_sandbox(case: Case, sandbox: Any) -> None:
    for rel, content in case.files.items():
        sandbox.write(_fill(rel, sandbox), content)
    for rel in case.fifos:
        path = sandbox.fs / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(path)
    if case.config is not None:
        sandbox.write_config(_fill(case.config, sandbox))
    if case.credentials is not None:
        sandbox.write_credentials(_fill(case.credentials, sandbox))


def lookup(params: Any, path: str) -> Any:
    value = params
    for part in path.split('.'):
        if isinstance(value, list):
            try:
                value = value[int(part)]
            except (ValueError, IndexError):
                return '<missing>'
        elif isinstance(value, Mapping):
            if part not in value:
                return '<missing>'
            value = value[part]
        else:
            return '<missing>'
    return value


def expect_for(case: Case) -> oracles.Expect:
    kwargs: dict[str, Any] = {
        'allow_execs': case.allow_execs,
        'rc': case.rc,
        'secrets': case.secrets,
        'json_stdout': case.json_stdout,
    }
    if case.expect == 'reject':
        kwargs['rejected_client_side'] = True
    elif case.expect == 'accept':
        kwargs['rejected_client_side'] = False
        kwargs['rc'] = 0 if case.rc is None else case.rc
    elif case.expect == 'sent':
        kwargs['rejected_client_side'] = False
    elif case.expect == 'local':
        kwargs['max_requests'] = 0
    return oracles.Expect(**kwargs)


def run_case(adv_run: Any, case: Case, **kwargs: Any) -> Any:
    """Run a :class:`Case` and give its single verdict."""
    sandbox = adv_run.sandbox
    prepare_sandbox(case, sandbox)
    argv = [_fill(token, sandbox) for token in case.argv]
    env = {
        k: (_fill(v, sandbox) if isinstance(v, str) else v)
        for k, v in case.env.items()
    }
    if case.undecodable_ok:
        kwargs.setdefault('replies', _tolerant_reply)
    result = run(
        adv_run,
        argv,
        env=env,
        stdin=case.stdin,
        tty=case.tty,
        timeout=case.timeout,
        **kwargs,
    )
    extra = []
    if case.want:
        params = result.requests[0].params if result.requests else None
        for path, value in case.want.items():
            got = lookup(params, path) if params is not None else '<none>'
            extra += mismatch('IN5', f'request param {path}', got, value)
    first = result.requests[0] if result.requests else None
    if first is not None:
        if case.host is not None:
            extra += mismatch('IN8', 'request host', first.host, case.host)
        if case.path is not None:
            extra += mismatch(
                'IN8', 'request path', raw_path(first), case.path
            )
        if case.scope is not None:
            extra += mismatch(
                'IN8', 'signing scope', signing_scope(first), case.scope
            )
        for name in case.absent_headers:
            extra += mismatch(
                'IN8', f'header {name}', header(first, name), None
            )
    for text in case.forbid_stderr:
        if text in result.stderr:
            extra.append(
                oracles.Finding(
                    'contract',
                    'IN7',
                    f'stderr mentions {text!r} (internal or not given by '
                    'the user)',
                )
            )
    verdict(result, expect_for(case), extra=extra)
    return result


def case_params(cases: list[Case]) -> list[Any]:
    """pytest params with the case signature as ledger key."""
    seen: set[str] = set()
    params = []
    for case in cases:
        if case.sig in seen:
            raise ValueError(f'duplicate case signature {case.sig}')
        seen.add(case.sig)
        params.append(
            pytest.param(
                case,
                id=case.id,
                marks=pytest.mark.adv_signature(case.sig),
            )
        )
    return params
