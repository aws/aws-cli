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
"""Custom (``custom``) integration-type plugin.

The N+1 bring-your-own-resource type: it connects any AWS resource
with no first-party integration. The customer supplies the
environment variables their application needs at runtime and,
optionally, the ARN of the resource behind them, so the plugin
validates only the generic ARN shape (no per-service allowlist --
"any resource" is the point) and opts into customer-supplied env
vars via :attr:`supports_customer_env_vars`.

``--arn`` is optional: not every custom target is ARN-addressable,
so a custom integration may carry only customer-defined environment
variables with no backing AWS resource (``CustomConfiguration.
ResourceArn`` is optional on the wire). The service of the resource
is not modeled.
"""

from __future__ import annotations

import re
from collections import OrderedDict
from typing import (
    Any,
    Dict,
    Optional,
    TextIO,
    TypedDict,
)

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.integration.type_plugins import (
    IntegrationTypePlugin,
    detail_line,
)


# Generic AWS ARN shape:
#   arn:<partition>:<service>:<region>:<account>:<resource>
# Region and account are optional segments — S3 bucket ARNs
# (arn:aws:s3:::bucket) and IAM ARNs (arn:aws:iam::123456789012:role/x)
# legitimately leave them empty. Everything after the account segment
# is the resource part, which may itself contain colons and slashes.
_CUSTOM_ARN_RE = re.compile(
    r'^arn:[a-z0-9-]+:[a-z0-9-]+:[a-z0-9-]*:\d{0,12}:.+$'
)


CustomRawConfig = TypedDict(
    'CustomRawConfig',
    {
        'id': str,
        'arn': str,
    },
    total=False,
)


class CustomResourceConfig(TypedDict, total=False):
    """Custom tagged-union inner shape (the value under the
    ``custom`` key). ``ResourceArn`` is optional: an env-var-only
    custom integration omits it entirely.
    """

    ResourceArn: str


class CustomParsedConfig(TypedDict):
    """The ``ResourceConfiguration`` shape produced by the plugin."""

    custom: CustomResourceConfig


def _validate_resource_arn(arn: str) -> None:
    """Raise :class:`ValidationError` if ``arn`` is not a
    syntactically valid AWS resource ARN."""
    if not _CUSTOM_ARN_RE.match(arn):
        raise ValidationError(
            f"Invalid AWS resource ARN: '{arn}'. Expected format: "
            f"arn:<partition>:<service>:<region>:<account>:"
            f"<resource>."
        )


def _service_from_arn(arn: str) -> str:
    """Return the service segment of ``arn``, or ``''`` when the
    string is not shaped like an ARN."""
    parts = arn.split(':')
    if len(parts) < 3 or parts[0] != 'arn':
        return ''
    return parts[2]


