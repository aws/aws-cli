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
"""Workarounds for gaps in :mod:`awscli.localfs`, shared with agentregistry."""

import contextlib
import errno
import os

from awscli.localfs.lazy import get_localfs


def open_read(path, **kwargs):
    """``get_localfs().open_read``, with the path in its errors.

    LOCALFS-GAP: ``LocalFS.open_read`` opens with ``os.open`` and then
    ``os.fdopen``. On POSIX a folder opens fine and ``fdopen`` raises
    ``IsADirectoryError`` naming the file descriptor (``Is a directory:
    4``) where ``open`` named the path. The layer should raise with
    ``filename=path``, as ``open`` does.
    """
    try:
        return get_localfs().open_read(path, **kwargs)
    except OSError as e:
        if isinstance(e.filename, int):
            raise type(e)(e.errno, e.strerror, os.fspath(path)) from None
        raise


@contextlib.contextmanager
def open_exclusive(path, **kwargs):
    """``get_localfs().open_write(path, exclusive=True)``, never via a link.

    LOCALFS-GAP: with the default policy (write through links),
    ``open_write`` resolves a symlink at ``path`` before opening, so
    ``exclusive=True`` on a dangling link creates the link's target, where
    ``O_EXCL`` on the path refuses any existing name. Until ``exclusive``
    implies not resolving the link (and ``O_NOFOLLOW``), this refuses links
    at the target, and raises ``FileExistsError`` as ``O_EXCL`` does.
    """
    from awscli.localfs import LinkAtWriteTarget, PolicyViolation

    fs = get_localfs().with_policy(
        link_at_write_target=LinkAtWriteTarget.REFUSE
    )
    with contextlib.ExitStack() as stack:
        try:
            f = stack.enter_context(
                fs.open_write(path, exclusive=True, **kwargs)
            )
        except PolicyViolation:
            raise FileExistsError(
                errno.EEXIST, os.strerror(errno.EEXIST), os.fspath(path)
            ) from None
        yield f
