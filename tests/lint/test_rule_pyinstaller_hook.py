# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.core import FileContext
from lint.engine import META_RULES, check_file, load_rules
from lint.testing import check_snippet, lines_of

RULE = 'pyinstaller-hook-references-resolve'
PATH = 'exe/pyinstaller/hook-awscli.py'


@pytest.fixture
def tree(tmp_path):
    for rel in (
        'awscli/__init__.py',
        'awscli/plugin.py',
        'awscli/handlers_registry.py',
        'awscli/customizations/__init__.py',
        'awscli/customizations/s3/__init__.py',
        # A port's file does not satisfy a comment in hook-awscli.py.
        'awscli/botocore/handlers.py',
    ):
        full = tmp_path / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text('')
    (tmp_path / 'exe' / 'pyinstaller').mkdir(parents=True)
    return tmp_path


def lint_hook(root, source, **kwargs):
    rules = load_rules()
    ctx = FileContext(PATH, source, root=str(root), **kwargs)
    selected = [rules[RULE]()] + [rules[m]() for m in META_RULES]
    return check_file(ctx, selected, set(rules))


GOOD = '''\
hiddenimports = [
    'docutils',
    'awscli.customizations.s3',
    'awscli.plugin',
]
# plugin.py uses importlib.import_module; see handlers_registry.py.
'''


def test_good_hook(tree):
    assert lint_hook(tree, GOOD) == []


def test_pr_10363_removed_module_and_pr_10356_stale_comment(tree):
    source = (
        "hiddenimports = ['awscli.handlers_old', 'awscli.plugin']\n"
        '# handlers.py uses importlib.import_module at runtime\n'
        "x = 'awscli.customizations.gone'\n"
    )
    vs = lint_hook(tree, source)
    assert lines_of(vs) == [1, 2, 3]
    assert 'awscli.handlers_old' in vs[0].message
    assert 'handlers.py' in vs[1].message


def test_removed_stdlib_hidden_import_is_a_warning_on_added_lines():
    source = (
        "hiddenimports = [\n    'httplib',\n    'pipes',\n    'json',\n]\n"
    )
    vs = check_snippet(RULE, PATH, source, dedent=False)
    assert lines_of(vs) == [2, 3]
    assert {v.severity for v in vs} == {'warning'}
    vs = check_snippet(
        RULE,
        PATH,
        source,
        dedent=False,
        mode='diff',
        status='M',
        added_lines={4},
    )
    assert vs == []


def test_whole_hook_checked_when_touched(tree):
    source = "hiddenimports = ['awscli.nope']\nX = 1\n"
    vs = lint_hook(tree, source, status='M', added_lines={2}, diff_mode=True)
    assert lines_of(vs) == [1]


def test_suppression(tree):
    source = (
        "hiddenimports = ['awscli.generated']  "
        '# lint: allow pyinstaller-hook-references-resolve -- built at '
        'package time\n'
    )
    assert lint_hook(tree, source) == []


def test_port_hook_resolves_files_in_the_port(tree):
    rules = load_rules()
    ctx = FileContext(
        'exe/pyinstaller/hook-botocore.py',
        '# handlers.py registers the event handlers\n',
        root=str(tree),
    )
    selected = [rules[RULE]()] + [rules[m]() for m in META_RULES]
    assert check_file(ctx, selected, set(rules)) == []
