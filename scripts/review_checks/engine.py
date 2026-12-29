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

import importlib
import os
import pkgutil
import subprocess

from review_checks import suppressions
from review_checks.core import (
    FileContext,
    ParseFailure,
    Violation,
    registered_rules,
)

PARSE_ERROR = 'parse-error'
BAD_SUPPRESSION = 'bad-suppression'
BINARY_SNIFF_BYTES = 8192


class UsageError(Exception):
    pass


def load_rules():
    """Import every module of ``review_checks.rules``; return all rules."""
    import review_checks.rules as package

    for info in pkgutil.iter_modules(package.__path__):
        importlib.import_module(f'{package.__name__}.{info.name}')
    return registered_rules()


def select_rules(all_rules, rule_ids=()):
    """Instantiate the rules with ``rule_ids`` (all when none given)."""
    unknown = sorted(set(rule_ids) - set(all_rules))
    if unknown:
        raise UsageError(f'unknown rule id(s): {", ".join(unknown)}')
    return [all_rules[i]() for i in sorted(rule_ids or all_rules)]


def check_file(ctx, rules, known_ids):
    """Run ``rules`` on ``ctx`` and apply its suppressions."""
    found = []
    ran = set()
    out = []
    for rule in rules:
        if not rule.applies_to(ctx.path):
            continue
        ctx.rule = rule
        try:
            found.extend(list(rule.check(ctx)))
        except ParseFailure as e:
            error = Violation(
                ctx.path,
                e.line,
                e.col,
                PARSE_ERROR,
                f'cannot parse file: {e.message}',
            )
            if error not in out:
                out.append(error)
            continue
        except Exception as e:
            raise RuntimeError(f'{rule.id} crashed on {ctx.path}') from e
        ran.add(rule.id)

    sups, malformed = suppressions.parse(ctx)
    used = set()
    for v in found:
        hits = [(s.line, v.rule_id) for s in sups if s.matches(v)]
        used.update(hits)
        if not hits:
            out.append(v)
    for line in sorted(set(malformed)):
        out.append(
            Violation(
                ctx.path,
                line,
                1,
                BAD_SUPPRESSION,
                'expected "review-check: allow RULE-ID[, RULE-ID]"',
            )
        )
    for s in sups:
        for rule_id in s.rule_ids:
            if rule_id not in known_ids:
                message = f'unknown rule id {rule_id!r}'
            elif rule_id in ran and (s.line, rule_id) not in used:
                message = f'suppression of {rule_id} matched nothing'
            else:
                continue
            out.append(
                Violation(ctx.path, s.line, 1, BAD_SUPPRESSION, message)
            )
    return sorted(out)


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


def find_root(cwd):
    """The top of the git checkout containing ``cwd``."""
    out = _git(cwd, 'rev-parse', '--show-toplevel')
    if not out or not out.strip():
        raise UsageError(f'not a git checkout: {cwd}')
    return os.path.realpath(out.strip())


def discover(root):
    """Tracked and untracked (not ignored) files, repo-relative."""
    out = _git(
        root, 'ls-files', '-z', '--cached', '--others', '--exclude-standard'
    )
    if out is None:
        raise UsageError(f'git ls-files failed in {root}')
    return sorted(set(filter(None, out.split('\0'))))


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
    """The decoded contents, or None for a binary file."""
    with open(full_path, 'rb') as f:
        data = f.read()
    if b'\0' in data[:BINARY_SNIFF_BYTES]:
        return None
    return data.decode('utf-8', 'surrogateescape')


def run(root, rules, known_ids, paths=None):
    """Check every discovered file (under ``paths``, if given)."""
    violations = []
    for path in discover(root):
        if paths is not None and not _under(path, paths):
            continue
        full = os.path.join(root, path)
        if os.path.islink(full) or not os.path.isfile(full):
            continue
        text = read_text(full)
        if text is None:
            continue
        violations.extend(
            check_file(FileContext(path, text), rules, known_ids)
        )
    return sorted(violations)
