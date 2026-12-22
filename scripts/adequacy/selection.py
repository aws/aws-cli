# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Pick the test functions a change adds or modifies, by AST diffing.

A test is selected when its own definition (body, signature, decorators,
parametrize lists) is new or different, when a helper, fixture, class
attribute or import it references by name changed, when an ``setUp``-like
method or autouse fixture of its class or module changed, or when the
header (bases, decorators) of its class changed. Comments and formatting
never select anything: definitions are compared with ``ast.dump``.
"""

import ast
import re
from dataclasses import dataclass, field

TEST_ROOTS = ('tests/unit/', 'tests/functional/')
SETUP_NAMES = frozenset(
    {
        'setUp',
        'tearDown',
        'setUpClass',
        'tearDownClass',
        'asyncSetUp',
        'asyncTearDown',
        'setup_method',
        'teardown_method',
        'setup_class',
        'teardown_class',
        'setup',
        'teardown',
    }
)
_IDENT = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')


def is_test_file(path):
    if not path.startswith(TEST_ROOTS) or not path.endswith('.py'):
        return False
    name = path.rsplit('/', 1)[-1]
    return name.startswith('test_') or name.endswith('_test.py')


@dataclass(frozen=True)
class Selected:
    path: str
    qualname: str
    reason: str
    lineno: int


@dataclass
class _Def:
    dump: str
    refs: frozenset
    lineno: int
    scope: str  # enclosing class qualname, '' at module level
    autouse: bool = False


@dataclass
class FileInfo:
    tests: dict = field(default_factory=dict)
    helpers: dict = field(default_factory=dict)
    classes: dict = field(default_factory=dict)
    bases: dict = field(default_factory=dict)
    syntax_error: str = ''


def parse(source):
    info = FileInfo()
    if source is None:
        return info
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        info.syntax_error = f'line {e.lineno}: {e.msg}'
        return info
    _visit(tree.body, '', info)
    return info


def _visit(body, scope, info):
    prefix = f'{scope}.' if scope else ''
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qual = prefix + node.name
            d = _Def(
                ast.dump(node),
                _refs(node),
                node.lineno,
                scope,
                _is_autouse(node),
            )
            if node.name.startswith('test'):
                info.tests[qual] = d
            else:
                info.helpers[qual] = d
        elif isinstance(node, ast.ClassDef):
            qual = prefix + node.name
            header = ast.dump(
                ast.Module(
                    body=[
                        ast.Expr(ast.Tuple(node.bases, ast.Load())),
                        ast.Expr(ast.Tuple(node.keywords, ast.Load())),
                        ast.Expr(ast.Tuple(node.decorator_list, ast.Load())),
                    ],
                    type_ignores=[],
                )
            )
            info.classes[qual] = header
            info.bases[qual] = [_name_of(b) for b in node.bases]
            _visit(node.body, qual, info)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = (
                node.targets if isinstance(node, ast.Assign) else [node.target]
            )
            for name in _target_names(targets):
                info.helpers[prefix + name] = _Def(
                    ast.dump(node), _refs(node.value), node.lineno, scope
                )
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            module = getattr(node, 'module', None) or ''
            for alias in node.names:
                name = (alias.asname or alias.name).split('.')[0]
                info.helpers[prefix + name] = _Def(
                    f'{module}:{alias.name}:{alias.asname}:'
                    f'{getattr(node, "level", 0)}',
                    frozenset(),
                    node.lineno,
                    scope,
                )
        elif isinstance(node, ast.If):
            _visit(node.body, scope, info)
            _visit(node.orelse, scope, info)
        elif isinstance(node, ast.Try):
            _visit(node.body, scope, info)
            for handler in node.handlers:
                _visit(handler.body, scope, info)
            _visit(node.orelse, scope, info)
            _visit(node.finalbody, scope, info)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            _visit(node.body, scope, info)


def _name_of(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        return _name_of(node.value)
    return ''


def _target_names(targets):
    for target in targets:
        if isinstance(target, ast.Name):
            yield target.id
        elif isinstance(target, (ast.Tuple, ast.List)):
            yield from _target_names(target.elts)


def _refs(node):
    names = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            names.add(child.id)
        elif isinstance(child, ast.Attribute):
            names.add(child.attr)
        elif isinstance(child, ast.arg):
            names.add(child.arg)
    for deco in getattr(node, 'decorator_list', []):
        for child in ast.walk(deco):
            if isinstance(child, ast.Constant) and isinstance(
                child.value, str
            ):
                for part in child.value.split(','):
                    if _IDENT.match(part.strip()):
                        names.add(part.strip())
    return frozenset(names)


def _is_autouse(node):
    for deco in node.decorator_list:
        for child in ast.walk(deco):
            if (
                isinstance(child, ast.keyword)
                and child.arg == 'autouse'
                and isinstance(child.value, ast.Constant)
                and child.value.value is True
            ):
                return True
    return False


def _short(qual):
    return qual.rsplit('.', 1)[-1]


def _subclasses(info, cls):
    """``cls`` plus every class in the file deriving from it."""
    found = {cls}
    changed = True
    while changed:
        changed = False
        for qual, bases in info.bases.items():
            if qual in found:
                continue
            if any(b and b in {_short(f) for f in found} for b in bases):
                found.add(qual)
                changed = True
    return found


def _class_tests(info, cls, seen=None):
    """Test names visible on ``cls``: its own plus those inherited from
    base classes defined in the same file."""
    seen = seen or set()
    if cls in seen:
        return set()
    seen.add(cls)
    names = {_short(q) for q, d in info.tests.items() if d.scope == cls}
    by_short = {_short(q): q for q in info.classes}
    for base in info.bases.get(cls, []):
        if base in by_short:
            names |= _class_tests(info, by_short[base], seen)
    return names


def diff_file(path, base_source, head_source):
    """Return ``(selected, notes)`` for one file."""
    head = parse(head_source)
    notes = []
    if head.syntax_error:
        notes.append(f'{path}: syntax error on head ({head.syntax_error})')
        return [], notes
    base = parse(base_source)
    if base.syntax_error:
        base = FileInfo()
    picked = {}

    def pick(qual, reason, lineno):
        picked.setdefault(qual, (reason, lineno))

    for qual, d in head.tests.items():
        old = base.tests.get(qual)
        if old is None:
            pick(qual, 'new', d.lineno)
        elif old.dump != d.dump:
            pick(qual, 'modified', d.lineno)

    changed_helpers = set()
    for q in set(head.helpers) | set(base.helpers):
        new, old = head.helpers.get(q), base.helpers.get(q)
        if new and old:
            if new.dump != old.dump:
                changed_helpers.add(q)
        elif _short(q) in SETUP_NAMES or (new or old).autouse:
            # A helper only one side has matters to unchanged tests only
            # when it runs implicitly; any test naming it changed itself.
            changed_helpers.add(q)
    # A helper that calls a changed helper changed too.
    grew = True
    while grew:
        grew = False
        # setUp-like hooks run implicitly; ``super().setUp()`` naming one
        # is handled through the subclass walk below, not by name.
        short = {_short(q) for q in changed_helpers} - SETUP_NAMES
        for q, d in head.helpers.items():
            if q not in changed_helpers and d.refs & short:
                changed_helpers.add(q)
                grew = True

    whole_classes = {}
    module_wide = []
    for q in sorted(changed_helpers):
        d = head.helpers.get(q) or base.helpers.get(q)
        if _short(q) in SETUP_NAMES or d.autouse:
            if d.scope:
                whole_classes.setdefault(d.scope, f'{_short(q)} changed')
            else:
                module_wide.append(_short(q))
    for cls, header in head.classes.items():
        if base.classes.get(cls) != header:
            reason = (
                'new class'
                if cls not in base.classes
                else ('class definition changed')
            )
            whole_classes.setdefault(cls, reason)

    for cls, reason in sorted(whole_classes.items()):
        for sub in sorted(_subclasses(head, cls)):
            for name in sorted(_class_tests(head, sub)):
                qual = f'{sub}.{name}'
                d = head.tests.get(qual)
                pick(qual, reason, d.lineno if d else 0)
    if module_wide:
        reason = f'autouse fixture {", ".join(module_wide)} changed'
        for qual, d in head.tests.items():
            pick(qual, reason, d.lineno)

    short_changed = {}
    for q in changed_helpers:
        if _short(q) not in SETUP_NAMES:
            short_changed.setdefault(_short(q), q)
    for qual, d in sorted(head.tests.items()):
        hit = sorted(d.refs & set(short_changed))
        if hit:
            pick(qual, f'uses changed {", ".join(hit)}', d.lineno)

    selected = [
        Selected(path, qual, reason, lineno)
        for qual, (reason, lineno) in sorted(picked.items())
    ]
    return selected, notes
