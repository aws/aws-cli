# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import re

from lint.core import AstRule, register

_SUFFIX_IN_RE = re.compile(
    r'amazonaws\.com|amazonaws\.eu|amazonwebservices\.com'
)
_SUFFIX_FULL_RE = re.compile(
    r'\.?(?:amazonaws\.com(?:\.cn)?|amazonaws\.eu|amazonwebservices\.com)'
)
# A module that reads the partition data is deriving suffixes properly.
_PARTITION_DATA_RE = re.compile(
    r'partitions\.json|dnsSuffix|_get_dns_suffixes'
)
# Suffix families of the different partitions; a literal allowlist that
# covers at least three of them is an explicit all-partition list.
_PARTITION_FAMILIES = (
    ('aws-cn', re.compile(r'amazonaws\.com\.cn|amazonwebservices\.com\.cn')),
    ('aws-eusc', re.compile(r'amazonaws\.eu|amazonwebservices\.eu')),
    ('aws-iso', re.compile(r'c2s\.ic\.gov|sc2s\.sgov\.gov|cloud\.adc-e\.uk')),
    ('aws-us-gov', re.compile(r'us-gov|amazonaws-us-gov\.com')),
    (
        'aws',
        re.compile(r'amazonaws\.com(?!\.cn)|amazonwebservices\.com(?!\.)'),
    ),
)


def _str_constants(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.JoinedStr):
        # f'.{region}.amazonaws.com': the literal parts, placeholders as '*'.
        return [
            ''.join(
                v.value if isinstance(v, ast.Constant) else '*'
                for v in node.values
            )
        ]
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        out = []
        for elt in node.elts:
            out.extend(_str_constants(elt))
        return out
    return []


def _module_constants(tree):
    """{name: Assign} for module-level ``NAME = (<str literals>)``."""
    out = {}
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and isinstance(stmt.value, (ast.Tuple, ast.List, ast.Set))
            and _str_constants(stmt.value)
        ):
            out[stmt.targets[0].id] = stmt
    return out


def _touched_element(ctx, assign):
    """The element of a literal list on an added line (else the
    assignment), so a diff that edits the list is reported there."""
    for elt in assign.value.elts:
        if ctx.is_added(elt.lineno):
            return elt
    return assign


def _loop_aliases(tree, constants):
    """{loop_var: Assign} for ``for s in CONST`` loops and comprehensions,
    so ``host.endswith(s)`` is checked against CONST's literals."""
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.For, ast.comprehension)):
            if (
                isinstance(node.target, ast.Name)
                and isinstance(node.iter, ast.Name)
                and node.iter.id in constants
            ):
                out[node.target.id] = constants[node.iter.id]
    return out


def _partitions_covered(values):
    covered = set()
    for value in values:
        for name, regex in _PARTITION_FAMILIES:
            if regex.search(value):
                covered.add(name)
                break
    return covered


@register
class NoHardcodedPartitionDnsSuffix(AstRule):
    id = 'no-hardcoded-partition-dns-suffix-host-check'
    title = (
        'Host checks in customizations derive DNS suffixes from partition '
        'data, not amazonaws.com literals'
    )
    rationale = (
        "A literal 'amazonaws.com' in endswith/startswith/in host checks "
        'breaks the China, EUSC and GovCloud partitions. The same bug was '
        'fixed four times in a year: SSO start URLs for China and EUSC '
        '(PR 10465, then 2.36.1 and 2.36.4) and the CodeCommit credential '
        'helper (PR 10916, then PR 10923, which derived the suffixes from '
        'partitions.json dnsSuffix). Diff-only, so the documented legacy '
        'S3-origin check in cloudfront/arguments.py is not enforced.'
    )
    evidence_prs = (10465, 10916, 10923)
    scope = ('awscli/customizations/**/*.py',)
    diff_only = True
    diff_scope = 'lines'
    fix = (
        "derive suffixes from the partition data ('dnsSuffix' in "
        'partitions.json), e.g. a _get_dns_suffixes() helper'
    )

    def check(self, ctx):
        if _PARTITION_DATA_RE.search(ctx.text):
            return
        tree = ctx.tree
        constants = _module_constants(tree)
        constants.update(_loop_aliases(tree, constants))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ('endswith', 'startswith')
            ):
                values = []
                where = node
                for arg in node.args:
                    found = _str_constants(arg)
                    if not found and isinstance(arg, ast.Name):
                        assign = constants.get(arg.id)
                        if assign is not None:
                            found = _str_constants(assign.value)
                            # Point at the literal list when the change
                            # touched it rather than the call.
                            if not ctx.is_added(node.lineno):
                                where = _touched_element(ctx, assign)
                    values.extend(found)
                hits = [v for v in values if _SUFFIX_IN_RE.search(v)]
                if not hits:
                    continue
                covered = _partitions_covered(values)
                if len(covered) >= 3:
                    continue
                yield ctx.violation(
                    where,
                    f'host check `.{node.func.attr}()` hard-codes '
                    f'{hits[0]!r} and covers only '
                    f'{", ".join(sorted(covered))}',
                )
            elif isinstance(node, ast.Compare):
                left = node.left
                if not (
                    isinstance(left, ast.Constant)
                    and isinstance(left.value, str)
                    and _SUFFIX_FULL_RE.fullmatch(left.value)
                ):
                    continue
                if any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
                    yield ctx.violation(
                        node,
                        f'host check `{left.value!r} in ...` matches one '
                        'partition only',
                    )
