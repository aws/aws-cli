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
"""AmplifyGen3 log-configuration subcommands.

Subcommand group under ``aws amplifygen3 logs-config`` wrapping the two
log-configuration operations: ``get`` (read the current sampling
configuration) and ``edit`` (write access-log sampling rates). Distinct
from ``aws amplifygen3 logs``, which retrieves and streams log *events*
rather than configuration.

There is no dedicated service API for log configuration; both
subcommands operate on the environment resource's
``AccessLogConfig``/``WafLogConfigs`` substructures via
``GetEnvironment``/``UpdateEnvironment``.
"""

from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
from awscli.customizations.amplifygen3.logs_config.edit import (
    LogsConfigEditCommand,
)
from awscli.customizations.amplifygen3.logs_config.get import (
    LogsConfigGetCommand,
)

__all__ = [
    'LogsConfigCommand',
    'LogsConfigEditCommand',
    'LogsConfigGetCommand',
]


class LogsConfigCommand(AmplifyGroupCommand):
    NAME = 'logs-config'
    DESCRIPTION = (
        "See or change how much of an environment's traffic is logged. "
        'Access logs and firewall (AWS WAF) logs record a percentage of '
        'requests, with a separate rate for CloudWatch Logs and for '
        'Amazon S3.\n'
        '\n'
        'To read the logs, use ``aws amplifygen3 logs``.'
    )
    SUBCOMMANDS = [
        {'name': 'get', 'command_class': LogsConfigGetCommand},
        {'name': 'edit', 'command_class': LogsConfigEditCommand},
    ]
