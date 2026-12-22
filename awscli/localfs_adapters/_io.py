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
"""Small helpers shared by the botocore adapters."""


class LazyLocalFS:
    """Holds a ``LocalFS``, or looks one up on first use.

    Adapters are often built before (or without) a session, so they
    accept ``localfs=None`` and fall back to ``get_localfs(None)``,
    which applies the environment's default policy. ``localfs`` may also
    be a zero-argument callable that returns the ``LocalFS``, so that
    building an adapter does not import ``awscli.localfs``.
    """

    def __init__(self, localfs=None):
        self._localfs = None
        self._factory = None
        if callable(localfs) and not hasattr(localfs, 'policy'):
            self._factory = localfs
        else:
            self._localfs = localfs

    def peek(self):
        """The ``LocalFS`` if it has been looked up already, else ``None``."""
        return self._localfs

    def get(self):
        if self._localfs is None:
            if self._factory is not None:
                self._localfs = self._factory()
            else:
                from awscli.localfs import get_localfs

                self._localfs = get_localfs(None)
        return self._localfs
