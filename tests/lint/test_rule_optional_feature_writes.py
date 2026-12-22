# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet, lines_of

RULE = 'optional-feature-fs-writes-fail-soft'
PATH = 'awscli/customizations/history/__init__.py'

# attach_history_handler on the current tree (critique section 35).
HISTORY_HANDLER = '''\
def attach_history_handler(session, parsed_args, **kwargs):
    if _should_enable_cli_history(session, parsed_args):
        history_filename = os.environ.get(
            HISTORY_FILENAME_ENV_VAR, DEFAULT_HISTORY_FILENAME
        )
        if not os.path.isdir(os.path.dirname(history_filename)):
            os.makedirs(os.path.dirname(history_filename))

        try:
            connection = DatabaseConnection(history_filename)
        except Exception as e:
            LOG.debug('Unable to open history database: %s', e)
            return
'''


def test_flags_the_history_handler():
    vs = check_snippet(RULE, PATH, HISTORY_HANDLER, dedent=False)
    assert lines_of(vs) == [7]
    assert vs[0].message == (
        'os.makedirs in an optional feature is not inside try/except OSError'
    )


@pytest.mark.parametrize(
    'body',
    [
        'os.mkdir(d)',
        'Path(d).mkdir(parents=True, exist_ok=True)',
        "open(p, 'w')",
        "compat_open(p, mode='a')",
        "io.open(p, 'r+')",
        "open(p, 'xb')",
    ],
)
def test_bad_writes(body):
    src = f'def f(p, d):\n    {body}\n'
    vs = check_snippet(RULE, 'awscli/telemetry.py', src, dedent=False)
    assert lines_of(vs) == [2]


@pytest.mark.parametrize(
    'src',
    [
        # The fix.
        '''\
        def attach(history_filename):
            try:
                os.makedirs(os.path.dirname(history_filename), exist_ok=True)
                connection = DatabaseConnection(history_filename)
            except Exception as e:
                LOG.debug('Unable to open history database: %s', e)
                return
        ''',
        '''\
        def f(p):
            try:
                with open(p, 'w') as f:
                    f.write('x')
            except (IOError, OSError):
                pass
        ''',
        '''\
        def f(p):
            try:
                os.makedirs(p)
            except:
                pass
        ''',
        # Reads are fine.
        "def f(p):\n    open(p)\n    open(p, 'rb')\n",
        # Methods run under the caller's try.
        '''\
        class DatabaseConnection:
            def __init__(self, path):
                os.makedirs(path, exist_ok=True)
        ''',
    ],
)
def test_good(src):
    assert check_snippet(RULE, 'awscli/autoprompt/history.py', src) == []


def test_handler_not_catching_oserror():
    src = '''\
        def f(p):
            try:
                os.makedirs(p)
            except ValueError:
                pass
        '''
    assert lines_of(check_snippet(RULE, PATH, src)) == [3]


def test_diff_only():
    vs = check_snippet(
        RULE,
        PATH,
        HISTORY_HANDLER,
        mode='diff',
        status='M',
        added_lines={10},
        dedent=False,
    )
    assert vs == []
