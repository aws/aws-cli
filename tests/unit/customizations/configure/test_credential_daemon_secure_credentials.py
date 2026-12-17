# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from awscli.customizations.configure import (
    credential_daemon_secure_credentials,
)
from awscli.customizations.credential_daemon.secure_credentials.eligibility import (
    Done,
    Outcome,
)


@pytest.mark.parametrize('outcome', list(Outcome))
def test_every_outcome_has_one_text(outcome):
    texts = [
        credential_daemon_secure_credentials._ERROR_CODES,
        credential_daemon_secure_credentials._NOT_MOVED_REASONS,
        credential_daemon_secure_credentials._DONE_TEXTS,
    ]
    assert [outcome in text for text in texts].count(True) == 1


def test_a_profile_no_rule_covers_isnt_moved():
    done = Done(Outcome.CANT_MOVE, ('c\x1bi',))
    assert credential_daemon_secure_credentials._done_text(done) == (
        "Profile 'ci' can't be moved by this command. Nothing was moved."
    )
