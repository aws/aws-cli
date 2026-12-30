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


def is_test_name(name):
    """Whether ``name`` matches pytest's default ``python_files``
    (``test_*.py`` and ``*_test.py``), or a collected test function."""
    return name.startswith('test_') or name.endswith('_test')


@register
class NoImportsFromTestModules(Rule):
    id = 'tests-no-import-from-test-modules'
    title = 'Tests import shared helpers, not other test modules'
    scope = ('tests/**/*.py',)

    def check(self, ctx):
        for node in ast.walk(ctx.tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    module = alias.name.rsplit('.', 1)[-1]
                    if is_test_name(module):
                        yield self._violation(ctx, node, alias.name)
            elif isinstance(node, ast.ImportFrom):
                dotted = '.' * node.level + (node.module or '')
                module = (node.module or '').rsplit('.', 1)[-1]
                if is_test_name(module):
                    yield self._violation(ctx, node, dotted)
                    continue
                for alias in node.names:
                    if is_test_name(alias.name):
                        sep = '' if dotted.endswith('.') else '.'
                        name = f'{dotted}{sep}{alias.name}'
                        yield self._violation(ctx, node, name)

    @staticmethod
    def _violation(ctx, node, name):
        return ctx.violation(
            node,
            f'imports test module {name}; move the shared code into a '
            'helper module, conftest.py or awscli.testutils',
        )
