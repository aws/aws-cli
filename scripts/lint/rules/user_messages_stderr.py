# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import re

from lint.core import AstRule, register

_PREFIX_RE = re.compile(r'(?i)^\s*(warning|error)\b')
_STDOUT_STREAMS = {'sys.stdout', 'self._stdout'}


def _dotted(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = _dotted(node.value)
        return f'{inner}.{node.attr}' if inner else None
    return None


def _leading_text(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values:
        first = node.values[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _leading_text(node.left)
    return None


def _stream_arg(call, keyword, positional):
    for kw in call.keywords:
        if kw.arg == keyword:
            return kw.value
    if positional and len(call.args) >= 2:
        return call.args[1]
    return None


@register
class UserMessagesViaUniPrintAndStderr(AstRule):
    id = 'user-messages-via-uni-print-and-stderr'
    title = 'Warning and error messages from customizations go to stderr'
    rationale = (
        'A warning or error on stdout corrupts output that scripts parse '
        'and looks like success. PR 10921: "other customizations write '
        'warnings to stderr with a lowercase `warning:` prefix ... Could '
        'this go to stderr the same way?" (uni_print with no stream); PR '
        '9924: "It\'s a _little_ weird that the command returns 0 and an '
        'error message is directed to stdout"; PR 10919 asked for '
        'uni_print instead of raw stream writes. Only messages that start '
        'with "warning" or "error" are checked; plain print and '
        'stream.write are too common to fail on. The wizard UI is out of '
        'scope.'
    )
    evidence_prs = (10921, 9924, 10919, 9890)
    scope = ('awscli/customizations/**/*.py',)
    exclude = ('awscli/customizations/wizard/**',)
    diff_only = True
    diff_scope = 'lines'
    fix = "uni_print('warning: ...\\n', sys.stderr)"

    def check(self, ctx):
        for node in ast.walk(ctx.tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            func = _dotted(node.func) or ''
            short = func.rsplit('.', 1)[-1]
            text = _leading_text(node.args[0])
            if text is None or not _PREFIX_RE.match(text):
                continue
            if short in ('uni_print', 'print'):
                if short == 'uni_print':
                    stream = _stream_arg(node, 'out_file', positional=True)
                else:
                    # print(*objects, file=...): positionals are text.
                    stream = _stream_arg(node, 'file', positional=False)
                if stream is not None and (
                    _dotted(stream) not in _STDOUT_STREAMS
                ):
                    continue
                where = 'stdout' if stream is None else _dotted(stream)
            elif short == 'write' and isinstance(node.func, ast.Attribute):
                where = _dotted(node.func.value)
                if where not in _STDOUT_STREAMS:
                    continue
            else:
                continue
            word = _PREFIX_RE.match(text).group(1).lower()
            yield ctx.violation(
                node,
                f'{word} message written to {where}; warnings and errors '
                'belong on stderr',
            )
