# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
"""The shared local file-system layer.

Commands call these operations instead of ``open``, ``os.walk``,
``shutil`` and ``zipfile``. Every operation applies the invocation's
:class:`FileSystemPolicy`. With the default policy each operation
reproduces the historical behavior of the call sites it replaces.
"""

import contextlib
import dataclasses
import errno
import fnmatch
import io
import logging
import os
import shutil
import stat
import sys
import tempfile
import time
import uuid
import zipfile
from typing import Optional

from awscli.localfs.policy import (
    ArchiveLimitExceeded,
    FileSystemPolicy,
    LinkAtWriteTarget,
    PathKind,
    PathOutsideRoot,
    PolicyNotEnforceable,
    PolicyViolation,
    SkipReporting,
    SymlinkMode,
)
from awscli.localfs.roots import in_roots, real_roots
from awscli.localfs.roots import is_within as _is_within

LOG = logging.getLogger(__name__)

_IS_WINDOWS = sys.platform == 'win32'
_O_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_O_BINARY = getattr(os, 'O_BINARY', 0)
_SEP_IS_SLASH = os.sep == '/'


@dataclasses.dataclass(frozen=True)
class LocalPath:
    """A customer-supplied path after expansion and policy checks.

    ``path`` is the path operations open: the value after the requested
    expansions and the join with ``base_dir``, spelled as given (not
    normalized, unless ``resolve(normalize=True)``), so the kernel
    resolves ``link/../x`` and ``file/`` exactly as ``open()`` would.
    ``str()`` and ``os.fspath()`` return ``path``, so a ``LocalPath``
    can be passed anywhere a path string is accepted. ``absolute`` is
    the normalized absolute form, for display and comparisons.
    """

    original: str
    path: str
    kind: PathKind

    def __fspath__(self):
        return self.path

    def __str__(self):
        return self.path

    @property
    def absolute(self):
        return os.path.abspath(self.path)

    @property
    def parent(self):
        return os.path.dirname(self.path)

    @property
    def name(self):
        return os.path.basename(self.path)


@dataclasses.dataclass(frozen=True)
class Entry:
    """One file or folder found by :meth:`LocalFS.walk` or a
    :class:`Traversal`.

    ``is_dir`` follows links (like ``DirEntry.is_dir()``); ``is_link``
    is true for symlinks and, when the policy's ``junctions_are_links``
    is set, Windows junctions. ``skip_reason`` is
    ``None`` for entries the policy keeps; for skipped entries (returned
    only by ``Traversal.children(include_skipped=True)``) it says why,
    with ``skip_kind`` the :class:`SkipKind`.
    """

    relative_path: str
    path: str
    is_link: bool
    is_dir: bool = False
    name: str = ''
    skip_reason: Optional[str] = None
    skip_kind: Optional[str] = None

    def lstat(self):
        return os.lstat(self.path)

    def stat(self):
        return os.stat(self.path)


class SkipKind:
    """Why an item was left out; the ``kind`` of a :class:`SkipReport`
    entry. Plain strings, so callers can add their own kinds."""

    LINK = 'link'
    BROKEN_LINK = 'broken-link'
    OUTSIDE_ROOT = 'outside-root'
    LOOP = 'loop'
    SPECIAL_FILE = 'special-file'
    EXCLUDED = 'excluded'
    ERROR = 'error'
    OTHER = 'other'


class SkipReport:
    """Collects the items a walk or delete left out, with a reason.

    Each item has a human-readable ``reason`` and a machine-readable
    ``kind`` (a :class:`SkipKind` value or a caller-defined string).
    """

    def __init__(self):
        self.items = []
        self._kinds = []

    def add(self, path, reason, kind=None):
        self.items.append((os.fspath(path), reason))
        self._kinds.append(kind or SkipKind.OTHER)

    def by_kind(self):
        """Return ``{kind: [path, ...]}`` in the order items were added."""
        grouped = {}
        for (path, _), kind in zip(self.items, self._kinds):
            grouped.setdefault(kind, []).append(path)
        return grouped

    def entries(self):
        """Yield ``(path, reason, kind)`` triples."""
        for (path, reason), kind in zip(self.items, self._kinds):
            yield path, reason, kind

    def __len__(self):
        return len(self.items)

    def __bool__(self):
        return bool(self.items)

    def __iter__(self):
        return iter(self.items)

    def summary(self):
        if not self.items:
            return ''
        count = len(self.items)
        noun = 'item' if count == 1 else 'items'
        lines = [f'Skipped {count} {noun}:']
        lines.extend(f'  {path}: {reason}' for path, reason in self.items)
        return '\n'.join(lines) + '\n'


def _realpath(path):
    return os.path.realpath(os.fspath(path))


def _fspath(path):
    if isinstance(path, LocalPath):
        return path.path
    return os.fspath(path)


