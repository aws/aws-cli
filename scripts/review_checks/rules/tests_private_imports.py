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

import ast
import re

from review_checks.core import Rule, register

_IMPORT_RE = re.compile(r'\bimport\b')
# An import statement holds no strings, so '#' always starts a comment.
_COMMENT_RE = re.compile(r'#.*')


def _is_private(name):
    return name.startswith('_') and not (
        name.startswith('__') and name.endswith('__')
    )


def _from_tests(node):
    """Whether an ``ImportFrom`` in a file under ``tests/`` imports from
    test code: ``tests``, a ``tests.`` module or a relative module."""
    if node.level:
        return True
    module = node.module or ''
    return module == 'tests' or module.startswith('tests.')


@register
class NoPrivateTestHelperImports(Rule):
    id = 'tests-no-private-helper-imports'
    title = 'Tests do not import private names from other test modules'
    scope = ('tests/**/*.py',)

    def check(self, ctx):
        for node in ast.walk(ctx.tree):
            if not isinstance(node, ast.ImportFrom) or not _from_tests(node):
                continue
            private = [a.name for a in node.names if _is_private(a.name)]
            module = '.' * node.level + (node.module or '')
            for name, pos in zip(private, _positions(ctx, node, private)):
                message = (
                    f'{name!r} is private to {module}; make it public or '
                    'move it to a shared helper module'
                )
                if pos is None:
                    yield ctx.violation(node, message)
                else:
                    yield ctx.violation(pos[0], message, col=pos[1])


def _positions(ctx, node, names):
    """The 1-based (line, col) of each of ``names`` after the ``import``
    keyword, or None when it cannot be found.

    ``ast.alias`` has no position on Python 3.9, so the source is searched.
    """
    lines = ctx.lines[node.lineno - 1 : node.end_lineno]
    text = '\n'.join(_COMMENT_RE.sub(_blank, line) for line in lines)
    first = lines[0].encode('utf-8', 'surrogateescape')[: node.col_offset]
    pos = len(first.decode('utf-8', 'surrogateescape'))
    m = _IMPORT_RE.search(text, pos)
    pos = m.end() if m else pos
    for name in names:
        m = re.compile(rf'(?<![\w.]){re.escape(name)}(?!\w)').search(text, pos)
        if m is None:
            yield None
            continue
        pos = m.end()
        before = text[: m.start()]
        line = node.lineno + before.count('\n')
        yield line, m.start() - (before.rfind('\n') + 1) + 1


def _blank(match):
    return ' ' * len(match.group())
