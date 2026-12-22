# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.astutil import FUNCTION_NODES, parent_map
from lint.core import AstRule, register
from lint.rules._shared_ast import dotted_name, enclosing

SETUP_NAMES = frozenset(('setUp', 'setup_method'))


def _sleep_aliases(tree):
    """Local names bound to time.sleep by ``from time import sleep``."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == 'time':
            for alias in node.names:
                if alias.name == 'sleep':
                    names.add(alias.asname or alias.name)
    return names


def _is_test_body(func):
    return func.name.startswith('test_') or func.name in SETUP_NAMES


@register
class NoSleepSynchronizationInTests(AstRule):
    id = 'tests-no-sleep-synchronization'
    title = (
        'Test bodies do not synchronize with time.sleep; join threads, '
        'wait on events or use waiters'
    )
    rationale = (
        'Sleep-based waits hide failures and flake on slow runners. In PR '
        '11110 the reviewer asked to "join the daemon thread instead of '
        '`time.sleep(0.2)` before checking `received`"; in PR 11154 '
        'sleeps tied to a 0.3s deadline broke on macOS runner stalls; in '
        'PR 10765 `time.sleep(5)` was replaced by a bucket_exists waiter. '
        'Only sleeps directly in a test_*/setUp/setup_method body are '
        'flagged: sleeps in nested callbacks or fakes that simulate slow '
        'work are fine. A named constant is as racy as a literal, so it '
        'is not exempt. tests/integration (AWS eventual consistency) is '
        'out of scope.'
    )
    evidence_prs = (11110, 11154, 10765)
    scope = ('tests/unit/**/*.py', 'tests/functional/**/*.py')
    diff_only = True
    diff_scope = 'lines'
    fix = (
        'join the thread, wait on a threading.Event/Condition with a '
        'timeout, or poll a condition with a deadline'
    )

    def check(self, ctx):
        tree = ctx.tree
        aliases = _sleep_aliases(tree)
        parents = None
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = dotted_name(node.func)
            if name != 'time.sleep' and name not in aliases:
                continue
            if parents is None:
                parents = parent_map(tree)
            func = enclosing(node, parents, FUNCTION_NODES + (ast.Lambda,))
            if not isinstance(func, FUNCTION_NODES) or not _is_test_body(func):
                continue
            arg = ast.unparse(node.args[0]) if node.args else ''
            yield ctx.violation(
                node,
                f'`{name}({arg})` used to synchronize in `{func.name}`',
            )
