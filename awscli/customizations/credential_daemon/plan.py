# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Config edits as data, and the writer that makes them."""

import errno
import os
import stat
from dataclasses import dataclass
from tempfile import mkstemp

from botocore.credential_daemon.text import strip_control_characters
from botocore.exceptions import ConfigParseError

from awscli.customizations.configure import warn_if_permissive
from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.customizations.credential_daemon.messages import profile_subject
from awscli.customizations.credential_daemon.storage.snapshot import (
    CREDENTIALS_FILE,
    ConfigSnapshot,
)
from awscli.customizations.credential_daemon.storage.values import (
    SectionKind,
)
from awscli.customizations.exceptions import ConfigurationError


class _Absent:
    def __repr__(self):
        return 'ABSENT'


# An ``Expect`` value: the key isn't there.
ABSENT = _Absent()


@dataclass(frozen=True)
class Edit:
    """Write ``values`` to the section ``header`` of ``file``
    (``CONFIG_FILE`` or ``CREDENTIALS_FILE``), as ``update_config`` takes
    them: None removes a key. ``remove_empty_section`` also removes the
    header of a section left with nothing in it, and ``check_permissions``
    warns about a file others can read, as for ``update_config``."""

    file: str
    header: str
    values: dict
    remove_empty_section: bool = False
    check_permissions: bool = False


@dataclass(frozen=True)
class Expect:
    """Once a stage is written, ``key`` of ``section``
    (``values.Section``) in ``file`` reads as ``value``, or isn't there
    (``ABSENT``), as botocore reads that file."""

    file: str
    section: object
    key: str
    value: object


@dataclass(frozen=True)
class Stage:
    """One write: ``edits`` in order, checked by ``expects``. A command
    runs its steps after a stage once it's written."""

    edits: tuple = ()
    expects: tuple = ()


class NotAsPlanned(ConfigurationError):
    """A stage's edits wouldn't read back as ``expect`` says, so nothing
    was written."""

    def __init__(self, expect):
        self.expect = expect
        super().__init__(_not_as_planned(expect))


class PlanWriter:
    """Writes a ``Stage``: each file once, with all of its edits, and only
    when the result reads back as the stage expects. A write that fails
    leaves the file as it was. Each file is replaced on its own, so with
    two files, one can be written when the other fails.

    ``files`` has the path written for each of ``CONFIG_FILE`` and
    ``CREDENTIALS_FILE``, as the command gives ``update_config``.
    """

    def __init__(self, files, writer=None):
        self._files = dict(files)
        self._writer = writer or ConfigFileWriter()

    def write(self, stage):
        """Write ``stage``'s edits. Raises ``NotAsPlanned``, or the
        ``OSError`` or ``UnicodeDecodeError`` of a file it can't read or
        write, and writes nothing to that file then."""
        rendered = {}
        for edit in stage.edits:
            if edit.file not in rendered:
                rendered[edit.file] = _Rendered.read(self._files[edit.file])
            rendered[edit.file].apply(self._writer, edit)
        for result in rendered.values():
            result.check_writable()
        temps = {}
        in_place = []
        try:
            for file, result in rendered.items():
                try:
                    temps[file] = result.to_temp()
                except _NoTempFile:
                    # Such as a folder this user can't write to that holds
                    # a file it can: written in place, as update_config
                    # writes it, and put back if the check fails.
                    result.write_in_place()
                    in_place.append(result)
            self._check(stage.expects, temps)
            for file in list(temps):
                rendered[file].replace(temps[file])
                del temps[file]
        except BaseException:
            # The temps go first, so a full disk has room for the restore.
            for temp in temps.values():
                _remove(temp)
            temps.clear()
            for result in in_place:
                result.restore()
            raise
        finally:
            for temp in temps.values():
                _remove(temp)
        for result in rendered.values():
            if result.check_permissions and result.existed:
                warn_if_permissive(result.path)

    def _check(self, expects, temps):
        if not expects:
            return
        files = {
            file: temps.get(file, path) for file, path in self._files.items()
        }
        snapshot = ConfigSnapshot(files)
        for expect in expects:
            try:
                value = _read(snapshot, expect)
            except ConfigParseError as e:
                raise NotAsPlanned(expect) from e
            if value != expect.value:
                raise NotAsPlanned(expect)


