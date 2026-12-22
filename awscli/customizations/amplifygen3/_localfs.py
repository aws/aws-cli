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
"""Thin wrappers over :mod:`awscli.localfs` for the amplifygen3 commands.

The wrappers keep the error text amplify shows today. ``LocalFS`` opens
the absolute path, so an ``OSError`` names that path instead of the one
the command was given, and a folder opened for reading is reported with
the file descriptor number as its name (``[Errno 21] Is a directory: 4``).
"""

import contextlib
import os

from awscli.localfs import (
    LinkAtWriteTarget,
    LocalFS,
    PolicyViolation,
    get_localfs,
)


# LOCALFS-GAP: get_localfs returns whatever session.get_component gives,
# so a stand-in session (a MagicMock in unit tests, or any session-like
# object) yields a stand-in LocalFS whose methods do nothing. Proposed:
# get_localfs checks the component is a LocalFS and otherwise registers
# or returns a default one.
def localfs(session=None):
    """The invocation's ``LocalFS`` (the default one without a session)."""
    fs = get_localfs(session)
    if not isinstance(fs, LocalFS):
        fs = get_localfs(None)
    return fs


# LOCALFS-GAP: LocalFS.open_read/open_write raise OSError naming the
# absolute path (and the fd number for a folder opened for reading), where
# the builtin open() names the path as given. Proposed: keep the caller's
# path in OSError.filename (LocalPath.original for a resolved value).
@contextlib.contextmanager
def caller_filename(path):
    """Report an ``OSError`` from opening *path* under *path* as given."""
    try:
        yield
    except OSError as e:
        if e.filename is not None:
            e.filename = os.fspath(path)
        raise


def open_read(fs, path, **kwargs):
    with caller_filename(path):
        return fs.open_read(path, **kwargs)


def read_text(fs, path, encoding=None, **kwargs):
    with open_read(fs, path, binary=False, encoding=encoding, **kwargs) as f:
        return f.read()


def read_bytes(fs, path, **kwargs):
    with open_read(fs, path, binary=True, **kwargs) as f:
        return f.read()


@contextlib.contextmanager
def open_write(fs, path, **kwargs):
    with contextlib.ExitStack() as stack:
        with caller_filename(path):
            f = stack.enter_context(fs.open_write(path, **kwargs))
        yield f


def write_text(fs, path, data, encoding=None, **kwargs):
    with open_write(fs, path, binary=False, encoding=encoding, **kwargs) as f:
        f.write(data)


def write_bytes(fs, path, data, **kwargs):
    with open_write(fs, path, binary=True, **kwargs) as f:
        f.write(data)


# LOCALFS-GAP: LocalFS.rename resolves a link at *dst* under the default
# write-through policy and renames over the link's target, where
# os.replace replaces the link itself. amplify's temp-file-and-rename
# writers replace the link today. Proposed:
# LocalFS.rename(src, dst, follow_dst=False).
def replace(fs, src, dst):
    """``os.replace(src, dst)`` with the layer's read-only and containment
    checks."""
    if fs.policy.read_only:
        raise PolicyViolation('The file-system policy is read-only.')
    fs.check_contained(os.fspath(dst))
    os.replace(src, dst)


# LOCALFS-GAP: no public way for a custom temp-and-rename writer to apply
# the policy's link_at_write_target. LocalFS._prepare_write_target does it
# for open_write only. Proposed: LocalFS.write_target(path) -> str.
def write_target(fs, path):
    """The path a writer that keeps its own temp-file-and-rename scheme
    writes to for *path*: through a link under the default policy (the
    resolved path, as ``os.path.realpath`` gives it), the link itself under
    ``replace``, and a refusal under ``refuse``."""
    path = os.fspath(path)
    policy = fs.policy.link_at_write_target
    if policy is LinkAtWriteTarget.WRITE_THROUGH:
        return os.path.realpath(path)
    if os.path.islink(path):
        if policy is LinkAtWriteTarget.REFUSE:
            raise PolicyViolation(
                f'Refusing to write to {path}: it is a symbolic link.'
            )
        return os.path.abspath(path)
    return os.path.realpath(path)
