# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Thin wrappers around the git commands the check needs."""

import io
import os
import subprocess
import tarfile


class GitError(Exception):
    pass


def git(repo, *args, binary=False):
    proc = subprocess.run(
        ['git', *args],
        cwd=repo,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode('utf-8', 'replace').strip()
        raise GitError(f'git {" ".join(args)} failed: {err}')
    if binary:
        return proc.stdout
    return proc.stdout.decode('utf-8', 'replace')


def toplevel(path):
    return git(path, 'rev-parse', '--show-toplevel').strip()


def resolve(repo, ref):
    return git(repo, 'rev-parse', '--verify', f'{ref}^{{commit}}').strip()


def merge_base(repo, base, head):
    return git(repo, 'merge-base', base, head).strip()


def changed_paths(repo, base_sha, head_sha=None):
    """Paths added, modified or deleted between ``base_sha`` and
    ``head_sha``, or the working tree (untracked files included) when
    ``head_sha`` is None. Renames are reported as delete plus add."""
    args = ['diff', '--name-only', '--no-renames', '-z', base_sha]
    if head_sha:
        args.append(head_sha)
    paths = set(_split_z(git(repo, *args)))
    if head_sha is None:
        out = git(repo, 'ls-files', '--others', '--exclude-standard', '-z')
        paths.update(_split_z(out))
    return sorted(paths)


def read_blob(repo, rev, path):
    """Return the text of ``path`` at ``rev``, or None if it is absent."""
    try:
        data = git(repo, 'show', f'{rev}:{path}', binary=True)
    except GitError:
        return None
    return data.decode('utf-8', 'replace')


def read_worktree(repo, path):
    full = os.path.join(repo, path)
    if not os.path.isfile(full):
        return None
    with open(full, 'rb') as f:
        return f.read().decode('utf-8', 'replace')


def worktree_files(repo, subdir):
    """Tracked and untracked (not ignored) files under ``subdir`` that
    exist in the working tree."""
    out = git(
        repo,
        'ls-files',
        '-z',
        '--cached',
        '--others',
        '--exclude-standard',
        '--',
        subdir,
    )
    return [
        p
        for p in sorted(set(_split_z(out)))
        if os.path.isfile(os.path.join(repo, p))
    ]


def add_worktree(repo, path, sha):
    git(repo, 'worktree', 'add', '--detach', '--quiet', path, sha)


def remove_worktree(repo, path):
    try:
        git(repo, 'worktree', 'remove', '--force', path)
    except GitError:
        pass


def prune_worktrees(repo):
    try:
        git(repo, 'worktree', 'prune')
    except GitError:
        pass


def extract_subdir(repo, sha, subdir, dest):
    """Write ``subdir`` as it is at ``sha`` under ``dest``."""
    data = git(repo, 'archive', '--format=tar', sha, '--', subdir, binary=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        if hasattr(tarfile, 'data_filter'):
            tar.extractall(dest, filter='data')
        else:
            tar.extractall(dest)


def _split_z(out):
    return [p for p in out.split('\0') if p]
