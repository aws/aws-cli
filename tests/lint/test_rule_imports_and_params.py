# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Bad/good fixtures for the rules that port ruff checks ruff can't scope."""

import pytest
from lint.core import FileContext
from lint.engine import check_file, load_rules
from lint.testing import check_snippet, lines_of

UNUSED = 'unused-function-params'
IMPORTS = 'imports-at-top-unless-lazy'


def messages(vs):
    return [v.message for v in vs]


# unused-function-params ----------------------------------------------------


def test_arg001_unused_parameter_of_plain_function():
    vs = check_snippet(
        UNUSED,
        'awscli/customizations/x.py',
        '''\
        def maybe_prompt(session, parsed_globals, stream=None):
            return session.get_config_variable('region')
        ''',
    )
    assert messages(vs) == [
        'ARG001 parameter `stream` of `maybe_prompt` is never used'
    ]


@pytest.mark.parametrize(
    'source',
    [
        # Methods (ARG002) and calling-convention names are not checked.
        'class C:\n    def m(self, value):\n        return 1\n',
        'def handler(parsed_args, parsed_globals, **kwargs):\n    return 1\n',
        'def f(_ignored):\n    return 1\n',
        'def f(x):\n    raise NotImplementedError\n',
        'def f(x):\n    """Doc."""\n',
        'import abc\n@abc.abstractmethod\ndef f(x):\n    return 1\n',
        'def f(x):  # noqa: ARG001\n    return 1\n',
    ],
)
def test_unused_vars_good(source):
    assert check_snippet(UNUSED, 'awscli/x.py', source) == []


def test_unused_vars_skips_upstream_ports():
    rule = load_rules()[UNUSED]()
    assert not rule.applies_to('awscli/botocore/client.py')
    assert not rule.applies_to('awscli/s3transfer/manager.py')
    assert not rule.applies_to('tests/unit/test_x.py')


def test_unused_vars_diff_mode_only_reports_added_lines():
    source = '''\
    def old(x):
        return 1


    def new(y):
        return 1
    '''
    vs = check_snippet(
        UNUSED,
        'awscli/x.py',
        source,
        mode='diff',
        status='M',
        added_lines={5, 6},
    )
    assert messages(vs) == ['ARG001 parameter `y` of `new` is never used']


# imports-at-top-unless-lazy ------------------------------------------------


def test_imports_in_test_bodies_are_flagged():
    vs = check_snippet(
        IMPORTS,
        'tests/unit/customizations/test_x.py',
        '''\
        import os


        class TestX:
            from json import dumps

            def test_path(self):
                from pathlib import Path
                assert Path(os.sep)
        ''',
    )
    assert lines_of(vs) == [5, 8]
    assert vs[1].message.startswith('PLC0415 `from pathlib import Path`')


@pytest.mark.parametrize(
    'body',
    [
        'if sys.platform == "win32":\n        import winreg',
        'if is_windows:\n        import msvcrt',
        'try:\n        import yaml\n    except ImportError:\n        pass',
        'import importlib\n    importlib.reload(mod)',
        'import sys\n    sys.modules.pop("x")',
    ],
)
def test_guarded_imports_in_tests_are_allowed(body):
    source = f'import sys\n\n\ndef test_x():\n    {body}\n'
    assert check_snippet(IMPORTS, 'tests/unit/test_x.py', source) == []


def test_windows_only_helper_may_import_lazily():
    source = 'def _as_windows():\n    import ntpath\n    return ntpath\n'
    assert check_snippet(IMPORTS, 'tests/unit/test_x.py', source) == []


def test_awscli_lazy_import_already_at_top_is_redundant():
    vs = check_snippet(
        IMPORTS,
        'awscli/customizations/logs/ui.py',
        '''\
        from prompt_toolkit.layout import Layout

        from awscli.customizations.s3 import utils
        from awscli.customizations.exceptions import ParamValidationError


        def run():
            from prompt_toolkit.application import Application
            from awscli.customizations.s3 import utils
            from awscli.customizations.exceptions import ConfigurationError
            return Application, Layout, utils, ConfigurationError
        ''',
    )
    assert [v.line for v in vs] == [8, 9, 10]
    assert 'package `prompt_toolkit`' in vs[0].message
    assert 'already imported at module level' in vs[1].message
    assert '`awscli.customizations.exceptions` is already' in vs[2].message


def test_awscli_deliberate_lazy_imports_are_allowed():
    source = '''\
    from awscli.customizations.commands import BasicCommand


    def _run_main():
        import prompt_toolkit
        from awscli.customizations.s3.utils import split_s3_bucket_key
        return prompt_toolkit, split_s3_bucket_key
    '''
    vs = check_snippet(IMPORTS, 'awscli/customizations/x.py', source)
    assert vs == []


def test_awscli_submodule_import_is_a_cycle_break(tmp_path):
    pkg = tmp_path / 'awscli' / 'pkg'
    pkg.mkdir(parents=True)
    (pkg / 'run.py').write_text('')
    source = (
        'from awscli.pkg import other\n\n\n'
        'def f():\n    from awscli.pkg import run\n    return run, other\n'
    )
    rules = load_rules()
    ctx = FileContext('awscli/pkg/x.py', source, root=str(tmp_path))
    assert check_file(ctx, [rules[IMPORTS]()], set(rules)) == []
