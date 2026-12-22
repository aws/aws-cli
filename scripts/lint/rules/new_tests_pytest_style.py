# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import re

from lint.core import AstRule, glob_match, register
from lint.rules._shared_ast import last_name

# Shared harness bases that wire up the CLI driver, help output or the
# s3 integration fixtures.  Subclassing them is still the house style.
HARNESS_BASES = frozenset(
    (
        'BaseAWSCommandParamsTest',
        'BaseAWSHelpOutputTest',
        'BaseCLIDriverTest',
        'BaseS3CLICommand',
        'BaseAWSPreviewCommandParamsTest',
    )
)
UPSTREAM_PORT_RE = re.compile(r'#\s*upstream-port\b')
BLACKBOX_GLOB = 'tests/blackbox/**'


def _testcase_classes(tree):
    """Names of classes defined in ``tree`` that derive (transitively,
    through classes of the same file) from TestCase."""
    classes = {
        n.name: n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)
    }
    memo = {}

    def derives(name, seen):
        if name in memo:
            return memo[name]
        if name in seen or name not in classes:
            return False
        seen = seen | {name}
        result = False
        for base in classes[name].bases:
            base_name = last_name(base)
            if base_name in HARNESS_BASES:
                continue
            if base_name == 'TestCase' or derives(base_name, seen):
                result = True
                break
        memo[name] = result
        return result

    return {name for name in classes if derives(name, frozenset())}


@register
class NewTestsPytestStyle(AstRule):
    id = 'new-tests-pytest-style'
    title = (
        'New test classes do not subclass unittest.TestCase; tests/blackbox '
        'uses module-level test functions'
    )
    rationale = (
        'Reviewers asked for pytest instead of unittest in new code even '
        'when the file already uses unittest: "Don\'t use unittest for new '
        'classes, prefer PyTest" (PR 10013, '
        '`+class TestHistoryDriverPermissions(unittest.TestCase)`), "Use '
        'pytest for net new test cases" (PR 10299, tests/unit/botocore), '
        'and for tests/blackbox "we should just move the tests out of '
        'classes moving forward" (PR 10591). Verbatim upstream botocore or '
        's3transfer ports may keep unittest (PR 10808) by adding a '
        'file-level `# upstream-port` comment. Classes moved by a refactor '
        'count as added and need `# lint: allow new-tests-pytest-style -- '
        'moved`.'
    )
    evidence_prs = (10013, 10299, 10808, 10591)
    scope = ('tests/**/*.py',)
    diff_only = True
    diff_scope = 'lines'
    fix = 'write module-level `def test_...()` functions with pytest fixtures'

    def check(self, ctx):
        tree = ctx.tree
        upstream_port = any(
            UPSTREAM_PORT_RE.search(text) for _, text in ctx.comments.values()
        )
        blackbox = glob_match(ctx.path, BLACKBOX_GLOB)
        derived = set() if upstream_port else _testcase_classes(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            if node.name in derived:
                yield ctx.violation(
                    node,
                    f'new test class `{node.name}` subclasses '
                    'unittest.TestCase',
                    key=f'testcase:{node.name}',
                )
            elif blackbox and node.name.startswith('Test'):
                yield ctx.violation(
                    node,
                    f'test class `{node.name}` in tests/blackbox; use '
                    'module-level test functions',
                    key=f'blackbox-class:{node.name}',
                )
