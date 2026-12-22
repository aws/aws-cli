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
"""Static (AST) inventories of the CLI's source tree.

Everything here reads source files only, so it works the same on the
working tree and on a ``git archive`` of a base ref.  Deterministic: the
results are sorted and keyed by dotted module names, never line numbers.

* ``env_vars``        environment variables read anywhere in awscli/ and
                      bin/ (``os.environ.get``/``[...]``/``in``,
                      ``getenv``, ``EnvironmentProvider(name=...)``,
                      ``env_var_names=[...]``).
* ``config_keys``     config-file keys read (``get_config_variable('k')``,
                      ``config_var_name='k'``, ``<...config>.get('k', d)``)
                      with their literal defaults.
* ``exit_codes``      module-level ``*_RC = <int>`` constants.
* ``events``          event-name templates passed to ``emit*`` (``*`` for
                      every interpolated part), plus string literals of
                      the same event families.
* ``templates``       user-facing message templates: ``fmt``,
                      ``MSG_TEMPLATE``, ``*_FORMAT``, ``ERROR_PREFIX``...
                      class/module attributes, and the string literals of
                      the core error-reporting modules, per function.
"""

from __future__ import annotations

import ast
import hashlib
import re
from collections import defaultdict
from pathlib import Path

ENV_NAME = re.compile(r'^[A-Z][A-Z0-9_]{2,}$')
CONFIG_KEY = re.compile(r'^[a-z][a-z0-9_]{1,}$')
EVENT = re.compile(r'^[a-z][a-z0-9-]*(?:\.[A-Za-z0-9*_-]+)*$')
TEMPLATE_ATTR = re.compile(
    r'^(fmt|MSG_TEMPLATE|ERROR_PREFIX|[A-Z_]*_(FORMAT|TEMPLATE|MESSAGE|MSG))$'
)
PLACEHOLDER = re.compile(r'%(\([^)]*\))?[sdr]|\{[^{}]*\}')
EMIT_METHODS = {
    'emit',
    'emit_first_non_none_response',
    'emit_until_response',
    '_emit',
    '_emit_first_non_none_response',
}
ENV_RECEIVERS = re.compile(r'(^|_)(environ|env)$')
CONFIG_RECEIVERS = re.compile(r'(scoped_config|profile_config)$')
#: Modules whose every string literal is part of the error contract.
TEMPLATE_MODULES = (
    'awscli.errorformat',
    'awscli.errorhandler',
    'awscli.argparser',
)
SCRIPTS = ('bin/aws', 'bin/aws_completer')
SHELL_FILES = ('bin/aws_bash_completer', 'bin/aws_zsh_completer.sh')


def iter_sources(root: Path):
    """(dotted module name, parsed tree) for awscli/**/*.py and bin/."""
    for path in sorted((root / 'awscli').rglob('*.py')):
        rel = path.relative_to(root).with_suffix('')
        parts = list(rel.parts)
        if parts[-1] == '__init__':
            parts.pop()
        yield '.'.join(parts), _parse(path)
    for script in SCRIPTS:
        path = root / script
        if path.is_file():
            yield script.replace('/', '.'), _parse(path)


def _parse(path: Path):
    try:
        return ast.parse(path.read_bytes(), str(path))
    except (SyntaxError, ValueError):
        return ast.Module(body=[], type_ignores=[])


