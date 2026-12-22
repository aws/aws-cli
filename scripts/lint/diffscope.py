# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Git plumbing for diff-scoped linting.

The change set is the working tree (staged, unstaged and untracked
files) compared with ``merge-base(BASE, HEAD)``, so a coding agent gets
the same answer before and after committing.
"""

import os
import re
import subprocess

from lint.core import FileChange

DEFAULT_BASE = 'origin/v2'

_HUNK_RE = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')


class GitError(Exception):
    pass


class Git:
    def __init__(self, root):
        self.root = root

    def __call__(self, *args, check=True, binary=False):
        cmd = [
            'git',
            '-c',
            'core.quotePath=false',
            '-c',
            'diff.noprefix=false',
            *args,
        ]
        env = dict(os.environ)
        env['LC_ALL'] = 'C'
        env.pop('GIT_EXTERNAL_DIFF', None)
        proc = subprocess.run(
            cmd,
            cwd=self.root,
            capture_output=True,
            env=env,
        )
        if check and proc.returncode != 0:
            raise GitError(
                f'{" ".join(cmd)} failed: '
                f'{proc.stderr.decode("utf-8", "replace").strip()}'
            )
        if binary:
            return proc.stdout
        return proc.stdout.decode('utf-8', 'surrogateescape')

    def show_file(self, rev, path):
        """Contents of ``path`` at ``rev`` as bytes, or None."""
        try:
            return self('show', f'{rev}:{path}', binary=True)
        except GitError:
            return None


def repo_root(start):
    out = Git(start)('rev-parse', '--show-toplevel')
    return out.strip()


def merge_base(git, base_ref):
    try:
        return git('merge-base', base_ref, 'HEAD').strip()
    except GitError as e:
        raise GitError(
            f'cannot compute merge-base of {base_ref!r} and HEAD '
            f'(fetch it first, e.g. git fetch origin v2): {e}'
        ) from None


def tracked_and_untracked_files(git, include_untracked=True):
    args = ['ls-files', '-z', '--cached']
    if include_untracked:
        args += ['--others', '--exclude-standard']
    out = git(*args)
    files = sorted({p for p in out.split('\0') if p})
    root = git.root
    return [p for p in files if os.path.isfile(os.path.join(root, p))]


def untracked_files(git):
    out = git('ls-files', '-z', '--others', '--exclude-standard')
    return sorted(p for p in out.split('\0') if p)


def _name_status(git, base):
    out = git(
        'diff',
        '--name-status',
        '-z',
        '--find-renames',
        '--no-ext-diff',
        base,
    )
    parts = out.split('\0')
    changes = {}
    i = 0
    while i < len(parts):
        status = parts[i]
        if not status:
            i += 1
            continue
        code = status[0]
        if code in 'RC':
            old, new = parts[i + 1], parts[i + 2]
            i += 3
            if code == 'C':
                changes[new] = FileChange(new, 'A')
            else:
                changes[new] = FileChange(new, 'R', old_path=old)
        else:
            path = parts[i + 1]
            i += 2
            if code == 'T':
                code = 'M'
            changes[path] = FileChange(path, code)
    return changes


def _unquote(path):
    path = path.rstrip('\t')
    if path.startswith('"') and path.endswith('"'):
        raw = path[1:-1].encode('latin-1', 'backslashreplace')
        return (
            raw.decode('unicode_escape')
            .encode('latin-1')
            .decode('utf-8', 'surrogateescape')
        )
    return path


def parse_unified_diff(text):
    """Parse ``git diff -U0`` output.

    Returns ``{new_path: (added_line_numbers, removed_line_texts)}``.
    Deleted files are keyed by their old path with an empty added set.
    """
    result = {}
    current = None
    old_path = None
    old_left = new_left = 0
    new_lineno = 0
    for line in text.split('\n'):
        if old_left > 0 or new_left > 0:
            # Inside a hunk body.
            if line.startswith('+'):
                current[0].add(new_lineno)
                new_lineno += 1
                new_left -= 1
                continue
            if line.startswith('-'):
                current[1].append(line[1:])
                old_left -= 1
                continue
            if line.startswith('\\'):
                continue
            if line.startswith(' '):
                new_lineno += 1
                old_left -= 1
                new_left -= 1
                continue
            old_left = new_left = 0
        if line.startswith('diff --git '):
            current = None
            old_path = None
            continue
        if line.startswith('--- '):
            src = line[4:]
            old_path = None if src == '/dev/null' else _unquote(src)[2:]
            continue
        if line.startswith('+++ '):
            dst = line[4:]
            if dst == '/dev/null':
                key = old_path
            else:
                key = _unquote(dst)[2:]
            current = result.setdefault(key, (set(), []))
            continue
        if line.startswith('@@') and current is not None:
            m = _HUNK_RE.match(line)
            if not m:
                continue
            old_left = int(m.group(2)) if m.group(2) is not None else 1
            new_start = int(m.group(3))
            new_left = int(m.group(4)) if m.group(4) is not None else 1
            new_lineno = new_start
    return result


def _count_lines(root, path):
    try:
        with open(os.path.join(root, path), 'rb') as f:
            data = f.read()
    except OSError:
        return 0
    if not data:
        return 0
    return data.count(b'\n') + (0 if data.endswith(b'\n') else 1)


def collect_changes(git, base, include_untracked=True):
    """Return ``{path: FileChange}`` for the working tree vs ``base``."""
    changes = _name_status(git, base)
    patch = git(
        'diff',
        '-U0',
        '--no-color',
        '--no-ext-diff',
        '--find-renames',
        '--src-prefix=a/',
        '--dst-prefix=b/',
        base,
    )
    for path, (added, removed) in parse_unified_diff(patch).items():
        change = changes.get(path)
        if change is None:
            continue
        change.added = added
        change.removed = removed
    if include_untracked:
        for path in untracked_files(git):
            if path in changes:
                continue
            change = FileChange(path, 'A')
            change.added = set(range(1, _count_lines(git.root, path) + 1))
            changes[path] = change
    return changes
