# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import contextlib

from tests import mock

FULL_DISK = OSError(28, 'No space left on device')


def failing_writes(error=FULL_DISK):
    """Make every ``PlanWriter`` write fail with ``error`` before it
    changes a file, as on a full disk."""
    return mock.patch(
        'awscli.customizations.credential_daemon.plan.mkstemp',
        side_effect=error,
    )


@contextlib.contextmanager
def counting(steps):
    """Count the calls of each ``(owner, attribute)`` in ``steps`` that
    return. Yields a list of the counts, in the order of ``steps``."""
    counts = [0] * len(steps)
    with contextlib.ExitStack() as stack:
        for i, (owner, attribute) in enumerate(steps):

            def count(i=i):
                counts[i] += 1

            stack.enter_context(_after(owner, attribute, count))
        yield counts


def crash_after(owner, attribute, n):
    """Stop the command with ``KeyboardInterrupt`` once the ``n``th call
    of ``owner.attribute`` returns (from 1), as Ctrl-C there does. Its
    ``except`` and ``finally`` blocks still run."""
    calls = [0]

    def crash():
        calls[0] += 1
        if calls[0] == n:
            raise KeyboardInterrupt()

    return _after(owner, attribute, crash)


def crash_points(steps, counts):
    """``(owner, attribute, n)`` for each call a run made, as ``counting``
    counted them, for ``crash_after``."""
    return [
        (owner, attribute, n)
        for (owner, attribute), count in zip(steps, counts)
        for n in range(1, count + 1)
    ]


def daemon_rows(fake):
    """What the fake holds: each credential's name, source and
    status."""
    return [
        (row['credential'], row['source'], row['status'])
        for row in fake.list_rows()
    ]


def _after(owner, attribute, then):
    real = getattr(owner, attribute)

    def call(*args, **kwargs):
        result = real(*args, **kwargs)
        then()
        return result

    return mock.patch.object(owner, attribute, call)
