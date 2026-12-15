# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Checks of the access keys stored in a credential daemon."""

from tests.utils.credential_daemon import (
    DEFAULT_IAM_USER_PRINCIPAL,
    KIND_IAM_USER,
)
from tests.utils.credential_daemon.real import real_target


def _sealed_pair(credential):
    secrets = credential.secrets
    return (secrets['access_key_id'], secrets['secret_access_key'])


def assert_keys_stored(
    fake, pair, name='keys.dev', principal=DEFAULT_IAM_USER_PRINCIPAL
):
    """``pair`` is stored under ``name``, as far as the target shows it."""
    credential = fake.credential(name)
    assert credential is not None
    assert credential.kind == KIND_IAM_USER
    assert credential.principal == principal
    # credsd never hands stored keys back, so only the fake shows the pair.
    if not real_target():
        assert _sealed_pair(credential) == pair


def assert_keys_not_stored(fake, pair, name='keys.dev'):
    """``pair`` isn't stored under ``name``."""
    # Only the fake shows the sealed pair. On a real credential daemon the
    # test's other checks (exit code, files) say nothing was replaced.
    if not real_target():
        assert _sealed_pair(fake.credential(name)) != pair
