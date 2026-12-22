# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import io
import re
import tokenize
import warnings

from lint.astutil import FUNCTION_NODES, TRY_NODES, ancestors, parent_map
from lint.core import AstRule, register

MIN_VERSION = (3, 9)

# module -> {name: Python version that added it}
NEW_APIS = {
    'os.path': {'isjunction': '3.12'},
    'itertools': {'pairwise': '3.10', 'batched': '3.12'},
    'datetime': {'UTC': '3.11'},
    'enum': {'StrEnum': '3.11'},
    'typing': {'Self': '3.11', 'TypeAlias': '3.10'},
    'contextlib': {'chdir': '3.11'},
}
NEW_MODULES = {'tomllib': '3.11'}
NEW_BUILTINS = {'ExceptionGroup': '3.11', 'BaseExceptionGroup': '3.11'}
_GUARD_ERRORS = frozenset(
    ('ImportError', 'ModuleNotFoundError', 'AttributeError', 'NameError')
)

# Text that may use grammar newer than 3.9: match/case, except*, type
# aliases and PEP 695 type parameters.
_NEW_GRAMMAR_RE = re.compile(
    r'^[ \t]*(?:match|case|type)\b|except\s*\*|'
    r'^[ \t]*(?:async[ \t]+)?(?:def|class)[ \t]+\w+[ \t]*\[',
    re.M,
)
# Text that has an f-string or t-string prefix.
_FSTRING_PREFIX_RE = re.compile(r'(?i)(?<![\w])(?:[rb]?[ft]|[ft]r)[\'"]')

_FSTRING_START = getattr(tokenize, 'FSTRING_START', None)
_FSTRING_END = getattr(tokenize, 'FSTRING_END', None)
_FSTRING_MIDDLE = getattr(tokenize, 'FSTRING_MIDDLE', None)
_TSTRING_START = getattr(tokenize, 'TSTRING_START', None)
_TSTRING_END = getattr(tokenize, 'TSTRING_END', None)


def _quote_of(token_string):
    body = token_string.lstrip('rRbBuUfFtT')
    for q in ('"""', "'''", '"', "'"):
        if body.startswith(q):
            return q
    return ''


def _conflicts(outer, inner):
    """Would ``inner`` end an f-string quoted with ``outer`` before 3.12?"""
    if len(outer) == 1:
        return inner.startswith(outer)
    return inner == outer


def fstring_problems(text):
    """(line, col, message) for f-string syntax that needs Python 3.12
    (PEP 701).  Only meaningful when running on 3.12+, where tokenize
    emits FSTRING_* tokens; returns [] on older interpreters, whose own
    parser already rejects these files."""
    if _FSTRING_START is None or not _FSTRING_PREFIX_RE.search(text):
        return []
    out = []
    stack = []  # quotes of the open f-strings
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return []
    prev_type = None
    for tok in tokens:
        line, col = tok.start[0], tok.start[1] + 1
        before, prev_type = prev_type, tok.type
        if _TSTRING_START is not None and tok.type == _TSTRING_START:
            out.append((line, col, 'template string (t-string) needs 3.14'))
            stack.append(_quote_of(tok.string))
            continue
        if tok.type == _FSTRING_START:
            quote = _quote_of(tok.string)
            if stack and any(_conflicts(q, quote) for q in stack):
                out.append(
                    (
                        line,
                        col,
                        'f-string nested inside an f-string with the same '
                        'quote needs 3.12',
                    )
                )
            stack.append(quote)
            continue
        if tok.type in (_FSTRING_END, _TSTRING_END):
            if stack:
                stack.pop()
            continue
        if not stack or tok.type == _FSTRING_MIDDLE:
            continue
        if tok.type == tokenize.STRING:
            quote = _quote_of(tok.string)
            if any(_conflicts(q, quote) for q in stack):
                out.append(
                    (
                        line,
                        col,
                        'string reusing the enclosing f-string quote needs '
                        '3.12; use a local variable or the other quote',
                    )
                )
            elif '\\' in tok.string:
                out.append(
                    (
                        line,
                        col,
                        'backslash inside an f-string expression needs 3.12',
                    )
                )
        elif tok.type == tokenize.COMMENT:
            out.append(
                (line, col, 'comment inside an f-string expression needs 3.12')
            )
        elif (
            tok.type == tokenize.NL
            and len(stack[-1]) == 1
            and before != tokenize.COMMENT
        ):
            out.append(
                (
                    line,
                    col,
                    'line break inside a single-quoted f-string expression '
                    'needs 3.12',
                )
            )
    return out


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return '.'.join(reversed(parts))
    return None


def _is_version_check(test):
    try:
        return 'version_info' in ast.unparse(test)
    except Exception:
        return False


def _guarded(node, parents):
    child = node
    for anc in ancestors(node, parents):
        if isinstance(anc, (ast.If, ast.IfExp)) and _is_version_check(
            anc.test
        ):
            return True
        if isinstance(anc, TRY_NODES) and child in anc.body:
            for handler in anc.handlers:
                types = handler.type
                if types is None:
                    return True
                elts = types.elts if isinstance(types, ast.Tuple) else [types]
                for t in elts:
                    name = _dotted(t) or ''
                    if name.rsplit('.', 1)[-1] in _GUARD_ERRORS:
                        return True
        child = anc
    return False


