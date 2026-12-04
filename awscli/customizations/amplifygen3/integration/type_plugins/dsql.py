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
"""DSQL (aws:dsql:cluster) integration-type plugin.

Owns DSQL-specific cluster ARN validation, ``ResourceConfiguration``
construction, and resource-reference rendering. The cluster must
already exist: ``aws amplifygen3 integ connect dsql`` registers it
by ARN.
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


# Default DatabaseUser when none is supplied via --database-user.
# Every DSQL cluster has an 'admin' role, so it's the safe default
# and the backfill for a partial edit.
_DEFAULT_DATABASE_USER = 'admin'

# DSQL cluster ARN pattern:
#   arn:aws(-[^:]+)?:dsql:[a-z0-9-]{1,20}:[0-9]{12}:cluster/[a-z0-9]{26}
# Cluster identifiers are exactly 26 lowercase alphanumeric chars
# (server-assigned).
_DSQL_ARN_RE = re.compile(
    r'^arn:aws(-[a-z-]+)?:dsql:[a-z0-9-]{1,20}:\d{12}:'
    r'cluster/[a-z0-9]{26}$'
)


# Functional TypedDict form because 'database-user' has a hyphen.
DsqlRawConfig = TypedDict(
    'DsqlRawConfig',
    {
        'id': str,
        'arn': str,
        'database-user': str,
    },
    total=False,
)


class DsqlResourceConfig(TypedDict):
    """DSQL tagged-union inner shape (the value under the ``dsql``
    key)."""

    ClusterArn: str
    DatabaseUser: str


class DsqlParsedConfig(TypedDict):
    """The ``ResourceConfiguration`` shape produced by the Dsql
    plugin."""

    dsql: DsqlResourceConfig


def _validate_cluster_arn(arn: str) -> None:
    """Raise :class:`ValidationError` if ``arn`` is not a legal DSQL
    cluster ARN."""
    if not _DSQL_ARN_RE.match(arn):
        raise ValidationError(
            f"Invalid DSQL cluster ARN: '{arn}'. "
            f"Expected format: arn:<partition>:dsql:<region>:"
            f"<account>:cluster/<26-char-id>."
        )


def _validate_database_user(user: str) -> None:
    """Raise :class:`ValidationError` if ``user`` violates the wire's
    DatabaseUser length constraint (1-63 chars), enforced locally
    for a clean error instead of a raw service ValidationException.
    """
    if not 1 <= len(user) <= 63:
        raise ValidationError(
            f"Invalid DSQL database user: '{user}'. "
            f"Must be between 1 and 63 characters."
        )


class DsqlIntegrationPlugin(IntegrationTypePlugin):
    """Integration-type plugin for ``aws:dsql:cluster``."""

    type_id = 'aws:dsql:cluster'
    # Wire name for this type's ResourceConfiguration union member,
    # distinct from `shorthand` since the union members are capitalised.
    wire_member = 'Dsql'
    # shorthand inherited from base property — derives 'dsql' from
    # the middle segment of type_id.
    RAW_CONFIG_TYPE = DsqlRawConfig
    # DSQL cluster IDs are server-assigned and the ARN carries region
    # + account, so a bare id cannot be promoted to an ARN locally.
    id_flag_help = None
    arn_flag_help = (
        'ARN of an existing Aurora DSQL cluster in this account, for '
        'example arn:aws:dsql:us-east-1:123456789012:cluster/'
        'abcdefghij0123456789klmnop. The cluster must be ACTIVE, IDLE, or '
        'INACTIVE (an idle or inactive cluster resumes on the next '
        'connection). Required.'
    )

    def connect_arg_table(self) -> 'OrderedDict[str, CustomArgument]':
        arg_table: 'OrderedDict[str, CustomArgument]' = OrderedDict()
        arg_table['database-user'] = CustomArgument(
            name='database-user',
            help_text=(
                'Postgres role your app connects to the database as. '
                "Defaults to 'admin'. Any other role must already exist "
                "and be granted to each environment's IAM role (see the "
                'description). Cannot be changed after the integration '
                'is created.'
            ),
            required=False,
        )
        return arg_table

    def connect_description(self) -> str:
        return (
            'Register an existing Aurora DSQL cluster as an '
            'integration and connect it to an app environment. '
            'Identify the cluster with --arn; it must be in this '
            'account. Your app gets PGHOST, PGUSER, PGDATABASE, PGPORT, '
            'PGSSLMODE, DSQL_REGION, and DSQL_ADMIN_USER, and its IAM '
            'role is allowed to connect to the cluster.\n'
            '\n'
            "By default the app connects as the 'admin' role. To "
            'connect as another Postgres role, pass --database-user. '
            'The role must already exist on the cluster, and you must '
            "map it to each connected environment's IAM role yourself, "
            "for example AWS IAM GRANT app_reader TO 'ROLE_ARN'. Find "
            'ROLE_ARN in the EnvironmentRoleArn field of '
            '``aws amplifygen3 env get -e ENV --output json``.'
        )

    def connect_examples(self) -> str:
        return (
            "Register a cluster with the default 'admin' role::\n"
            '\n'
            '    $ aws amplifygen3 integ connect dsql --name orders-db \\\n'
            '        --arn arn:aws:dsql:us-east-1:123456789012:'
            'cluster/abcdefghij0123456789klmnop\n'
            '\n'
            'Connect as a specific Postgres role. The role must already '
            "exist and be granted to the environment's IAM role::\n"
            '\n'
            '    $ aws amplifygen3 integ connect dsql --name orders-db \\\n'
            '        --arn arn:aws:dsql:us-east-1:123456789012:'
            'cluster/abcdefghij0123456789klmnop \\\n'
            '        --database-user app_reader\n'
        )

    def build_resource_configuration_from_user_values(
        self,
        raw_config: DsqlRawConfig,
        current_resource_configuration: Optional[Dict[str, Any]] = None,
    ) -> DsqlParsedConfig:
        id_value = raw_config.get('id')
        arn_value = raw_config.get('arn')
        if id_value and arn_value:
            raise ValidationError('--id and --arn are mutually exclusive.')
        if id_value:
            # DSQL cluster ARNs include region + account, so a bare
            # id can't be promoted to an ARN without lookups this
            # method doesn't have access to. Pass --arn instead.
            raise ValidationError(
                'dsql does not accept --id; pass --arn (the full '
                'DSQL cluster ARN) instead.'
            )
        # Backfill the cluster ARN from the current record when only
        # database-user is changing; the supplied value always wins.
        current_dsql = (current_resource_configuration or {}).get('Dsql') or {}
        database_user = raw_config.get(
            'database-user',
            current_dsql.get(
                'DatabaseUser',
                _DEFAULT_DATABASE_USER,
            ),
        )
        _validate_database_user(database_user)
        if arn_value:
            _validate_cluster_arn(arn_value)
            return {
                'Dsql': {
                    'ClusterArn': arn_value,
                    'DatabaseUser': database_user,
                },
            }
        # No --arn supplied: reuse the current ARN if there is one
        # (partial update changing only database-user). No need to
        # re-validate a service-stored ARN; the service already accepted it.
        current_arn = current_dsql.get('ClusterArn')
        if current_arn:
            return {
                'Dsql': {
                    'ClusterArn': current_arn,
                    'DatabaseUser': database_user,
                },
            }
        raise ValidationError(
            'An existing DSQL cluster is required: pass --arn '
            '(arn:<partition>:dsql:<region>:<account>:'
            'cluster/<26-char-id>).'
        )

    def render_resource_reference(
        self,
        service_response: Dict[str, Any],
        stream: TextIO,
    ) -> None:
        arn = (
            service_response.get('ResourceConfiguration', {})
            .get('Dsql', {})
            .get('ClusterArn', '')
        )
        stream.write(detail_line('Cluster', arn))
