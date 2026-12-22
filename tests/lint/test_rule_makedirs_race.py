# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet, lines_of

RULE = 'makedirs-no-check-then-create'
PATH = 'awscli/customizations/configure/writer.py'

# JSONFileCache before PR 10789.
PR_10789_BEFORE = '''\
import os


class JSONFileCache:
    def __setitem__(self, cache_key, value):
        full_key = self._convert_cache_key(cache_key)
        if not os.path.isdir(self._working_dir):
            os.makedirs(self._working_dir)
'''


def test_flags_the_pr_10789_code():
    vs = check_snippet(
        RULE, 'awscli/botocore/utils.py', PR_10789_BEFORE, dedent=False
    )
    assert lines_of(vs) == [8]
    assert vs[0].message == (
        'os.makedirs guarded by `not os.path.isdir(self._working_dir)` '
        'races with concurrent processes'
    )


@pytest.mark.parametrize(
    'src',
    [
        '''\
        if not os.path.exists(d):
            os.makedirs(d)
        ''',
        '''\
        if not os.path.isdir(os.path.dirname(fn)):
            os.makedirs(os.path.dirname(fn), exist_ok=False)
        ''',
        '''\
        if x:
            pass
        elif not os.path.exists(d):
            os.makedirs(d, 0o700)
        ''',
        '''\
        def f(d):
            if not isdir(d):
                makedirs(d)
        ''',
    ],
)
def test_bad(src):
    assert len(check_snippet(RULE, PATH, src)) == 1


@pytest.mark.parametrize(
    'src',
    [
        'os.makedirs(d, exist_ok=True)\n',
        '''\
        if not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        ''',
        '''\
        if not os.path.isdir(d):
            os.makedirs(d, 0o700, True)
        ''',
        # The race is handled.
        '''\
        if not os.path.isdir(d):
            try:
                os.makedirs(d)
            except FileExistsError:
                pass
        ''',
        '''\
        try:
            if not os.path.isdir(d):
                os.makedirs(d)
        except OSError:
            pass
        ''',
        # Other guards are not check-then-create.
        '''\
        if create_dirs:
            os.makedirs(d)
        ''',
        '''\
        if not os.path.isdir(d):
            log('creating')
        else:
            os.makedirs(d)
        ''',
        # The nearest If decides.
        '''\
        if not os.path.isdir(d):
            if really:
                os.makedirs(d)
        ''',
    ],
)
def test_good(src):
    assert check_snippet(RULE, PATH, src) == []


def test_diff_only_added_lines():
    src = '''\
        if not os.path.isdir(a):
            os.makedirs(a)
        if not os.path.isdir(b):
            os.makedirs(b)
        '''
    vs = check_snippet(
        RULE, PATH, src, mode='diff', status='M', added_lines={3, 4}
    )
    assert lines_of(vs) == [4]


def test_excluded_paths():
    with pytest.raises(AssertionError):
        check_snippet(RULE, 'awscli/testutils.py', 'x = 1\n')
