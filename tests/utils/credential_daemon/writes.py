# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from awscli.customizations.credential_daemon import plan
from tests import mock

FULL_DISK = OSError(28, 'No space left on device')


def failing_writes(error=FULL_DISK):
    """Make every ``PlanWriter`` write fail with ``error`` before it
    changes a file, as on a full disk."""
    return mock.patch(
        'awscli.customizations.credential_daemon.plan.mkstemp',
        side_effect=error,
    )


def failing_write_number(n, error=FULL_DISK):
    """Make the ``n``th ``PlanWriter`` write fail with ``error`` (from 1),
    and the others work. The mock's ``call_count`` counts the writes."""
    real = plan.mkstemp

    def mkstemp(*args, **kwargs):
        if fake.call_count == n:
            raise error
        return real(*args, **kwargs)

    fake = mock.Mock(side_effect=mkstemp)
    return mock.patch(
        'awscli.customizations.credential_daemon.plan.mkstemp', fake
    )
