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
"""Bedrock (aws:bedrock:model) integration-type plugin.

Owns Bedrock-specific model-ARN validation, ``ResourceConfiguration``
construction, and resource-reference rendering. The integration
references one foundation model, one system-defined inference
profile, or every foundation model and inference profile in any
Region. The CLI does not request model access (see
``connect_description``).
"""

from typing import (
    Any,
    Dict,
    Optional,
    TextIO,
    Tuple,
    TypedDict,
)

from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.integration.type_plugins import (
    IntegrationTypePlugin,
    detail_line,
)


class BedrockRawConfig(TypedDict, total=False):
    """``raw_config`` schema: the frame-owned keys only. ``region``
    carries the resolved resource region for the all-models case,
    where no ARN is present to encode it.
    """

    id: str
    arn: str
    region: str


class BedrockResourceConfig(TypedDict, total=False):
    """Bedrock tagged-union inner shape."""

    RegionName: str
    ModelId: str


class BedrockParsedConfig(TypedDict):
    """The ``ResourceConfiguration`` shape produced by the plugin."""

    bedrock: BedrockResourceConfig


_MODEL_ARN_RESOURCE_PREFIX = 'foundation-model/'
_PROFILE_ARN_RESOURCE_PREFIX = 'inference-profile/'
_APP_PROFILE_ARN_RESOURCE_PREFIX = 'application-inference-profile/'

_EXPECTED_ARN_SHAPES = (
    '"arn:aws:bedrock:REGION::foundation-model/MODEL_ID" or '
    '"arn:aws:bedrock:REGION:ACCOUNT:inference-profile/PROFILE_ID"'
)


def _invalid_arn(arn: str) -> ValidationError:
    return ValidationError(
        f'Invalid Bedrock model ARN: "{arn}". Expected {_EXPECTED_ARN_SHAPES}.'
    )


def _parse_model_arn(arn: str) -> Tuple[str, str]:
    """Parse a Bedrock model ARN into ``(model_id, region)``.

    Two shapes are accepted, matching what the service resolves from
    ``ModelId``:

    * Foundation model, a region-scoped AWS-managed resource with an
      empty account segment:
      ``arn:<partition>:bedrock:<region>::foundation-model/<model_id>``.
    * System-defined inference profile, which carries the account:
      ``arn:<partition>:bedrock:<region>:<account>:inference-profile/<profile_id>``.
      The profile id (e.g. ``us.anthropic.claude-...``) is sent as
      ``ModelId``; the service resolves the profile and scopes the
      session policy to it and to every model it routes to.

    Application inference profiles are rejected with their own message
    because the service supports only system-defined ones.

    Model IDs themselves contain colons (e.g. ``...-v1:0``), so the
    split is bounded to keep the trailing id intact.
    """
    parts = arn.split(':', 5)
    if (
        len(parts) != 6
        or parts[0] != 'arn'
        or parts[2] != 'bedrock'
        or not parts[3]
    ):
        raise _invalid_arn(arn)
    region, account, resource = parts[3], parts[4], parts[5]
    if resource.startswith(_MODEL_ARN_RESOURCE_PREFIX):
        model_id = resource[len(_MODEL_ARN_RESOURCE_PREFIX) :]
    elif resource.startswith(_PROFILE_ARN_RESOURCE_PREFIX):
        if not account:
            raise _invalid_arn(arn)
        model_id = resource[len(_PROFILE_ARN_RESOURCE_PREFIX) :]
    elif resource.startswith(_APP_PROFILE_ARN_RESOURCE_PREFIX):
        raise ValidationError(
            f'Application inference profiles are not supported: "{arn}". '
            f'Pass a foundation-model ARN or a system-defined '
            f'inference-profile ARN '
            f'(arn:aws:bedrock:REGION:ACCOUNT:inference-profile/PROFILE_ID).'
        )
    else:
        raise _invalid_arn(arn)
    if not model_id:
        raise _invalid_arn(arn)
    return model_id, region


