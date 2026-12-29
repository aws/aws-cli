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
"""The known-failure ledger: labels failures, never hides them.

``tests/adversarial/known-failures.txt`` has one entry per line::

    <stable-case-signature>  # <hard|contract|harness-gap|flaky>: <reason>

Blank lines and lines starting with ``#`` are comments.  A signature is
the case's *stable* identity (``adv_signature`` marker or fixture, see
the README), e.g. ``input/ec2/integer/body/integer.alpha``; tests without
one fall back to their pytest node id.  Signatures must not contain
whitespace or ``#``; duplicates are an error.

There is no xfail anywhere: a known failure is still a FAILED test.  The
terminal summary says ``known failing N, NEW failing K, stale ledger
entries S``; ``--adv-gate=new-only`` makes only K and S decide the session
exit status.  An entry is *stale* when every test carrying its signature
ran in this session and passed (``flaky`` entries are never stale).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

KINDS = ('hard', 'contract', 'harness-gap', 'flaky')
DEFAULT_LEDGER = Path(__file__).resolve().parents[1] / 'known-failures.txt'


class LedgerError(ValueError):
    pass


@dataclass(frozen=True)
class LedgerEntry:
    signature: str
    kind: str
    reason: str
    line: int


def parse_ledger(
    text: str, source: str = '<ledger>'
) -> dict[str, LedgerEntry]:
    entries: dict[str, LedgerEntry] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        signature, separator, annotation = stripped.partition('#')
        signature = signature.strip()
        if not separator or not signature:
            raise LedgerError(
                f'{source}:{number}: expected "<signature>  # <kind>: '
                '<reason>"'
            )
        if any(ch.isspace() for ch in signature):
            raise LedgerError(
                f'{source}:{number}: signature contains whitespace'
            )
        kind, colon, reason = annotation.partition(':')
        kind = kind.strip()
        if not colon or not reason.strip():
            raise LedgerError(
                f'{source}:{number}: expected "# <kind>: <reason>"'
            )
        if kind not in KINDS:
            raise LedgerError(
                f'{source}:{number}: unknown kind {kind!r}, '
                f'expected one of {KINDS}'
            )
        if signature in entries:
            raise LedgerError(
                f'{source}:{number}: duplicate signature {signature} '
                f'(first on line {entries[signature].line})'
            )
        entries[signature] = LedgerEntry(
            signature, kind, reason.strip(), number
        )
    return entries


def read_ledger(path: Path = DEFAULT_LEDGER) -> dict[str, LedgerEntry]:
    if not path.exists():
        return {}
    return parse_ledger(path.read_text('utf-8'), str(path))


def validate_signature(signature: str) -> str:
    if (
        not signature
        or any(ch.isspace() for ch in signature)
        or ('#' in signature)
    ):
        raise LedgerError(f'invalid case signature {signature!r}')
    return signature


@dataclass
class Summary:
    known: list[str] = field(default_factory=list)
    new: list[str] = field(default_factory=list)
    stale: list[str] = field(default_factory=list)
    passed: int = 0

    def line(self) -> str:
        return (
            f'known failing {len(self.known)}, NEW failing {len(self.new)}, '
            f'stale ledger entries {len(self.stale)}'
        )

    @property
    def gate_ok(self) -> bool:
        return not self.new and not self.stale


@dataclass
class Outcomes:
    """Per-signature outcomes collected from test reports."""

    failed: dict[str, list[str]] = field(default_factory=dict)
    passed: dict[str, list[str]] = field(default_factory=dict)

    def record(self, signature: str, nodeid: str, ok: bool) -> None:
        target = self.passed if ok else self.failed
        target.setdefault(signature, [])
        if nodeid not in target[signature]:
            target[signature].append(nodeid)

    def summarize(self, entries: Mapping[str, LedgerEntry]) -> Summary:
        summary = Summary()
        for signature in sorted(self.failed):
            if signature in entries:
                summary.known.append(signature)
            else:
                summary.new.append(signature)
        for signature in sorted(self.passed):
            if signature in self.failed:
                continue
            summary.passed += 1
            entry = entries.get(signature)
            if entry is not None and entry.kind != 'flaky':
                summary.stale.append(signature)
        return summary


def summary_lines(
    summary: Summary,
    entries: Mapping[str, LedgerEntry],
    outcomes: Outcomes,
    limit: int = 50,
) -> list[str]:
    lines = [summary.line()]
    if summary.new:
        lines.append('NEW failures (add a ledger entry or fix):')
        for signature in summary.new[:limit]:
            nodes = outcomes.failed.get(signature, [])
            lines.append(
                f'  {signature}  ({len(nodes)} test(s): '
                f'{nodes[0] if nodes else ""})'
            )
        if len(summary.new) > limit:
            lines.append(f'  ... {len(summary.new) - limit} more')
    if summary.stale:
        lines.append('stale ledger entries (now passing, remove them):')
        for signature in summary.stale[:limit]:
            entry = entries[signature]
            lines.append(
                f'  {signature}  (line {entry.line}: '
                f'{entry.kind}: {entry.reason})'
            )
    kinds: dict[str, int] = {}
    for signature in summary.known:
        kind = entries[signature].kind
        kinds[kind] = kinds.get(kind, 0) + 1
    if kinds:
        lines.append(
            'known failing by kind: '
            + ', '.join(f'{k} {v}' for k, v in sorted(kinds.items()))
        )
    return lines


def ledger_suggestions(signatures: Iterable[str], kind: str = 'hard') -> str:
    """Ledger lines to paste for new failures (reason to be filled in)."""
    return '\n'.join(f'{s}  # {kind}: TODO describe' for s in signatures)
