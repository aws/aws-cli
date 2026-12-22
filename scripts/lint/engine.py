# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Runs the selected rules over the repo (--all) or the change set
(--diff) and applies diff scoping and suppressions."""

import collections
import importlib
import os
import pkgutil
import traceback

from lint import diffscope, suppressions
from lint.core import (
    GLOBAL_EXCLUDES,
    FileContext,
    ParseFailure,
    Violation,
    match_any,
    registered_rules,
)

BAD_SUPPRESSION = 'bad-suppression'
UNUSED_SUPPRESSION = 'unused-suppression'
PARSE_ERROR = 'parse-error'
INTERNAL_ERROR = 'internal-error'
META_RULES = (BAD_SUPPRESSION, UNUSED_SUPPRESSION, PARSE_ERROR, INTERNAL_ERROR)
# Files larger than this are generated data (models, recorded fixtures)
# and are skipped rather than read.
MAX_FILE_BYTES = 4 * 1024 * 1024


class UsageError(Exception):
    pass


def load_rules():
    """Import every module in lint.rules so their @register runs."""
    import lint.rules as pkg

    for info in sorted(
        pkgutil.iter_modules(pkg.__path__), key=lambda i: i.name
    ):
        importlib.import_module(f'{pkg.__name__}.{info.name}')
    return registered_rules()


def select_rules(all_rules, rule_ids=None):
    if not rule_ids:
        return [all_rules[k]() for k in sorted(all_rules)]
    unknown = [r for r in rule_ids if r not in all_rules]
    if unknown:
        raise UsageError(
            f'unknown rule id(s): {", ".join(unknown)} '
            '(see --list for the available rules)'
        )
    selected = list(dict.fromkeys(rule_ids))
    # Meta rules (suppression bookkeeping, parse errors) always run.
    for meta in META_RULES:
        if meta in all_rules and meta not in selected:
            selected.append(meta)
    return [all_rules[k]() for k in selected]


def decode(data):
    """Return (text, is_binary)."""
    if b'\0' in data[:8192]:
        return '', True
    try:
        return data.decode('utf-8'), False
    except UnicodeDecodeError:
        return '', True


def _path_selected(path, filters):
    if not filters:
        return True
    for f in filters:
        f = f.rstrip('/')
        if path == f or path.startswith(f + '/') or match_any(path, [f]):
            return True
    return False


class LintResult:
    def __init__(self, mode, base, violations, files_checked, rules):
        self.mode = mode
        self.base = base
        self.violations = violations
        self.files_checked = files_checked
        self.rules = rules

    @property
    def errors(self):
        return [v for v in self.violations if v.severity == 'error']

    def summary(self):
        counts = collections.Counter(v.rule for v in self.violations)
        return dict(sorted(counts.items()))


class Engine:
    def __init__(
        self,
        root,
        rules,
        mode='diff',
        base_ref=diffscope.DEFAULT_BASE,
        include_untracked=True,
        paths=None,
    ):
        if mode not in ('all', 'diff'):
            raise UsageError(f'bad mode {mode!r}')
        self.root = os.path.abspath(root)
        self.rules = rules
        self.mode = mode
        self.base_ref = base_ref
        self.include_untracked = include_untracked
        self.paths = paths or []
        self.git = diffscope.Git(self.root)
        self.known_ids = set(registered_rules())

    def run(self):
        base = None
        changes = {}
        if self.mode == 'diff':
            base = diffscope.merge_base(self.git, self.base_ref)
            changes = diffscope.collect_changes(
                self.git, base, self.include_untracked
            )
            paths = sorted(p for p, c in changes.items() if c.status != 'D')
        else:
            paths = diffscope.tracked_and_untracked_files(
                self.git, self.include_untracked
            )
        violations = []
        checked = 0
        for path in paths:
            if match_any(path, GLOBAL_EXCLUDES):
                continue
            if not _path_selected(path, self.paths):
                continue
            rules = [
                r
                for r in self.rules
                if r.id not in META_RULES and r.applies_to(path)
            ]
            if not rules:
                continue
            rules += [r for r in self.rules if r.id in META_RULES]
            full = os.path.join(self.root, path)
            if not os.path.isfile(full) or os.path.islink(full):
                continue
            if os.path.getsize(full) > MAX_FILE_BYTES:
                continue  # generated data, not hand-written source
            with open(full, 'rb') as f:
                text, is_binary = decode(f.read())
            if is_binary:
                continue
            change = changes.get(path)
            ctx = FileContext(
                path,
                text,
                status=change.status if change else None,
                old_path=change.old_path if change else None,
                added_lines=change.added if change else None,
                removed_lines=change.removed if change else (),
                diff_mode=self.mode == 'diff',
                root=self.root,
            )
            checked += 1
            violations.extend(
                self.check_file(ctx, rules, base=base, change=change)
            )
        violations.sort(key=Violation.sort_key)
        return LintResult(
            self.mode,
            base,
            violations,
            checked,
            [r.id for r in self.rules],
        )

    def _base_context(self, ctx, base, change):
        if change is None or change.status not in ('M', 'R') or not base:
            return None
        data = self.git.show_file(base, change.old_path or change.path)
        if data is None:
            return None
        text, is_binary = decode(data)
        if is_binary:
            return None
        return FileContext(ctx.path, text, diff_mode=True, root=self.root)

    def check_file(self, ctx, rules, base=None, change=None):
        return check_file(
            ctx,
            rules,
            self.known_ids,
            base_ctx_factory=lambda: self._base_context(ctx, base, change),
        )


def _internal_error(rule, path, line):
    tb = traceback.format_exc().strip().splitlines()
    return Violation(
        INTERNAL_ERROR,
        path,
        line,
        1,
        f'rule {rule.id} crashed: {tb[-1] if tb else "unknown error"}',
        fix='this is a linter bug; report it with the file attached',
    )


def _run_rule(rule, ctx):
    ctx._rule = rule
    try:
        return list(rule.check(ctx)), None
    except ParseFailure as e:
        return [], e
    finally:
        ctx._rule = None


def _keyed_new(violations, base_violations):
    remaining = collections.Counter(v.key for v in base_violations)
    out = []
    for v in violations:
        if remaining[v.key] > 0:
            remaining[v.key] -= 1
        else:
            out.append(v)
    return out


def check_file(ctx, rules, known_ids, base_ctx_factory=None):
    """Run ``rules`` on one FileContext; returns kept violations.

    This is the single place where diff scoping and suppressions are
    applied, so tests (see lint.testing) exercise the same code path as
    the CLI.
    """
    found = []
    crashed = []
    ran = set()
    parse_error = None
    base_ctx = None
    base_loaded = False
    for rule in rules:
        if rule.id in META_RULES:
            ran.add(rule.id)
            continue
        try:
            vs, perr = _run_rule(rule, ctx)
        except Exception:
            crashed.append(_internal_error(rule, ctx.path, 1))
            continue
        ran.add(rule.id)
        if perr is not None:
            parse_error = perr
            continue
        if (
            ctx.diff_mode
            and rule.diff_only
            and rule.diff_scope == 'new-vs-base'
            and base_ctx_factory is not None
        ):
            if not base_loaded:
                base_ctx = base_ctx_factory()
                base_loaded = True
            if base_ctx is not None:
                try:
                    base_vs, _ = _run_rule(rule, base_ctx)
                except Exception:
                    base_vs = []
                new = {id(v) for v in _keyed_new(vs, base_vs)}
                found.extend((rule, v, id(v) in new) for v in vs)
                continue
        found.extend((rule, v, True) for v in vs)

    out = list(crashed)
    if parse_error is not None:
        out.append(
            Violation(
                PARSE_ERROR,
                ctx.path,
                parse_error.line,
                parse_error.col,
                f'cannot parse file: {parse_error.message}',
                fix='fix the syntax error so the AST rules can run',
            )
        )

    text = ctx.text
    if 'lint:' in text or 'noqa' in text.lower():
        sup = suppressions.parse(ctx, known_ids)
    else:
        sup = suppressions.FileSuppressions([], [], {})

    for rule, v, is_new in found:
        if sup.is_suppressed(v, rule.noqa_codes) or not is_new:
            continue
        if (
            ctx.diff_mode
            and rule.diff_only
            and rule.diff_scope == 'lines'
            and not ctx.is_added(v.line)
        ):
            continue
        out.append(v)

    meta = []
    if BAD_SUPPRESSION in ran:
        for line, col, message in sup.problems:
            meta.append(
                Violation(
                    BAD_SUPPRESSION,
                    ctx.path,
                    line,
                    col,
                    message,
                    fix='use "# lint: allow RULE-ID -- reason"',
                )
            )
    if UNUSED_SUPPRESSION in ran:
        for s in sup.suppressions:
            unused = sorted(
                i for i in s.rule_ids if i in ran and i not in s.used
            )
            if unused:
                meta.append(
                    Violation(
                        UNUSED_SUPPRESSION,
                        ctx.path,
                        s.line,
                        s.col,
                        f'suppression of {", ".join(unused)} matched '
                        'nothing',
                        fix='remove the stale suppression',
                    )
                )
    for v in meta:
        if ctx.diff_mode and not ctx.is_added(v.line):
            continue
        out.append(v)
    out.sort(key=Violation.sort_key)
    return out
