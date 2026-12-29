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
import pytest
from review_checks.engine import load_rules
from review_checks.testing import check_snippet

RULE = 'user-message-capitalization'
PATH = 'awscli/customizations/mod.py'


def locations(text, path=PATH):
    return [
        (v.line, v.col, v.rule_id) for v in check_snippet(RULE, path, text)
    ]


@pytest.mark.parametrize(
    'text, expected',
    [
        ("msg = \"note: The daemon can't listen on port 80\"\n", [(1, 7)]),
        ("msg = 'note:'\n", [(1, 7)]),
        ("msg = '  note: indented'\n", [(1, 7)]),
        ("msg = '\\nnote: after a newline'\n", [(1, 7)]),
        ("msg = 'Done.\\n\\tnote: tab indented'\n", [(1, 7)]),
        ("msg = f'note: {name} was kept'\n", [(1, 7)]),
        ("msg = f'{name}\\nnote: kept'\n", [(1, 7)]),
        ("msg = f'{a} b\\nnote: kept'\n", [(1, 7)]),
        # A later line of a triple-quoted string.
        ('msg = """Done.\nnote: kept\n"""\n', [(1, 7)]),
        # Implicit concatenation is one literal, reported at its start.
        ("msg = (\n    'Done.\\n'\n    'note: kept'\n)\n", [(2, 5)]),
        ("print('note: x')\nprint('note: y')\n", [(1, 7), (2, 7)]),
        ("NOTE = (\n    \"note: The {daemon} can't listen\"\n)\n", [(2, 5)]),
    ],
)
def test_flagged(text, expected):
    assert locations(text) == [(line, col, RULE) for line, col in expected]


@pytest.mark.parametrize(
    'text',
    [
        "msg = 'Note: The daemon cannot listen on port 80'\n",
        "msg = 'NOTE: shouting is not this rule'\n",
        "msg = '.. note::'\n",
        "msg = 'note::'\n",
        # Not at the start of the string or of a line.
        "msg = 'a note: inline'\n",
        "msg = 'Footnote: x'\n",
        "msg = '(note: x)'\n",
        "msg = f'{prefix}note: x'\n",
        "msg = f'{a}{b} note: x'\n",
        "msg = 'notes: x'\n",
        "msg = 'note x'\n",
        # Other prefixes keep their existing casing.
        "msg = 'warning: Skipping file'\n",
        # Comments, docstrings and other bare strings are never printed.
        "x = 1  # note: a comment\n",
        '"""note: a module docstring."""\n',
        'def f():\n    """note: a docstring."""\n',
        'class C:\n    """\n    note: a docstring line.\n    """\n',
        "def f():\n    f'note: {x}'\n",
        # Bytes are not messages.
        "msg = b'note: x'\n",
        '',
    ],
)
def test_allowed(text):
    assert locations(text) == []


def test_suppressed():
    text = (
        "msg = 'note: kept for compatibility'  "
        '# review-check: allow user-message-capitalization -- printed as is\n'
    )
    assert locations(text) == []


def test_suppressed_on_previous_line():
    text = (
        '# review-check: allow user-message-capitalization -- parser input\n'
        "PREFIX = 'note:'\n"
    )
    assert locations(text) == []


def test_unused_suppression_is_reported():
    text = (
        '# review-check: allow user-message-capitalization -- stale\n'
        "PREFIX = 'Note:'\n"
    )
    assert [v.rule_id for v in check_snippet(RULE, PATH, text)] == [
        'unused-suppression'
    ]


@pytest.mark.parametrize(
    'path, applies',
    [
        ('awscli/customizations/mod.py', True),
        ('awscli/clidriver.py', True),
        ('awscli/botocore/client.py', False),
        ('awscli/s3transfer/manager.py', False),
        ('tests/unit/test_mod.py', False),
        ('scripts/mod.py', False),
        ('awscli/examples/s3/cp.rst', False),
    ],
)
def test_scope(path, applies):
    assert load_rules()[RULE]().applies_to(path) is applies


def test_metadata():
    rule = load_rules()[RULE]
    assert rule.python


def test_message_names_the_label():
    (violation,) = check_snippet(RULE, PATH, "msg = 'note: x'\n")
    assert violation.message == (
        'capitalize "note:" as "Note:" in user messages'
    )


@pytest.mark.parametrize(
    'text, label',
    [('tip: x', 'tip'), ('Done.\n  note: x', 'note'), ('Tip: x', None)],
)
def test_label_regex_takes_more_labels(text, label):
    from review_checks.rules.user_message_capitalization import label_regex

    match = label_regex(('note', 'tip')).search(text)
    assert (match and match.group(1)) == label
