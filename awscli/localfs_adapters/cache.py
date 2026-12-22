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
"""A ``JSONFileCache`` whose file access goes through localfs."""

import os

from botocore.compat import json
from botocore.utils import JSONFileCache

from awscli.localfs_adapters._io import LazyLocalFS


class LocalFSJSONFileCache(JSONFileCache):
    """Drop-in ``botocore.utils.JSONFileCache`` that uses ``LocalFS``.

    Under the default policy every operation matches the parent class:

    * ``in``: ``os.path.isfile`` (follows links).
    * read: text mode, locale encoding, follows links; ``OSError`` and
      ``ValueError`` become ``KeyError``.
    * write: the folder is created with ``os.makedirs`` (mode 0777 less
      umask) when missing; the file is opened ``O_WRONLY|O_CREAT`` with
      mode 0600 at creation, truncated in place and rewritten (not an
      atomic replace), and an existing file keeps its mode.
    * delete: unlinks the file; a missing file raises ``KeyError``.

    A stricter policy can refuse a read or write (for example a cache file
    that is a symbolic link); that ``PolicyViolation`` propagates rather
    than being reported as a cache miss.
    """

    def __init__(
        self,
        working_dir=JSONFileCache.CACHE_DIR,
        dumps_func=None,
        localfs=None,
    ):
        super().__init__(working_dir=working_dir, dumps_func=dumps_func)
        self._localfs = LazyLocalFS(localfs)

    def __contains__(self, cache_key):
        actual_key = self._convert_cache_key(cache_key)
        return self._localfs.get().is_file(actual_key)

    def __getitem__(self, cache_key):
        """Retrieve value from a cache key."""
        actual_key = self._convert_cache_key(cache_key)
        fs = self._localfs.get()
        try:
            with fs.open_read(actual_key, binary=False) as f:
                return json.load(f)
        except (OSError, ValueError):
            raise KeyError(cache_key)

    def __delitem__(self, cache_key):
        actual_key = self._convert_cache_key(cache_key)
        try:
            self._localfs.get().remove(actual_key)
        except FileNotFoundError:
            raise KeyError(cache_key)

    def __setitem__(self, cache_key, value):
        full_key = self._convert_cache_key(cache_key)
        try:
            file_content = self._dumps(value)
        except (TypeError, ValueError):
            raise ValueError(
                f"Value cannot be cached, must be JSON serializable: {value}"
            )
        fs = self._localfs.get()
        if not os.path.isdir(self._working_dir):
            fs.makedirs(self._working_dir, exist_ok=True)
        # secret=True gives 0600 at creation; truncate=False opens with
        # O_WRONLY|O_CREAT and the explicit truncate() below empties the
        # file in place, as the parent class does.
        with fs.open_write(
            full_key,
            binary=False,
            secret=True,
            truncate=False,
            atomic=False,
        ) as f:
            f.truncate()
            f.write(file_content)


# Lets call sites switch with an import change only.
JSONFileCache = LocalFSJSONFileCache
