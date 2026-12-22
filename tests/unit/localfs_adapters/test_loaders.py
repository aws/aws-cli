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
import gzip
import json
import os
import sys
from unittest import mock

import pytest
from botocore.loaders import JSONFileLoader, Loader

from awscli.localfs import default_internal_roots
from awscli.localfs import FileSystemPolicy, LocalFS, PolicyViolation
from awscli.localfs_adapters.loaders import (
    LocalFSJSONFileLoader,
    create_localfs_loader,
)

needs_posix = pytest.mark.skipif(
    sys.platform == 'win32', reason='symlinks need privileges on Windows'
)

DATA = {'test_key_1': 'v', 'non_ascii': '\u00e9\u4e2d', 'n': [1, 2]}


@pytest.fixture
def customer_dir(tmp_path):
    (tmp_path / 'plain.json').write_bytes(
        json.dumps(DATA, ensure_ascii=False).encode('utf-8')
    )
    with gzip.open(tmp_path / 'packed.json.gz', 'wb') as f:
        f.write(json.dumps(DATA).encode('utf-8'))
    return tmp_path


def localfs_loader(policy=None):
    return LocalFSJSONFileLoader(localfs=LocalFS(policy))


@pytest.mark.parametrize('name', ['plain', 'packed'])
def test_same_result_as_botocore(customer_dir, name):
    path = str(customer_dir / name)
    expected = JSONFileLoader().load_file(path)
    actual = localfs_loader().load_file(path)
    assert actual == expected == DATA
    assert list(actual) == list(expected)


def test_missing_returns_none(customer_dir):
    assert localfs_loader().load_file(str(customer_dir / 'nope')) is None


def test_exists_unchanged(customer_dir):
    loader = localfs_loader()
    assert loader.exists(str(customer_dir / 'packed'))
    assert not loader.exists(str(customer_dir / 'nope'))


def test_customer_file_goes_through_localfs(customer_dir):
    fs = LocalFS()
    loader = LocalFSJSONFileLoader(localfs=fs)
    with mock.patch.object(fs, 'open_read', wraps=fs.open_read) as op:
        loader.load_file(str(customer_dir / 'plain'))
    op.assert_called_once()


def test_builtin_model_bypasses_localfs():
    fs = mock.Mock()
    loader = LocalFSJSONFileLoader(localfs=fs)
    path = os.path.join(Loader.BUILTIN_DATA_PATH, 'endpoints')
    assert loader.is_internal(path + '.json')
    assert loader.load_file(path) is not None
    fs.open_read.assert_not_called()
    fs.is_file.assert_not_called()


def test_builtin_model_readable_under_root_policy(tmp_path):
    loader = localfs_loader(
        FileSystemPolicy(
            root=str(tmp_path), internal_roots=default_internal_roots()
        )
    )
    path = os.path.join(Loader.BUILTIN_DATA_PATH, 'endpoints')
    assert loader.load_file(path) is not None


def test_bootstrap_policy_treats_shipped_models_as_internal():
    from awscli.localfs import get_localfs

    fs = get_localfs(None)
    assert fs.is_internal(
        os.path.join(Loader.BUILTIN_DATA_PATH, 'endpoints.json')
    )


def test_policy_applies_to_customer_models(customer_dir, tmp_path_factory):
    elsewhere = tmp_path_factory.mktemp('root')
    loader = localfs_loader(FileSystemPolicy(root=str(elsewhere)))
    with pytest.raises(PolicyViolation):
        loader.load_file(str(customer_dir / 'plain'))


@needs_posix
def test_follows_links_by_default(customer_dir):
    os.symlink(customer_dir / 'plain.json', customer_dir / 'linked.json')
    assert localfs_loader().load_file(str(customer_dir / 'linked')) == DATA


def test_create_localfs_loader_keeps_search_paths(monkeypatch, tmp_path):
    monkeypatch.setenv('MY_MODELS', str(tmp_path))
    search = os.pathsep.join(['$MY_MODELS', '~/models'])
    loader = create_localfs_loader(search, localfs=LocalFS())
    assert isinstance(loader.file_loader, LocalFSJSONFileLoader)
    assert loader.search_paths == [
        str(tmp_path),
        os.path.expanduser('~/models'),
        Loader.CUSTOMER_DATA_PATH,
        Loader.BUILTIN_DATA_PATH,
    ]


def test_create_localfs_loader_loads_service_model():
    loader = create_localfs_loader(None, localfs=LocalFS())
    model = loader.load_service_model('sts', 'service-2')
    assert model['metadata']['endpointPrefix'] == 'sts'
