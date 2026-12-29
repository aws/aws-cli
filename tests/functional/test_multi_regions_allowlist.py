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
"""Checks of every --multi-regions allowlist entry against the models."""

import re

import botocore.session
import pytest

from awscli.customizations.multiregion.allowlist import ALLOWED_OPERATIONS
from awscli.customizations.multiregion.arguments import (
    MULTI_REGIONS_NAME,
    MultiRegionsArgument,
)
from awscli.customizations.multiregion.pagination import (
    get_pagination_tokens,
)
from awscli.customizations.paginate import get_paginator_config
from tests.unit.customizations.multiregion import (
    cli_command_table,
    get_cli_command,
    is_mergeable,
)


@pytest.fixture(scope='module')
def session():
    # Models are cached on the session, so one session for the module
    # keeps the sweeps cheap.
    return botocore.session.get_session()


# A model update can break the sweeps below, so they are marked as model
# validation and record the operation they check (see tests/conftest.py).
# The CLI command table is still built once for the module: the allowlist
# is a few hundred commands, and a driver per test would add minutes.
validates_allowlisted_models = pytest.mark.validates_models


def record_operation(record_property, command):
    operation_model = command._operation_model
    record_property('aws_service', operation_model.service_model.service_name)
    record_property('aws_operation', operation_model.name)


def allowlist_entries():
    return [
        (cli_service_name, operation_name)
        for cli_service_name, operations in sorted(ALLOWED_OPERATIONS.items())
        for operation_name in sorted(operations)
    ]


@validates_allowlisted_models
@pytest.mark.parametrize(
    'cli_service_name, operation_name', allowlist_entries()
)
def test_allowlisted_command_can_be_merged(
    session, cli_service_name, operation_name, record_property
):
    """Every entry names a real command whose response can be merged."""
    assert cli_service_name in cli_command_table()
    command = get_cli_command(cli_service_name, operation_name)
    record_operation(record_property, command)
    operation_model = command._operation_model
    _, tokens = get_pagination_tokens(session, operation_model)
    assert is_mergeable(operation_model, tokens)


@validates_allowlisted_models
@pytest.mark.parametrize(
    'cli_service_name, operation_name', allowlist_entries()
)
def test_allowlisted_command_has_no_multi_regions_option_of_its_own(
    cli_service_name, operation_name, record_property
):
    # Building the argument table raises if the command already defines
    # the option, for example after a service adds a parameter of that
    # name.
    command = get_cli_command(cli_service_name, operation_name)
    record_operation(record_property, command)
    argument = command.arg_table[MULTI_REGIONS_NAME]
    assert isinstance(argument, MultiRegionsArgument)


@validates_allowlisted_models
@pytest.mark.parametrize(
    'cli_service_name, operation_name', allowlist_entries()
)
def test_allowlisted_command_can_be_paged(
    session, cli_service_name, operation_name, record_property
):
    # A command the service paginates but botocore has no paginator model
    # for cannot be paged with --starting-token.  Token names are only
    # guessed here, so a wrong guess fails this test instead of shipping.
    command = get_cli_command(cli_service_name, operation_name)
    record_operation(record_property, command)
    operation_model = command._operation_model
    service_name = operation_model.service_model.service_name
    if get_paginator_config(session, service_name, operation_model.name):
        return
    input_shape = operation_model.input_shape
    members = input_shape.members if input_shape else {}
    assert not [
        name for name in members if re.search(r'(Token|Marker)s?$', name, re.I)
    ]


@validates_allowlisted_models
@pytest.mark.parametrize(
    'cli_service_name, operation_name', allowlist_entries()
)
def test_allowlisted_command_takes_no_required_input(
    cli_service_name, operation_name, record_property
):
    command = get_cli_command(cli_service_name, operation_name)
    record_operation(record_property, command)
    input_shape = command._operation_model.input_shape
    assert input_shape is None or not input_shape.required_members


# The names of read-only operations.  An operation named otherwise must
# be reviewed against the rules in allowlist.py, and added here when it
# is read-only, so that a mutating operation is never added by mistake.
READ_ONLY_OPERATION_PREFIXES = ('Describe', 'Get', 'List', 'Search')


@validates_allowlisted_models
@pytest.mark.parametrize(
    'cli_service_name, operation_name', allowlist_entries()
)
def test_allowlisted_command_is_named_like_a_read_only_operation(
    cli_service_name, operation_name, record_property
):
    command = get_cli_command(cli_service_name, operation_name)
    record_operation(record_property, command)
    assert command._operation_model.name.startswith(
        READ_ONLY_OPERATION_PREFIXES
    )
