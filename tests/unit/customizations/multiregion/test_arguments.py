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
import botocore.session
import pytest

from awscli.customizations.exceptions import ParamValidationError
from awscli.customizations.multiregion.arguments import MultiRegionsArgument
from awscli.customizations.multiregion.caller import (
    MultiRegionOperationCaller,
)
from awscli.customizations.multiregion.validation import MultiRegionSpec
from tests.unit.customizations.multiregion.utils import (
    FakeOperationCommand,
    args_with,
    globals_with,
)


def make_argument(session):
    return MultiRegionsArgument(
        session, FakeOperationCommand('ec2', 'describe-vpcs')
    )


class TestMultiRegionsArgumentResolve:
    def test_gives_the_caller_the_parsed_spec(self, session):
        argument = make_argument(session)
        argument.resolve(
            args_with(multi_regions='us-east-1,eu-west-1'), globals_with()
        )
        spec = argument._command._operation_caller._spec
        assert isinstance(spec, MultiRegionSpec)
        assert spec.regions == ('us-east-1', 'eu-west-1')

    def test_gives_the_caller_all(self, session):
        argument = make_argument(session)
        argument.resolve(args_with(multi_regions='all'), globals_with())
        assert argument._command._operation_caller._spec.is_all is True

    def test_no_op_when_the_argument_is_absent(self, session):
        argument = make_argument(session)
        single_region_caller = argument._command._operation_caller
        argument.resolve(args_with(), globals_with())
        assert argument._command._operation_caller is single_region_caller

    def test_no_op_when_the_argument_is_none(self, session):
        argument = make_argument(session)
        single_region_caller = argument._command._operation_caller
        argument.resolve(args_with(multi_regions=None), globals_with())
        assert argument._command._operation_caller is single_region_caller

    def test_global_args_are_validated_before_the_region_list(self, session):
        # The conflicting option is reported even though the region list
        # would not parse either, so the user is told what to fix first.
        with pytest.raises(ParamValidationError) as excinfo:
            make_argument(session).resolve(
                args_with(multi_regions='not-a-region'),
                globals_with(region='us-west-2'),
            )
        assert str(excinfo.value).startswith(
            '--region can only be used with --multi-regions all'
        )


class TestResolveHandlerRegistration:
    def test_resolves_only_for_its_own_command(self):
        session = botocore.session.get_session()
        other = globals_with()
        own = globals_with()

        command = FakeOperationCommand('ec2', 'describe-vpcs')
        single_region_caller = command._operation_caller
        MultiRegionsArgument(session, command)

        session.emit(
            'operation-args-parsed.ec2.describe-subnets',
            parsed_args=args_with(multi_regions='us-east-1'),
            parsed_globals=other,
        )
        assert command._operation_caller is single_region_caller

        session.emit(
            'operation-args-parsed.ec2.describe-vpcs',
            parsed_args=args_with(multi_regions='us-east-1'),
            parsed_globals=own,
        )
        assert command._operation_caller._spec.regions == ('us-east-1',)

    def test_replaces_the_operation_caller_of_its_own_command(self):
        session = botocore.session.get_session()
        command = FakeOperationCommand('ec2', 'describe-vpcs')
        single_region_caller = command._operation_caller
        MultiRegionsArgument(session, command)

        session.emit(
            'operation-args-parsed.ec2.describe-vpcs',
            parsed_args=args_with(multi_regions='us-east-1,eu-west-1'),
            parsed_globals=globals_with(),
        )

        # The fan-out happens where the single-region call would be made,
        # after every calling-command handler has run.
        caller = command._operation_caller
        assert isinstance(caller, MultiRegionOperationCaller)
        assert caller._operation_caller is single_region_caller
        assert caller._spec.regions == ('us-east-1', 'eu-west-1')

    def test_keeps_the_operation_caller_without_the_option(self):
        session = botocore.session.get_session()
        command = FakeOperationCommand('ec2', 'describe-vpcs')
        single_region_caller = command._operation_caller
        MultiRegionsArgument(session, command)

        for value in ('us-east-1', None):
            session.emit(
                'operation-args-parsed.ec2.describe-vpcs',
                parsed_args=args_with(multi_regions=value),
                parsed_globals=globals_with(),
            )

        assert command._operation_caller is single_region_caller
