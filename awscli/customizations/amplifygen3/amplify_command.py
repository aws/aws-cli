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
from awscli.customizations.amplifygen3.access_control.command import (
    AccessControlCommand,
)
from awscli.customizations.amplifygen3.app.command import AppCommand
from awscli.customizations.amplifygen3.app.create import CreateCommand
from awscli.customizations.amplifygen3.backend.command import BackendCommand
from awscli.customizations.amplifygen3.backend.db.command import (
    BackendDbCommand,
)
from awscli.customizations.amplifygen3.backend.migration import (
    BackendMigrationCommand,
)
from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
from awscli.customizations.amplifygen3.branch.command import BranchCommand
from awscli.customizations.amplifygen3.cache.command import CacheCommand
from awscli.customizations.amplifygen3.deploy.command import (
    DeployCommand,
    DeploymentCommand,
)
from awscli.customizations.amplifygen3.deploy.rollback import (
    DeploymentRollbackCommand,
)
from awscli.customizations.amplifygen3.domain.command import DomainCommand
from awscli.customizations.amplifygen3.env.command import EnvCommand
from awscli.customizations.amplifygen3.integration import (
    AmplifyIntegrationCommand,
)
from awscli.customizations.amplifygen3.local.command import LocalCommand
from awscli.customizations.amplifygen3.logs.logs import LogsCommand
from awscli.customizations.amplifygen3.logs_config.command import (
    LogsConfigCommand,
)
from awscli.customizations.amplifygen3.network.command import NetworkCommand
from awscli.customizations.amplifygen3.telemetry.command import (
    TelemetryCommand,
)
from awscli.customizations.amplifygen3.templates.command import (
    TemplatesCommand,
)
from awscli.customizations.amplifygen3.var.command import VarCommand
from awscli.customizations.utils import rename_command


class AmplifyCommand(AmplifyGroupCommand):
    # Display only (help title, event and user-agent lineage); dispatch
    # keys off the name registered in handlers_registry.
    NAME = 'amplifygen3'
    DESCRIPTION = (
        'Build, deploy, and manage web apps on Amplify.\n'
        '\n'
        'To get started, run ``aws amplifygen3 create`` in your app '
        'directory. It creates the app and its IAM roles, and writes an '
        'amplify.jsonc file with the app settings. Then run '
        '``aws amplifygen3 deploy`` to deploy the app, by default the app'
        ' gets deployed to the preview environment.'
        '\n'
    )
    SUBCOMMANDS = [
        {
            'name': 'local',
            'command_class': LocalCommand,
            'summary': 'Run and manage the app on a local dev stack, offline, '
            'no credentials (init, run, migrations).',
        },
        {
            'name': 'create',
            'command_class': CreateCommand,
            'summary': 'Create the cloud app and its amplify.jsonc '
            '(cloud, needs credentials).',
        },
        {
            'name': 'deploy',
            'command_class': DeployCommand,
            'summary': 'Deploy the app frontend and/or backend to the cloud.',
        },
        {
            'name': 'deployment',
            'command_class': DeploymentCommand,
            'summary': 'Inspect and control cloud deployments.',
        },
        {
            'name': 'rollback',
            'command_class': DeploymentRollbackCommand,
            'summary': 'Roll back a cloud deployment to a previous version.',
        },
        {
            'name': 'app',
            'command_class': AppCommand,
            'summary': 'Manage the cloud app itself (get, list, edit, delete).',
        },
        {
            'name': 'integration',
            'command_class': AmplifyIntegrationCommand,
            'summary': 'Manage backend integrations (S3, DSQL, Bedrock, custom).',
        },
        {
            'name': 'integ',
            'command_class': AmplifyIntegrationCommand,
            'alias': True,
        },
        {
            'name': 'access-control',
            'command_class': AccessControlCommand,
            'summary': 'Manage app access control and identity-provider config.',
        },
        {'name': 'ac', 'command_class': AccessControlCommand, 'alias': True},
        {
            'name': 'var',
            'command_class': VarCommand,
            'summary': 'Manage environment variables for the app.',
        },
        {
            'name': 'env',
            'command_class': EnvCommand,
            'summary': 'Manage app environments.',
        },
        {
            'name': 'domain',
            'command_class': DomainCommand,
            'summary': 'Manage custom domains for the app.',
        },
        {
            'name': 'cache',
            'command_class': CacheCommand,
            'summary': 'Purge or revalidate the app CDN cache.',
        },
        {
            'name': 'backend',
            'command_class': BackendCommand,
            'summary': "Work with a cloud environment's backend (keys, seed).",
        },
        {
            'name': 'branch',
            'command_class': BranchCommand,
            'summary': "Inspect and delete an environment's backend branches.",
        },
        {
            'name': 'db',
            'command_class': BackendDbCommand,
            'summary': "Query, inspect and connect to a cloud backend database.",
        },
        {
            'name': 'migration',
            'command_class': BackendMigrationCommand,
            'summary': 'List applied vs. pending cloud backend migrations.',
        },
        {
            'name': 'network',
            'command_class': NetworkCommand,
            'summary': 'Manage private network connectivity for the backend.',
        },
        {'name': 'net', 'command_class': NetworkCommand, 'alias': True},
        {
            'name': 'logs',
            'command_class': LogsCommand,
            'summary': 'Fetch cloud app and deployment logs.',
        },
        {
            'name': 'logs-config',
            'command_class': LogsConfigCommand,
            'summary': 'Manage logs configuration.',
        },
        {
            'name': 'templates',
            'command_class': TemplatesCommand,
            'summary': 'Scaffold and validate auth email templates (local '
            'files, no credentials).',
        },
        {
            'name': 'telemetry',
            'command_class': TelemetryCommand,
            'summary': 'Turn anonymous usage data collection on or off.',
        },
    ]


def register_amplify_command(cli):
    cli.register('building-command-table.main', _add_amplify_command)


def _add_amplify_command(command_table, session, **kwargs):
    # Mirrors the amplifygen3 entries in MAIN_COMMAND_TABLE_OPS: the
    # modeled API moves to amplifygen3-api and this command takes its name.
    if 'amplifygen3' in command_table:
        rename_command(command_table, 'amplifygen3', 'amplifygen3-api')
    AmplifyCommand.add_command(command_table, session, **kwargs)