class _Rendered:
    """One file's lines with a stage's edits applied, in memory."""

    def __init__(self, path, original, lines, existed):
        self.path = path
        self._original = original
        self._before = ''.join(lines)
        self._lines = lines
        self.existed = existed
        # Whether every edit only added a section, so the file's own bytes
        # stay as they are, as update_config keeps them.
        self._appends_only = True
        self.check_permissions = False

    @classmethod
    def read(cls, path):
        if not os.path.exists(path):
            return cls(path, b'', [], existed=False)
        with open(path, 'rb') as f:
            original = f.read()
        with open(path) as f:
            lines = f.readlines()
        return cls(path, original, lines, existed=True)

    def apply(self, writer, edit):
        values = dict(edit.values)
        found = writer.find_section(self._lines, edit.header) is not None
        lines = writer.render_sections(self._lines, {edit.header: values})
        if found:
            self._appends_only = False
            if edit.remove_empty_section:
                writer.remove_section_if_empty(lines, edit.header)
                lines = [line for line in lines if line]
        self._lines = lines
        self.check_permissions |= edit.check_permissions

    def check_writable(self):
        """Raise the ``PermissionError`` writing the file itself would,
        such as for a read-only file: replacing it would get around
        that."""
        if self.existed:
            with open(self.path, 'ab'):
                pass

    def to_temp(self):
        """The file as it will be, in a new file next to it. Returns its
        path."""
        directory = os.path.dirname(_real_path(self.path))
        if not os.path.isdir(directory):
            os.makedirs(directory)
        try:
            fd, temp = mkstemp(dir=directory, prefix='.', suffix='.tmp')
        except PermissionError as e:
            raise _NoTempFile() from e
        try:
            if self._appends_only:
                # The file's own bytes, then the new sections as
                # update_config appends them: a file with CRLF line ends
                # keeps them.
                with os.fdopen(fd, 'wb') as f:
                    f.write(self._original)
                with open(temp, 'a') as f:
                    f.write(self._added())
            else:
                with os.fdopen(fd, 'w') as f:
                    f.write(''.join(self._lines))
        except BaseException:
            _remove(temp)
            raise
        return temp

    def replace(self, temp):
        """Put ``temp`` in the file's place, with the file's mode and
        owner. Where that can't be done, such as for a file another user
        owns, write the file in place instead."""
        target = _real_path(self.path)
        if not self.existed:
            os.replace(temp, target)
            return
        st = os.stat(target)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            # Such as a hard link: replacing it would split the names.
            self._write_in_place(target, temp)
            return
        try:
            os.chmod(temp, stat.S_IMODE(st.st_mode))
            if hasattr(os, 'chown') and (
                st.st_uid != os.stat(temp).st_uid
                or st.st_gid != os.stat(temp).st_gid
            ):
                os.chown(temp, st.st_uid, st.st_gid)
            os.replace(temp, target)
        except OSError as e:
            if e.errno not in _IN_PLACE_ERRORS:
                raise
            # Such as a file owned by another user, one another program has
            # open on Windows, or a file mounted on its own, as a container
            # mounts ~/.aws/config.
            self._write_in_place(target, temp)

    def write_in_place(self):
        """Write the file as it will be over the file itself, or put it
        back as it was if that fails part way, such as on a full disk."""
        try:
            self._write_over()
        except BaseException:
            self.restore()
            raise

    def _write_over(self):
        if not self.existed:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600)
            with os.fdopen(fd, 'w') as f:
                f.write(''.join(self._lines))
        elif self._appends_only:
            with open(self.path, 'a') as f:
                f.write(self._added())
        else:
            with open(self.path, 'w') as f:
                f.write(''.join(self._lines))

    def _added(self):
        return ''.join(self._lines)[len(self._before) :]

    def restore(self):
        """Put back what ``write_in_place`` wrote over."""
        if not self.existed:
            _remove(self.path)
            return
        with open(self.path, 'wb') as f:
            f.write(self._original)

    def _write_in_place(self, target, temp):
        with open(temp, 'rb') as f:
            content = f.read()
        try:
            with open(target, 'wb') as f:
                f.write(content)
        except BaseException:
            self.restore()
            raise
        _remove(temp)


# Why a file can't be replaced, so it's written in place instead.
_IN_PLACE_ERRORS = (errno.EACCES, errno.EPERM, errno.EBUSY, errno.EXDEV)


class _NoTempFile(Exception):
    """The folder doesn't let this user make a file next to the one it
    writes."""


def _real_path(path):
    # A symlink's target is replaced, so the link stays.
    return os.path.realpath(path)


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _read(snapshot, expect):
    if expect.file == CREDENTIALS_FILE:
        section = snapshot.credentials.get(expect.section.name, {})
    else:
        key = (
            'sso_sessions'
            if expect.section.kind is SectionKind.SSO_SESSION
            else 'profiles'
        )
        section = snapshot.config_profiles[key].get(expect.section.name, {})
    return section.get(expect.key, ABSENT)


def _not_as_planned(expect):
    section = expect.section
    if section.kind is SectionKind.SSO_SESSION:
        label = f"sso-session '{strip_control_characters(section.name)}'"
    else:
        label = profile_subject(section.name)
    if expect.value is ABSENT:
        return (
            f'{label} would still have {expect.key} after the edit, so '
            "the file wasn't changed."
        )
    return (
        f"{label} wouldn't have {expect.key} = "
        f"{strip_control_characters(str(expect.value))} after the edit, so "
        "the file wasn't changed."
    )
