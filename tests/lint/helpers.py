# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Shared helpers for the lint framework tests."""

import io
import json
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

from lint import cli  # noqa: E402

LICENSE = (
    '# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.\n'
    '# SPDX-License-Identifier: Apache-2.0\n'
)


class GitRepo:
    """A throwaway git repository for end-to-end diff-scoping tests."""

    def __init__(self, root):
        self.root = str(root)
        os.makedirs(self.root, exist_ok=True)
        self.git('init', '-q')
        self.git('checkout', '-q', '-b', 'main')

    def git(self, *args):
        proc = subprocess.run(
            ['git', *args],
            cwd=self.root,
            capture_output=True,
            check=True,
        )
        return proc.stdout.decode('utf-8')

    def write(self, path, text, dedent=True):
        if dedent:
            text = textwrap.dedent(text)
        full = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, 'w', newline='') as f:
            f.write(text)

    def remove(self, path):
        os.remove(os.path.join(self.root, path))

    def commit(self, message='change'):
        self.git('add', '-A')
        self.git('commit', '-q', '--allow-empty', '-m', message)

    def lint(self, *args):
        """Run the CLI in-process; returns (exit_code, stdout, stderr)."""
        out = io.StringIO()
        err = io.StringIO()
        code = cli.main(['--repo', self.root, *args], out=out, err=err)
        return code, out.getvalue(), err.getvalue()

    def lint_json(self, *args):
        code, out, err = self.lint('--format', 'json', *args)
        return code, json.loads(out)
