# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet, lines_of

RULE = 'boolean-env-uses-ensure-boolean'
PY = 'awscli/customizations/foo.py'


@pytest.mark.parametrize(
    'expr',
    [
        "os.environ.get('AWS_CLI_X', '').lower() in ('1', 'yes', 'true')",
        "os.environ.get('AWS_CLI_X') == '1'",
        "os.getenv('AWS_CLI_X', 'false').strip().lower() == 'true'",
        "os.environ['AWS_CLI_X'] != 'TRUE'",
        "'yes' == os.environ.get('AWS_CLI_X')",
        "environ.get('AWS_CLI_X') in {'on', 'off'}",
        "os.environ.get(ENV_VAR) in ['1', 'True']",
    ],
)
def test_bad_python(expr):
    src = f"""\
        import os
        from os import environ

        ENV_VAR = 'AWS_CLI_SKIP'

        if {expr}:
            pass
        """
    vs = check_snippet(RULE, PY, src)
    assert lines_of(vs) == [6]


def test_name_assigned_from_env_in_same_function():
    vs = check_snippet(
        RULE,
        PY,
        """\
        import os

        def skip_wait():
            raw = os.environ.get('AWS_SKIP_WAIT', '')
            return raw.lower() in ('1', 'true')
        """,
    )
    assert lines_of(vs) == [5]
    assert 'AWS_SKIP_WAIT' in vs[0].message


@pytest.mark.parametrize(
    'src',
    [
        # Uses the helper.
        "x = ensure_boolean(os.environ.get('AWS_CLI_X', 'false'))\n",
        # External conventions are not AWS_* variables.
        "x = os.environ.get('PYTHONUTF8') == '1'\n",
        "x = os.environ.get('CI') == 'true'\n",
        # Not a boolean comparison.
        "x = os.environ.get('AWS_PROFILE') == 'default'\n",
        "x = os.environ.get('AWS_CLI_X') in ('json', 'text')\n",
        # A name not read from the environment.
        "raw = get_value()\nx = raw == 'true'\n",
    ],
)
def test_good_python(src):
    assert check_snippet(RULE, PY, 'import os\n' + src, dedent=False) == []


def test_name_from_another_function_is_not_tracked():
    src = """\
        import os

        def a():
            raw = os.environ.get('AWS_X')

        def b(raw):
            return raw == 'true'
        """
    assert check_snippet(RULE, PY, src) == []


# Shell and PowerShell (the PR 10672 evidence) ------------------------------

PR_10672_SHELL = '''\
#!/bin/sh
case "${AWS_CLI_INSTALL_SKIP_SIGNATURE_VERIFICATION:-}" in
  1 | true | TRUE | yes | YES) ARG_SKIP_VERIFY=1 ;;
esac
'''


def test_flags_the_pr_10672_case_arm():
    vs = check_snippet(
        RULE, 'scripts/install-v2/install.sh', PR_10672_SHELL, dedent=False
    )
    assert lines_of(vs) == [3]
    assert '1, yes' in vs[0].message


@pytest.mark.parametrize(
    'arm',
    [
        '  true) ARG_SKIP_VERIFY=1 ;;',
        '  true | TRUE | True) ARG_SKIP_VERIFY=1 ;;',
        '  --version) shift ;;',
        '  linux | darwin) ;;',
        '  *) ;;',
    ],
)
def test_good_shell(arm):
    src = f'case "$x" in\n{arm}\nesac\n'
    assert check_snippet(RULE, 'scripts/install-v2/install.sh', src) == []


def test_powershell():
    bad = (
        "if ($env:AWS_CLI_INSTALL_SKIP_SIGNATURE_VERIFICATION -in "
        "@('1', 'true', 'yes')) {}\n"
    )
    good = (
        "if ($env:AWS_CLI_INSTALL_SKIP_SIGNATURE_VERIFICATION -ieq 'true') "
        "{}\n# -eq '1' in a comment\n"
    )
    path = 'scripts/install-v2/install.ps1'
    assert lines_of(check_snippet(RULE, path, bad)) == [1]
    assert check_snippet(RULE, path, good) == []


def test_diff_only_added_lines():
    src = """\
        import os
        A = os.environ.get('AWS_A') == '1'
        B = os.environ.get('AWS_B') == '1'
        """
    vs = check_snippet(RULE, PY, src, mode='diff', status='M', added_lines={3})
    assert lines_of(vs) == [3]


def test_suppression():
    src = (
        "import os\n"
        "A = os.environ.get('AWS_A') == '1'  "
        "# lint: allow boolean-env-uses-ensure-boolean -- documented value\n"
    )
    assert check_snippet(RULE, PY, src, dedent=False) == []
