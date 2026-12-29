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

from review_checks.core import Rule, register

# Functions that pytest, pathlib, tempfile and coverage call while a test
# runs, so replacing them on the shared module breaks more than the code
# under test.  Kept short on purpose: most other os patches are harmless.
_FUNCTIONS = {
    'os': ('stat', 'lstat', 'isatty'),
    'os.path': ('realpath',),
}
_TARGETS = tuple(
    f'{module}.{name}'
    for module, names in _FUNCTIONS.items()
    for name in names
)


def _dotted(node):
    """``a.b.c`` for a Name/Attribute chain, else None."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return '.'.join(reversed(parts))


def _string(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _os_module(node):
    """'os' or 'os.path' when ``node`` names the real module, even through
    another module (``utils.os``)."""
    name = _dotted(node)
    if name is None:
        return None
    for module in ('os.path', 'os'):
        if name == module or name.endswith('.' + module):
            return module
    return None


def _target_hit(target):
    """The banned ``os`` function a string patch target refers to."""
    if target is None:
        return None
    target = target.strip()
    for banned in _TARGETS:
        if target == banned or target.endswith('.' + banned):
            return banned
    return None


def _attribute_hit(obj, attribute):
    module = _os_module(obj)
    if module is not None and attribute in _FUNCTIONS[module]:
        return f'{module}.{attribute}'
    return None


def _arg(call, index, keyword):
    if len(call.args) > index:
        return call.args[index]
    for kw in call.keywords:
        if kw.arg == keyword:
            return kw.value
    return None


def _is_patch(func):
    """``patch``, ``mock.patch``, ``mocker.patch`` and the like."""
    if isinstance(func, ast.Name):
        return func.id == 'patch'
    return isinstance(func, ast.Attribute) and func.attr == 'patch'


def _hits(call):
    func = call.func
    if _is_patch(func):
        yield _target_hit(_string(_arg(call, 0, 'target')))
    elif isinstance(func, ast.Attribute) and _is_patch(func.value):
        if func.attr == 'object':
            yield _attribute_hit(
                _arg(call, 0, 'target'), _string(_arg(call, 1, 'attribute'))
            )
        elif func.attr == 'multiple':
            obj = _arg(call, 0, 'target')
            for kw in call.keywords:
                if kw.arg and kw.arg != 'target':
                    if _string(obj) is not None:
                        yield _target_hit(f'{_string(obj)}.{kw.arg}')
                    else:
                        yield _attribute_hit(obj, kw.arg)
    elif (isinstance(func, ast.Name) and func.id == 'setattr') or (
        isinstance(func, ast.Attribute) and func.attr == 'setattr'
    ):
        # monkeypatch.setattr('os.stat', value) or setattr(os, 'stat', value)
        first = _arg(call, 0, 'target')
        if _string(first) is not None:
            yield _target_hit(_string(first))
        else:
            yield _attribute_hit(first, _string(_arg(call, 1, 'name')))


@register
class ProcessWideOsPatch(Rule):
    id = 'tests-no-process-wide-os-patch'
    title = 'Tests do not patch os.stat/lstat/isatty or os.path.realpath'
    scope = ('tests/**/*.py',)

    def check(self, ctx):
        for node in ast.walk(ctx.tree):
            if not isinstance(node, ast.Call):
                continue
            for hit in _hits(node):
                if hit:
                    yield ctx.violation(
                        node,
                        f'patches {hit} for the whole process; patch a '
                        'wrapper in the module under test instead',
                    )
