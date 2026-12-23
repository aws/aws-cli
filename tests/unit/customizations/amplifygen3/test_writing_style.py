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
"""Writing conventions the CLI's own text keeps (fnf 11/16): its string
literals other than docstrings, and the help examples it ships."""

import ast
import pathlib
import re
import unittest

import awscli.customizations.amplifygen3 as amplifygen3

_PACKAGE = pathlib.Path(amplifygen3.__file__).parent
#: The ``.rst`` pages ``aws amplifygen3 <command> help`` prints as examples.
_EXAMPLES = _PACKAGE.parents[1] / 'examples' / 'amplifygen3'
_EG_WITHOUT_COMMA = re.compile(r'e\.g\.(?!,)', re.IGNORECASE)


def _docstrings(tree):
    """The docstring nodes: internal prose, which users do not read."""
    nodes = set()
    for node in ast.walk(tree):
        if (
            isinstance(
                node,
                (
                    ast.Module,
                    ast.FunctionDef,
                    ast.AsyncFunctionDef,
                    ast.ClassDef,
                ),
            )
            and node.body
        ):
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                nodes.add(id(first.value))
    return nodes


class TestEgTakesAComma(unittest.TestCase):
    def test_the_code_writes_e_g_with_a_comma(self):
        # Help text, prompts and messages write "e.g.," as the review asked;
        # comments and docstrings are not checked.
        offenders = []
        for path in sorted(_PACKAGE.rglob('*.py')):
            tree = ast.parse(path.read_text(encoding='utf-8'))
            skip = _docstrings(tree)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and id(node) not in skip
                    and _EG_WITHOUT_COMMA.search(node.value)
                ):
                    offenders.append(
                        f'{path.relative_to(_PACKAGE)}:{node.lineno}'
                    )
        self.assertEqual(offenders, [])

    def test_the_help_examples_write_e_g_with_a_comma(self):
        self.assertTrue(_EXAMPLES.is_dir(), _EXAMPLES)
        offenders = [
            f'{path.relative_to(_EXAMPLES)}:{number}'
            for path in sorted(_EXAMPLES.rglob('*.rst'))
            for number, line in enumerate(
                path.read_text(encoding='utf-8').splitlines(), 1
            )
            if _EG_WITHOUT_COMMA.search(line)
        ]
        self.assertEqual(offenders, [])
