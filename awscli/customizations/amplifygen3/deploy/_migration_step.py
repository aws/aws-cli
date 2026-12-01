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
"""A deployment's steps, as ``GetDeployment`` reports them.

``GetDeployment.Steps`` carries three steps -- ``Build``, ``Migration`` and
``Deploy`` -- each with a ``Status`` (``NOT_STARTED``, ``IN_PROGRESS``,
``SUCCEEDED`` or ``FAILED``), a ``StartedAt`` and an ``EndedAt``. ``Migration``
additionally carries ``AppliedMigrationNames`` and ``SkippedMigrationNames``.

A step is present from the moment the deployment is created, and only when the
deployment has that work to do: a frontend-only app's deployment has no
``Migration``. A migration step with nothing to apply is ``SUCCEEDED`` with an
empty ``AppliedMigrationNames``.

Read a step through :func:`deployment_step` (or :func:`migration_step`, kept
because most callers want that one) rather than walking ``Steps`` by hand, so
a deployment with no ``Steps`` at all is handled in one place.
"""

from datetime import timezone

from awscli.customizations.amplifygen3.deploy._timestamps import (
    _coerce_to_datetime,
)

#: Every step name the wire defines. The order is a tie-break only, never the
#: order the service runs them in (it may run ``Migration`` before ``Build``):
#: which step is running is read from each step's own ``Status``, and finished
#: steps are ordered by their ``EndedAt``.
STEP_NAMES = ('Build', 'Migration', 'Deploy')

__all__ = [
    'STEP_NAMES',
    'deployment_step',
    'ended_epoch',
    'migration_step',
    'seconds_since_start',
    'timespan_seconds',
]


def deployment_step(deployment, name):
    """``deployment``'s ``Steps.<name>``, or ``None`` when it has none."""
    return ((deployment or {}).get('Steps') or {}).get(name) or None


def migration_step(deployment):
    """The deployment's ``Steps.Migration``, or ``None`` when it has none."""
    return deployment_step(deployment, 'Migration')


def timespan_seconds(timed):
    """``timed``'s ``StartedAt``-to-``EndedAt`` span in seconds, or ``None``.

    Takes anything the wire stamps with that pair -- a step, or the deployment
    itself, which carries its own ``StartedAt``/``EndedAt`` beside ``Steps``.

    Measured by the service, so it is the real duration rather than the slice
    of it a watching CLI happened to observe: work that starts and finishes
    between two polls still reports correctly, and a client that attaches late
    does not under-report.

    ``None`` when either end is missing (still running, or one the service did
    not timestamp) or when the pair does not parse, so a caller renders no
    duration rather than a wrong one. A negative interval (clock skew between
    the two stamps) is also rejected for the same reason.
    """
    started = _coerce_to_datetime((timed or {}).get('StartedAt'))
    ended = _coerce_to_datetime((timed or {}).get('EndedAt'))
    if started is None or ended is None:
        return None
    try:
        seconds = (ended - started).total_seconds()
    except TypeError:
        # One stamp tz-aware and the other naive: not subtractable. The wire
        # is UTC by contract, so this is a deserialiser quirk, not a value to
        # guess at.
        return None
    return seconds if seconds >= 0 else None


def seconds_since_start(timed, now_epoch):
    """Seconds from ``timed``'s ``StartedAt`` to ``now_epoch``, or ``None``.

    For a clock counting something still running, started from when the
    service says it started rather than from when a poll first saw it.

    ``now_epoch`` is this host's wall clock, so the result carries any skew
    between it and the service. A negative result -- this host's clock behind
    the service's -- is rejected as ``None``, so the caller falls back to its
    own measure rather than showing a time that has not passed yet.
    """
    started = _coerce_to_datetime((timed or {}).get('StartedAt'))
    if started is None:
        return None
    if started.tzinfo is None:
        # The wire is UTC by contract (`_timestamps.py` `format_timestamp`).
        started = started.replace(tzinfo=timezone.utc)
    seconds = now_epoch - started.timestamp()
    return seconds if seconds >= 0 else None


def ended_epoch(timed):
    """``timed``'s ``EndedAt`` as epoch seconds, or ``None`` when it has none."""
    ended = _coerce_to_datetime((timed or {}).get('EndedAt'))
    if ended is None:
        return None
    if ended.tzinfo is None:
        ended = ended.replace(tzinfo=timezone.utc)
    return ended.timestamp()
