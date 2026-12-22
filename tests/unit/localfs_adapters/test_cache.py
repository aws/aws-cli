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
import json
import os
import stat
import sys
from unittest import mock

import pytest
from botocore.utils import JSONFileCache as BotocoreJSONFileCache

from awscli.localfs import (
    FileSystemPolicy,
    LinkAtWriteTarget,
    LocalFS,
    PolicyViolation,
)
from awscli.localfs_adapters import cache as cache_module
from awscli.localfs_adapters.cache import LocalFSJSONFileCache

needs_posix = pytest.mark.skipif(
    sys.platform == 'win32', reason='POSIX modes and symlinks'
)


def make_localfs_cache(working_dir, **kwargs):
    return LocalFSJSONFileCache(working_dir, localfs=LocalFS(), **kwargs)


# Every parity test runs against botocore's class and the adapter.
CACHE_FACTORIES = [
    pytest.param(BotocoreJSONFileCache, id='botocore'),
    pytest.param(make_localfs_cache, id='localfs'),
]


@pytest.fixture(params=CACHE_FACTORIES)
def factory(request):
    return request.param


@pytest.fixture
def cache(factory, tmp_path):
    return factory(str(tmp_path))


class TestParity:
    def test_contains(self, cache):
        assert 'mykey' not in cache
        cache['mykey'] = {'foo': 'bar'}
        assert 'mykey' in cache

    def test_round_trip(self, cache):
        cache['mykey'] = {'foo': 'bar'}
        assert cache['mykey'] == {'foo': 'bar'}

    def test_missing_key_is_key_error(self, cache):
        with pytest.raises(KeyError):
            cache['missing']

    def test_invalid_json_is_key_error(self, cache, tmp_path):
        (tmp_path / 'bad.json').write_text('{not json')
        with pytest.raises(KeyError):
            cache['bad']

    def test_directory_at_key_is_key_error(self, cache, tmp_path):
        (tmp_path / 'adir.json').mkdir()
        assert 'adir' not in cache
        with pytest.raises(KeyError):
            cache['adir']

    def test_not_serializable(self, cache):
        with pytest.raises(ValueError, match='must be JSON serializable'):
            cache['mykey'] = set()

    def test_truncated_before_writing(self, cache, tmp_path):
        cache['mykey'] = {'a long key in the cache': 'a long value'}
        cache['mykey'] = {'a': 'b'}
        assert (tmp_path / 'mykey.json').read_text() == '{"a": "b"}'

    def test_working_dir_created(self, factory, tmp_path):
        working_dir = tmp_path / 'a' / 'b'
        c = factory(str(working_dir))
        c['foo'] = {'bar': 'baz'}
        assert c['foo'] == {'bar': 'baz'}

    def test_working_dir_created_concurrently(self, factory, tmp_path):
        working_dir = str(tmp_path / 'foo')
        c = factory(working_dir)
        real_isdir = os.path.isdir
        checked = []

        def racing_isdir(path):
            if not checked:
                checked.append(path)
                result = real_isdir(path)
                os.makedirs(working_dir)
                return result
            return real_isdir(path)

        with mock.patch('os.path.isdir', side_effect=racing_isdir):
            c['foo'] = {'bar': 'baz'}
        assert c['foo'] == {'bar': 'baz'}

    def test_custom_dumps(self, factory, tmp_path):
        def dumps(obj):
            return json.dumps(obj, default=lambda o: 'custom')

        c = factory(str(tmp_path), dumps_func=dumps)
        c['k'] = {'bar': object()}
        assert c['k'] == {'bar': 'custom'}

    def test_delete(self, cache, tmp_path):
        cache['k'] = {'a': 1}
        del cache['k']
        assert not (tmp_path / 'k.json').exists()
        with pytest.raises(KeyError):
            del cache['k']

    @needs_posix
    def test_new_file_is_0600(self, cache, tmp_path):
        cache['mykey'] = {'foo': 'bar'}
        mode = stat.S_IMODE(os.stat(tmp_path / 'mykey.json').st_mode)
        assert mode == 0o600

    @needs_posix
    def test_existing_file_keeps_its_mode(self, cache, tmp_path):
        path = tmp_path / 'mykey.json'
        path.write_text('{}')
        os.chmod(path, 0o644)
        cache['mykey'] = {'foo': 'bar'}
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o644

    @needs_posix
    def test_rewritten_in_place(self, cache, tmp_path):
        cache['mykey'] = {'foo': 'bar'}
        inode = os.stat(tmp_path / 'mykey.json').st_ino
        cache['mykey'] = {'foo': 'baz'}
        assert os.stat(tmp_path / 'mykey.json').st_ino == inode

    @needs_posix
    def test_new_dir_mode_follows_umask(self, factory, tmp_path):
        old = os.umask(0o022)
        try:
            factory(str(tmp_path / 'new'))['k'] = {}
        finally:
            os.umask(old)
        assert stat.S_IMODE(os.stat(tmp_path / 'new').st_mode) == 0o755

    @needs_posix
    def test_writes_and_reads_through_symlink(self, cache, tmp_path):
        real = tmp_path / 'real.json'
        real.write_text('{}')
        os.symlink(real, tmp_path / 'link.json')
        cache['link'] = {'a': 1}
        assert os.path.islink(tmp_path / 'link.json')
        assert json.loads(real.read_text()) == {'a': 1}
        assert cache['link'] == {'a': 1}


class TestLocalFSSpecific:
    def test_import_alias(self):
        assert cache_module.JSONFileCache is LocalFSJSONFileCache
        assert issubclass(LocalFSJSONFileCache, BotocoreJSONFileCache)

    def test_default_localfs_is_lazy(self, tmp_path):
        with mock.patch(
            'awscli.localfs_adapters._io.get_localfs',
            return_value=LocalFS(),
        ) as get_localfs:
            c = LocalFSJSONFileCache(str(tmp_path))
            get_localfs.assert_not_called()
            c['k'] = {'a': 1}
            assert c['k'] == {'a': 1}
        get_localfs.assert_called_once_with(None)

    def test_writes_through_localfs(self, tmp_path):
        fs = LocalFS()
        c = LocalFSJSONFileCache(str(tmp_path), localfs=fs)
        with mock.patch.object(fs, 'open_write', wraps=fs.open_write) as ow:
            c['k'] = {'a': 1}
        _, kwargs = ow.call_args
        assert kwargs['secret'] is True
        assert kwargs['truncate'] is False
        assert kwargs['atomic'] is False
        assert kwargs['binary'] is False

    def test_read_only_policy_refuses_write(self, tmp_path):
        fs = LocalFS(FileSystemPolicy(read_only=True))
        c = LocalFSJSONFileCache(str(tmp_path), localfs=fs)
        with pytest.raises(PolicyViolation):
            c['k'] = {'a': 1}

    @needs_posix
    def test_refuse_policy_refuses_symlinked_cache_file(self, tmp_path):
        real = tmp_path / 'real.json'
        real.write_text('{}')
        os.symlink(real, tmp_path / 'link.json')
        fs = LocalFS(
            FileSystemPolicy(link_at_write_target=LinkAtWriteTarget.REFUSE)
        )
        c = LocalFSJSONFileCache(str(tmp_path), localfs=fs)
        with pytest.raises(PolicyViolation):
            c['link'] = {'a': 1}
        assert real.read_text() == '{}'
