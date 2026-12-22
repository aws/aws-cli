# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.engine import load_rules
from lint.testing import check_snippet, lines_of

RULE = 'tests-no-sleep-synchronization'
PATH = 'tests/functional/credential_daemon/test_client.py'


def check(source, path=PATH, **kw):
    return check_snippet(RULE, path, source, **kw)


def test_pr_11110_sleep_before_checking_received():
    source = '''\
    import time


    class TestCall:
        def test_late_answer(self, sock_dir):
            def answer(progress):
                # Simulated slow work in a callback is fine.
                time.sleep(0.35)

            error = call(on_progress=answer, timeout=0.3)
            assert error.code == 'AUTH_TIMEOUT'
            time.sleep(0.2)
            assert received == []
    '''
    vs = check(source)
    assert [(v.line, v.message) for v in vs] == [
        (12, '`time.sleep(0.2)` used to synchronize in `test_late_answer`')
    ]


@pytest.mark.parametrize(
    'source',
    [
        'import time\ndef test_a():\n    time.sleep(1)\n',
        'from time import sleep\ndef test_a():\n    sleep(0.1)\n',
        'from time import sleep as nap\ndef test_a():\n    nap(0.1)\n',
        # A named constant is just as racy.
        'import time\ndef test_a():\n    time.sleep(PAST_DEADLINE)\n',
        'import time\nclass T:\n    def setUp(self):\n        time.sleep(1)\n',
        'import time\nclass T:\n    def setup_method(self):\n'
        '        time.sleep(1)\n',
        'import time\nasync def test_a():\n    time.sleep(1)\n',
        'import time\ndef test_a():\n    for _ in range(3):\n'
        '        if x:\n            time.sleep(1)\n',
    ],
)
def test_bad(source):
    assert check(source)


@pytest.mark.parametrize(
    'source',
    [
        'import time\ndef helper():\n    time.sleep(1)\n',
        'import time\ndef test_a():\n    f = lambda: time.sleep(1)\n',
        'import time\ndef test_a():\n    mock.side_effect = '
        'lambda *a: time.sleep(0.1)\n',
        'import time\ndef test_a():\n    def slow():\n'
        '        time.sleep(0.1)\n',
        'import asyncio\nasync def test_a():\n    await asyncio.sleep(0)\n',
        'def test_a(sleep):\n    sleep(1)\n',
        'import time\ndef test_a(thread):\n    thread.join(timeout=5)\n',
    ],
)
def test_good(source):
    assert check(source) == []


def test_integration_tests_are_out_of_scope():
    rule = load_rules()[RULE]()
    assert not rule.applies_to('tests/integration/test_cli.py')
    assert rule.applies_to('tests/unit/test_x.py')


def test_suppression_with_reason():
    source = '''\
    import time


    def test_stress():
        # lint: allow tests-no-sleep-synchronization -- stress duration
        time.sleep(3)
    '''
    assert check(source, 'tests/functional/botocore/test_bucket.py') == []


def test_diff_mode_only_added_lines():
    source = (
        'import time\ndef test_a():\n    time.sleep(1)\n    time.sleep(2)\n'
    )
    vs = check(source, mode='diff', status='M', added_lines={4})
    assert lines_of(vs) == [4]
