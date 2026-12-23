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
"""``aws amplifygen3 var unset`` -- remove a single environment variable.

Removes the variable identified by ``<key>`` from each target
environment via :meth:`VariableBackend.unset_variable`. ``-e`` is
repeatable, as on ``var set``: with several environments every one is
attempted, each gets a result line, and the exit code is 0 only when
all of them succeeded. With ``--output`` or ``--query`` the result
lines become one document listing each environment's outcome. The backend
wraps :meth:`AmplifyApiClient.delete_environment_variables` with a
single-element ``Keys`` list -- the Smithy contract has no per-key
DELETE endpoint, only the bulk ``DeleteEnvironmentVariables``
operation, so the per-invocation wire shape is ``{Keys: [<key>]}``.

A 404 from the wire is translated by the API client to an
:class:`AmplifyError` with a ``No changes made.`` message; the error
propagates unchanged through the backend and is rendered by this
command's standard error envelope. The wire DELETE is ``@idempotent``
and side-effect-free on the failure path, so a missing key never
leaves the environment partially modified.
"""

import sys

from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.app.utils import (
    resolve_app_name,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    MultiEnvOutcome,
    collect_multi_env,
    multi_env_results_payload,
    run_multi_env,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.var.backend import VariableBackend
from awscli.customizations.amplifygen3.var.utils import (
    multi_env_arg_table_entry,
    app_arg_table_entry,
    resolve_target_envs,
)


class VarUnsetCommand(AmplifyBaseCommand):
    NAME = 'unset'
    DESCRIPTION = (
        'Remove one environment variable from one or more environments. '
        'If the variable does not exist in an environment, the command '
        'fails for that environment and changes nothing there.'
    )
    # Only the positional ``key`` is declared declaratively. The
    # shared ``--app`` / ``-a`` and ``--env`` / ``-e`` bindings
    # are spliced in by ``_build_arg_table`` so both option strings
    # of each are aliased to the same dest -- ``--env`` with the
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
            'help_text': 'Name of the variable to remove.',
        },
    ]

    def _build_arg_table(self):
        arg_table = super()._build_arg_table()
        name, app_arg = app_arg_table_entry()
        arg_table[name] = app_arg
        name, env_arg = multi_env_arg_table_entry(
            help_text=(
                'Environment to remove the variable from. Defaults to '
                'preview. Repeat the flag for several environments, for '
                'example -e preview -e production. Shorthand: -e.'
            ),
        )
        arg_table[name] = env_arg
        # Required positional; flagged for the docs to show [required].
        arg_table['key']._DOCUMENT_AS_REQUIRED = True
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        envs = resolve_target_envs(parsed_args)
        key = parsed_args.key
        backend = self._make_backend(parsed_globals, parsed_args)

        # backend.unset_variable wraps delete_environment_variables
        # with a single-element ``Keys`` list. A 404 is an AmplifyError.
        def unset_in(env):
            backend.unset_variable(env, key)

        if wants_structured_output(parsed_globals):
            return self._unset_structured(
                envs,
                unset_in,
                key,
                parsed_globals,
            )

        if len(envs) > 1:
            return run_multi_env(envs, unset_in)
        # One environment: failures reach the standard error envelope,
        # and the confirmation names the environment so the ``--env``
        # default (``preview`` when omitted) is visible rather than
        # implied. Symmetric with ``var set``.
        unset_in(envs[0])
        sys.stdout.write(
            f'{CHECK_MARK} Unset {key} in {envs[0]} environment\n'
        )
        return 0

    def _unset_structured(self, envs, unset_in, key, parsed_globals):
        """Report the removal as one document instead of result lines.

        Exit codes match the text path, as on ``var set``: a single
        environment's failure raises to the standard error envelope;
        with several, every environment is attempted and each one's
        outcome is listed.
        """
        if len(envs) == 1:
            unset_in(envs[0])
            outcome = MultiEnvOutcome(((envs[0], True, None),), (), ())
        else:
            outcome = collect_multi_env(envs, unset_in)
        self._display_structured(
            {
                'AppName': self._app_name,
                'Key': key,
                'Environments': multi_env_results_payload(outcome.results),
            },
            parsed_globals,
        )
        return outcome.finish()

    def _make_backend(self, parsed_globals, parsed_args=None):
        # Unset path does not consult ``list_integration_variables``
        # -- removing a Key contributed by an integration is a no-op
        # at the user-variable layer, so there is no collision check
        # to perform. The backend is constructed without
        # region / account_id, matching the read-only paths
        # (download, get, list).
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
        validate_aws_credentials(self._session, parsed_globals)
        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        return VariableBackend(api, app_name)
