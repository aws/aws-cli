# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Build the base tree and run the selected tests in a clean subprocess."""

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field

from adequacy import gitutil

PLUGIN_MODULE = '_adequacy_probe'
# Generated files the source tree needs but git does not track. They are
# copied from the main checkout when a temporary tree lacks them.
GENERATED_FILES = ('awscli/data/ac.index',)
_SCRUB_PREFIXES = ('AWS_', 'COV_CORE_', 'PYTEST_')
_SCRUB_NAMES = frozenset(
    {
        'PYTHONPATH',
        'PYTHONSAFEPATH',
        'PYTHONSTARTUP',
        'PYTHONHOME',
        'TESTS_REMOVE_REPO_ROOT_FROM_PATH',
        'BOTO_CONFIG',
    }
)


class HarnessError(Exception):
    pass


@dataclass
class RunResult:
    label: str
    tree: str
    outcomes: dict = field(default_factory=dict)
    selected: dict = field(default_factory=dict)
    collection_errors: dict = field(default_factory=dict)
    collected_total: int = 0
    awscli_file: str = ''
    returncode: int = 0
    duration: float = 0.0
    output_tail: str = ''


def clean_env(home, pythonpath):
    """The parent environment minus anything that changes how awscli or
    pytest behave (AWS_*, coverage and pytest hooks, path overrides)."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(_SCRUB_PREFIXES)
        and k.upper() not in _SCRUB_NAMES
    }
    env['HOME'] = home
    env['USERPROFILE'] = home
    env['PYTHONPATH'] = pythonpath
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['PYTHONHASHSEED'] = '0'
    return env


def copy_generated(repo, tree):
    for rel in GENERATED_FILES:
        src = os.path.join(repo, rel)
        dst = os.path.join(tree, rel)
        if os.path.isfile(src) and not os.path.exists(dst):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)


def make_head_tree(repo, head_sha, dest):
    gitutil.add_worktree(repo, dest, head_sha)
    copy_generated(repo, dest)
    return dest


def make_base_tree(repo, base_sha, head_sha, dest):
    """A checkout of ``base_sha`` whose ``tests/`` is replaced by the head's
    (``head_sha``, or the working tree when None): base source, head
    tests."""
    gitutil.add_worktree(repo, dest, base_sha)
    shutil.rmtree(os.path.join(dest, 'tests'), ignore_errors=True)
    if head_sha:
        gitutil.extract_subdir(repo, head_sha, 'tests', dest)
    else:
        for rel in gitutil.worktree_files(repo, 'tests'):
            target = os.path.join(dest, rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copy2(os.path.join(repo, rel), target)
    copy_generated(repo, dest)
    return dest


def _within(path, root):
    root = os.path.realpath(root)
    path = os.path.realpath(path) if path and not path.startswith('<') else ''
    return bool(path) and (path == root or path.startswith(root + os.sep))


def run_pytest(
    label,
    tree,
    files,
    keys,
    workdir,
    python=None,
    extra_args=(),
    timeout=1800,
):
    """Run ``files`` in ``tree``, keeping only items matching ``keys``.

    Raises HarnessError when the run produced no result or imported awscli
    from anywhere but ``tree``.
    """
    rundir = os.path.join(workdir, label)
    plugin_dir = os.path.join(rundir, 'plugin')
    home = os.path.join(rundir, 'home')
    os.makedirs(plugin_dir)
    os.makedirs(home)
    shutil.copy2(
        os.path.join(os.path.dirname(__file__), 'pytest_plugin.py'),
        os.path.join(plugin_dir, f'{PLUGIN_MODULE}.py'),
    )
    selection = os.path.join(rundir, 'selection.json')
    result_path = os.path.join(rundir, 'result.json')
    with open(selection, 'w') as f:
        json.dump({'keys': sorted(list(k) for k in keys)}, f)
    env = clean_env(home, os.pathsep.join([tree, plugin_dir]))
    env['ADEQUACY_SELECTION'] = selection
    env['ADEQUACY_RESULT'] = result_path
    cmd = [
        python or sys.executable,
        '-m',
        'pytest',
        '-p',
        'no:cacheprovider',
        '-p',
        'no:xdist',
        '-p',
        PLUGIN_MODULE,
        '-q',
        '--color=no',
        '-rN',
        # One test module that cannot import on base must not stop the
        # others from running.
        '--continue-on-collection-errors',
        f'--rootdir={tree}',
        *files,
        *extra_args,
    ]
    start = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=tree,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise HarnessError(f'{label}: pytest timed out after {timeout}s')
    duration = time.monotonic() - start
    output = proc.stdout.decode('utf-8', 'replace')
    with open(os.path.join(rundir, 'pytest.log'), 'w') as f:
        f.write(output)
    tail = '\n'.join(output.splitlines()[-30:])
    if not os.path.isfile(result_path):
        raise HarnessError(
            f'{label}: pytest exited {proc.returncode} without a result '
            f'(cmd: {" ".join(cmd)})\n{tail}'
        )
    with open(result_path) as f:
        data = json.load(f)
    awscli_file = data.get('awscli_file', '')
    for name in ('awscli_file', 'botocore_file'):
        if not _within(data.get(name, ''), tree):
            raise HarnessError(
                f'{label}: the run imported {name.split("_")[0]} from '
                f'{data.get(name)!r}, not from {tree}. Something on the path '
                'shadows the tree under test; refusing to report.'
            )
    return RunResult(
        label=label,
        tree=tree,
        outcomes=data['outcomes'],
        selected={
            k: [tuple(m) for m in v] for k, v in data['selected'].items()
        },
        collection_errors=data['collection_errors'],
        collected_total=data['collected_total'],
        awscli_file=awscli_file,
        returncode=proc.returncode,
        duration=duration,
        output_tail=tail,
    )
