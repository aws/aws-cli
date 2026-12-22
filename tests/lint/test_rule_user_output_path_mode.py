# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet, lines_of

RULE = 'user-output-path-no-mode-change'

# awscli/customizations/s3events.py as PR 10196 changed it (reverted by
# PR 10215 because it changed /dev/null's mode).
PR_10196_S3EVENTS = '''\
import os

from awscli.arguments import CustomArgument


class S3SelectStreamOutputArgument(CustomArgument):
    def add_to_params(self, parameters, value):
        self._output_file = value

    def save_file(self, parsed, **kwargs):
        fd = os.open(
            self._output_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
        )
        os.chmod(self._output_file, 0o600)
        with os.fdopen(fd, 'wb') as fp:
            fp.write(b'')
'''


def check(source, path='awscli/customizations/s3events.py', **kw):
    return check_snippet(RULE, path, source, **kw)


def test_pr_10196_os_open_mode_and_chmod():
    vs = check(PR_10196_S3EVENTS)
    assert [(v.line, v.message) for v in vs] == [
        (
            11,
            '`os.open` sets the mode of user-supplied output path '
            '`self._output_file` without a regular-file check',
        ),
        (
            14,
            '`os.chmod` sets the mode of user-supplied output path '
            '`self._output_file` without a regular-file check',
        ),
    ]


def test_pr_10196_streaming_output_argument():
    source = '''\
    import os

    from awscli.arguments import BaseCLIArgument


    class StreamingOutputArgument(BaseCLIArgument):
        def save_file(self, parsed, **kwargs):
            os.chmod(self._output_file, 0o600)
    '''
    path = 'awscli/customizations/streamingoutputarg.py'
    assert lines_of(check(source, path)) == [8]


def test_surviving_instance_in_customizations_arguments():
    source = '''\
    import os


    class QueryOutFileArgument(CustomArgument):
        def save_query(self, parsed, **kwargs):
            with compat_open(self.value, 'w', access_permissions=self.perm):
                pass
            os.chmod(self.value, self.perm)
    '''
    path = 'awscli/customizations/arguments.py'
    assert lines_of(check(source, path)) == [8]


@pytest.mark.parametrize(
    'source',
    [
        # Regular-file guard.
        'class A(CustomArgument):\n    def save(self):\n'
        '        if os.path.isfile(self.value):\n'
        '            os.chmod(self.value, 0o600)\n',
        'class A(CustomArgument):\n    def save(self):\n'
        '        st = os.stat(self.value)\n'
        '        if stat.S_ISREG(st.st_mode):\n'
        '            os.chmod(self.value, 0o600)\n',
        # Plain open without a mode.
        'class A(CustomArgument):\n    def save(self):\n'
        '        fd = os.open(self.value, os.O_WRONLY)\n',
        # Not an argument class.
        'class Cache:\n    def save(self):\n'
        '        os.chmod(self.value, 0o600)\n',
        # A path the CLI owns.
        'def save(cache_path):\n    os.chmod(cache_path, 0o600)\n',
    ],
)
def test_good(source):
    assert check(source) == []


@pytest.mark.parametrize(
    'source',
    [
        'def run(parsed_args):\n    os.chmod(parsed_args.outfile, 0o600)\n',
        'class A(StatefulArgument):\n    def save(self):\n'
        '        os.open(self.output_file, flags, mode=0o600)\n',
        'class A(CustomArgument):\n    def save(self, fd):\n'
        '        os.lchmod(self._outfile, 0o600)\n',
    ],
)
def test_bad(source):
    assert check(source)


def test_new_vs_base_reports_only_new_mode_changes():
    vs = check(
        PR_10196_S3EVENTS,
        mode='diff',
        status='M',
        added_lines={14},
        base_source=PR_10196_S3EVENTS.replace(
            "        os.chmod(self._output_file, 0o600)\n", ''
        ),
    )
    assert lines_of(vs) == [14]
