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

from botocore.paginate import TokenDecoder, TokenEncoder

from awscli.customizations.exceptions import ParamValidationError
from awscli.customizations.paginate import get_paginator_config

# Where botocore puts the resume token of a paginated listing.
_AGGREGATED_RESUME_TOKEN = 'NextToken'


def encode_token(region, region_token):
    """Token that resumes in ``region``, at ``region_token`` if given."""
    return TokenEncoder().encode({'region': region, 'token': region_token})


def decode_token(token, regions):
    """The index of the region to resume in, and that region's token."""
    try:
        decoded = TokenDecoder().decode(token)
        region, region_token = decoded['region'], decoded['token']
    except Exception:
        raise ParamValidationError(
            '--starting-token is not a token returned by a command run '
            'with --multi-regions.'
        )
    if region not in regions:
        raise ParamValidationError(
            f'--starting-token resumes in {region}, which is not one of '
            'the regions of --multi-regions.'
        )
    return regions.index(region), region_token


def get_pagination_tokens(session, operation_model):
    """The members that carry pagination state rather than data.

    Returns the input members that resume pagination in one region, and
    the output members that are pagination state.
    """
    config = get_paginator_config(
        session,
        operation_model.service_model.service_name,
        operation_model.name,
    )
    if config is None:
        # The allowlist only has unpaginated commands without a model.
        return frozenset(), frozenset()
    input_tokens = frozenset(_as_list(config.get('input_token')))
    # Some services echo the input token, e.g. efs describe-file-systems.
    response_tokens = {_AGGREGATED_RESUME_TOKEN, *input_tokens}
    for key in ('output_token', 'more_results'):
        response_tokens.update(_as_list(config.get(key)))
    return input_tokens, frozenset(response_tokens)


def pop_pagination_tokens(response, response_tokens):
    """Remove the tokens; return whether any of them had a value."""
    truncated = False
    for token in response_tokens:
        if response.pop(token, None):
            truncated = True
    return truncated


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return list(value)


def region_parameters(parameters, max_items, starting_token):
    """One region's parameters, with its own MaxItems and StartingToken."""
    if 'PaginationConfig' not in parameters:
        return parameters
    config = dict(parameters['PaginationConfig'])
    config.pop('StartingToken', None)
    if starting_token is not None:
        config['StartingToken'] = starting_token
    if max_items is not None:
        config['MaxItems'] = max_items
    return dict(parameters, PaginationConfig=config)


def count_items(page_iterator, response):
    # botocore counts --max-items against the first result key.
    items = page_iterator.result_keys[0].search(response)
    return len(items) if items else 0
