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
"""S3 (aws:s3:bucket) integration-type plugin.

Owns S3-specific bucket-name/ARN validation, ``ResourceConfiguration``
construction, and the resource-reference rendering.
"""

import re
from typing import (
    Any,
    Dict,
    Optional,
    TextIO,
    TypedDict,
)

from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.integration.type_plugins import (
    IntegrationTypePlugin,
    detail_line,
)


S3RawConfig = TypedDict(
    'S3RawConfig',
    {'id': str, 'arn': str},
    total=False,
)


class S3ResourceConfig(TypedDict):
    """S3 tagged-union inner shape (the value under the ``s3`` key)."""

    BucketArn: str


class S3ParsedConfig(TypedDict):
    """The ``ResourceConfiguration`` shape produced by the S3 plugin."""

    s3: S3ResourceConfig


# S3 bucket-name rules: 3–63 chars, lowercase alphanumeric/dot/hyphen,
# must start and end with an alphanumeric.
_S3_BUCKET_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9\-.]{1,61}[a-z0-9]$')
# Match S3 bucket ARN prefixes across every AWS partition (commercial,
# GovCloud, China, ISO, ISO-B): ``arn:aws[-<partition>]:s3:::``.
_S3_ARN_PREFIX_RE = re.compile(r'^arn:aws(-[a-z-]+)?:s3:::')
# Default prefix for the ``--id`` → ARN construction path; users in
# non-commercial partitions supply ``--arn`` directly.
_S3_ARN_PREFIX = 'arn:aws:s3:::'


def _validate_bucket_name(name: str) -> None:
    """Raise :class:`ValidationError` if ``name`` is not a legal S3
    bucket name."""
    if not _S3_BUCKET_NAME_RE.match(name):
        raise ValidationError(f"Invalid S3 bucket name: '{name}'.")


def _validate_bucket_arn(arn: str) -> None:
    """Raise :class:`ValidationError` if ``arn`` is not a legal S3
    bucket ARN.

    S3 bucket ARNs are ``arn:<partition>:s3:::<name>`` — exactly five
    colons, no region or account segments. Accepts every AWS partition.
    """
    if not _S3_ARN_PREFIX_RE.match(arn):
        raise ValidationError(
            f"Invalid S3 bucket ARN: '{arn}'. "
            f"Expected format: arn:<partition>:s3:::<bucket-name>."
        )
    if arn.count(':') != 5:
        raise ValidationError(
            f"Invalid S3 bucket ARN: '{arn}'. "
            f"S3 bucket ARNs do not contain region or account "
            f"segments."
        )


class S3IntegrationPlugin(IntegrationTypePlugin):
    """Integration-type plugin for ``aws:s3:bucket``."""

    type_id = 'aws:s3:bucket'
    # Wire name for this type's ResourceConfiguration union member,
    # distinct from `shorthand` since the union members are capitalised.
    wire_member = 'S3'
    # shorthand inherited from base property — derives 's3' from
    # the middle segment of type_id.
    # Default ``accepted_config_keys`` derives the keyset from this.
    RAW_CONFIG_TYPE = S3RawConfig
    id_flag_help = (
        'Name of an existing S3 bucket. The CLI turns it into the ARN '
        'arn:aws:s3:::NAME. Pass this or --arn.'
    )
    arn_flag_help = (
        'ARN of an existing S3 bucket, for example arn:aws:s3:::my-bucket.'
    )

    def connect_description(self) -> str:
        return (
            'Register an existing S3 bucket as an integration and '
            'connect it to an app environment. Identify the bucket with '
            '--id (its name) or --arn; one of them is required. Your '
            'app gets BUCKET_NAME and BUCKET_REGION, and its IAM role '
            'is allowed to read, write, delete, and list the objects in '
            'the bucket.'
        )

    def connect_examples(self) -> str:
        return (
            'Register a bucket by name and connect it to the '
            'preview environment::\n'
            '\n'
            '    $ aws amplifygen3 integ connect s3 --name assets '
            '--id my-existing-bucket\n'
            '\n'
            'Register a bucket by ARN::\n'
            '\n'
            '    $ aws amplifygen3 integ connect s3 --name assets '
            '--arn arn:aws:s3:::my-existing-bucket\n'
        )

    def build_resource_configuration_from_user_values(
        self,
        raw_config: S3RawConfig,
        current_resource_configuration: Optional[Dict[str, Any]] = None,
    ) -> S3ParsedConfig:
        id_value = raw_config.get('id')
        arn_value = raw_config.get('arn')
        if id_value and arn_value:
            raise ValidationError('--id and --arn are mutually exclusive.')
        if arn_value:
            _validate_bucket_arn(arn_value)
            return {'S3': {'BucketArn': arn_value}}
        if id_value:
            _validate_bucket_name(id_value)
            return {
                'S3': {'BucketArn': f'{_S3_ARN_PREFIX}{id_value}'},
            }
        raise ValidationError(
            'An existing S3 bucket is required: pass --id (bucket '
            'name) or --arn (arn:<partition>:s3:::<bucket-name>).'
        )

    def render_resource_reference(
        self,
        service_response: Dict[str, Any],
        stream: TextIO,
    ) -> None:
        arn = (
            service_response.get('ResourceConfiguration', {})
            .get('S3', {})
            .get('BucketArn', '')
        )
        stream.write(detail_line('Bucket', arn))
