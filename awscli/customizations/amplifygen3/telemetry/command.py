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
"""``aws amplifygen3 telemetry`` -- turn usage data collection on or off.

The leaves extend :class:`BasicCommand` rather than
:class:`~awscli.customizations.amplifygen3.base.AmplifyBaseCommand` on
purpose: changing the telemetry preference must not itself be recorded,
nor trigger the first-run notice.
"""

import sys

from awscli.customizations.amplifygen3.base import (
    AmplifyGroupCommand,
    safe_stderr_write,
)
from awscli.customizations.amplifygen3.exit_codes import GENERAL_ERROR_RC
from awscli.customizations.amplifygen3.output import (
    wants_structured_output,
    write_structured,
)
from awscli.customizations.commands import BasicCommand
from awscli.customizations.amplifygen3.telemetry.config import TelemetryConfig


class _SetTelemetryCommand(BasicCommand):
    ENABLED = None

    def _run_main(self, parsed_args, parsed_globals):
        config = TelemetryConfig.get_instance()
        try:
            config.set_enabled(self.ENABLED)
        except OSError as e:
            safe_stderr_write(
                f'Could not update the telemetry setting in '
                f'{config.config_path}: {e}\n'
            )
            return GENERAL_ERROR_RC

        if wants_structured_output(parsed_globals):
            # The stored setting. The override note below stays on stderr.
            write_structured(
                {'Enabled': self.ENABLED},
                parsed_globals,
                session=self._session,
            )
        else:
            state = 'enabled' if self.ENABLED else 'disabled'
            sys.stdout.write(f'Amplify telemetry is now {state}.\n')
        self._warn_if_env_overrides(config)
        return 0

    def _warn_if_env_overrides(self, config):
        override = config.env_override()
        if override is None or override == self.ENABLED:
            return
        state = 'disables' if override is False else 'enables'
        safe_stderr_write(
            f'Note: an environment variable (AWS_AMPLIFY_TELEMETRY or '
            f'AWS_CLI_SESSION_ID_DISABLED) currently {state} telemetry '
            f'and takes precedence over this setting.\n'
        )


class TelemetryEnableCommand(_SetTelemetryCommand):
    NAME = 'enable'
    DESCRIPTION = (
        'Turn on collection of anonymous usage data for '
        '``aws amplifygen3`` commands. The setting is stored in '
        '~/.aws/amplify/telemetry.json. The AWS_AMPLIFY_TELEMETRY '
        'environment variable, when set, takes precedence over it.'
    )
    ENABLED = True


class TelemetryDisableCommand(_SetTelemetryCommand):
    NAME = 'disable'
    DESCRIPTION = (
        'Turn off collection of anonymous usage data for '
        '``aws amplifygen3`` commands. The setting is stored in '
        '~/.aws/amplify/telemetry.json. Setting the '
        'AWS_AMPLIFY_TELEMETRY environment variable to 0 also turns '
        'telemetry off.'
    )
    ENABLED = False


class TelemetryCommand(AmplifyGroupCommand):
    NAME = 'telemetry'
    DESCRIPTION = (
        '``aws amplifygen3`` commands collect anonymous usage data (command name, '
        'duration, exit status, Amplify API operations called, CLI and '
        'Python versions, OS platform, AWS region, and the location in the '
        'CLI\'s code (module, function, line) where an error occurred) to '
        'help improve '
        'the product. It does not collect customer data, like project files, '
        'command arguments, or credentials. Use these commands to turn the '
        'collection on or off.'
    )
    SUBCOMMANDS = [
        {'name': 'enable', 'command_class': TelemetryEnableCommand},
        {'name': 'disable', 'command_class': TelemetryDisableCommand},
    ]
