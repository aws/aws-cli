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
import os
import stat

import pytest

from awscli.compat import is_windows
from awscli.customizations.agenttoolkit.fsutils import (
    open_exclusive,
    open_read,
)


def test_open_read_names_the_path_of_a_folder(tmp_path):
    with pytest.raises(OSError) as e:
        open_read(str(tmp_path), binary=False, encoding='utf-8')
    assert e.value.filename == str(tmp_path)
    assert str(tmp_path) in str(e.value)


def test_open_read_reads(tmp_path):
    path = tmp_path / 'f.json'
    path.write_text('{}', encoding='utf-8')
    with open_read(str(path), binary=False, encoding='utf-8') as f:
        assert f.read() == '{}'


def test_open_exclusive_creates_with_mode(tmp_path):
    path = tmp_path / 'new'
    with open_exclusive(str(path), mode=0o600) as f:
        f.write(b'data')
    assert path.read_bytes() == b'data'
    if not is_windows:
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_open_exclusive_refuses_an_existing_file(tmp_path):
    path = tmp_path / 'existing'
    path.write_bytes(b'old')
    with pytest.raises(FileExistsError):
        with open_exclusive(str(path), mode=0o600) as f:
            f.write(b'new')
    assert path.read_bytes() == b'old'


@pytest.mark.skipif(is_windows, reason='symlinks need privileges on Windows')
def test_open_exclusive_never_writes_through_a_dangling_link(tmp_path):
    outside = tmp_path / 'outside'
    link = tmp_path / 'link'
    os.symlink(outside, link)
    with pytest.raises(FileExistsError):
        with open_exclusive(str(link), mode=0o600) as f:
            f.write(b'data')
    assert not outside.exists()
