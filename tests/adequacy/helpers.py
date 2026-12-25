# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Shared helpers for the test adequacy check tests."""

import os
import subprocess
import sys
import textwrap

REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
SCRIPTS_DIR = os.path.join(REPO_ROOT, 'scripts')
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from adequacy import cli  # noqa: E402


class GitRepo:
    """A throwaway repository shaped like the CLI: a tiny ``awscli``
    package, a ``botocore`` stub and ``tests/unit``."""

    def __init__(self, root):
        self.root = str(root)
        os.makedirs(self.root, exist_ok=True)
        self.git('init', '-q')
        self.git('checkout', '-q', '-b', 'main')
        self.write('awscli/__init__.py', '')
        self.write('botocore/__init__.py', '')
        self.write('tests/__init__.py', '')
        self.write('tests/unit/__init__.py', '')

    def git(self, *args):
        proc = subprocess.run(
            ['git', *args],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout.strip()

    def write(self, path, text):
        full = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, 'w') as f:
            f.write(textwrap.dedent(text))

    def commit(self, message='change'):
        self.git('add', '-A')
        self.git('commit', '-q', '-m', message)
        return self.git('rev-parse', 'HEAD')

    def check(self, *args, capsys):
        code = cli.main(['--repo', self.root, *args])
        out = capsys.readouterr().out
        return code, out
