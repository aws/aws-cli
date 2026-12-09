# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from argparse import Namespace
from unittest import mock

import pytest

from awscli.customizations.assistant.client import (
    resolve_assistant_region,
    resolve_target_region,
)
from awscli.customizations.exceptions import ParamValidationError


def make_session(config_region=None):
    session = mock.Mock()
    session.get_config_variable.return_value = config_region
    return session


@pytest.mark.parametrize(
    'flag, configured, endpoint_url, expected',
    [
        ('eu-central-1', 'us-west-2', None, 'eu-central-1'),
        (None, 'eu-central-1', None, 'eu-central-1'),
        (None, None, None, 'us-east-1'),
        ('us-west-2', None, 'https://x', 'us-west-2'),
    ],
)
def test_assistant_region(flag, configured, endpoint_url, expected):
    parsed_globals = Namespace(region=flag, endpoint_url=endpoint_url)
    session = make_session(config_region=flag or configured)
    assert resolve_assistant_region(session, parsed_globals) == expected


def test_unsupported_assistant_region_is_an_error():
    parsed_globals = Namespace(region=None, endpoint_url=None)
    with pytest.raises(
        ParamValidationError, match='does not support us-west-2'
    ):
        resolve_assistant_region(
            make_session(config_region='us-west-2'), parsed_globals
        )


@pytest.mark.parametrize(
    'flag, session_region, expected',
    [
        ('us-west-2', 'us-east-1', 'us-west-2'),
        (None, 'us-east-1', 'us-east-1'),
        (None, None, 'us-east-1'),
    ],
)
def test_target_region(flag, session_region, expected):
    session = make_session(config_region=session_region)
    assert resolve_target_region(session, flag) == expected
