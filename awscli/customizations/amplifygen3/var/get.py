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
"""``aws amplifygen3 var get`` -- return the value of a single variable.

Looks up a variable by Key in the target environment via
:meth:`VariableBackend.get_variable` and writes its value to stdout
on hit, with the mask token substituted for ``SENSITIVE`` entries. On
miss, writes a descriptive error to stderr and returns the mapped RC
without modifying any state.

``--output`` (and ``--query``) emit ``Key`` / ``Value`` / ``Type``
instead of the bare value, through the shared
:func:`~awscli.customizations.amplifygen3.var.masking.masked_entry` so
masking is identical to ``var list`` and a sensitive Value cannot reach
structured output.

The backend's ``get_variable`` is a list+filter composite over
:meth:`AmplifyApiClient.list_environment_variables` -- the Smithy
contract has no per-key GET endpoint, only the bulk, paginated
``ListEnvironmentVariables`` operation. The client reads every page,
so a variable on a later page is found: one round-trip per page.
"""

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.app.utils import (
    resolve_app_name,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.display import strict_stdout
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.var.backend import VariableBackend
from awscli.customizations.amplifygen3.var.masking import (
    mask_value,
    masked_entry,
)
from awscli.customizations.amplifygen3.var.utils import (
    app_arg_table_entry,
    env_arg_table_entry,
    resolve_target_env,
)


class VarGetCommand(AmplifyBaseCommand):
    NAME = 'get'
    DESCRIPTION = (
        'Show the value of one environment variable. A secret is shown '
        'as ``******``; its value cannot be revealed, including with '
        '--output. --output also shows the type and scope. The command '
        'fails if the variable does not exist.'
    )
    # Only the positional ``key`` is declared declaratively. The
    # shared ``--app`` / ``-a`` and ``--env`` / ``-e`` bindings
    # are spliced in by _build_arg_table() so both option strings of
    # each are aliased to the same dest -- ``--env`` with the
    # documented preview-environment fallback, and ``--app`` with
    # the standard app-resolution fallback.
    ARG_TABLE = [
        {
            # ``key`` is a required positional. argparse rejects
            # ``required=True`` for positionals (a positional
            # without ``nargs`` is implicitly required); omitting
            # ``nargs`` therefore gives the right semantics, and
            # ``cli_type_name='string'`` keeps the docs consistent
            # with the rest of the var family.
            'name': 'key',
            'positional_arg': True,
            'cli_type_name': 'string',
            'help_text': 'Name of the variable to show.',
        },
    ]

    def _build_arg_table(self):
        arg_table = super()._build_arg_table()
        name, app_arg = app_arg_table_entry()
        arg_table[name] = app_arg
        name, env_arg = env_arg_table_entry(
            help_text=(
                'Environment to read the variable from. Defaults to '
                'preview. Shorthand: -e.'
            ),
        )
        arg_table[name] = env_arg
        # Required positional; flagged for the docs to show [required].
        arg_table['key']._DOCUMENT_AS_REQUIRED = True
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        env = resolve_target_env(parsed_args)
        key = parsed_args.key
        backend = self._make_backend(parsed_globals, parsed_args)
        # get_variable issues exactly one ``list_variables`` call
        # (the wire has no per-key GET); the result is None on miss.
        variable = backend.get_variable(env, key)
        if variable is None:
            raise AmplifyResourceNotFoundError(
                f"Variable '{key}' not found in environment '{env}'."
            )
        # ``--output`` / ``--query`` take the structured path. The entry
        # is built by ``masked_entry`` -- the same helper ``var list``
        # uses -- so both commands mask identically and neither can leak
        # a sensitive Value into machine-readable output.
        if wants_structured_output(parsed_globals):
            self._display_structured(masked_entry(variable), parsed_globals)
            return 0

        # Display path is single-render: mask_value is single-arg
        # by design so there is no debug/verbose bypass.
        # The value alone, for a script to read: data, written as it is.
        strict_stdout().write(mask_value(variable) + '\n')
        return 0

    def _make_backend(self, parsed_globals, parsed_args=None):
        # Read-only get path: list_integration_variables is never
        # called, so the backend is constructed without
        # region / account_id (matching VarDownloadCommand).
        #
        # An explicit ``--app`` wins over amplify.jsonc /
        # package.json / cwd resolution; omitting it falls back to
        # them, so ``resolve_app_name`` stays the
        # single resolution site.
        app_name = resolve_app_name(
            name_arg=getattr(parsed_args, 'app', None),
            config_path='amplify.jsonc',
        )
        validate_aws_credentials(self._session, parsed_globals)
        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        return VariableBackend(api, app_name)
