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
"""File discovery and running rules over files."""

import dataclasses
import importlib
import os
import pkgutil
import subprocess

from review_checks import suppressions
from review_checks.core import (
    FileContext,
    ParseFailure,
    Rule,
    Violation,
    match_any,
    register,
    registered_rules,
)

# Never checked: generated service models, vendored code, git internals.
GLOBAL_EXCLUDES = (
    'awscli/botocore/data/**',
    'awscli/botocore/vendored/**',
    '.git/**',
)
BINARY_SNIFF_BYTES = 8192


class UsageError(Exception):
    pass


class _MetaRule(Rule):
    """Reported by the engine itself; listed so ``--list`` shows them."""

    source = ('framework',)
    scope = ('**',)

    def check(self, ctx):
        return ()


@register
class BadSuppression(_MetaRule):
    id = 'bad-suppression'
    title = 'Suppressions are well formed, name known rules and give a reason'
    why = 'A suppression nobody can review, or that names no rule, hides bugs.'


@register
class UnusedSuppression(_MetaRule):
    id = 'unused-suppression'
    title = 'Suppressions suppress something'
    why = 'Stale suppressions hide future violations on the same lines.'


@register
class ParseError(_MetaRule):
    id = 'parse-error'
    title = 'Python files checked by AST rules parse on Python 3.9'
    why = 'Rules that read the syntax tree cannot check a file that fails.'


@register
class InternalError(_MetaRule):
    id = 'internal-error'
    title = 'A rule crashed on a file'
    why = 'Rule bugs are reported instead of silently skipping files.'


META_RULES = {
    cls.id: cls
    for cls in (BadSuppression, UnusedSuppression, ParseError, InternalError)
}


def load_rules():
    """Import every module of ``review_checks.rules``; return all rules."""
    import review_checks.rules as package

    for info in sorted(pkgutil.iter_modules(package.__path__)):
        importlib.import_module(f'{package.__name__}.{info.name}')
    return registered_rules()


def select_rules(all_rules, rule_ids=()):
    """Instantiate the selected non-meta rules (all when none given)."""
    unknown = [r for r in rule_ids if r not in all_rules]
    if unknown:
        raise UsageError(
            f'unknown rule id(s): {", ".join(unknown)} (see --list)'
        )
    ids = sorted(set(rule_ids) if rule_ids else all_rules)
    return [all_rules[i]() for i in ids if i not in META_RULES]


def check_file(ctx, rules, known_ids):
    """Run ``rules`` on ``ctx`` and apply suppressions.

    ``rules`` are the selected rule instances; the ones whose scope does
    not cover ``ctx.path`` are skipped.  ``known_ids`` are the rule ids a
    suppression may name.
    """
    found = []
    out = []
    not_run = set()
    parse_failed = False
    for rule in rules:
        if not rule.applies_to(ctx.path):
            continue
        if rule.python and not ctx.is_python:
            continue
        ctx.rule = rule
        try:
            if rule.python:
                ctx.tree  # parse first so a failure is a parse-error
            found.extend(list(rule.check(ctx) or ()))
        except ParseFailure as e:
            not_run.add(rule.id)
            if not parse_failed:
                parse_failed = True
                out.append(
                    Violation(
                        ctx.path,
                        e.line,
                        e.col,
                        ParseError.id,
                        f'cannot parse file: {e.message}',
                    )
                )
        except Exception as e:
            not_run.add(rule.id)
            out.append(
                Violation(
                    ctx.path,
                    1,
                    1,
                    InternalError.id,
                    f'rule {rule.id} crashed: {type(e).__name__}: {e}',
                )
            )
        finally:
            ctx.rule = None

    sups, problems = suppressions.parse(ctx, known_ids, META_RULES)
    used = set()
    for v in found:
        hits = [n for n, s in enumerate(sups) if s.matches(v)]
        used.update((n, v.rule_id) for n in hits)
        if not hits:
            out.append(v)
    for line, col, message in problems:
        out.append(Violation(ctx.path, line, col, BadSuppression.id, message))
    evaluated = {r.id for r in rules} - not_run
    for n, s in enumerate(sups):
        unused = sorted(
            i for i in s.rule_ids if i in evaluated and (n, i) not in used
        )
        if unused:
            out.append(
                Violation(
                    ctx.path,
                    s.line,
                    s.col,
                    UnusedSuppression.id,
                    f'suppression of {", ".join(unused)} matched nothing',
                )
            )
    return sorted(out, key=Violation.sort_key)


@dataclasses.dataclass
class Result:
    violations: list
    files_checked: int


def _git(root, *args):
    try:
        proc = subprocess.run(
            ['git', *args], cwd=root, capture_output=True, check=False
        )
    except OSError as e:
        raise UsageError(f'cannot run git: {e}')
    if proc.returncode != 0:
        return None
    return proc.stdout.decode('utf-8', 'surrogateescape')


def find_root(cwd, fallback):
    """The git checkout containing ``cwd``, else the one containing
    ``fallback``."""
    for start in (cwd, fallback):
        if start and os.path.isdir(start):
            out = _git(start, 'rev-parse', '--show-toplevel')
            if out and out.strip():
                return os.path.realpath(out.strip())
    raise UsageError(f'not a git checkout: {cwd}')


def discover(root):
    """Tracked and untracked (not ignored) files, repo-relative."""
    tracked = _git(root, 'ls-files', '-z')
    others = _git(root, 'ls-files', '-z', '--others', '--exclude-standard')
    if tracked is None or others is None:
        raise UsageError(f'git ls-files failed in {root}')
    return sorted(set(filter(None, (tracked + others).split('\0'))))


def to_repo_paths(root, cwd, paths):
    """Turn PATHS given on the command line into repo-relative prefixes."""
    result = []
    for p in paths:
        full = os.path.realpath(os.path.join(cwd, p))
        if not os.path.exists(full):
            raise UsageError(f'no such file or directory: {p}')
        try:
            rel = os.path.relpath(full, root)
        except ValueError:  # another drive on Windows
            rel = os.pardir
        if rel == os.pardir or rel.startswith(os.pardir + os.sep):
            raise UsageError(f'path is outside the repository: {p}')
        result.append('' if rel == os.curdir else rel.replace(os.sep, '/'))
    return result


def _under(path, prefixes):
    return any(
        not p or path == p or path.startswith(p + '/') for p in prefixes
    )


def read_text(full_path):
    """The decoded file contents, or None for binary files."""
    with open(full_path, 'rb') as f:
        data = f.read()
    if b'\0' in data[:BINARY_SNIFF_BYTES]:
        return None
    return data.decode('utf-8', 'surrogateescape')


def run(root, rules, known_ids, paths=None):
    """Check every discovered file (under ``paths``, if given)."""
    violations = []
    checked = 0
    for path in discover(root):
        if match_any(path, GLOBAL_EXCLUDES):
            continue
        if paths is not None and not _under(path, paths):
            continue
        full = os.path.join(root, path)
        if os.path.islink(full) or not os.path.isfile(full):
            continue
        text = read_text(full)
        if text is None:
            continue
        checked += 1
        violations.extend(
            check_file(FileContext(path, text), rules, known_ids)
        )
    return Result(sorted(violations, key=Violation.sort_key), checked)