class LocalFS:
    """File access for one CLI invocation: a policy plus local primitives."""

    def __init__(self, policy=None, stderr=None, is_junction=None):
        self.policy = policy or FileSystemPolicy()
        self._stderr = stderr
        # The Windows junction test; injectable so tests can model
        # junctions on any platform.
        self._is_junction = is_junction or _is_junction

    # ------------------------------------------------------------------
    # Policy plumbing
    # ------------------------------------------------------------------
    def with_policy(self, **overrides):
        """Return a ``LocalFS`` whose policy has ``overrides`` applied."""
        if not overrides:
            return self
        return LocalFS(
            self.policy.narrow(**overrides),
            stderr=self._stderr,
            is_junction=self._is_junction,
        )

    def with_command_args(self, parsed_args, report_explicit=True):
        """Apply a command's shared symlink options to the policy.

        Reads ``parsed_args.symlinks`` (a mode string) and
        ``parsed_args.follow_symlinks`` (``True``, ``False`` or ``None``).
        ``--no-follow-symlinks`` means ``skip``. When ``report_explicit``
        is set, choosing any mode other than ``follow`` switches silent
        skip reporting to warn.

        ``--symlinks MODE`` (other than ``follow``) also makes walks
        treat Windows junctions as links. ``--no-follow-symlinks`` does
        not, so it leaves out exactly the links it always did.
        """
        overrides = {}
        mode = getattr(parsed_args, 'symlinks', None)
        follow = getattr(parsed_args, 'follow_symlinks', None)
        if mode is not None:
            overrides['symlinks'] = SymlinkMode(mode)
            if overrides['symlinks'] is not SymlinkMode.FOLLOW:
                overrides['junctions_are_links'] = True
        elif follow is False:
            overrides['symlinks'] = SymlinkMode.SKIP
        elif follow is True:
            overrides['symlinks'] = SymlinkMode.FOLLOW
        if (
            report_explicit
            and overrides.get('symlinks', SymlinkMode.FOLLOW)
            is not SymlinkMode.FOLLOW
            and self.policy.skip_reporting is SkipReporting.SILENT
        ):
            overrides['skip_reporting'] = SkipReporting.WARN
        return self.with_policy(**overrides)

    def emit(self, report, stream=None):
        """Print ``report`` to stderr unless skip reporting is silent."""
        if not report or self.policy.skip_reporting is SkipReporting.SILENT:
            return
        stream = stream or self._stderr or sys.stderr
        stream.write(report.summary())

    # ------------------------------------------------------------------
    # Paths
    # ------------------------------------------------------------------
    def resolve(
        self,
        value,
        *,
        kind,
        base_dir=None,
        expand_user=False,
        expand_vars=False,
        must_exist=False,
        normalize=False,
    ):
        """Turn a customer-supplied path string into a ``LocalPath``.

        Expansion is opt-in per call site, because call sites differ
        today: ``expand_user`` applies ``~`` expansion and then
        ``expand_vars`` applies ``$VAR`` expansion. A relative path is
        joined to ``base_dir`` when one is given. The result is kept as
        spelled, so it opens the same file ``open()`` would; policy
        checks use its real path. ``normalize=True`` makes ``path``
        absolute and lexically normalized (``os.path.abspath``), for call
        sites whose historical behavior did that. Symlinks are never
        resolved in ``path``.

        Raises:
            PathOutsideRoot: the path falls outside ``root`` or
                ``allowed_roots``.
            FileNotFoundError: ``must_exist`` is set and an input path
                does not exist with the expected type.
            PolicyViolation: an output path under a read-only policy.
        """
        if isinstance(value, LocalPath):
            original = value.original
            text = value.path
        else:
            original = os.fspath(value)
            text = original
        if expand_user:
            text = os.path.expanduser(text)
        if expand_vars:
            text = os.path.expandvars(text)
        if base_dir is not None and not os.path.isabs(text):
            text = os.path.join(_fspath(base_dir), text)
        path = os.path.abspath(text) if normalize else text
        self.check_contained(path)
        if not kind.is_input and self.policy.read_only:
            raise PolicyViolation(
                f'Cannot write to {path}: the file-system policy is read-only.'
            )
        if must_exist and kind.is_input:
            exists = {
                PathKind.INPUT_FILE: os.path.isfile,
                PathKind.INPUT_DIR: os.path.isdir,
                PathKind.INPUT_ANY: os.path.exists,
            }[kind]
            if not exists(path):
                raise FileNotFoundError(path)
        return LocalPath(original=original, path=path, kind=kind)

    def check_contained(self, path):
        """Raise ``PathOutsideRoot`` if ``path`` escapes the policy roots."""
        roots = list(self.policy.allowed_roots)
        if self.policy.root is not None:
            roots.append(self.policy.root)
        if not roots:
            return
        real = _realpath(path)
        for root in real_roots(roots):
            if _is_within(real, root):
                return
        if self.is_internal(path):
            return
        raise PathOutsideRoot(
            f'{_fspath(path)} is outside the folders this command may access.'
        )

    def is_internal(self, path):
        """Return whether ``path`` is under one of the policy's
        ``internal_roots`` (files the CLI ships itself, such as service
        models). Internal files are readable under any containment
        policy and never writable."""
        return in_roots(_fspath(path), self.policy.internal_roots)

    def _check_writable(self, path, verb='write to'):
        p = _fspath(path)
        if self.policy.read_only:
            raise PolicyViolation(
                f'Cannot {verb} {p}: the file-system policy is read-only.'
            )
        if self.is_internal(p):
            raise PolicyViolation(
                f'Cannot {verb} {p}: it is a file the AWS CLI ships.'
            )

    def _as_path(self, path, kind):
        if isinstance(path, LocalPath):
            return path
        return self.resolve(path, kind=kind)

    @contextlib.contextmanager
    def _errors_name(self, path):
        # os.open/os.fdopen errors can name another spelling of the path
        # or, after the open, nothing at all. Report the path the caller
        # gave, as the builtin open() does.
        try:
            yield
        except OSError as e:
            if e.filename is not None:
                e.filename = _fspath(path)
            raise

    # ------------------------------------------------------------------
    # Links
    # ------------------------------------------------------------------
    def link_decision(self, path, root, mode=None, current_dir=None):
        """Decide whether a walk keeps the link at ``path``.

        Returns ``None`` to keep it, or a reason string to skip it.
        Non-links are always kept. ``root`` is the walk's root; links
        are judged by where they resolve relative to it. With
        ``current_dir`` (the folder being listed), a link to that folder
        or one of its parents is refused as ``'symbolic link loop'`` in
        every mode, so custom walkers don't recurse until ``ELOOP``.

        Raises:
            PolicyViolation: ``error`` mode met a link that escapes
                ``root``, or a broken link.
        """
        return self._link_decision(path, root, mode, current_dir)[0]

    def _link_decision(self, path, root, mode=None, current_dir=None):
        # Returns (reason, kind); (None, None) keeps the entry.
        path = _fspath(path)
        if not self.is_link(path, junctions=self.policy.junctions_are_links):
            return None, None
        reason, kind = self._mode_decision(path, root, mode)
        if (
            reason is None
            and current_dir is not None
            and os.path.isdir(path)
            and _is_within(_realpath(current_dir), _realpath(path))
        ):
            return 'symbolic link loop', SkipKind.LOOP
        return reason, kind

    def _mode_decision(self, path, root, mode):
        mode = mode or self.policy.symlinks
        if mode is SymlinkMode.FOLLOW:
            return None, None
        if mode is SymlinkMode.FOLLOW_FILES:
            if os.path.isdir(path):
                return 'symbolic link to a folder', SkipKind.LINK
            return None, None
        if mode is SymlinkMode.SKIP:
            return 'symbolic link', SkipKind.LINK
        target = _realpath(path)
        broken = not os.path.exists(path)
        inside = root is not None and _is_within(
            target, _realpath(_fspath(root))
        )
        if mode is SymlinkMode.WITHIN_ROOT:
            if broken:
                return 'broken symbolic link', SkipKind.BROKEN_LINK
            if not inside:
                return (
                    f'symbolic link points outside {_fspath(root)}',
                    SkipKind.OUTSIDE_ROOT,
                )
            return None, None
        # ERROR
        if broken or not inside:
            raise PolicyViolation(
                f'{path} is a symbolic link to {target}, which is outside '
                f'{_fspath(root)}.'
            )
        return None, None

    def has_link_in_path(self, path, stop_at=None):
        """Return the first symlink among ``path`` and its parents.

        Parents above ``stop_at`` are not checked. Returns ``None`` when
        there is no link.
        """
        path = os.path.abspath(_fspath(path))
        stop = os.path.abspath(_fspath(stop_at)) if stop_at else None
        current = path
        while True:
            if self.is_link(current, junctions=True):
                return current
            if stop is not None and os.path.normcase(
                current
            ) == os.path.normcase(stop):
                return None
            parent = os.path.dirname(current)
            if parent == current:
                return None
            current = parent

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------
    def open_read(
        self,
        path,
        *,
        binary=True,
        encoding=None,
        errors=None,
        newline=None,
        follow=None,
        root=None,
    ):
        """Open a file for reading.

        ``follow=None`` follows a link at the final component when the
        policy follows links. With ``root`` given, it instead keeps the
        link when :meth:`link_decision` keeps it for a walk of ``root``
        (so a ``within-root`` walker can open the in-root links it
        kept). A refused link is detected on the open handle
        (``O_NOFOLLOW``) rather than before it, where the platform
        supports it. Special files are refused unless
        ``allow_special_files`` is set.

        Errors behave like the builtin ``open()``: ``OSError.filename``
        is the path as given, and a folder raises ``IsADirectoryError``
        at open time. ``encoding=None`` in text mode means ``open()``'s
        default encoding.

        Raises:
            PolicyViolation: the file is a refused link or special file.
        """
        if isinstance(path, LocalPath):
            p = path.path
        else:
            # What resolve(kind=INPUT_FILE) checks for a plain path,
            # without building a LocalPath on this per-file path.
            p = os.fspath(path)
            self.check_contained(p)
        if follow is None:
            if root is not None and os.path.islink(p):
                follow = self.link_decision(p, root) is None
            else:
                follow = self.policy.follows_links
        try:
            return self._open_read(
                p, binary, encoding, errors, newline, follow
            )
        except OSError as e:
            # As _errors_name: name the path as given, like open().
            if e.filename is not None:
                e.filename = p
            raise

    def _open_read(self, path, binary, encoding, errors, newline, follow):
        flags = os.O_RDONLY | _O_BINARY
        if not follow:
            if os.path.islink(path):
                raise PolicyViolation(f'{path} is a symbolic link.')
            flags |= _O_NOFOLLOW
        nonblock = 0
        if not self.policy.allow_special_files:
            # Opening a FIFO blocks until a writer appears; open it
            # non-blocking so the type check below can refuse it.
            nonblock = getattr(os, 'O_NONBLOCK', 0)
        try:
            fd = os.open(path, flags | nonblock)
        except OSError as e:
            if not follow and _O_NOFOLLOW and e.errno == errno.ELOOP:
                raise PolicyViolation(f'{path} is a symbolic link.')
            raise
        try:
            st_mode = os.fstat(fd).st_mode
            if stat.S_ISDIR(st_mode):
                raise IsADirectoryError(
                    errno.EISDIR, os.strerror(errno.EISDIR), path
                )
            if not self.policy.allow_special_files:
                if not stat.S_ISREG(st_mode):
                    raise PolicyViolation(f'{path} is not a regular file.')
                if nonblock:
                    os.set_blocking(fd, True)
            if binary:
                return os.fdopen(fd, 'rb')
            return os.fdopen(
                fd, 'r', encoding=encoding, errors=errors, newline=newline
            )
        except BaseException:
            os.close(fd)
            raise

    def read_bytes(self, path, **kwargs):
        with self.open_read(path, binary=True, **kwargs) as f:
            return f.read()

    def read_text(self, path, encoding=None, **kwargs):
        with self.open_read(
            path, binary=False, encoding=encoding, **kwargs
        ) as f:
            return f.read()

    # ------------------------------------------------------------------
    # Writing
    # ------------------------------------------------------------------
    def _link_mode(self, requested):
        # The site's choice, tightened by the policy: a site may ask for
        # write-through, but a policy that replaces or refuses wins.
        order = [
            LinkAtWriteTarget.WRITE_THROUGH,
            LinkAtWriteTarget.REPLACE,
            LinkAtWriteTarget.REFUSE,
        ]
        policy = self.policy.link_at_write_target
        if requested is None:
            return policy
        return max(requested, policy, key=order.index)

    @contextlib.contextmanager
    def open_write(
        self,
        path,
        *,
        binary=True,
        encoding=None,
        errors=None,
        newline=None,
        atomic=None,
        secret=False,
        mode=None,
        preserve_mode=True,
        append=False,
        exclusive=False,
        truncate=True,
        create_parents=False,
        parent_mode=None,
        link_at_target=None,
    ):
        """Open a file for writing; the write is committed on exit.

        Atomic writes go to a temp file in the same folder that is
        flushed, fsynced and renamed over the target; on error the temp
        file is removed and the target is untouched. Non-atomic writes
        truncate (or append to) the target in place.

        A link at the target is handled per ``link_at_target`` (a
        :class:`LinkAtWriteTarget`), tightened by the policy. Its
        default depends on the write: in-place writes follow the policy
        (``write-through`` by default, like ``open()``); atomic writes
        replace the link itself (like ``os.replace``) unless the site
        passes ``WRITE_THROUGH``; ``exclusive`` writes never follow a
        link, so an existing or dangling link fails with
        ``FileExistsError`` (``O_EXCL`` semantics).

        ``secret`` creates the file 0600 (and missing parents 0700) at
        creation time. ``mode`` sets the creation mode explicitly.
        ``truncate=False`` opens an existing file without truncating it
        (``O_WRONLY|O_CREAT``), matching ``JSONFileCache``. Errors name
        the path as given. ``encoding=None`` in text mode means
        ``open()``'s default encoding.

        Raises:
            PolicyViolation: the policy is read-only, the target is an
                internal file, or the target is a link and the link
                mode refuses it.
        """
        lp = self._as_path(path, PathKind.OUTPUT_FILE)
        self._check_writable(lp.path)
        if atomic is None:
            atomic = bool(self.policy.atomic_writes)
        if append or exclusive or not truncate:
            atomic = False
        if atomic and link_at_target is None:
            link_at_target = LinkAtWriteTarget.REPLACE
        link_mode = self._link_mode(link_at_target)
        with self._errors_name(lp.path):
            if exclusive:
                target = lp.path
                if (
                    os.path.islink(target)
                    and link_mode is LinkAtWriteTarget.REFUSE
                ):
                    raise PolicyViolation(
                        f'Refusing to write to {target}: it is a symbolic '
                        'link.'
                    )
            elif atomic:
                target = self._atomic_target(lp.path, link_mode)
            else:
                target = self._prepare_write_target(lp.path, link_mode)
            if create_parents:
                parent = os.path.dirname(target)
                if parent:
                    self.makedirs(
                        parent,
                        mode=parent_mode
                        if parent_mode is not None
                        else (0o700 if secret else 0o777),
                    )
            create_mode = (
                mode if mode is not None else (0o600 if secret else 0o666)
            )
            if atomic:
                atomic_cm = self._atomic_write(
                    target,
                    binary=binary,
                    encoding=encoding,
                    errors=errors,
                    newline=newline,
                    create_mode=create_mode,
                    explicit_mode=secret or mode is not None,
                    preserve_mode=preserve_mode,
                )
                f = atomic_cm.__enter__()
            else:
                atomic_cm = None
                flags = os.O_WRONLY | os.O_CREAT | _O_BINARY
                if append:
                    flags |= os.O_APPEND
                elif exclusive:
                    flags |= os.O_EXCL | _O_NOFOLLOW
                elif truncate:
                    flags |= os.O_TRUNC
                if link_mode is not LinkAtWriteTarget.WRITE_THROUGH:
                    flags |= _O_NOFOLLOW
                fd = os.open(target, flags, create_mode)
                f = self._fdopen_write(
                    fd, binary, encoding, errors, newline, append
                )
        if atomic_cm is not None:
            # Errors raised by the caller's block are the caller's; only
            # the commit (fsync, rename) is reported against the path.
            try:
                yield f
            except BaseException:
                if not atomic_cm.__exit__(*sys.exc_info()):
                    raise
            else:
                with self._errors_name(lp.path):
                    atomic_cm.__exit__(None, None, None)
            return
        with f:
            yield f

    def _fdopen_write(self, fd, binary, encoding, errors, newline, append):
        try:
            if binary:
                return os.fdopen(fd, 'ab' if append else 'wb')
            return os.fdopen(
                fd,
                'a' if append else 'w',
                encoding=encoding,
                errors=errors,
                newline=newline,
            )
        except BaseException:
            os.close(fd)
            raise

    def _prepare_write_target(self, path, link_mode=None):
        if not os.path.islink(path):
            return path
        if link_mode is None:
            link_mode = self.policy.link_at_write_target
        if link_mode is LinkAtWriteTarget.REFUSE:
            raise PolicyViolation(
                f'Refusing to write to {path}: it is a symbolic link.'
            )
        if link_mode is LinkAtWriteTarget.REPLACE:
            os.unlink(path)
            return path
        # Write through: open the given path and let the kernel follow
        # the link, as open() does (a dangling link creates its target).
        return path

    def _atomic_target(self, path, link_mode):
        # The temp file is renamed over the returned path. For REPLACE
        # that is the link itself (os.replace semantics); for
        # WRITE_THROUGH it is the link's target.
        if not os.path.islink(path):
            return path
        if link_mode is LinkAtWriteTarget.REFUSE:
            raise PolicyViolation(
                f'Refusing to write to {path}: it is a symbolic link.'
            )
        if link_mode is LinkAtWriteTarget.REPLACE:
            return path
        return _realpath(path)

    @contextlib.contextmanager
    def _atomic_write(
        self,
        target,
        *,
        binary,
        encoding,
        errors,
        newline,
        create_mode,
        explicit_mode,
        preserve_mode,
    ):
        directory = os.path.dirname(target) or '.'
        fd, tmp = tempfile.mkstemp(
            dir=directory,
            prefix='.' + os.path.basename(target) + '.',
            suffix='.tmp',
        )
        try:
            final_mode = None
            if explicit_mode:
                final_mode = create_mode
            elif (
                preserve_mode
                and os.path.exists(target)
                and not os.path.islink(target)
            ):
                final_mode = stat.S_IMODE(os.stat(target).st_mode)
            else:
                final_mode = create_mode & ~_umask()
            os.chmod(tmp, final_mode)
            f = self._fdopen_write(
                fd, binary, encoding, errors, newline, False
            )
            fd = None
            with f:
                yield f
                f.flush()
                os.fsync(f.fileno())
            try:
                os.replace(tmp, target)
            except PermissionError:
                if not _IS_WINDOWS:
                    raise
                # Windows refuses to replace a file another process has
                # open. Fall back to an in-place copy.
                shutil.copyfile(tmp, target)
                os.unlink(tmp)
            tmp = None
        finally:
            if fd is not None:
                os.close(fd)
            if tmp is not None and os.path.exists(tmp):
                os.unlink(tmp)

    def write_bytes(self, path, data, **kwargs):
        with self.open_write(path, binary=True, **kwargs) as f:
            f.write(data)

    def write_text(self, path, data, encoding=None, **kwargs):
        with self.open_write(
            path, binary=False, encoding=encoding, **kwargs
        ) as f:
            f.write(data)

    def makedirs(self, path, mode=0o777, exist_ok=True):
        """Create a folder and its missing parents (``os.makedirs``).

        Like ``os.makedirs``, an empty path raises ``FileNotFoundError``.
        """
        path = _fspath(path)
        self._check_writable(path, 'create')
        self.check_contained(path)
        os.makedirs(path, mode=mode, exist_ok=exist_ok)

    def chmod(self, path, mode):
        path = _fspath(path)
        self._check_writable(path, 'change')
        os.chmod(path, mode)

    def rename(self, src, dst, *, link_at_target=None):
        """Rename ``src`` over ``dst`` (``os.replace`` semantics).

        A link at ``dst`` is replaced itself, as ``os.replace`` does,
        unless the site passes ``link_at_target=WRITE_THROUGH`` (rename
        over the link's target) or the policy refuses links at write
        targets.
        """
        src, dst = _fspath(src), _fspath(dst)
        self._check_writable(dst)
        self.check_contained(dst)
        if link_at_target is None:
            link_at_target = LinkAtWriteTarget.REPLACE
        dst = self._atomic_target(dst, self._link_mode(link_at_target))
        os.replace(src, dst)

    @contextlib.contextmanager
    def replace_dir(self, path, *, keep_old=False):
        """Build a folder's new contents, then swap them in.

        Yields a new, empty folder next to ``path``. On a clean exit the
        old folder (if any) is moved aside and the new one renamed into
        place; the old one is then deleted (or, with ``keep_old``, its
        path is returned as ``ctx.old``). On error the new folder is
        deleted and ``path`` is untouched. The swap is two renames, so a
        reader can see ``path`` missing for an instant, but never a
        half-written folder. A link at ``path`` is replaced, not
        followed.
        """
        path = _fspath(path)
        self._check_writable(path)
        self.check_contained(path)
        parent = os.path.dirname(os.path.abspath(path))
        base = os.path.basename(path.rstrip(os.sep)) or 'dir'
        new = tempfile.mkdtemp(dir=parent, prefix=f'.{base}.new-')
        ctx = _DirSwap(new)
        try:
            yield ctx
        except BaseException:
            _rmtree(new, ignore_errors=True, clear_readonly=True)
            raise
        old = None
        if os.path.lexists(path):
            old = tempfile.mkdtemp(dir=parent, prefix=f'.{base}.old-')
            os.rmdir(old)
            os.replace(path, old)
        try:
            os.replace(new, path)
        except BaseException:
            if old is not None:
                os.replace(old, path)
            _rmtree(new, ignore_errors=True, clear_readonly=True)
            raise
        if old is not None:
            if keep_old:
                ctx.old = old
            elif os.path.islink(old) or not os.path.isdir(old):
                os.unlink(old)
            else:
                _rmtree(old, ignore_errors=False, clear_readonly=True)

    @contextlib.contextmanager
    def lock(
        self,
        path,
        *,
        timeout=None,
        poll_interval=0.05,
        create_parents=False,
        mode=0o600,
    ):
        """Hold an exclusive advisory lock on ``path`` for the block.

        The lock file is created if missing (``mode``, default 0600) and
        opened without truncating it; ``create_parents`` creates its
        folder first. Uses ``fcntl.flock`` on POSIX and
        ``msvcrt.locking`` on Windows, polled so a stuck holder can't
        block forever: ``timeout`` (seconds) raises ``TimeoutError``.
        Not reentrant. Processes that don't take the lock aren't
        blocked. Honors read-only, containment and internal roots.
        """
        path = _fspath(path)
        self._check_writable(path)
        self.check_contained(path)
        if create_parents:
            parent = os.path.dirname(path)
            if parent:
                self.makedirs(parent, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | _O_BINARY
        if self._link_mode(None) is not LinkAtWriteTarget.WRITE_THROUGH:
            flags |= _O_NOFOLLOW
        with self._errors_name(path):
            fd = os.open(path, flags, mode)
        try:
            deadline = None if timeout is None else time.monotonic() + timeout
            while not _try_lock(fd):
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError(
                        f'timed out after {timeout} seconds waiting for {path}'
                    )
                time.sleep(poll_interval)
            try:
                yield
            finally:
                _unlock(fd)
        finally:
            os.close(fd)

    # ------------------------------------------------------------------
    # Walking
    # ------------------------------------------------------------------
    def traversal(
        self,
        root,
        *,
        report=None,
        mode=None,
        default_mode=None,
        detect_loops=None,
        onerror=None,
    ):
        """Return a :class:`Traversal` of ``root`` for a caller-driven walk.

        The traversal makes every policy decision (links, loops, special
        files) and records skipped items in ``report``; the caller picks
        the order, filtering and hooks. ``mode`` overrides the policy's
        link mode. ``default_mode`` is the command's historical mode,
        used only while the policy is at its default (``follow``): for
        example ``FOLLOW_FILES`` for code that used ``os.walk``.
        ``detect_loops``: ``None`` detects loops except in ``follow``
        mode, ``True`` detects links to the current folder or an
        ancestor, ``'visited'`` also refuses a folder already entered
        through another link.
        """
        enter_dir_links = True
        if mode is None:
            mode = self.policy.symlinks
            if default_mode is SymlinkMode.FOLLOW_FILES:
                # The command never entered folder links; a stricter
                # policy decides the links it does see, but can't make
                # the command enter more folders than it used to.
                enter_dir_links = False
            elif default_mode is not None and mode is SymlinkMode.FOLLOW:
                mode = default_mode
        return Traversal(
            self,
            _fspath(root),
            mode=mode,
            report=report,
            detect_loops=detect_loops,
            onerror=onerror,
            enter_dir_links=enter_dir_links,
        )

    def walk(
        self,
        root,
        *,
        include=(),
        exclude=(),
        report=None,
        prune_dir=None,
        mode=None,
        default_mode=None,
        onerror=None,
        detect_loops=None,
    ):
        """Yield the files under ``root`` in ``os.walk`` order.

        ``os.walk`` order is kept so archives built from the walk are
        byte-identical to today's. ``exclude`` patterns (fnmatch, matched
        against the path relative to ``root`` with ``/`` separators)
        prune folders and drop files; ``include`` patterns, when given,
        keep only matching files. ``prune_dir(relative_dir)`` can prune
        further (it runs before the link decision, so a link the command
        prunes is neither reported nor refused).
        Links are handled per ``mode`` (default: the policy, or
        ``default_mode`` while the policy is at its default).

        Loops (a link to the current folder or an ancestor) are never
        re-entered, except in ``follow`` mode, which keeps today's
        behavior of following loops until the OS refuses
        (``detect_loops=True`` turns detection on in every mode).

        A thin consumer of :meth:`traversal`.

        Raises:
            PolicyViolation: ``error`` mode met an escaping link.
        """
        trav = self.traversal(
            root,
            report=report,
            mode=mode,
            default_mode=default_mode,
            detect_loops=detect_loops,
            onerror=onerror,
        )
        yield from self._walk_dir(trav, trav.root, include, exclude, prune_dir)

    def _walk_dir(self, trav, dirpath, include, exclude, prune_dir):
        entries = trav.children(
            dirpath, exclude=exclude, include=include, prune_dir=prune_dir
        )
        dirs = []
        for entry in entries:
            if entry.is_dir:
                dirs.append(entry)
                continue
            yield entry
        for entry in dirs:
            if trav.enter(entry):
                yield from self._walk_dir(
                    trav, entry.path, include, exclude, prune_dir
                )

    def list_dir(self, path):
        """Return the names in a folder (``os.listdir``)."""
        return os.listdir(_fspath(path))

    def scandir(self, path):
        return os.scandir(_fspath(path))

    # ------------------------------------------------------------------
    # Archives
    # ------------------------------------------------------------------
    @contextlib.contextmanager
    def build_zip(
        self,
        root,
        *,
        report=None,
        layout='legacy',
        entries=None,
        dest=None,
        compression=zipfile.ZIP_DEFLATED,
        **walk_kwargs,
    ):
        """Zip ``root`` into a temp file and yield the archive's path.

        ``root`` may be a folder or a single file. ``layout='legacy'``
        reproduces ``cloudformation package``'s ``make_zip`` byte for
        byte for folders; for a single file it reproduces the old
        copy-to-temp-folder behavior, whose entry timestamp is the time
        of the run. ``layout='deterministic'`` sorts entries and fixes
        timestamps and permissions.

        ``entries`` replaces the walk with an iterable of
        ``(path, arcname)`` pairs, for commands with their own file
        selection. ``dest`` writes the archive to that path (and keeps
        it) instead of a temp file. The temp archive is removed on exit,
        including on failure.
        """
        root_path = _fspath(root) if root is not None else None
        if dest is None:
            target = os.path.join(
                tempfile.gettempdir(), 'data-' + uuid.uuid4().hex + '.zip'
            )
            keep = False
        else:
            target = _fspath(dest)
            keep = True
        try:
            with self.open_write(target, binary=True) as f:
                with contextlib.closing(
                    zipfile.ZipFile(f, 'w', compression)
                ) as zf:
                    if entries is None:
                        entries = self._zip_entries(
                            root_path, report, walk_kwargs
                        )
                    if layout == 'deterministic':
                        entries = sorted(entries, key=lambda e: e[1])
                    single_file = (
                        root_path is not None
                        and not os.path.isdir(root_path)
                        and layout == 'legacy'
                    )
                    for path, arcname in entries:
                        self._zip_write(zf, path, arcname, layout, single_file)
            yield target
        except BaseException:
            if os.path.exists(target):
                os.remove(target)
            raise
        else:
            if not keep and os.path.exists(target):
                os.remove(target)

    def _zip_entries(self, root_path, report, walk_kwargs):
        if os.path.isdir(root_path):
            for entry in self.walk(root_path, report=report, **walk_kwargs):
                yield entry.path, entry.relative_path
        else:
            yield root_path, os.path.basename(root_path)

    def _zip_write(self, zf, path, arcname, layout, single_file):
        if layout == 'legacy' and not single_file:
            zf.write(path, arcname)
            return
        info = zipfile.ZipInfo.from_file(path, arcname)
        if layout == 'deterministic':
            info.date_time = (1980, 1, 1, 0, 0, 0)
            executable = info.external_attr >> 16 & 0o111
            info.external_attr = (0o100755 if executable else 0o100644) << 16
        else:
            # The old code copied the file with shutil.copy, which does
            # not keep the modification time.
            info.date_time = time.localtime(time.time())[:6]
        info.compress_type = zf.compression
        with self.open_read(path) as src, zf.open(info, 'w') as dst:
            shutil.copyfileobj(src, dst, 1024 * 8)

    def extract_zip(
        self,
        archive,
        dest,
        *,
        members=None,
        max_entries=None,
        max_total_size=None,
        max_ratio=None,
    ):
        """Extract ``archive`` into ``dest``; return the files written.

        ``archive`` is a path or a seekable binary file object (for an
        in-memory archive). Rejects absolute paths, ``..`` components,
        drive letters and symlink entries, and refuses to write through
        an existing link under ``dest``. Optional limits guard against
        archive bombs: ``max_entries`` (number of entries),
        ``max_total_size`` (sum of uncompressed sizes, also enforced on
        the bytes actually written) and ``max_ratio`` (uncompressed /
        compressed size of any one entry). Nothing is written if any
        entry is rejected or a declared size exceeds a limit.

        Raises:
            PolicyViolation: an entry would land outside ``dest``.
            ArchiveLimitExceeded: a limit was exceeded.
        """
        dest_path = os.path.abspath(_fspath(dest))
        self._check_writable(dest_path)
        self.check_contained(dest_path)
        real_dest = _realpath(dest_path)
        if not hasattr(archive, 'read'):
            archive = _fspath(archive)
        with zipfile.ZipFile(archive) as zf:
            infos = zf.infolist()
            if members is not None:
                wanted = set(members)
                infos = [i for i in infos if i.filename in wanted]
            if max_entries is not None and len(infos) > max_entries:
                raise ArchiveLimitExceeded(
                    f'The archive has {len(infos)} entries; the limit is '
                    f'{max_entries}.'
                )
            declared = sum(i.file_size for i in infos)
            if max_total_size is not None and declared > max_total_size:
                raise ArchiveLimitExceeded(
                    f'The archive expands to {declared} bytes; the limit '
                    f'is {max_total_size}.'
                )
            if max_ratio is not None:
                for i in infos:
                    if i.file_size > max(i.compress_size, 1) * max_ratio:
                        raise ArchiveLimitExceeded(
                            f'Archive entry {i.filename} has a compression '
                            f'ratio above {max_ratio}.'
                        )
            planned = []
            for info in infos:
                name = info.filename
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise PolicyViolation(
                        f'Archive entry {name} is a symbolic link.'
                    )
                normalized = name.replace('\\', '/')
                parts = [p for p in normalized.split('/') if p]
                if (
                    normalized.startswith('/')
                    or (parts and ':' in parts[0])
                    or '..' in parts
                ):
                    raise PolicyViolation(
                        f'Archive entry {name} would be written outside '
                        f'{dest_path}.'
                    )
                out = os.path.join(dest_path, *parts) if parts else dest_path
                if not _is_within(os.path.abspath(out), dest_path):
                    raise PolicyViolation(
                        f'Archive entry {name} would be written outside '
                        f'{dest_path}.'
                    )
                link = self.has_link_in_path(out, stop_at=dest_path)
                if link is not None and _realpath(link) != real_dest:
                    raise PolicyViolation(
                        f'Archive entry {name} would be written through '
                        f'the symbolic link {link}.'
                    )
                planned.append((info, out))
            written = []
            budget = [max_total_size]
            for info, out in planned:
                if info.is_dir():
                    os.makedirs(out, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(out), exist_ok=True)
                with zf.open(info) as src, self.open_write(out) as dst:
                    _copy_limited(src, dst, budget)
                written.append(out)
            return written

    # ------------------------------------------------------------------
    # Deleting
    # ------------------------------------------------------------------
    def remove(self, path, missing_ok=False):
        """Delete one file. A symlink is removed itself, never its target."""
        path = _fspath(path)
        self._check_writable(path, 'delete')
        self.check_contained(path)
        try:
            os.remove(path)
        except FileNotFoundError:
            if not missing_ok:
                raise

    def remove_tree(
        self, path, *, report=None, ignore_errors=False, clear_readonly=False
    ):
        """Delete a folder and everything in it.

        A link at ``path`` is removed as a link. Links inside the folder
        are removed as links, never traversed (``shutil.rmtree``
        semantics), and recorded in ``report`` when given.
        ``clear_readonly`` clears read-only entries and retries, as
        ``TemporaryDirectory`` cleanup does (needed on Windows).
        """
        path = _fspath(path)
        self._check_writable(path, 'delete')
        self.check_contained(path)
        if os.path.islink(path):
            os.unlink(path)
            return
        if report is not None:
            for dirpath, dirnames, filenames in os.walk(path):
                for name in dirnames + filenames:
                    full = os.path.join(dirpath, name)
                    if os.path.islink(full):
                        report.add(
                            full,
                            'symbolic link removed, not followed',
                            SkipKind.LINK,
                        )
        _rmtree(
            path, ignore_errors=ignore_errors, clear_readonly=clear_readonly
        )

    # ------------------------------------------------------------------
    # Temp files
    # ------------------------------------------------------------------
    @contextlib.contextmanager
    def temp_dir(self, *, ignore_cleanup_errors=False, **kwargs):
        """Create a private (0700) temp folder; delete it on exit.

        Cleanup matches ``tempfile.TemporaryDirectory``: read-only
        entries are made writable and retried, and any other cleanup
        failure raises unless ``ignore_cleanup_errors`` is set.
        """
        path = tempfile.mkdtemp(**kwargs)
        try:
            yield path
        finally:
            _rmtree(
                path,
                ignore_errors=ignore_cleanup_errors,
                clear_readonly=True,
            )

    def mkdtemp(self, **kwargs):
        """Create a private temp folder the caller deletes."""
        return tempfile.mkdtemp(**kwargs)

    def named_temp_file(self, **kwargs):
        """``tempfile.NamedTemporaryFile``, created 0600."""
        return tempfile.NamedTemporaryFile(**kwargs)

    # ------------------------------------------------------------------
    # Native consumers
    # ------------------------------------------------------------------
    def for_native(self, path, *, root=None, write=False, consumer=None):
        """Return a path string for native code or a child process.

        For consumers that only take a path (CRT transfers, OpenSSL,
        ``scp``, ``docker``). Applies the checks that can be made on a
        path: containment, read-only, links and special files. The
        consumer opens the path later, so a race window remains.

        Raises:
            PolicyNotEnforceable: the policy refuses a link here and the
                consumer would follow it.
            PolicyViolation: containment, read-only or special-file
                checks fail.
        """
        p = _fspath(path)
        what = consumer or 'this operation'
        self.check_contained(p)
        if write:
            if self.policy.read_only:
                raise PolicyViolation(
                    f'Cannot write to {p}: the file-system policy is '
                    'read-only.'
                )
            if os.path.islink(p):
                if (
                    self.policy.link_at_write_target
                    is LinkAtWriteTarget.REFUSE
                ):
                    raise PolicyNotEnforceable(
                        f'{p} is a symbolic link and {what} would write '
                        'through it.'
                    )
        elif not self.policy.follows_links and os.path.islink(p):
            if root is None or self.link_decision(p, root) is not None:
                raise PolicyNotEnforceable(
                    f'{p} is a symbolic link and {what} would follow it.'
                )
        if not self.policy.allow_special_files and os.path.exists(p):
            if not stat.S_ISREG(os.stat(p).st_mode) and not os.path.isdir(p):
                raise PolicyViolation(f'{p} is not a regular file.')
        return p

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------
    @staticmethod
    def exists(path):
        return os.path.exists(_fspath(path))

    @staticmethod
    def is_file(path):
        return os.path.isfile(_fspath(path))

    @staticmethod
    def is_dir(path):
        return os.path.isdir(_fspath(path))

    def is_link(self, path, junctions=False):
        """``os.path.islink``; with ``junctions``, also true for a Windows
        junction (on every Python version)."""
        p = _fspath(path)
        if os.path.islink(p):
            return True
        return junctions and self._is_junction(p)

    @staticmethod
    def stat(path, follow=True):
        p = _fspath(path)
        return os.stat(p) if follow else os.lstat(p)

    @staticmethod
    def getsize(path):
        return os.path.getsize(_fspath(path))

    @staticmethod
    def getmtime(path):
        return os.path.getmtime(_fspath(path))


@dataclasses.dataclass
class _DirSwap:
    path: str
    old: Optional[str] = None


class Traversal:
    """A caller-driven walk of one folder tree under a policy.

    Created by :meth:`LocalFS.traversal`. :meth:`children` lists one
    folder with every policy decision applied; :meth:`enter` says
    whether a folder entry may be descended into (and records it for
    ``'visited'`` loop detection). The caller owns the order (sort the
    list), filtering and per-entry hooks; it cannot reach a link the
    policy refused, because refused entries are not returned unless
    asked for, and then carry ``skip_reason``.
    """

    def __init__(
        self,
        fs,
        root,
        *,
        mode,
        report=None,
        detect_loops=None,
        onerror=None,
        enter_dir_links=True,
    ):
        self.fs = fs
        self.enter_dir_links = enter_dir_links
        self.root = root
        self.mode = mode
        self.report = report
        if detect_loops is None:
            detect_loops = mode is not SymlinkMode.FOLLOW
        self.detect_loops = detect_loops
        self._onerror = onerror
        self._rel = {root: ''}
        self._visited = set()
        if detect_loops == 'visited':
            self._visited.add(os.path.normcase(_realpath(root)))

    def _skip(self, path, reason, kind):
        if self.report is not None:
            self.report.add(path, reason, kind)

    def children(
        self,
        dirpath,
        *,
        include_skipped=False,
        exclude=(),
        include=(),
        prune_dir=None,
    ):
        """List ``dirpath`` (``os.scandir`` order) as :class:`Entry` items.

        ``exclude``/``include`` are fnmatch patterns on the ``/``-joined
        path relative to the root, as for :meth:`LocalFS.walk`;
        ``prune_dir(relative_dir)`` drops folders before the link
        decision. Entries the policy refuses are recorded in the report
        and left out, or returned with ``skip_reason`` set when
        ``include_skipped`` is true. A listing error goes to ``onerror``
        (as for ``os.walk``) and yields an empty list.

        Raises:
            PolicyViolation: ``error`` mode met an escaping link.
        """
        dirpath = _fspath(dirpath)
        rel_dir = self._rel.get(dirpath)
        if rel_dir is None:
            rel_dir = os.path.relpath(dirpath, self.root).replace(os.sep, '/')
            if rel_dir == '.':
                rel_dir = ''
        try:
            with os.scandir(dirpath) as it:
                listing = list(it)
        except OSError as e:
            if self._onerror is not None:
                self._onerror(e)
            return []
        fs = self.fs
        follow_all = self.mode is SymlinkMode.FOLLOW
        # Junctions count as links only when the policy says so; v2 (and
        # os.walk) treated them as ordinary folders.
        junctions = fs.policy.junctions_are_links
        result = []
        for de in listing:
            name = de.name
            full = os.path.join(dirpath, name)
            rel = _join_rel(rel_dir, name)
            try:
                is_dir = de.is_dir()
            except OSError:
                is_dir = False
            if is_dir:
                if exclude and _matches(rel, exclude, is_dir=True):
                    continue
                if prune_dir is not None and prune_dir(rel):
                    continue
            else:
                if exclude and _matches(rel, exclude):
                    continue
                if include and not _matches(rel, include):
                    continue
            # DirEntry.is_symlink() answers from the listing (d_type)
            # without another lstat; it matches os.path.islink.
            try:
                is_symlink = de.is_symlink()
            except OSError:
                is_symlink = False
            is_link = is_symlink or (junctions and fs._is_junction(full))
            reason = kind = None
            if is_link and not follow_all:
                # Non-links are always kept, and follow mode keeps every
                # link, so only links outside follow mode need a decision.
                reason, kind = fs._mode_decision(full, self.root, self.mode)
            if (
                reason is None
                and is_dir
                and is_link
                and self.detect_loops
                and _is_within(_realpath(dirpath), _realpath(full))
            ):
                reason, kind = 'symbolic link loop', SkipKind.LOOP
            if (
                reason is None
                and not is_dir
                and not fs.policy.allow_special_files
                and os.path.exists(full)
                and not stat.S_ISREG(os.stat(full).st_mode)
            ):
                reason, kind = 'not a regular file', SkipKind.SPECIAL_FILE
            if reason is not None:
                self._skip(full, reason, kind)
                if not include_skipped:
                    continue
            elif is_dir and not self.enter_dir_links and is_link:
                # The command's own rule (os.walk's default), not a
                # policy skip: left out without a report entry.
                if not include_skipped:
                    continue
                reason, kind = 'symbolic link to a folder', SkipKind.LINK
            if is_dir:
                self._rel[full] = rel
            result.append(
                Entry(
                    # rel is the lexical path from the root, which is
                    # what os.path.relpath(full, root) returns here.
                    relative_path=rel
                    if _SEP_IS_SLASH
                    else rel.replace('/', os.sep),
                    path=full,
                    is_link=is_link,
                    is_dir=is_dir,
                    name=name,
                    skip_reason=reason,
                    skip_kind=kind,
                )
            )
        return result

    def enter(self, entry):
        """Return whether the walk may descend into ``entry``.

        False for files, refused entries and (with
        ``detect_loops='visited'``) a folder already entered through
        another path; that last case is reported as a loop.
        """
        if not entry.is_dir or entry.skip_reason is not None:
            return False
        if self.detect_loops == 'visited':
            real = os.path.normcase(_realpath(entry.path))
            if real in self._visited:
                self._skip(entry.path, 'folder already visited', SkipKind.LOOP)
                return False
            self._visited.add(real)
        return True


def _copy_limited(src, dst, budget, chunk=1024 * 64):
    while True:
        data = src.read(chunk)
        if not data:
            return
        if budget[0] is not None:
            budget[0] -= len(data)
            if budget[0] < 0:
                raise ArchiveLimitExceeded(
                    'The archive expands past its size limit.'
                )
        dst.write(data)


def _join_rel(rel_dir, name):
    return f'{rel_dir}/{name}' if rel_dir else name


def _matches(rel, patterns, is_dir=False):
    rel = rel.replace(os.sep, '/')
    for pattern in patterns:
        if fnmatch.fnmatch(rel, pattern):
            return True
        if is_dir and fnmatch.fnmatch(rel + '/', pattern):
            return True
    return False


def _is_junction(path):
    if not _IS_WINDOWS:
        return False
    isjunction = getattr(os.path, 'isjunction', None)  # Python 3.12+
    if isjunction is not None:
        return isjunction(path)
    try:
        st = os.lstat(path)
    except (OSError, ValueError):
        return False
    tag = getattr(st, 'st_reparse_tag', None)
    return tag == getattr(stat, 'IO_REPARSE_TAG_MOUNT_POINT', 0xA0000003)


def _rmtree(path, *, ignore_errors=False, clear_readonly=False):
    """``shutil.rmtree`` that can clear read-only bits and retry.

    With ``clear_readonly`` it behaves like ``TemporaryDirectory``'s
    cleanup: on ``PermissionError`` it makes the entry and its parent
    writable and retries; a vanished entry is ignored; any other error
    is raised unless ``ignore_errors``.
    """
    if not clear_readonly:
        shutil.rmtree(path, ignore_errors=ignore_errors)
        return

    def resetperms(p):
        # Never through a link: a link inside the tree must not change
        # its target's mode or flags (CPython's fix for CVE-2023-6597).
        chflags = getattr(os, 'chflags', None)
        if chflags is not None:
            try:
                _dont_follow_symlinks(chflags, p, 0)
            except OSError:
                pass
        _dont_follow_symlinks(os.chmod, p, 0o700)

    def handle(func, p, exc):
        if isinstance(exc, PermissionError):
            try:
                if p != path:
                    resetperms(os.path.dirname(p))
                resetperms(p)
                try:
                    os.unlink(p)
                except (IsADirectoryError, PermissionError):
                    _rmtree(
                        p, ignore_errors=ignore_errors, clear_readonly=True
                    )
            except FileNotFoundError:
                pass
            except OSError:
                if not ignore_errors:
                    raise
        elif isinstance(exc, FileNotFoundError):
            pass
        elif not ignore_errors:
            raise exc

    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=handle)
        else:
            shutil.rmtree(path, onerror=lambda f, p, ei: handle(f, p, ei[1]))
    except OSError:
        if not ignore_errors:
            raise


def _dont_follow_symlinks(func, path, *args):
    # As tempfile._dont_follow_symlinks: use follow_symlinks=False where
    # the platform has it, and otherwise leave links alone. Windows
    # before Python 3.13 has no follow_symlinks for chmod, but its chmod
    # sets the attributes of the link itself, so it is called as is.
    if func in os.supports_follow_symlinks:
        func(path, *args, follow_symlinks=False)
    elif _IS_WINDOWS or not os.path.islink(path):
        func(path, *args)


if _IS_WINDOWS:
    import msvcrt

    def _try_lock(fd):
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(fd):
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _unlock(fd):
        fcntl.flock(fd, fcntl.LOCK_UN)


def _umask():
    mask = os.umask(0)
    os.umask(mask)
    return mask


def open_in_memory_text(data):
    return io.StringIO(data)
