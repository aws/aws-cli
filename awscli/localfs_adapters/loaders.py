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
"""A botocore model-file loader that reads customer data through localfs.

The models shipped with the CLI (``botocore/data`` and ``awscli/data``)
are internal and are read directly. Model files found anywhere else
(``~/.aws/models``, folders listed in a customer-set ``AWS_DATA_PATH``)
are customer-supplied and are read with ``LocalFS.open_read``.
"""

import gzip
import logging

from botocore.compat import OrderedDict, json
from botocore.loaders import JSONFileLoader, create_loader

from awscli.localfs.roots import default_internal_roots, in_roots
from awscli.localfs_adapters._io import LazyLocalFS

LOG = logging.getLogger('botocore.loaders')


class LocalFSJSONFileLoader(JSONFileLoader):
    """``JSONFileLoader`` that reads customer model files via localfs.

    Under the default policy the result is the same as the parent class:
    ``os.path.isfile`` gates the read, the file is read as bytes and
    decoded as UTF-8, ``.json.gz`` files are decompressed, and links
    are followed.
    """

    def __init__(self, localfs=None):
        self._localfs = LazyLocalFS(localfs)

    def is_internal(self, full_path):
        """Shipped model files (the policy's ``internal_roots``) are read
        directly: they are always readable and this keeps model loading
        as fast as before.

        Until a customer file needs the ``LocalFS``, the check uses the
        default internal roots, which are the roots of the policy the
        lookup would return (``get_localfs`` registers the environment
        policy, whose ``internal_roots`` are these), so most commands
        never import ``awscli.localfs`` for model loading.
        """
        fs = self._localfs.peek()
        if fs is not None:
            return fs.is_internal(full_path)
        return in_roots(full_path, default_internal_roots())

    def _load_file(self, full_path, open_method):
        if self.is_internal(full_path):
            return super()._load_file(full_path, open_method)
        fs = self._localfs.get()
        if not fs.is_file(full_path):
            return
        with fs.open_read(full_path, binary=True) as raw:
            if open_method is open:
                payload = raw.read()
            else:
                # Only gzip is registered besides plain JSON.
                with gzip.GzipFile(fileobj=raw, mode='rb') as fp:
                    payload = fp.read()
        payload = payload.decode('utf-8')
        LOG.debug("Loading JSON file: %s", full_path)
        return json.loads(payload, object_pairs_hook=OrderedDict)


def create_localfs_loader(search_path_string=None, localfs=None):
    """``botocore.loaders.create_loader`` with a ``LocalFSJSONFileLoader``.

    Search-path handling (``$VAR`` then ``~`` expansion, default
    paths) is botocore's own.
    """
    loader = create_loader(search_path_string)
    loader.file_loader = LocalFSJSONFileLoader(localfs=localfs)
    return loader
