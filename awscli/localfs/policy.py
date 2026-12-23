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
"""File-system policy for one CLI invocation."""

import dataclasses
import enum
import os
from typing import Optional


class SymlinkMode(enum.Enum):
    """What a folder walk does when it meets a symbolic link."""

    FOLLOW = 'follow'
    # os.walk's default: follow links to files, never enter links to
    # folders. For commands whose historical walk was a plain os.walk.
    FOLLOW_FILES = 'follow-files'
    WITHIN_ROOT = 'within-root'
    SKIP = 'skip'
    ERROR = 'error'


class LinkAtWriteTarget(enum.Enum):
    """What a write does when the target path is a symbolic link."""

    WRITE_THROUGH = 'write-through'
    REPLACE = 'replace'
    REFUSE = 'refuse'


class SkipReporting(enum.Enum):
    SILENT = 'silent'
    WARN = 'warn'
    REPORT = 'report'


class PathKind(enum.Enum):
    INPUT_FILE = 'input-file'
    INPUT_DIR = 'input-dir'
    INPUT_ANY = 'input-any'
    OUTPUT_FILE = 'output-file'
    OUTPUT_DIR = 'output-dir'

    @property
    def is_input(self):
        return self in (
            PathKind.INPUT_FILE,
            PathKind.INPUT_DIR,
            PathKind.INPUT_ANY,
        )


class PolicyViolation(Exception):
    """An operation was refused because of the file-system policy."""


class PathOutsideRoot(PolicyViolation):
    """A path falls outside the policy's root or allowed roots."""


class PolicyNotEnforceable(PolicyViolation):
    """The policy asks for something the consumer cannot honor."""


class ArchiveLimitExceeded(PolicyViolation):
    """An archive exceeds an extraction limit (entries, size, ratio)."""


# Fields a sandbox can fix. Once fixed, ``narrow`` may only tighten them.
_TIGHTENING_ORDER = {
    'symlinks': [
        SymlinkMode.FOLLOW,
        SymlinkMode.FOLLOW_FILES,
        SymlinkMode.WITHIN_ROOT,
        SymlinkMode.SKIP,
        SymlinkMode.ERROR,
    ],
    'link_at_write_target': [
        LinkAtWriteTarget.WRITE_THROUGH,
        LinkAtWriteTarget.REPLACE,
        LinkAtWriteTarget.REFUSE,
    ],
}


@dataclasses.dataclass(frozen=True)
class FileSystemPolicy:
    """Immutable description of how the CLI touches the local file system.

    The defaults reproduce the CLI's historical behavior: follow every
    link, write through links, no containment, special files allowed,
    and each call site keeps its own atomic-write behavior.
    """

    symlinks: SymlinkMode = SymlinkMode.FOLLOW
    link_at_write_target: LinkAtWriteTarget = LinkAtWriteTarget.WRITE_THROUGH
    root: Optional[str] = None
    allow_special_files: bool = True
    atomic_writes: Optional[bool] = None
    skip_reporting: SkipReporting = SkipReporting.SILENT
    read_only: bool = False
    allowed_roots: tuple[str, ...] = ()
    # Folders of files the CLI ships (service models, CLI data). They
    # are readable under any containment policy and never writable.
    internal_roots: tuple[str, ...] = ()
    # Whether walks treat a Windows junction as a link. CPython does
    # not (``os.path.islink``, ``DirEntry.is_symlink()`` and ``os.walk``
    # see an ordinary folder), and neither did the CLI, so the default
    # policy and the pre-existing ``--no-follow-symlinks`` flag leave it
    # off. A mode chosen with ``AWS_CLI_FILE_SYMLINKS`` or ``--symlinks``
    # (other than ``follow``) turns it on, so the opt-in modes judge
    # junctions as they judge symlinks. No effect off Windows.
    junctions_are_links: bool = False
    # Names of fields a sandbox has fixed; ``narrow`` may only tighten them.
    locked: frozenset = frozenset()

    def narrow(self, **overrides):
        """Return a copy of this policy with ``overrides`` applied.

        Raises:
            PolicyViolation: an override would loosen a locked field.
        """
        for name, value in overrides.items():
            if name not in self.locked:
                continue
            current = getattr(self, name)
            if not _is_tightening(name, current, value):
                raise PolicyViolation(
                    f'File-system policy field "{name}" is fixed at '
                    f'{_display(current)} and cannot be changed to '
                    f'{_display(value)}.'
                )
        if 'root' in overrides and overrides['root'] is not None:
            overrides['root'] = os.path.abspath(overrides['root'])
        for name in ('allowed_roots', 'internal_roots'):
            if name in overrides:
                overrides[name] = tuple(
                    os.path.abspath(r) for r in overrides[name]
                )
        return dataclasses.replace(self, **overrides)

    @property
    def follows_links(self):
        return self.symlinks is SymlinkMode.FOLLOW


def _display(value):
    return getattr(value, 'value', value)


def _is_tightening(name, current, new):
    if current == new:
        return True
    if name in _TIGHTENING_ORDER:
        order = _TIGHTENING_ORDER[name]
        return order.index(new) >= order.index(current)
    if name == 'read_only':
        return bool(new) or not current
    if name == 'allow_special_files':
        return not new or not current
    if name == 'junctions_are_links':
        return bool(new) or not current
    if name == 'allowed_roots':
        if not current:
            return True
        return bool(new) and all(
            any(_is_within(r, c) for c in current) for r in new
        )
    if name == 'root':
        return current is None or (
            new is not None and _is_within(new, current)
        )
    return False


def _is_within(path, root):
    path = os.path.normcase(os.path.abspath(path))
    root = os.path.normcase(os.path.abspath(root))
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def symlink_mode_from_string(value):
    try:
        return SymlinkMode(value)
    except ValueError:
        choices = ', '.join(m.value for m in SymlinkMode)
        raise ValueError(
            f'Invalid symlink mode "{value}". Valid values: {choices}.'
        )
