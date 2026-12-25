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

from awscli.customizations.exceptions import ParamValidationError
from awscli.customizations.multiregion.pagination import (
    get_pagination_tokens,
)
from awscli.customizations.multiregion.validation import (
    MultiRegionSpec,
    parse_multi_regions,
    validate_call_parameters,
    validate_options,
)
from tests.unit.customizations.multiregion.utils import (
    globals_with,
    operation_model,
)


def input_tokens_for(session, service_name, operation_name):
    """The operation's modeled pagination input token names.

    These are read out of the shipped paginator/service models, the same
    way the CLI driver reads them, rather than restated from a list kept
    in the CLI's own source.
    """
    input_tokens, _ = get_pagination_tokens(
        session, operation_model(session, service_name, operation_name)
    )
    return input_tokens


class TestMultiRegionSpec:
    def test_no_regions_means_all(self):
        assert MultiRegionSpec().is_all is True

    def test_explicit_regions_are_a_tuple(self):
        spec = MultiRegionSpec(regions=['us-east-1', 'eu-west-1'])
        assert spec.regions == ('us-east-1', 'eu-west-1')
        assert spec.is_all is False

    def test_repr_shows_regions(self):
        spec = MultiRegionSpec(['us-east-1'])
        assert repr(spec) == "MultiRegionSpec(regions=('us-east-1',))"


class TestParseMultiRegions:
    def test_all_has_no_explicit_regions(self):
        spec = parse_multi_regions('all')
        assert spec.is_all is True
        assert spec.regions == ()

    def test_explicit_list_keeps_order(self):
        spec = parse_multi_regions('eu-west-1,us-east-1')
        assert spec.is_all is False
        assert spec.regions == ('eu-west-1', 'us-east-1')

    def test_whitespace_around_names_is_stripped(self):
        spec = parse_multi_regions('us-east-1 , eu-west-1')
        assert spec.regions == ('us-east-1', 'eu-west-1')

    def test_repeated_region_is_only_listed_once(self):
        # A region named twice is only called once, and the first
        # occurrence keeps its place in the order.
        spec = parse_multi_regions('us-east-1,eu-west-1,us-east-1')
        assert spec.regions == ('us-east-1', 'eu-west-1')

    def test_does_not_validate(self):
        spec = parse_multi_regions('all,not-a-region,')
        assert spec.regions == ('all', 'not-a-region', '')


def validate(value, session, parsed_globals=None):
    validate_options(
        parse_multi_regions(value), parsed_globals or globals_with(), session
    )


class TestValidateOptions:
    @pytest.mark.parametrize(
        'value',
        [
            'all',
            'us-east-1',
            'eu-west-1,us-east-1',
            'cn-north-1,cn-northwest-1',
            'us-gov-west-1,us-gov-east-1',
        ],
    )
    def test_valid_value_is_accepted(self, session, value):
        validate(value, session)

    def test_region_not_yet_in_shipped_region_list_is_accepted(self, session):
        # A name that matches the partition's regionRegex but that the
        # shipped endpoint data does not know about is deliberately
        # accepted so that a brand new region works before the CLI data
        # catches up.
        assert 'us-east-99' not in session.get_available_regions('ec2')
        validate('us-east-99', session)

    @pytest.mark.parametrize(
        'value, message',
        [
            ('us-east-1,', 'the region list has an empty entry'),
            ('', 'the region list has an empty entry'),
            ('not-a-region', '"not-a-region" is not a valid region name.'),
            (
                'us-east-1,cn-north-1',
                'all regions must be in the same partition (us-east-1 is '
                'in "aws", cn-north-1 is in "aws-cn").',
            ),
            (
                'all,us-east-1',
                '"all" cannot be combined with explicit region names.',
            ),
        ],
    )
    def test_invalid_value_is_rejected(self, session, value, message):
        with pytest.raises(ParamValidationError) as excinfo:
            validate(value, session)
        assert f'--multi-regions: {message}' in str(excinfo.value)

    @pytest.mark.parametrize('value', ['us-east-1', 'all'])
    def test_endpoint_url_is_rejected(self, session, value):
        with pytest.raises(ParamValidationError) as excinfo:
            validate(
                value, session, globals_with(endpoint_url='https://localhost')
            )
        assert str(excinfo.value) == (
            '--endpoint-url cannot be used together with --multi-regions.'
        )

    def test_region_is_rejected_with_a_list_of_regions(self, session):
        with pytest.raises(ParamValidationError) as excinfo:
            validate('us-east-1', session, globals_with(region='us-east-1'))
        assert str(excinfo.value) == (
            '--region can only be used with --multi-regions all, where it '
            'chooses the partition and the region that lists the enabled '
            'regions.'
        )

    def test_region_is_accepted_with_all(self, session):
        # It finds the partition and lists the enabled regions, like the
        # default region would.
        validate('all', session, globals_with(region='eu-west-1'))


class TestValidateCallParameters:
    def test_modeled_input_token_is_rejected(self, session):
        input_tokens = input_tokens_for(session, 'ec2', 'DescribeVpcs')
        assert input_tokens == frozenset(['NextToken'])
        with pytest.raises(ParamValidationError) as excinfo:
            validate_call_parameters({'NextToken': 'token'}, input_tokens)
        assert str(excinfo.value) == (
            '--next-token (NextToken) cannot be used together with '
            '--multi-regions because pagination tokens are specific to one '
            'region.'
        )

    def test_modeled_input_token_is_rejected_among_other_parameters(
        self, session
    ):
        input_tokens = input_tokens_for(session, 'dynamodb', 'ListTables')
        assert input_tokens == frozenset(['ExclusiveStartTableName'])
        with pytest.raises(ParamValidationError) as excinfo:
            validate_call_parameters(
                {'Limit': 5, 'ExclusiveStartTableName': 'widgets'},
                input_tokens,
            )
        assert str(excinfo.value).startswith(
            '--exclusive-start-table-name (ExclusiveStartTableName) cannot be '
            'used together with '
        )

    def test_ordinary_parameters_pass(self, session):
        input_tokens = input_tokens_for(session, 'ec2', 'DescribeVpcs')
        assert (
            validate_call_parameters(
                {'VpcIds': ['vpc-1'], 'MaxResults': 5, 'DryRun': False},
                input_tokens,
            )
            is None
        )

    def test_empty_parameters_pass(self, session):
        input_tokens = input_tokens_for(session, 'ec2', 'DescribeVpcs')
        assert validate_call_parameters({}, input_tokens) is None

    def test_pagination_config_without_a_token_passes(self, session):
        input_tokens = input_tokens_for(session, 'ec2', 'DescribeVpcs')
        assert (
            validate_call_parameters(
                {'PaginationConfig': {'PageSize': 10, 'MaxItems': 100}},
                input_tokens,
            )
            is None
        )

    def test_token_of_another_operation_passes(self, session):
        # ``Marker`` paginates ``lambda list-functions`` but means
        # nothing to ``ec2 describe-vpcs``, so only the tokens this
        # operation models are rejected.
        input_tokens = input_tokens_for(session, 'ec2', 'DescribeVpcs')
        assert 'Marker' in input_tokens_for(session, 'lambda', 'ListFunctions')
        assert 'Marker' not in input_tokens
        assert validate_call_parameters({'Marker': 'token'}, input_tokens) is (
            None
        )
