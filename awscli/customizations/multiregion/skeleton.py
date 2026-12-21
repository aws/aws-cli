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
"""``--generate-cli-skeleton`` for a command run with ``--multi-regions``."""

from awscli.customizations.multiregion import MULTI_REGIONS_DEST
from awscli.customizations.multiregion.merge import label_region_response
from awscli.customizations.multiregion.pagination import get_pagination_tokens
from awscli.customizations.multiregion.validation import parse_multi_regions


def get_multi_regions_spec(parsed_args):
    """The ``MultiRegionSpec`` of the command, or None without the option."""
    value = getattr(parsed_args, MULTI_REGIONS_DEST, None)
    # Already validated when the operation's arguments were parsed.
    return None if value is None else parse_multi_regions(value)


def remove_input_tokens(session, operation_model, skeleton):
    """Leave out the input tokens, which --multi-regions rejects."""
    input_tokens, _ = _get_pagination_tokens(session, operation_model)
    for token in input_tokens:
        skeleton.pop(token, None)


def generate_output_skeleton(
    session,
    operation_caller,
    operation_model,
    call_parameters,
    parsed_globals,
    spec,
):
    """Print the output skeleton the way --multi-regions prints results."""
    # One region stands for all of them, so that no API call is needed to
    # find the regions and the skeleton shows one example of each list,
    # like a single-region skeleton.
    region = (
        spec.regions[0]
        if spec.regions
        else session.get_config_variable('region') or 'us-east-1'
    )
    client = session.create_client(
        operation_model.service_model.service_name,
        region_name=region,
        verify=parsed_globals.verify_ssl,
    )
    response = operation_caller._make_client_call(
        client, operation_model.name, call_parameters, parsed_globals
    )
    _, response_tokens = _get_pagination_tokens(session, operation_model)
    skeleton, _ = label_region_response(response, region, response_tokens)
    if response_tokens:
        # Where the token that resumes a --max-items listing goes.
        skeleton['NextToken'] = 'NextToken'
    operation_caller._display_response(
        operation_model.name, skeleton, parsed_globals
    )
    return 0


def _get_pagination_tokens(session, operation_model):
    return get_pagination_tokens(
        session, operation_model.service_model.service_name, operation_model
    )
