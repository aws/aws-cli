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
"""Which sessions telemetry may be collected from.

The same shape as ``agenttoolkit/hint.py``, which has the same problem: the
Agent Toolkit API exists in one commercial region, so that module refuses to
run its wizard for callers outside the commercial partition. Kept local for
now; the region lookup wants extracting once there is a third caller.
"""

import logging
import re
from functools import lru_cache

from botocore.loaders import Loader

LOG = logging.getLogger(__name__)

#: The only partition telemetry is collected from.
TELEMETRY_PARTITION = 'aws'


@lru_cache(maxsize=1)
def _partitions():
    """``partitions.json``, read once per process.

    7 KB and roughly 0.2 ms to parse, against the 1.2 MB ``endpoints.json``
    that going through the session's endpoint resolver would pull in -- and
    reading it directly also avoids ``get_component('endpoint_resolver')``,
    which is deprecated and warns.

    Cached because this sits on the startup path of every command and a fresh
    ``Loader`` defeats botocore's own per-instance cache.
    """
    return Loader().load_data('partitions')['partitions']


def region_partition(region):
    """The partition id for ``region``, or ``None`` if it belongs to none.

    Both lookups botocore itself uses: the explicit region list, then the
    partition's ``regionRegex`` for regions too new to be listed.
    """
    for partition in _partitions():
        if region in partition.get('regions', {}):
            return partition['id']
        regex = partition.get('regionRegex')
        if regex and re.match(regex, region):
            return partition['id']
    return None


def is_telemetry_partition(session) -> bool:
    """Whether ``session`` targets the partition telemetry is collected in.

    The collection endpoint is a commercial us-west-2 API, so emitting from
    a session configured for another partition -- ``aws-cn``, ``aws-us-gov``,
    the ISO partitions, ``aws-eusc`` -- would carry the metric across a
    partition boundary. Those invocations go unmeasured instead.

    The partition comes from the session's resolved region, which accounts for
    ``--region``, ``AWS_REGION``, ``AWS_DEFAULT_REGION`` and the active
    profile, and is matched against botocore's own partition data rather than
    a region-name pattern of our own: the commercial list keeps growing
    (``mx-``, ``il-``) and a local copy would drift out of date.

    A region belonging to no known partition answers False, as does any
    failure resolving one. An unrecognized region is not evidence of being in
    the commercial partition.

    A session with no region at all answers True. The other partitions share
    no region with the commercial one and offer no usable default, so reaching
    one without a configured region does not happen in practice -- whereas
    leaving the region unset is ordinary in commercial, and refusing there
    would silence most collection rather than protect anyone.
    """
    try:
        region = session.get_config_variable('region')
        if not region:
            return True
        return region_partition(region) == TELEMETRY_PARTITION
    except Exception:
        LOG.debug(
            'Could not resolve the partition; skipping telemetry',
            exc_info=True,
        )
        return False
