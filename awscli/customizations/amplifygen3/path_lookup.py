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
"""Find the programs the CLI runs (a container runtime, git, a package manager).

On Windows a program started by bare name, and ``shutil.which``, look in the
current folder before PATH, so a ``docker.exe`` in the folder a command runs
from would run in place of the installed one. :func:`find_on_path` searches
the folders on PATH alone, and callers start the absolute path it returns.
"""

import errno
import os

# What Windows uses when PATHEXT is unset.
_DEFAULT_PATHEXT = ".COM;.EXE;.BAT;.CMD"


def _windows():
    return os.name == "nt"


def _is_executable(path):
    if not os.path.isfile(path):
        return False
    # Windows has no execute bit: a file with a PATHEXT ending runs.
    return _windows() or os.access(path, os.X_OK)


def _candidates(name):
    """The file names that start ``name``: on Windows, it with each PATHEXT
    ending in order, unless it already has one of them."""
    if not _windows():
        return [name]
    endings = [
        e
        for e in os.environ.get("PATHEXT", _DEFAULT_PATHEXT).split(os.pathsep)
        if e
    ]
    if any(name.lower().endswith(e.lower()) for e in endings):
        return [name]
    return [name + e for e in endings]


def find_on_path(name):
    """The absolute path of the program ``name`` in a folder on PATH, or None.

    Never the current folder: an empty, ``.`` or other relative PATH entry is
    skipped. A ``name`` with a folder in it is checked as given.
    """
    if os.path.dirname(name):
        path = os.path.abspath(name)
        return path if _is_executable(path) else None
    for folder in os.environ.get("PATH", os.defpath).split(os.pathsep):
        # A relative entry names a folder under the current one.
        if not folder or not os.path.isabs(folder):
            continue
        for candidate in _candidates(name):
            path = os.path.join(folder, candidate)
            if _is_executable(path):
                return path
    return None


def not_found(name):
    """The error starting ``name`` raises when it is not on PATH."""
    return FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), name)
