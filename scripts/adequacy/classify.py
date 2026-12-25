# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Classify each selected test from its base and head outcomes, and decide
the verdict."""

import os
import re
from dataclasses import dataclass

FAIL_TO_PASS = 'fail-to-pass'
PASS_TO_PASS = 'pass-to-pass'
NOT_RUNNABLE = 'not-runnable'
BROKEN = 'broken-on-head'
SKIPPED = 'skipped'
HEAD_ONLY = 'passes-on-head'
NOT_COLLECTED = 'not-collected'

ORDER = (
    BROKEN,
    FAIL_TO_PASS,
    PASS_TO_PASS,
    NOT_RUNNABLE,
    HEAD_ONLY,
    SKIPPED,
    NOT_COLLECTED,
)

_FAILED = ('failed', 'error')
_NO_MODULE = re.compile(r"No module named '([\w.]+)'")
_NO_FIXTURE = re.compile(r"fixture '(\w+)' not found")
# A module-level name the test imports, patches or reads is missing.
_MODULE_ATTR = (
    re.compile(r"module '([\w.]+)' has no attribute '(\w+)'"),
    re.compile(r"<module '([\w.]+)'.*does not have the attribute '(\w+)'"),
)
_ANY_ATTR = re.compile(r"has no attribute '(\w+)'")
_NEW_KWARG = re.compile(r"unexpected keyword argument '(\w+)'")
_IDENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
SOURCE_PACKAGE = 'awscli'


@dataclass
class ResultRow:
    nodeid: str
    path: str
    qualname: str
    reason: str
    classification: str
    base_status: str = ''
    head_status: str = ''
    detail: str = ''


class SourceIndex:
    """Identifiers that appear anywhere in a tree's ``awscli/`` Python
    source, built lazily on first use."""

    def __init__(self, tree):
        self.tree = tree
        self._names = None

    def has(self, name):
        if self._names is None:
            self._names = set()
            root = os.path.join(self.tree, SOURCE_PACKAGE)
            for dirpath, _, files in os.walk(root):
                for fname in files:
                    if fname.endswith('.py'):
                        path = os.path.join(dirpath, fname)
                        with open(
                            path, encoding='utf-8', errors='replace'
                        ) as f:
                            self._names.update(_IDENT.findall(f.read()))
        return name in self._names

    def has_module(self, dotted):
        base = os.path.join(self.tree, *dotted.split('.'))
        return os.path.isfile(base + '.py') or os.path.isfile(
            os.path.join(base, '__init__.py')
        )


def missing_on_base(exc_type, message, index):
    """Return why a base failure means "the code under test does not exist
    on base yet", or '' when it is a genuine failure.

    Only called for tests that pass on head, so a name the test needs that
    the base lacks is new (or moved) API, not a bug the test caught.
    """
    short = (exc_type or '').rsplit('.', 1)[-1]
    message = message or ''
    fixture = _NO_FIXTURE.search(message)
    if fixture:
        return f'fixture {fixture.group(1)!r} does not exist on base'
    module = _NO_MODULE.search(message)
    if module and short in ('ModuleNotFoundError', 'ImportError'):
        name = module.group(1)
        if not index.has_module(name):
            return f'module {name!r} does not exist on base'
        return ''
    if short == 'ImportError':
        return 'import fails on base'
    if short == 'TypeError':
        kwarg = _NEW_KWARG.search(message)
        if kwarg:
            return f'parameter {kwarg.group(1)!r} does not exist on base'
        return ''
    if short != 'AttributeError':
        return ''
    for pattern in _MODULE_ATTR:
        found = pattern.search(message)
        if found:
            return f'{found.group(1)}.{found.group(2)} does not exist on base'
    found = _ANY_ATTR.search(message)
    if found and not index.has(found.group(1)):
        return f'{found.group(1)!r} does not exist in base source'
    return ''


def _detail(rec):
    if not rec:
        return ''
    text = f'{rec.get("exc_type") or ""}: {rec.get("message") or ""}'
    text = text.strip(': ').splitlines()[0] if text.strip(': ') else ''
    return text[:200]


def _collection_error_for(run, path):
    """The collection error that kept ``path`` from being collected: its
    own, or that of a conftest.py or package above it."""
    if path in run.collection_errors:
        return run.collection_errors[path]
    for where, error in sorted(run.collection_errors.items()):
        scope = where
        if where.endswith('.py'):
            if not where.endswith(('conftest.py', '__init__.py')):
                continue
            scope = where.rsplit('/', 1)[0] if '/' in where else ''
        if scope in ('', '.') or path.startswith(scope.rstrip('/') + '/'):
            return error
    return None


def classify(selected_keys, head, base, base_index):
    """``head``/``base`` are RunResults (``base`` None when the base was not
    run). Return a list of ResultRow."""
    results = []
    reasons = {(s.path, s.qualname): s.reason for s in selected_keys}
    matched = set()
    for nodeid in sorted(head.selected):
        keys = head.selected[nodeid]
        matched.update(keys)
        path, qualname = keys[0]
        reason = '; '.join(sorted({reasons.get(k, '') for k in keys} - {''}))
        h = head.outcomes.get(nodeid)
        res = ResultRow(nodeid, path, qualname, reason, '')
        res.head_status = h['status'] if h else 'not-run'
        if h is None or h['status'] in _FAILED:
            res.classification = BROKEN
            res.detail = _detail(h) or 'no result on head'
            if base is not None:
                b = base.outcomes.get(nodeid)
                res.base_status = b['status'] if b else 'absent'
            results.append(res)
            continue
        if h['status'] in ('skipped', 'xfailed'):
            res.classification = SKIPPED
            res.detail = (h.get('message') or '')[:200]
            results.append(res)
            continue
        if base is None:
            res.classification = HEAD_ONLY
            results.append(res)
            continue
        b = base.outcomes.get(nodeid)
        file_error = _collection_error_for(base, nodeid.split('::')[0])
        if b is None:
            res.base_status = 'absent'
            res.classification = NOT_RUNNABLE
            if file_error:
                res.detail = 'module does not import on base: ' + _detail(
                    file_error
                )
            else:
                res.detail = 'test id is not collected on base'
            results.append(res)
            continue
        res.base_status = b['status']
        if b['status'] == 'passed':
            res.classification = PASS_TO_PASS
        elif b['status'] in ('skipped', 'xfailed'):
            res.classification = NOT_RUNNABLE
            res.detail = 'skipped on base'
        else:
            why = missing_on_base(b['exc_type'], b['message'], base_index)
            if why:
                res.classification = NOT_RUNNABLE
                res.detail = f'{why} ({_detail(b)})'
            else:
                res.classification = FAIL_TO_PASS
                res.detail = _detail(b)
        results.append(res)
    for path, qualname in sorted(set(reasons) - matched):
        error = _collection_error_for(head, path)
        res = ResultRow(
            f'{path}::{qualname.replace(".", "::")}',
            path,
            qualname,
            reasons[(path, qualname)],
            BROKEN if error else NOT_COLLECTED,
        )
        res.head_status = 'collection error' if error else 'not collected'
        res.detail = (
            'module does not import on head: ' + _detail(error)
            if error
            else 'pytest collected no item for this function'
        )
        results.append(res)
    return results


@dataclass
class Verdict:
    ok: bool
    summary: str
    hints: tuple = ()


def decide(results, source_paths, notes):
    counts = {c: 0 for c in ORDER}
    for r in results:
        counts[r.classification] += 1
    hints = []
    broken = counts[BROKEN]
    syntax = [n for n in notes if 'syntax error' in n]
    if broken or syntax:
        hints.append(
            'Fix the tests marked broken-on-head: every test the change adds '
            'or modifies must pass on head.'
        )
        n = broken + len(syntax)
        return Verdict(False, f'{n} changed test(s) fail on head.', hints)
    f2p, p2p, nr = (
        counts[FAIL_TO_PASS],
        counts[PASS_TO_PASS],
        counts[NOT_RUNNABLE],
    )
    if p2p and f2p:
        hints.append(
            f'{p2p} pass-to-pass test(s) pass on base too; they do not '
            'exercise the change (fine if they cover refactors).'
        )
    if not source_paths:
        summary = 'No shipped source changed'
        if results:
            summary += '; changed tests were only checked to pass on head'
        return Verdict(True, summary + '.', tuple(hints))
    if not results:
        return Verdict(
            True,
            'Shipped source changed but no test under tests/unit or '
            'tests/functional was added or modified (informational).',
            ('Add a test that fails without your change.',),
        )
    if f2p:
        return Verdict(
            True,
            f'{f2p} changed test(s) fail on base and pass on head.',
            tuple(hints),
        )
    if nr:
        return Verdict(
            True,
            f'No fail-to-pass test, but {nr} changed test(s) cannot run on '
            'base because they test code that is new in this change.',
            tuple(hints),
        )
    if p2p:
        hints.append(
            'Every changed test also passes on the base source, so none of '
            'them shows the change is needed. Add or strengthen an assertion '
            'that fails without your source change (revert the source '
            'locally and confirm the test fails).'
        )
        return Verdict(
            False,
            f'All {p2p} runnable changed test(s) pass on base: no test '
            'exercises the change.',
            tuple(hints),
        )
    return Verdict(
        True,
        'No changed test could be evaluated (skipped or not collected).',
        tuple(hints),
    )
