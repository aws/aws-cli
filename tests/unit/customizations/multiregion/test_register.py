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
import pytest
from botocore.hooks import HierarchicalEmitter

from awscli.customizations.multiregion import (
    MULTI_REGIONS_DEST,
    MULTI_REGIONS_NAME,
)
from awscli.customizations.multiregion.arguments import MultiRegionsArgument
from awscli.customizations.multiregion.register import register_multi_region
from tests.unit.customizations.multiregion.utils import (
    FakeOperationCommand,
    operation_model,
)


def build_argument_table(
    session,
    service_name,
    modeled_operation_name,
    cli_operation_name,
    argument_table=None,
):
    """Emit the command's building-argument-table event, as the CLI does."""
    if argument_table is None:
        argument_table = {}
    command = FakeOperationCommand(service_name, cli_operation_name)
    emitter = HierarchicalEmitter()
    register_multi_region(emitter)
    emitter.emit(
        f'building-argument-table.{service_name}.{cli_operation_name}',
        session=session,
        operation_model=operation_model(
            session, service_name, modeled_operation_name
        ),
        argument_table=argument_table,
        command=command,
    )
    return argument_table


class TestAddMultiRegionsArgument:
    def test_added_to_an_eligible_command(self, session):
        argument_table = build_argument_table(
            session, 'ec2', 'DescribeVpcs', 'describe-vpcs'
        )
        assert list(argument_table) == [MULTI_REGIONS_NAME]
        argument = argument_table[MULTI_REGIONS_NAME]
        assert isinstance(argument, MultiRegionsArgument)
        assert argument.cli_name == '--multi-regions'
        assert argument.py_name == MULTI_REGIONS_DEST

    def test_not_added_to_an_ineligible_command(self, session):
        argument_table = build_argument_table(
            session, 'ec2', 'TerminateInstances', 'terminate-instances'
        )
        assert argument_table == {}

    def test_command_with_its_own_option_of_that_name_is_an_error(
        self, session
    ):
        # For example a service adding a --multi-regions parameter to an
        # allowlisted command.  Neither option may silently win.
        with pytest.raises(ValueError) as excinfo:
            build_argument_table(
                session,
                'ec2',
                'DescribeVpcs',
                'describe-vpcs',
                argument_table={MULTI_REGIONS_NAME: object()},
            )
        assert 'aws ec2 describe-vpcs already has a --multi-regions' in str(
            excinfo.value
        )

    def test_command_that_is_not_allowlisted_keeps_its_own_option(
        self, session
    ):
        own_option = object()
        argument_table = build_argument_table(
            session,
            'ec2',
            'TerminateInstances',
            'terminate-instances',
            argument_table={MULTI_REGIONS_NAME: own_option},
        )
        assert argument_table[MULTI_REGIONS_NAME] is own_option