class BedrockIntegrationPlugin(IntegrationTypePlugin):
    """Integration-type plugin for ``aws:bedrock:model``."""

    type_id = 'aws:bedrock:model'
    # Wire name for this type's ResourceConfiguration union member,
    # distinct from `shorthand` since the union members are capitalised.
    wire_member = 'Bedrock'
    RAW_CONFIG_TYPE = BedrockRawConfig
    # A bare --id carries no region, and
    # build_resource_configuration_from_user_values rejects it, so
    # the flag has no reachable success case and is not registered.
    id_flag_help = None
    arn_flag_help = (
        'ARN of a foundation model, as '
        'arn:aws:bedrock:REGION::foundation-model/MODEL_ID, or of a '
        'system-defined inference profile, as '
        'arn:aws:bedrock:REGION:ACCOUNT:inference-profile/PROFILE_ID. A '
        'foundation model must be available in that Region and support '
        'on-demand invocation; for a model offered only through an '
        'inference profile, pass the profile ARN. Application '
        'inference profiles are not accepted. Omit this flag to allow '
        'all foundation models and inference profiles, in any Region.'
    )

    def connect_description(self) -> str:
        return (
            'Register Amazon Bedrock as an integration and connect it '
            'to an app environment. Pass --arn to allow a single '
            'foundation model or system-defined inference profile; use '
            'a profile for models that are only offered through one, '
            'such as recent Anthropic Claude models. Omit it to allow '
            'all foundation models and inference profiles, in any '
            'Region.\n'
            '\n'
            'Your app gets BEDROCK_REGION, plus BEDROCK_MODEL_ID (the '
            'model or profile id) when --arn is passed. BEDROCK_REGION '
            'is the Region in the ARN, '
            'or without --arn, the Region given with --region.\n'
            '\n'
            'Bedrock turns on most models the first time they are '
            'called. Two things can still block that first call. First, '
            'a model sold through AWS Marketplace, such as an Anthropic '
            'model, needs the aws-marketplace:Subscribe permission, which '
            'the app does not have. Second, an Anthropic model older than '
            "Claude Opus 4.7 also needs Bedrock's one-time use-case form. "
            'So call each new model once yourself, for example in the '
            'Bedrock console playground, before the app does. The CLI '
            "does not request model access for you. For Bedrock's current "
            'rules, see https://docs.aws.amazon.com/bedrock/latest/'
            'userguide/model-access.html.'
        )

    def connect_examples(self) -> str:
        return (
            'Connect a single foundation model this account already '
            'has access to::\n'
            '\n'
            '    $ aws amplifygen3 integ connect bedrock --name chat-model \\\n'
            '        --arn arn:aws:bedrock:us-east-1::'
            'foundation-model/amazon.nova-pro-v1:0\n'
            '\n'
            'Connect a system-defined (cross-Region) inference '
            'profile::\n'
            '\n'
            '    $ aws amplifygen3 integ connect bedrock --name claude \\\n'
            '        --arn arn:aws:bedrock:us-east-1:123456789012:'
            'inference-profile/us.anthropic.claude-haiku-4-5-20251001-v1:0\n'
            '\n'
            'Connect all foundation models and inference profiles::\n'
            '\n'
            '    $ aws amplifygen3 integ connect bedrock --name models\n'
        )

    def build_resource_configuration_from_user_values(
        self,
        raw_config: BedrockRawConfig,
        current_resource_configuration: Optional[Dict[str, Any]] = None,
    ) -> BedrockParsedConfig:
        # The region comes from a full ARN, or from the frame, or from
        # the stored record on an edit. A bare --id carries none of
        # those and is rejected.
        arn = raw_config.get('arn')
        if arn:
            model_id, region = _parse_model_arn(arn)
            return {
                'Bedrock': {
                    'RegionName': region,
                    'ModelId': model_id,
                }
            }
        if raw_config.get('id'):
            raise ValidationError(
                'Referencing a Bedrock model by --id is not '
                'supported here because the model region cannot be '
                'resolved. Pass --arn with a full model or inference '
                f'profile ARN ({_EXPECTED_ARN_SHAPES}), which encodes '
                'the region.'
            )
        # No model named: the service grants every foundation model
        # and inference profile in any Region (a region wildcard, so
        # cross-region inference profiles work). The region here only
        # sets BEDROCK_REGION; it does not bound the grant. ModelId is
        # omitted entirely, which is how the wire contract expresses
        # "all models".
        region = raw_config.get('region') or (
            (current_resource_configuration or {})
            .get('Bedrock', {})
            .get('RegionName')
        )
        if not region:
            raise ValidationError(
                'Could not resolve a region for the Bedrock '
                'integration. Pass --arn with a full model or inference '
                f'profile ARN ({_EXPECTED_ARN_SHAPES}), or set --region.'
            )
        return {'Bedrock': {'RegionName': region}}

    def render_resource_reference(
        self,
        service_response: Dict[str, Any],
        stream: TextIO,
    ) -> None:
        model_id = (
            service_response.get('ResourceConfiguration', {})
            .get('Bedrock', {})
            .get('ModelId', '')
        )
        if model_id:
            stream.write(detail_line('Model', model_id))
        else:
            # Serves an all-models integration and any existing record
            # whose stored configuration has no ModelId. Say "any
            # Region" explicitly: the grant is region-wildcarded, and
            # the BEDROCK_REGION shown alongside is not a bound.
            stream.write(
                detail_line(
                    'Model',
                    'all foundation models and inference profiles, in any '
                    'Region',
                )
            )
