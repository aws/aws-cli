# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import re

from lint.astutil import FUNCTION_NODES
from lint.core import AstRule, register

_RECEIVER_NAME_RE = re.compile(r'(_re$|pattern|regex)', re.I)
_CONSTANT_NAME_RE = re.compile(r'^_?[A-Z][A-Z0-9_]*$')
_PARTIAL_NAMES = {'partial'}


def _is_re_call(node, attrs):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in attrs
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == 're'
    )


def _target_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _is_callable_value(value):
    if isinstance(value, ast.Lambda):
        return True
    if isinstance(value, ast.Call):
        func = value.func
        name = _target_name(func)
        return name in _PARTIAL_NAMES
    return False


class _ModuleFacts:
    def __init__(self, tree):
        self.compiled = set()  # names/attrs assigned from re.compile
        self.callables = set()  # names bound to a def, lambda or partial
        self.bindings = {}  # name -> [value]
        for node in ast.walk(tree):
            if isinstance(node, FUNCTION_NODES):
                self.callables.add(node.name)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = (
                    node.targets
                    if isinstance(node, ast.Assign)
                    else [node.target]
                )
                value = node.value
                if value is None:
                    continue
                for target in targets:
                    name = _target_name(target)
                    if name is None:
                        continue
                    self.bindings.setdefault(name, []).append(value)
                    if _is_re_call(value, ('compile',)):
                        self.compiled.add(name)
                    if _is_callable_value(value):
                        self.callables.add(name)

    def is_regex_receiver(self, node):
        name = _target_name(node)
        if name is None:
            return False
        return (
            name in self.compiled
            or bool(_RECEIVER_NAME_RE.search(name))
            or bool(_CONSTANT_NAME_RE.match(name))
        )

    def _visible_value(self, value):
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            return '\\' not in value.value
        return isinstance(value, (ast.JoinedStr, ast.BinOp, ast.Lambda))

    def opaque(self, repl):
        """True if ``repl`` is a Name/Attribute/Subscript whose value
        (string template or callable) cannot be seen statically."""
        if isinstance(repl, ast.Subscript):
            return True
        if not isinstance(repl, (ast.Name, ast.Attribute)):
            return False
        name = _target_name(repl)
        if name in self.callables:
            return False
        values = self.bindings.get(name)
        if isinstance(repl, ast.Name) and values:
            if all(self._visible_value(v) for v in values):
                return False
        return True


def _repl_arg(call, index):
    for kw in call.keywords:
        if kw.arg == 'repl':
            return kw.value
    if len(call.args) > index:
        return call.args[index]
    return None


@register
class LiteralRegexReplacement(AstRule):
    id = 'literal-regex-replacement'
    title = (
        're.sub / pattern.sub with an opaque replacement must pass a '
        'callable'
    )
    rationale = (
        're.sub parses a string replacement as a template, so a backslash '
        'in a replacement that comes from elsewhere (a registry, a '
        'parameter, an attribute) is interpreted as an escape or raises '
        're.error. PR 10713 review of awscli/redaction.py: "replacement '
        'goes to re.sub as a template ... Suggest `pattern.sub(lambda _: '
        'replacement, text)`". Literal strings, f-strings and '
        'concatenations (deliberate \\g<1> templates), lambdas, and names '
        'bound to a def or functools.partial are not flagged.'
    )
    evidence_prs = (10713,)
    scope = ('awscli/**/*.py',)
    diff_only = True
    diff_scope = 'lines'
    fix = 'pass `lambda _: replacement` so the text is used literally'

    def check(self, ctx):
        facts = _ModuleFacts(ctx.tree)
        for node in ast.walk(ctx.tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not isinstance(func, ast.Attribute):
                continue
            if func.attr not in ('sub', 'subn'):
                continue
            if isinstance(func.value, ast.Name) and func.value.id == 're':
                repl = _repl_arg(node, 1)
            elif facts.is_regex_receiver(func.value):
                repl = _repl_arg(node, 0)
            else:
                continue
            if repl is None or not facts.opaque(repl):
                continue
            yield ctx.violation(
                node,
                f'`{ast.unparse(repl)}` is passed to `.{func.attr}()` as a '
                'replacement template; backslashes in it are interpreted',
            )
