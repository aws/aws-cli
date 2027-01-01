# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import os
import stat
import sys

import pytest

import awscli

AWSCLI_DIR = os.path.dirname(os.path.abspath(awscli.__file__))
EXECUTABLE_BITS = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH


def _executable_files(root, extensions):
    for dirpath, _, filenames in os.walk(root):
        for filename in filenames:
            if not filename.endswith(extensions):
                continue
            path = os.path.join(dirpath, filename)
            if os.stat(path).st_mode & EXECUTABLE_BITS:
                yield os.path.relpath(path, AWSCLI_DIR)


@pytest.mark.skipif(
    sys.platform == 'win32', reason='Windows has no executable file bit.'
)
def test_example_files_are_not_executable():
    examples_dir = os.path.join(AWSCLI_DIR, 'examples')
    executable = sorted(_executable_files(examples_dir, ('.rst',)))
    assert not executable, (
        'Documentation example files must not have the executable bit set '
        f'(chmod a-x): {", ".join(executable)}'
    )


@pytest.mark.skipif(
    sys.platform == 'win32', reason='Windows has no executable file bit.'
)
def test_python_modules_are_not_executable():
    executable = sorted(_executable_files(AWSCLI_DIR, ('.py',)))
    assert not executable, (
        'Python modules in awscli must not have the executable bit set '
        f'(chmod a-x): {", ".join(executable)}'
    )
