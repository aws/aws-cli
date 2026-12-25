# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The ruff configuration in pyproject.toml and the nested ruff.toml files
catches what it is meant to catch."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parents[2]


def find_ruff():
    beside = Path(sys.executable).parent / 'ruff'
    return (
        os.environ.get('RUFF')
        or (str(beside) if beside.exists() else None)
        or shutil.which('ruff')
    )


RUFF = find_ruff()
needs_ruff = pytest.mark.skipif(RUFF is None, reason='ruff is not installed')


def test_workflow_installs_the_pinned_ruff():
    pre_commit = (REPO_ROOT / '.pre-commit-config.yaml').read_text()
    pinned = re.search(r'ruff-pre-commit\s+rev:\s*v(\S+)', pre_commit).group(1)
    workflow = (REPO_ROOT / '.github/workflows/run-ruff.yml').read_text()
    assert f'ruff=={pinned}' in workflow


@needs_ruff
@pytest.mark.parametrize(
    'path, source, code',
    [
        # Unused imports, variables and loop variables.
        ('awscli/clidriver.py', 'import os\n', 'F401'),
        ('tests/unit/test_x.py', 'import os\n', 'F401'),
        ('awscli/clidriver.py', 'def f():\n    x = 1\n', 'F841'),
        (
            'awscli/clidriver.py',
            'def f(xs):\n    for x in xs:\n        pass\n',
            'B007',
        ),
        # Jumps out of finally swallow the exception.
        (
            'awscli/clidriver.py',
            'def f():\n    try:\n        pass\n    finally:\n        return 1\n',
            'B012',
        ),
        # prompt_toolkit, and the UI modules that load it, stay lazy.
        ('awscli/clidriver.py', 'import prompt_toolkit\n', 'TID253'),
        (
            'awscli/customizations/s3/x.py',
            'from awscli.customizations.wizard.ui.prompt import x\n',
            'TID253',
        ),
        (
            'awscli/clidriver.py',
            'from awscli.autoprompt import core\n',
            'TID253',
        ),
        # Blackbox tests don't import the implementation.
        ('tests/blackbox/test_x.py', 'import awscli\n', 'TID251'),
        (
            'tests/blackbox/test_x.py',
            'from botocore import session\n',
            'TID251',
        ),
        ('tests/blackbox/test_x.py', 'import s3transfer.manager\n', 'TID251'),
        # exit()/quit() are for the interactive interpreter.
        (
            'awscli/customizations/s3/x.py',
            'def f():\n    exit(1)\n',
            'PLR1722',
        ),
    ],
)
def test_ruff_flags(path, source, code):
    assert code in codes(path, source)


@needs_ruff
@pytest.mark.parametrize(
    'path, source, code',
    [
        # Re-exports.
        ('awscli/customizations/__init__.py', 'import os\n', 'F401'),
        ('awscli/compat.py', 'import os\n', 'F401'),
        # Underscore-prefixed locals and loop variables are fine.
        ('awscli/clidriver.py', 'def f():\n    _x = 1\n', 'F841'),
        (
            'awscli/clidriver.py',
            'def f(xs):\n    for _x in xs:\n        pass\n',
            'B007',
        ),
        # Lazy imports and the designated UI modules.
        (
            'awscli/clidriver.py',
            'def f():\n    import prompt_toolkit\n\n    return prompt_toolkit\n',
            'TID253',
        ),
        (
            'awscli/autoprompt/widgets.py',
            'import prompt_toolkit\n\nprompt_toolkit\n',
            'TID253',
        ),
        (
            'awscli/customizations/wizard/ui/prompt.py',
            'import prompt_toolkit\n\nprompt_toolkit\n',
            'TID253',
        ),
        (
            'tests/unit/autoprompt/test_x.py',
            'import prompt_toolkit\n\nprompt_toolkit\n',
            'TID253',
        ),
        # Vendored code that ruff skips.
        ('awscli/botocore/vendored/six.py', 'import os\n', 'F401'),
    ],
)
def test_ruff_allows(path, source, code):
    assert code not in codes(path, source)


def codes(path, source):
    proc = subprocess.run(
        [
            RUFF,
            'check',
            '--no-fix',
            '--no-cache',
            '--force-exclude',
            '--output-format',
            'json',
            '--stdin-filename',
            path,
            '-',
        ],
        cwd=REPO_ROOT,
        input=source,
        capture_output=True,
        text=True,
    )
    assert proc.returncode in (0, 1), proc.stderr
    return {d['code'] for d in json.loads(proc.stdout or '[]')}
