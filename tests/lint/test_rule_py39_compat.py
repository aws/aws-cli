# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import sys

import pytest
from lint.testing import check_snippet, lines_of, rule_hits

RULE = 'py39-compatible-syntax-and-apis'
PATH = 'awscli/customizations/foo.py'
PEP_701_PARSES = sys.version_info >= (3, 12)


def hits(src, path=PATH):
    return check_snippet(RULE, path, src, dedent=False)


# PEP 701 f-strings: rule hits on 3.12+, a parse-error on older Pythons.


@pytest.mark.parametrize(
    'src, message',
    [
        # PR 11089: a subscript with nested quotes inside an f-string.
        (
            'print(f"{d["key"]}")\n',
            'string reusing the enclosing f-string quote needs 3.12; use a '
            'local variable or the other quote',
        ),
        (
            "x = f'{f'{y}'}'\n",
            'f-string nested inside an f-string with the same quote needs '
            '3.12',
        ),
        (
            "x = f'{chr(10).join(a)}{\"\\n\".join(b)}'\n",
            'backslash inside an f-string expression needs 3.12',
        ),
        (
            "x = f'{a # comment\n}'\n",
            'comment inside an f-string expression needs 3.12',
        ),
        (
            "x = f'{a +\n b}'\n",
            'line break inside a single-quoted f-string expression needs '
            '3.12',
        ),
    ],
)
def test_pep_701_fstrings(src, message):
    vs = hits(src)
    if PEP_701_PARSES:
        assert [v.message for v in rule_hits(vs, RULE)] == [message]
    else:
        assert [v.rule for v in vs] == ['parse-error']


@pytest.mark.parametrize(
    'src',
    [
        "key = d['key']\nprint(f'{key}')\n",
        'print(f"{d[\'key\']}")\n',
        'x = f"""{d["key"]}"""\n',
        "x = f'{x!r:>{width}}'\n",
        "x = f'{f\"{y}\"}'\n",
        'x = f"""{a +\n b}"""\n',
        "x = rf'\\d{n}'\n",
    ],
)
def test_py39_fstrings(src):
    assert hits(src) == []


# Grammar newer than 3.9 that the 3.14 parser accepts.


@pytest.mark.parametrize(
    'src',
    [
        'match x:\n    case 1:\n        pass\n',
        'try:\n    pass\nexcept* ValueError:\n    pass\n',
        'type Alias = int\n',
    ],
)
def test_newer_grammar(src):
    vs = hits(src)
    if (
        sys.version_info >= (3, 12)
        or 'match' in src
        and sys.version_info
        >= (
            3,
            10,
        )
    ):
        msgs = [v.message for v in rule_hits(vs, RULE)]
        assert len(msgs) == 1
        assert msgs[0].startswith('not valid Python 3.9 syntax')
    else:
        assert vs


# Newer stdlib APIs (PR 10919: os.path.isjunction).


@pytest.mark.parametrize(
    'src, name',
    [
        ('import os\nos.path.isjunction(p)\n', 'os.path.isjunction'),
        ('from os.path import isjunction\n', 'os.path.isjunction'),
        ('import itertools\nitertools.pairwise(x)\n', 'itertools.pairwise'),
        ('from itertools import batched\n', 'itertools.batched'),
        ('import datetime\ndatetime.UTC\n', 'datetime.UTC'),
        ('from enum import StrEnum\n', 'enum.StrEnum'),
        ('from typing import Self\n', 'typing.Self'),
        ('from typing import TypeAlias\n', 'typing.TypeAlias'),
        ('import contextlib\ncontextlib.chdir(d)\n', 'contextlib.chdir'),
        ('import tomllib\n', 'tomllib'),
        ('from tomllib import loads\n', 'tomllib'),
        ('raise ExceptionGroup("x", [])\n', 'ExceptionGroup'),
    ],
)
def test_new_apis(src, name):
    msgs = [v.message for v in hits(src)]
    assert len(msgs) == 1
    assert msgs[0].startswith(f'`{name}` needs Python 3.')


def test_zip_strict():
    assert [v.message for v in hits('zip(a, b, strict=True)\n')] == [
        '`zip(..., strict=...)` needs Python 3.10'
    ]


@pytest.mark.parametrize(
    'src',
    [
        # The getattr form in amplifygen3/deploy/uploader.py.
        "isjunction = getattr(os.path, 'isjunction', None)\n",
        "if hasattr(os.path, 'isjunction'):\n    pass\n",
        'if sys.version_info >= (3, 12):\n    os.path.isjunction(p)\n',
        'try:\n    import tomllib\nexcept ImportError:\n    tomllib = None\n',
        'try:\n    from enum import StrEnum\n'
        'except (ImportError, AttributeError):\n    StrEnum = str\n',
        '# os.path.isjunction in a comment\n',
        "x = 'os.path.isjunction in a string'\n",
        'from typing_extensions import Self\n',
    ],
)
def test_guarded_or_not_code(src):
    assert hits(src) == []


# X | Y annotations evaluated at definition time.


@pytest.mark.parametrize(
    'src, line',
    [
        ('def f(x: int | None):\n    pass\n', 1),
        ('def f() -> str | None:\n    pass\n', 1),
        ('class C:\n    x: int | None = None\n', 2),
        ('x: dict[str, int | None] = {}\n', 1),
    ],
)
def test_runtime_union_annotations(src, line):
    vs = hits(src)
    assert lines_of(vs) == [line]
    assert vs[0].message == (
        '`X | Y` in an evaluated annotation needs Python 3.10'
    )


@pytest.mark.parametrize(
    'src',
    [
        'from __future__ import annotations\n\n'
        'def f(x: int | None):\n    pass\n',
        'def f(x: "int | None"):\n    pass\n',
        'def f(x: Optional[int]):\n    pass\n',
        # Local variable annotations are never evaluated.
        'def f():\n    y: int | None = None\n',
        'flags = A | B\n',
    ],
)
def test_union_annotations_fine(src):
    assert hits(src) == []


def test_enforced_on_whole_changed_file():
    src = 'from enum import StrEnum\nx = 1\n'
    vs = check_snippet(
        RULE, PATH, src, mode='diff', status='M', added_lines={2}
    )
    assert lines_of(vs) == [1]


def test_tests_and_scripts_are_in_scope():
    assert lines_of(hits('import tomllib\n', 'tests/unit/test_x.py')) == [1]
    assert lines_of(hits('import tomllib\n', 'scripts/foo.py')) == [1]