def _has_future_annotations(tree):
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.module == '__future__':
            if any(a.name == 'annotations' for a in stmt.names):
                return True
    return False


def _union_in(annotation):
    if annotation is None:
        return None
    for sub in ast.walk(annotation):
        if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
            return sub
    return None


@register
class Py39CompatibleSyntaxAndApis(AstRule):
    id = 'py39-compatible-syntax-and-apis'
    title = 'Code parses on Python 3.9 and avoids 3.10+ only stdlib APIs'
    rationale = (
        'requires-python is >=3.9. PR 11089: a subscript with nested '
        'quotes inside an f-string (PEP 701, 3.12) "breaks on Python '
        '3.9"; PR 10919: os.path.isjunction needs 3.12. The 3.9 CI '
        'job only catches what the tests import and execute (not, e.g., '
        'Windows-only branches). The check parses with '
        'feature_version=(3, 9) (match, except*, type aliases), scans '
        'f-string tokens for PEP 701 syntax, flags X | Y annotations '
        'that are evaluated at definition time, and a denylist of newer '
        'stdlib names unless guarded by a sys.version_info check or a '
        'try/except ImportError/AttributeError.'
    )
    evidence_prs = (11089, 10919)
    scope = ('awscli/**/*.py', 'tests/**/*.py', 'scripts/**/*.py')
    exclude = ('awscli/botocore/data/**', 'tests/lint/**')
    diff_only = False
    fix = 'write it the Python 3.9 way, or guard it on sys.version_info'

    def check(self, ctx):
        tree = ctx.tree
        yield from self._grammar(ctx)
        for line, col, message in fstring_problems(ctx.text):
            yield ctx.violation(line, message, col=col)
        parents = None
        functions = []
        for node in ast.walk(tree):
            if isinstance(node, FUNCTION_NODES):
                functions.append(node)
                continue
            found = self._new_api(node)
            if found or (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == 'zip'
            ):
                if parents is None:
                    parents = parent_map(tree)
            if found and not _guarded(node, parents):
                name, version = found
                yield ctx.violation(node, f'`{name}` needs Python {version}')
            elif isinstance(node, ast.Call):
                for kw in node.keywords:
                    if (
                        kw.arg == 'strict'
                        and isinstance(node.func, ast.Name)
                        and node.func.id == 'zip'
                        and not _guarded(node, parents)
                    ):
                        yield ctx.violation(
                            node, '`zip(..., strict=...)` needs Python 3.10'
                        )
        if not _has_future_annotations(tree):
            yield from self._runtime_unions(ctx, tree, functions)

    def _grammar(self, ctx):
        # A second parse only matters for grammar newer than 3.9.
        if not _NEW_GRAMMAR_RE.search(ctx.text):
            return
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            try:
                ast.parse(ctx.text, feature_version=MIN_VERSION)
            except SyntaxError as e:
                yield ctx.violation(
                    e.lineno or 1,
                    f'not valid Python 3.9 syntax: {e.msg}',
                    col=e.offset or 1,
                )

    @staticmethod
    def _new_api(node):
        if isinstance(node, ast.Attribute):
            dotted = _dotted(node)
            if dotted:
                module, _, name = dotted.rpartition('.')
                version = NEW_APIS.get(module, {}).get(name)
                if version:
                    return dotted, version
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module in NEW_MODULES:
                return node.module, NEW_MODULES[node.module]
            names = NEW_APIS.get(node.module or '', {})
            for alias in node.names:
                if alias.name in names:
                    return f'{node.module}.{alias.name}', names[alias.name]
        elif isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split('.')[0]
                if top in NEW_MODULES:
                    return alias.name, NEW_MODULES[top]
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id in NEW_BUILTINS:
                return node.id, NEW_BUILTINS[node.id]
        return None

    @staticmethod
    def _runtime_unions(ctx, tree, functions):
        """`X | Y` in annotations Python evaluates at definition time:
        function signatures and module/class level variable
        annotations (not those inside function bodies)."""
        annotations = []
        for func in functions:
            args = func.args
            every = (
                args.posonlyargs
                + args.args
                + args.kwonlyargs
                + [a for a in (args.vararg, args.kwarg) if a]
            )
            annotations.extend(a.annotation for a in every)
            annotations.append(func.returns)
        todo = [tree]
        while todo:
            node = todo.pop()
            for child in ast.iter_child_nodes(node):
                if isinstance(child, FUNCTION_NODES):
                    continue
                if isinstance(child, ast.AnnAssign):
                    annotations.append(child.annotation)
                elif isinstance(child, (ast.stmt, ast.excepthandler)):
                    todo.append(child)
        for annotation in annotations:
            union = _union_in(annotation)
            if union is not None:
                yield ctx.violation(
                    union,
                    '`X | Y` in an evaluated annotation needs Python 3.10',
                    fix='add `from __future__ import annotations` or use '
                    'typing.Optional/Union',
                )