def _terminal(node) -> str:
    """Last identifier of ``a.b.c`` / ``a().b`` (``''`` otherwise)."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Call):
        return _terminal(node.func) + '()'
    return ''


def _const_str(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def template_of(node):
    """A string template for ``node`` with ``*`` for interpolations."""
    text = _const_str(node)
    if text is not None:
        return text
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            literal = _const_str(value)
            parts.append(literal if literal is not None else '*')
        return ''.join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        left = _const_str(node.left)
        if left is not None:
            return re.sub(
                r'%(\([^)]*\))?[-#0 +]*\d*(\.\d+)?[sdrfi]', '*', left
            )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = template_of(node.left), template_of(node.right)
        return f'{left or "*"}{right or "*"}'
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == 'format'
    ):
        base = _const_str(node.func.value)
        if base is not None:
            return re.sub(r'\{[^{}]*\}', '*', base)
    return None


def _docstring_nodes(tree) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(
            node,
            (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
        ):
            body = getattr(node, 'body', [])
            if (
                body
                and isinstance(body[0], ast.Expr)
                and _const_str(body[0].value) is not None
            ):
                ids.add(id(body[0].value))
    return ids


def _local_constants(func) -> dict[str, object]:
    found = {}
    for node in ast.walk(func):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant)
        ):
            found[node.targets[0].id] = node.value.value
    return found


class _Scanner(ast.NodeVisitor):
    def __init__(self, module: str, out: Inventory, docstrings: set[int]):
        self.module = module
        self.out = out
        self.docstrings = docstrings
        self.scope: list[str] = []
        self.locals: list[dict] = [{}]

    # scopes -----------------------------------------------------------
    def _scoped(self, node, name):
        self.scope.append(name)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self.locals.append(_local_constants(node))
        self.generic_visit(node)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self.locals.pop()
        self.scope.pop()

    def visit_ClassDef(self, node):
        self._scoped(node, node.name)

    def visit_FunctionDef(self, node):
        self._scoped(node, node.name)

    visit_AsyncFunctionDef = visit_FunctionDef

    @property
    def where(self) -> str:
        return '.'.join([self.module, *self.scope])

    # env vars -----------------------------------------------------------
    def _env(self, name):
        if name and ENV_NAME.match(name):
            self.out.env_vars[name].add(self.module)

    def _config(self, key, default=None, has_default=False):
        if key and CONFIG_KEY.match(key):
            entry = self.out.config_keys[key]
            entry['modules'].add(self.module)
            if has_default:
                entry['defaults'].add(repr(default))

    def _default_value(self, node):
        if isinstance(node, ast.Constant):
            return node.value, True
        if isinstance(node, ast.Name) and node.id in self.locals[-1]:
            return self.locals[-1][node.id], True
        return None, False

    def visit_Call(self, node):
        func = node.func
        method = func.attr if isinstance(func, ast.Attribute) else None
        name = _terminal(func)
        receiver = _terminal(func.value) if method else ''
        first = node.args[0] if node.args else None
        if method in ('get', 'pop', 'setdefault', '__getitem__') and (
            ENV_RECEIVERS.search(receiver)
        ):
            self._env(_const_str(first))
        if name in ('getenv',):
            self._env(_const_str(first))
        if name == 'EnvironmentProvider':
            for kw in node.keywords:
                if kw.arg == 'name':
                    self._env(_const_str(kw.value))
            self._env(_const_str(first))
        for kw in node.keywords:
            if kw.arg in ('env_var_names', 'env_var_name'):
                values = (
                    kw.value.elts
                    if isinstance(kw.value, (ast.List, ast.Tuple))
                    else [kw.value]
                )
                for value in values:
                    self._env(_const_str(value))
            if kw.arg == 'config_var_name':
                self._config(_const_str(kw.value))
        if method == 'get_config_variable':
            self._config(_const_str(first))
        if method == 'get' and (
            CONFIG_RECEIVERS.search(receiver.removesuffix('()'))
            or receiver == 'get_scoped_config()'
        ):
            if len(node.args) > 1:
                default, known = self._default_value(node.args[1])
                self._config(_const_str(first), default, known)
            else:
                self._config(_const_str(first))
        if method in EMIT_METHODS and first is not None:
            template = template_of(first)
            if template:
                self.out.add_event(template, self.module, emitted=True)
        self.generic_visit(node)

    def visit_Subscript(self, node):
        if ENV_RECEIVERS.search(_terminal(node.value)):
            self._env(_const_str(node.slice))
        self.generic_visit(node)

    def visit_Compare(self, node):
        if (
            len(node.ops) == 1
            and isinstance(node.ops[0], (ast.In, ast.NotIn))
            and ENV_RECEIVERS.search(_terminal(node.comparators[0]))
        ):
            self._env(_const_str(node.left))
        self.generic_visit(node)

    # constants and templates -----------------------------------------
    def visit_Assign(self, node):
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            if (
                not self.scope
                and target.id.endswith('_RC')
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, int)
            ):
                key = f'{self.module}.{target.id}'
                self.out.exit_codes[key] = node.value.value
            if TEMPLATE_ATTR.match(target.id) and (
                len(self.scope) <= 1
            ):  # module or class level
                template = template_of(node.value)
                if template is not None:
                    key = f'{self.where}.{target.id}'
                    self.out.templates[key] = template
        self.generic_visit(node)

    def _literal(self, node):
        if id(node) in self.docstrings:
            return
        template = template_of(node)
        if template is None:
            return
        # Event names built before the emit call are interpolated
        # (f-strings, '%s'/'{}' templates); plain constants are handler
        # *registrations*, which are not a contract.
        if isinstance(node, ast.JoinedStr):
            candidate = template
        elif PLACEHOLDER.search(template):
            candidate = PLACEHOLDER.sub('*', template)
        else:
            candidate = None
        if candidate and EVENT.match(candidate) and '.' in candidate:
            self.out.candidate_events[candidate].add(self.module)
        if (
            self.module in TEMPLATE_MODULES
            and self.scope
            and re.search('[A-Za-z]{2}', template)
            and ' ' in template
        ):
            self.out.literals[self.where].add(template)

    def visit_Constant(self, node):
        self._literal(node)

    def visit_JoinedStr(self, node):
        self._literal(node)
        # Do not descend: the parts are not separate literals.


class Inventory:
    def __init__(self) -> None:
        self.env_vars: dict[str, set[str]] = defaultdict(set)
        self.config_keys: dict[str, dict[str, set]] = defaultdict(
            lambda: {'modules': set(), 'defaults': set()}
        )
        self.exit_codes: dict[str, int] = {}
        self.events: dict[str, set[str]] = defaultdict(set)
        self.candidate_events: dict[str, set[str]] = defaultdict(set)
        self.templates: dict[str, str] = {}
        self.literals: dict[str, set[str]] = defaultdict(set)
        self.files: dict[str, str] = {}

    def add_event(self, template, module, emitted=False):
        if template.strip('*.') and EVENT.match(template):
            self.events[template].add(module)

    def finish(self) -> None:
        # Event families are the first segments of emitted templates;
        # literals of the same families (names built before emit) count.
        families = {
            t.split('.')[0] for t in self.events if '*' not in t.split('.')[0]
        }
        for template, modules in self.candidate_events.items():
            family = template.split('.')[0]
            # Event families are hyphenated ('before-call'); dotted module
            # paths built with f-strings are not.
            if family in families or ('-' in family and '*' not in family):
                self.events[template] |= modules
        for key, values in self.literals.items():
            self.templates[key] = sorted(values)


def scan(root: Path) -> Inventory:
    inventory = Inventory()
    for module, tree in iter_sources(root):
        _Scanner(module, inventory, _docstring_nodes(tree)).visit(tree)
    inventory.finish()
    for rel in SHELL_FILES:
        path = root / rel
        if path.is_file():
            inventory.files[rel] = hashlib.sha256(
                path.read_bytes().replace(b'\r\n', b'\n')
            ).hexdigest()[:16]
    return inventory
