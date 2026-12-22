# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Helpers for unit-testing rules without git or files on disk.

``check_snippet`` runs rules through the same ``engine.check_file`` code
path the CLI uses (diff scoping, suppressions, unused-suppression
reporting), on an in-memory file.
"""

import textwrap

from lint.core import FileContext
from lint.engine import META_RULES, check_file, load_rules


def check_snippet(
    rule_id,
    path,
    source,
    *,
    mode='all',
    status='A',
    added_lines=None,
    removed_lines=(),
    base_source=None,
    dedent=True,
    with_meta=True,
):
    """Return the violations ``rule_id`` reports for ``source``.

    mode='all' treats the file as fully in scope.  mode='diff' simulates
    a change: ``status`` is 'A', 'M' or 'R'; ``added_lines`` is the set
    of added line numbers (default: every line when status is 'A',
    none otherwise); ``base_source`` is the merge-base content used by
    diff_scope='new-vs-base' rules.

    Raises AssertionError if the rule's scope does not cover ``path``,
    so a test cannot silently check nothing.
    """
    rules = load_rules()
    rule = rules[rule_id]()
    assert rule.applies_to(path), f'{rule_id} does not apply to {path}'
    if dedent:
        source = textwrap.dedent(source)
        if base_source is not None:
            base_source = textwrap.dedent(base_source)
    diff = mode == 'diff'
    if diff and added_lines is None:
        if status == 'A':
            added_lines = set(range(1, source.count('\n') + 2))
        else:
            added_lines = set()
    ctx = FileContext(
        path,
        source,
        status=status if diff else None,
        added_lines=set(added_lines) if diff else None,
        removed_lines=removed_lines if diff else (),
        diff_mode=diff,
    )
    selected = [rule]
    if with_meta:
        selected += [rules[m]() for m in META_RULES]

    def base_factory():
        if base_source is None:
            return None
        return FileContext(path, base_source, diff_mode=True)

    return check_file(ctx, selected, set(rules), base_ctx_factory=base_factory)


def rule_hits(violations, rule_id):
    return [v for v in violations if v.rule == rule_id]


def lines_of(violations, rule_id=None):
    return sorted(
        v.line for v in violations if rule_id is None or v.rule == rule_id
    )
