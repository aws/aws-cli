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
"""Path checks that are cheap to import.

The model loader asks "is this a file the CLI ships?" for every model
file, on every command. These helpers answer it without importing the
rest of ``awscli.localfs``.
"""

import functools
import os


@functools.cache
def default_internal_roots():
    """The folders of files the CLI ships: botocore's and the CLI's data.

    Cached: both come from module locations, which don't change while
    the process runs.
    """
    from botocore.loaders import Loader

    import awscli

    return (
        os.path.abspath(Loader.BUILTIN_DATA_PATH),
        os.path.join(
            os.path.dirname(os.path.abspath(awscli.__file__)), 'data'
        ),
    )


def is_within(path, root):
    """Lexical containment of two already-resolved paths."""
    path = os.path.normcase(path)
    root = os.path.normcase(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


@functools.lru_cache(maxsize=64)
def _real_absolute_roots(roots):
    return tuple(os.path.realpath(r) for r in roots)


def real_roots(roots):
    """``os.path.realpath`` of each root.

    Absolute roots are resolved once per process. Policy roots are the
    CLI's own install folders or folders a command or sandbox chose for
    this invocation; neither is re-linked while the CLI runs. Relative
    roots depend on the current folder, so they are resolved each time.
    """
    roots = tuple(os.fspath(r) for r in roots)
    if all(os.path.isabs(r) for r in roots):
        return _real_absolute_roots(roots)
    return tuple(os.path.realpath(r) for r in roots)


def in_roots(path, roots):
    """Return whether the real path of ``path`` is under one of ``roots``."""
    if not roots:
        return False
    real = os.path.realpath(os.fspath(path))
    return any(is_within(real, r) for r in real_roots(roots))