class CustomIntegrationPlugin(IntegrationTypePlugin):
    """Integration-type plugin for ``custom``."""

    #: The service registers this type as the bare string ``custom``
    #: rather than the ``aws:<service>:<resource>`` form the
    #: first-party types use (``IntegrationType.CUSTOM`` on the
    #: service side).
    type_id = 'custom'
    # Declared explicitly: the base property derives the shorthand
    # from the middle segment of a three-part type_id, which a bare
    # type_id has none of.
    shorthand = 'custom'
    # Wire name for this type's ResourceConfiguration union member,
    # distinct from `shorthand` since the union members are capitalised.
    wire_member = 'Custom'
    RAW_CONFIG_TYPE = CustomRawConfig
    # The customer owns this type's env vars; the create/edit frames
    # gate --integ-env-var / --integ-secret-env-var / --integ-secret-env-file /
    # --integ-env-var-unset on this flag.
    supports_customer_env_vars = True
    # No session-policy fragment can be synthesized for an arbitrary
    # resource, so the app can only reach it when the environment
    # runs with --role-permissions-mode full; the connect frame
    # prints that advisory.
    requires_full_permissions_mode = True
    # A bare id carries no service, region, or account, so it cannot
    # be promoted to an ARN locally.
    id_flag_help = None
    arn_flag_help = (
        'ARN of the AWS resource the environment variables refer to. '
        'It is stored for reference only and does not give your app '
        'access to the resource.'
    )

    def connect_arg_table(self) -> 'OrderedDict[str, CustomArgument]':
        arg_table: 'OrderedDict[str, CustomArgument]' = OrderedDict()
        arg_table['integ-env-var'] = CustomArgument(
            name='integ-env-var',
            help_text=(
                'Plaintext environment variable to pass to your app, as '
                'KEY=VALUE. VALUE cannot be empty. Repeat the flag for '
                'more.'
            ),
            action='append',
            required=False,
        )
        # action='append' collects a list; a scalar-string
        # argument_model would make BasicCommand's schema validation
        # reject it (see cache/utils.py). env_vars.py validates the
        # entries instead.
        arg_table['integ-env-var'].argument_model = None
        arg_table['integ-secret-env-var'] = CustomArgument(
            name='integ-secret-env-var',
            help_text=(
                'Name of a secret environment variable to pass to your '
                'app. Repeat the flag for more. The value is read from '
                'the file given with --integ-secret-env-file, so it '
                'never appears in your shell history, and it is never '
                'displayed after it is stored.'
            ),
            action='append',
            required=False,
        )
        arg_table['integ-secret-env-var'].argument_model = None
        arg_table['integ-secret-env-file'] = CustomArgument(
            name='integ-secret-env-file',
            help_text=(
                'Path to a dotenv file, one KEY=VALUE per line (the '
                'same format as ``aws amplifygen3 var upload``). Only '
                'the keys named with --integ-secret-env-var are read; '
                'other keys are ignored, so you can pass your app\'s '
                '.env file.'
            ),
            required=False,
        )
        return arg_table

    def raw_config_from_args(self, parsed_args) -> Dict[str, Any]:
        # The env-var flags feed the command frame's env-var spec,
        # not the resource config, so this type contributes no
        # raw_config keys of its own.
        return {}

    def connect_description(self) -> str:
        return (
            'Register an integration that holds the environment '
            'variables your app needs to use a resource, such as a '
            'queue URL or the URL and key of a third-party service, and '
            'connect it to an app environment. Pass --arn to record the '
            'AWS resource the variables refer to, or omit it for an '
            'integration with no AWS resource.\n'
            '\n'
            'A custom integration gives your app no AWS permissions, '
            "and it can be connected only to environments whose role "
            "permissions mode is 'full'. Set the mode with ``aws "
            'amplifygen3 env edit --role-permissions-mode full``. In '
            "'full' mode the app can use every permission of the "
            "environment's IAM role; the role Amplify creates for an "
            'environment has the AWS managed PowerUserAccess policy. To '
            'limit what the app can do, give the environment your own '
            'role with ``aws amplifygen3 env edit --role-arn``.'
        )

    def connect_examples(self) -> str:
        return (
            'Connect an SQS queue with a plaintext variable and a '
            'secret whose value comes from a dotenv file::\n'
            '\n'
            '    $ aws amplifygen3 integ connect custom --name orders-queue \\\n'
            '        --arn arn:aws:sqs:us-east-1:123456789012:orders \\\n'
            '        --integ-env-var QUEUE_URL=https://sqs.us-east-1.'
            'amazonaws.com/123456789012/orders \\\n'
            '        --integ-secret-env-var API_KEY \\\n'
            '        --integ-secret-env-file secrets.env\n'
            '\n'
            'Create an env-var-only integration (no AWS resource) for '
            'a third-party endpoint::\n'
            '\n'
            '    $ aws amplifygen3 integ connect custom --name payments-api \\\n'
            '        --integ-env-var PAYMENTS_URL=https://api.example.'
            'com \\\n'
            '        --integ-secret-env-var PAYMENTS_TOKEN \\\n'
            '        --integ-secret-env-file secrets.env\n'
        )

    def build_resource_configuration_from_user_values(
        self,
        raw_config: CustomRawConfig,
        current_resource_configuration: Optional[Dict[str, Any]] = None,
    ) -> CustomParsedConfig:
        id_value = raw_config.get('id')
        arn_value = raw_config.get('arn')
        if id_value and arn_value:
            raise ValidationError('--id and --arn are mutually exclusive.')
        if id_value:
            raise ValidationError(
                'custom does not accept --id: there is no service '
                'context to build an ARN from. Pass --arn with the '
                'full ARN of the resource instead.'
            )
        if not arn_value:
            # Env-var-only custom integration: no backing AWS
            # resource, so the union member carries no ResourceArn.
            return {'Custom': {}}
        _validate_resource_arn(arn_value)
        # ResourceArn is optional on the wire's CustomConfiguration
        # member, so it's omitted rather than sent empty when absent.
        return {'Custom': {'ResourceArn': arn_value}}

    def render_resource_reference(
        self,
        service_response: Dict[str, Any],
        stream: TextIO,
    ) -> None:
        arn = (
            service_response.get('ResourceConfiguration', {})
            .get('Custom', {})
            .get('ResourceArn', '')
        )
        if not arn:
            # Env-var-only integration: nothing to describe here, the
            # frame still prints the env-var summary.
            return
        stream.write(detail_line('ARN', arn))
        service = _service_from_arn(arn)
        if service:
            stream.write(detail_line('Service', service))
