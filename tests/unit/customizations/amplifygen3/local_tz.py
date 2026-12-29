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
"""Pin the process's local timezone for a block of a test.

``datetime.astimezone()`` with no argument, which renders a wire
timestamp in the host's zone, reads the C runtime's timezone. A test
that asserts on the rendered text must fix that zone, or it passes only
on a host in the zone its author used.

The zone is given as ``TZ`` text in the form both the POSIX C library and
the Windows UCRT parse: a name, then the offset *west* of UTC, so
``UTC0`` is UTC and ``UTC-5`` is five hours *east* of it. (IANA names such
as ``Etc/GMT-5`` are POSIX only.)
"""

import contextlib
import ctypes
import os
import time


def _reload_local_tz():
    """Make the C runtime re-read the ``TZ`` environment variable."""
    if hasattr(time, 'tzset'):
        time.tzset()
    else:
        # Windows has no ``time.tzset``; the UCRT's ``_tzset`` does the
        # same job for ``datetime.astimezone()``.
        ctypes.CDLL('ucrtbase')._tzset()


@contextlib.contextmanager
def local_tz(tz):
    """Run the block with the local timezone set to ``tz`` (``TZ`` text,
    e.g. ``UTC-5`` for UTC+05:00), then restore the previous one."""
    previous = os.environ.get('TZ')
    os.environ['TZ'] = tz
    _reload_local_tz()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = previous
        _reload_local_tz()


def utc_local_tz():
    """Run the block with the local timezone set to UTC."""
    return local_tz('UTC0')
