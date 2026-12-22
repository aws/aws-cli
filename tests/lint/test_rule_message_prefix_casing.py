# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet, lines_of

RULE = 'user-message-prefix-casing'
PATH = 'awscli/customizations/credential_daemon/storage/lines.py'

# The PR 11004 hunk.
PR_11004 = '''\
REDIRECT_PORT_FILES_NOTE = (
    "note: The {daemon} can't listen on port {port}, so this sign-in uses "
    'the files.'
)
'''


def test_flags_the_pr_11004_constant():
    vs = check_snippet(RULE, PATH, PR_11004, dedent=False)
    assert lines_of(vs) == [2]
    assert vs[0].message == (
        'message starts with lowercase "note:"; use "Note:"'
    )


@pytest.mark.parametrize(
    'src',
    [
        "uni_print('note: the daemon is not running\\n', sys.stderr)\n",
        "msg = f'note: {name} is ignored'\n",
        "msg = '  note: indented'\n",
        "msg = 'Stored.\\nnote: the old key stays'\n",
        "msg = f'Stored {x}.\\nnote: the old key stays'\n",
    ],
)
def test_bad(src):
    assert lines_of(check_snippet(RULE, PATH, src, dedent=False)) == [1]


@pytest.mark.parametrize(
    'src',
    [
        "uni_print('Note: the daemon is not running\\n', sys.stderr)\n",
        "msg = 'warning: lowercase warning keeps its convention'\n",
        "msg = 'a footnote: is not a prefix'\n",
        "msg = 'note:no-space'\n",
        "msg = f'{x} note: in the middle'\n",
        '"""note: a module docstring."""\n',
        'def f():\n    """note: a docstring."""\n',
        "class C:\n    '''note: a class docstring.'''\n",
    ],
)
def test_good(src):
    assert check_snippet(RULE, PATH, src, dedent=False) == []


def test_diff_only():
    src = "A = 'note: a'\nB = 'note: b'\n"
    vs = check_snippet(
        RULE, PATH, src, mode='diff', status='M', added_lines={2}
    )
    assert lines_of(vs) == [2]
