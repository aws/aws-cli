# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from lint.testing import check_snippet, lines_of

RULE = 'sensitive-file-permissions'
PATH = 'awscli/autoprompt/history.py'


def test_pr_10013_platform_branch_and_owner_check():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import os
        import platform

        def save(self, history):
            with open(self.filename, 'w') as f:
                f.write(history)
            if platform.system() != 'Windows':
                if os.stat(self.filename).st_uid == os.getuid():
                    os.chmod(self.filename, 0o600)

        def cache_dir():
            if not is_windows:
                _CACHE_DIR.chmod(0o700)
        ''',
    )
    assert lines_of(vs) == [9, 13]
    assert 'platform or owner check' in vs[0].message


def test_owner_only_chmod_outside_try():
    vs = check_snippet(
        RULE,
        'awscli/customizations/iamvirtmfa.py',
        '''\
        import os
        import stat

        def write(fd, path):
            os.fchmod(fd, 0o600)
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
            os.chmod(path, mode=0o700)
        ''',
    )
    assert lines_of(vs) == [5, 6, 7]


def test_good_shapes():
    vs = check_snippet(
        RULE,
        'awscli/customizations/ec2instanceconnect/ssh.py',
        '''\
        import os

        def write(path, key_path):
            try:
                os.chmod(path, 0o600)
            except OSError as e:
                LOG.debug('chmod failed: %s', e)
            try:
                path.chmod(0o700)
            except (PermissionError, ValueError):
                pass
            # Functional modes must fail loudly.
            os.chmod(key_path, 0o400)
            os.chmod(key_path, 0o755)
        ''',
    )
    assert vs == []


def test_diff_only_added_lines():
    src = 'import os\nos.chmod(a, 0o600)\nos.chmod(b, 0o600)\n'
    vs = check_snippet(
        RULE,
        'awscli/telemetry.py',
        src,
        mode='diff',
        status='M',
        added_lines={3},
    )
    assert lines_of(vs) == [3]
