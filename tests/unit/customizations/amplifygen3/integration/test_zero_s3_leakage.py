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
"""Zero-S3-leakage CI guard for the type-agnostic command modules.

The three command modules (``connect.py``, ``edit.py``, ``get.py``)
and the ``print_integration_detail`` helper in ``utils.py`` must
not contain any S3-specific literals outside of docstrings. This
test parses each target file with Python's :mod:`ast` module,
structurally strips every docstring node
(``ast.Expr(value=ast.Constant(value=<str>))`` at any module /
class / function body position), and asserts the resulting source
text contains none of the FORBIDDEN literals.
"""

import ast
import os
import unittest


# Literals forbidden in the command modules (connect.py / edit.py /
# get.py). Bare ``s3`` and ``bucket`` are NOT in this list because
# they appear legitimately in import paths like
# ``type_plugins.s3`` and in runtime-composed help text sourced
# from ``plugin.shorthand``.
FORBIDDEN = [
    'aws:s3:bucket',
    'BucketArn',
    'BucketName',
    'BUCKET_NAME',
    'BUCKET_REGION',
]


def _find_awscli_root():
    """Walk up from this test file to find the ``awscli/`` directory.

    Portable across checkouts: no hardcoded absolute path. The
    ``awscli/`` directory and the ``tests/`` directory are siblings
    under the package root, so walking up from this file's location
    and checking each ancestor for an ``awscli`` child directory
    reliably lands on the package root.
    """
    current = os.path.abspath(os.path.dirname(__file__))
    while True:
        candidate = os.path.join(current, 'awscli')
        if os.path.isdir(candidate):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            raise RuntimeError(
                "Could not locate the 'awscli/' directory by walking "
                "up from the test file."
            )
        current = parent


_REPO_ROOT = _find_awscli_root()


def _strip_docstrings(tree):
    """Remove every docstring node from a parsed AST in place.

    A docstring is an ``ast.Expr`` whose value is an ``ast.Constant``
    carrying a ``str``. They appear as the first statement in
    module, class, function, and async-function bodies. We walk the
    entire tree and drop any such node from any ``body`` list we
    encounter — this is stricter than :func:`ast.get_docstring`
    (which only looks at the first statement) because a codebase
    could in theory have stray string-constant expressions anywhere,
    and for this grep guard we want every string literal that's
    structurally a documentation node removed.
    """
    for node in ast.walk(tree):
        body = getattr(node, 'body', None)
        if isinstance(body, list):
            node.body = [
                stmt
                for stmt in body
                if not (
                    isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                )
            ]


def _read_stripped(relpath):
    """Return the source of ``relpath`` with docstrings removed.

    Parses the file with :mod:`ast`, structurally strips every
    docstring-shaped ``ast.Expr(value=ast.Constant(value=<str>))``
    node, and returns the unparsed source via :func:`ast.unparse`
    (Python 3.9+).
    """
    path = os.path.join(_REPO_ROOT, relpath)
    with open(path, 'r', encoding='utf-8') as fh:
        source = fh.read()
    tree = ast.parse(source)
    _strip_docstrings(tree)
    return ast.unparse(tree)


def _extract_function_body(relpath, func_name):
    """Return the unparsed body of a named module-scope function.

    Parses the file, locates the function definition at module
    scope, strips docstrings from the function's body (and any
    nested classes/functions), then unparses just the body
    statements. Raises :exc:`LookupError` if the function is not
    found at module scope.
    """
    path = os.path.join(_REPO_ROOT, relpath)
    with open(path, 'r', encoding='utf-8') as fh:
        source = fh.read()
    tree = ast.parse(source)
    for node in tree.body:
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == func_name
        ):
            _strip_docstrings(node)
            return '\n'.join(ast.unparse(stmt) for stmt in node.body)
    raise LookupError(
        f"Function '{func_name}' not found at module scope in '{relpath}'."
    )


class TestZeroS3Leakage(unittest.TestCase):
    """Guard against reintroducing S3-specific literals in the
    type-agnostic modules.
    """

    _TARGETS = [
        'awscli/customizations/amplifygen3/integration/connect.py',
        'awscli/customizations/amplifygen3/integration/edit.py',
        'awscli/customizations/amplifygen3/integration/get.py',
    ]

    def test_no_s3_literals_in_type_agnostic_modules(self):
        for relpath in self._TARGETS:
            source = _read_stripped(relpath)
            for literal in FORBIDDEN:
                self.assertNotIn(
                    literal,
                    source,
                    f"{relpath} contains forbidden literal "
                    f"'{literal}' outside of docstrings.",
                )

    def test_print_integration_detail_is_clean(self):
        # The body of print_integration_detail must be 100%
        # plugin-driven — stricter check that also bans bare 's3'
        # and 'bucket' substrings.
        body = _extract_function_body(
            'awscli/customizations/amplifygen3/integration/utils.py',
            'print_integration_detail',
        )
        for literal in FORBIDDEN + ['s3', 'bucket']:
            self.assertNotIn(
                literal,
                body,
                f"print_integration_detail contains forbidden "
                f"literal '{literal}' outside of docstrings.",
            )


if __name__ == '__main__':
    unittest.main()
