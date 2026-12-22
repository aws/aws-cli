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
"""Glue between the s3 commands, s3transfer and ``awscli.localfs``."""

import os
import types

from s3transfer.utils import OSUtils, ReadFileChunk

from awscli.localfs import (
    LocalFS,
    PolicyViolation,
    SymlinkMode,
    get_localfs,
)

CRT_CONSUMER = 'the CRT S3 client'
CRT_TLS_CONSUMER = 'the CRT TLS context'


def localfs_with_follow(follow_symlinks, session=None):
    """Return a ``LocalFS`` for an s3 command's ``follow_symlinks`` value.

    ``None`` (neither flag given) keeps the invocation's policy; ``True``
    or ``False`` override it. Skip reports stay silent so the command's
    output does not change.
    """
    args = types.SimpleNamespace(follow_symlinks=follow_symlinks)
    fs = get_localfs(session)
    if not isinstance(fs, LocalFS):
        # get_localfs returns whatever the session's component is; a mock
        # session (unit tests) hands back a mock.
        fs = get_localfs(None)
    return fs.with_command_args(args, report_explicit=False)


def localfs_from_params(params, session=None):
    """Return the ``LocalFS`` stored in an s3 command's parameters.

    Callers that build the parameters themselves (tests, other
    customizations) may not have one; derive it from
    ``follow_symlinks`` as the commands did before.
    """
    fs = params.get('localfs')
    if fs is None:
        fs = localfs_with_follow(
            bool(params.get('follow_symlinks', True)), session
        )
    return fs


def refuse_unfollowable_link(fs, path, root, error_cls=PolicyViolation):
    """Raise ``error_cls`` if the policy would leave out the link at ``path``.

    ``root`` is the folder the command was given, so a link the listing
    kept (for example one that stays inside the folder) is not refused
    when it is opened.
    """
    # LOCALFS-GAP: open_read(follow=None) re-applies the link policy
    # without a root, so it refuses links a root-relative walk kept.
    # open_read should take ``root=`` like for_native does.
    if fs.policy.follows_links or not fs.is_link(path):
        return
    if fs.link_decision(path, root) is not None:
        raise error_cls(f'{path} is a symbolic link.')


def for_native_config_file(fs, path, consumer):
    """``for_native`` for a file named in configuration (a CA bundle).

    The symlink mode is about reading folders; a configured file is
    followed as it is today unless a sandbox has fixed the mode.
    """
    # LOCALFS-GAP: for_native has no way to say "this path was named
    # explicitly, do not apply the folder symlink mode". Proposed:
    # for_native(path, ..., follow=True).
    try:
        fs = fs.with_policy(symlinks=SymlinkMode.FOLLOW)
    except PolicyViolation:
        pass
    return fs.for_native(path, consumer=consumer)


class LocalFSOSUtils(OSUtils):
    """s3transfer ``OSUtils`` whose file access goes through ``LocalFS``.

    ``root`` is the local path the command was given (the upload source
    or the download destination); link decisions are made relative to
    it, as the file listing does.
    """

    def __init__(self, localfs, root=None):
        self._fs = localfs
        self._root = root

    def get_file_size(self, filename):
        return self._fs.getsize(filename)

    def open_file_chunk_reader(self, filename, start_byte, size, callbacks):
        # Same as ReadFileChunk.from_filename, with the open routed here.
        f = self.open(filename, 'rb')
        f.seek(start_byte)
        file_size = os.fstat(f.fileno()).st_size
        return ReadFileChunk(
            f, size, file_size, callbacks, enable_callbacks=False
        )

    def open(self, filename, mode):
        if 'r' in mode and '+' not in mode:
            refuse_unfollowable_link(self._fs, filename, self._root)
            return self._fs.open_read(
                filename, binary='b' in mode, follow=True
            )
        # LOCALFS-GAP: open_write is a context manager that commits on
        # exit; s3transfer needs a plain handle it opens, seeks, writes
        # and closes itself (DeferredOpenFile, once per part). Proposed:
        # fs.open_write_handle(path, *, binary, truncate=True) -> file.
        # Until then, apply the path checks and open as before.
        self._fs.for_native(filename, write=True, consumer='s3transfer')
        return open(filename, mode)

    def remove_file(self, filename):
        """Remove a file, noop if file does not exist."""
        try:
            self._fs.remove(filename)
        except OSError:
            pass

    # LOCALFS-GAP: rename_file is inherited. Under the default policy
    # LocalFS.rename resolves a link at the destination and replaces its
    # target (and fails across file systems), while s3transfer replaces
    # the link itself. Proposed: rename(src, dst, *, link_at_dst=None)
    # whose default is os.replace semantics.


class CRTLocalFSOSUtils(LocalFSOSUtils):
    """``OSUtils`` for the CRT transfer manager.

    The CRT opens ``send_filepath`` and ``recv_filepath`` natively. The
    paths are checked with ``LocalFS.for_native`` where CRTTransferManager
    asks for them: the size of the upload source just before it is handed
    off, and the temp file the download is written to.
    """

    def get_file_size(self, filename):
        path = self._fs.for_native(
            filename, root=self._root, consumer=CRT_CONSUMER
        )
        return super().get_file_size(path)

    def get_temp_filename(self, filename):
        temp_filename = super().get_temp_filename(filename)
        return self._fs.for_native(
            temp_filename, write=True, consumer=CRT_CONSUMER
        )
