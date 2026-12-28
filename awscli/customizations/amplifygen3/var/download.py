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
"""``aws amplifygen3 var download`` -- write env variables to a dotenv file.

Reads the target environment's variables via
:meth:`VariableBackend.list_variables` and writes them to a local
dotenv file. Sensitive variables emit only the Key with an empty
value so the file never carries a secret on disk -- the file is
intentionally lossy for SENSITIVE entries to keep
``amplifygen3 var download`` safe to run in any directory and to
commit to source control.

Re-uploading a downloaded file therefore cannot change a secret's
value unless the user fills it in: ``amplifygen3 var upload`` treats
an empty value for a variable that is already a secret as "keep the
stored value" and leaves that Key out of the write, and rejects any
other empty value with an attributable, key-named error before the
wire would reject it with a generic ``BadRequestException``.

Integration variable Keys are merged client-side from
:meth:`VariableBackend.list_integration_variables` because the
wire's ``ListEnvironmentVariables`` does not currently include
integration-contributed Keys in its response. Each merged Key is
written with the resolved value the service stamped into
the contributing ``IntegrationConfiguration`` (e.g. the bucket name
for an ``aws:s3:bucket`` integration). The line format is the same
as user-set Variables -- no ``#`` annotation -- so a downloaded file
contains every Key and Value the running app would observe at deploy
time. When the service returns a Variable without a resolved
``Value``, the entry is emitted with an empty
value so the line format stays uniform.
"""

import sys

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.backend.db._leaf import AmplifyOutput
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.db_commands_core import (
    refuse_unwritable_output_file,
)
from awscli.customizations.amplifygen3.app.utils import (
    resolve_app_name,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.var.backend import VariableBackend
from awscli.customizations.amplifygen3.var.dotenv import write_dotenv
from awscli.customizations.amplifygen3.var.utils import (
    env_arg_table_entry,
    app_arg_table_entry,
    resolve_region,
    resolve_target_env,
)


class VarDownloadCommand(AmplifyBaseCommand):
    NAME = 'download'
    DESCRIPTION = (
        'Save the variables of an environment to a local dotenv file, '
        'replacing the file if it already exists. Variables provided by '
        'integrations are included, with the values they have at '
        'deploy time.\n'
        '\n'
        'Secrets are written with an empty value, so no secret is saved '
        'on disk. When you upload the file again with ``aws amplifygen3 '
        'var upload``, a secret left empty keeps its stored value; fill '
        'in a value to replace it.'
    )
    # Only the positional ``file`` is declared declaratively. The
    # shared ``--app`` / ``-a`` and ``--env`` / ``-e`` bindings
    # are spliced in by _build_arg_table() so both option strings of
    # each are aliased to the same dest -- ``--env`` with the
    # documented preview-environment fallback, and ``--app`` with
    # the standard app-resolution fallback.
    ARG_TABLE = [
        {
            'name': 'file',
            'positional_arg': True,
            'nargs': '?',
            # The synopsis does not bracket a positional on its own.
            'synopsis': '[<file>]',
            'default': '.env',
            'help_text': (
                'Path of the dotenv file to write. Defaults to .env in '
                'the current directory.'
            ),
        },
    ]

    def _build_arg_table(self):
        arg_table = super()._build_arg_table()
        name, app_arg = app_arg_table_entry()
        arg_table[name] = app_arg
        name, env_arg = env_arg_table_entry(
            help_text=(
                'Environment to download the variables of. Defaults to '
                'preview. Shorthand: -e.'
            ),
        )
        arg_table[name] = env_arg
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        env = resolve_target_env(parsed_args)
        # The file is written last, so a folder that is missing or cannot be
        # written is refused before the STS call and the variable reads.
        refuse_unwritable_output_file(
            parsed_args.file,
            AmplifyOutput(
                parsed_globals,
                lambda data: self._display_structured(data, parsed_globals),
            ),
        )
        backend = self._make_backend(parsed_globals, parsed_args)
        # ``list_variables`` returns user-set variables in the env.
        # The wire's ``ListEnvironmentVariables`` does not currently
        # merge integration-contributed Keys into its response, so
        # we union them in client-side via
        # ``list_integration_variables``. Each integration entry
        # carries the resolved ``Value`` the service stamped
        # into the contributing ``IntegrationConfiguration`` (e.g.
        # the bucket name for an ``aws:s3:bucket`` integration), so
        # a downloaded file reflects what the running app would
        # observe at deploy time. The line format matches user-set
        # variables (no ``#`` annotation).
        variables = backend.list_variables(env)
        existing_keys = {v['Key'] for v in variables}
        integration_vars = backend.list_integration_variables(env)
        for key, entry in integration_vars.items():
            if key in existing_keys:
                # User-set entries take precedence on Key conflict
                # so a hand-set override survives the merge.
                continue
            variables.append(
                {
                    'Key': key,
                    'Value': entry.get('Value'),
                    'Type': 'PLAINTEXT',
                    'Comment': None,
                    # An integration binding is delivered wherever the app
                    # runs, so it reads as the default scope.
                    'Scope': 'ALL',
                }
            )
        write_dotenv(parsed_args.file, variables)
        if wants_structured_output(parsed_globals):
            # The keys written, never a value: the file is the place for
            # those, and a secret's is left empty there too.
            self._display_structured(
                {
                    'AppName': self._app_name,
                    'EnvironmentName': env,
                    'File': parsed_args.file,
                    'Keys': [v['Key'] for v in variables],
                },
                parsed_globals,
            )
            return 0
        sys.stdout.write(
            f'{CHECK_MARK} Downloaded {len(variables)} environment '
            f'variables to {parsed_args.file}\n'
        )
        return 0

    def _make_backend(self, parsed_globals, parsed_args=None):
        # Download needs ``list_integration_variables`` to merge
        # integration-contributed Keys into the dotenv, which builds
        # an ``EnvironmentArn`` from region + account_id. Resolve
        # both up front, mirroring upload. ``parsed_globals.region``
        # only carries an explicit ``--region`` flag value; fall
        # back to the session's resolved region (covers
        # ``~/.aws/config`` and AWS_REGION / AWS_DEFAULT_REGION env
        # vars) so users with a default region configured don't
        # have to pass ``--region`` to every call.
        #
        # An explicit ``--app`` wins over amplify.jsonc /
        # package.json / cwd resolution; omitting it falls back to
        # them, so ``resolve_app_name`` stays the
        # single resolution site.
        app_name = resolve_app_name(
            name_arg=getattr(parsed_args, 'app', None),
            config_path='amplify.jsonc',
        )
        self._app_name = app_name
        account_id = validate_aws_credentials(self._session, parsed_globals)
        # resolve_region returns the explicit --region flag or the
        # configured region, so the SigV4 signing region and the
        # region in the EnvironmentArn are the same one.
        region = resolve_region(self._session, parsed_globals)
        api = AmplifyApiClient(
            self._session,
            region_name=region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        return VariableBackend(
            api,
            app_name,
            region=region,
            account_id=account_id,
        )
