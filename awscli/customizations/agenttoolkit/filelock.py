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
import contextlib

from awscli.localfs.lazy import get_localfs

DEFAULT_TIMEOUT = 10
_RETRY_INTERVAL = 0.05


@contextlib.contextmanager
def file_lock(path, timeout=None):
    """Hold an exclusive lock on ``path``, creating it if needed.

    The lock isn't reentrant: taking it again in the same process, even
    from the same thread, waits for ``timeout`` and raises.

    :param timeout: Seconds to wait. Defaults to ``DEFAULT_TIMEOUT``.
    :raises TimeoutError: if the lock isn't acquired in time.
    """
    if timeout is None:
        timeout = DEFAULT_TIMEOUT
    with get_localfs().lock(
        path,
        timeout=timeout,
        poll_interval=_RETRY_INTERVAL,
        create_parents=True,
    ):
        yield
