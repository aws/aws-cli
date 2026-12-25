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
"""``aws amplifygen3 var set`` -- set or replace a single environment variable.

Stores a single ``(key, value)`` pair in the target environment via
:meth:`VariableBackend.set_variable`. The command supports:

* ``-e`` / ``--env`` -- repeatable, so one invocation can write the
  same ``(key, value)`` to several environments (for example
  ``-e preview -e production``). Omitting the flag targets
  ``preview``. With a single environment the behavior is unchanged
  (silent on success, errors go to the standard stderr envelope);
  with several, every environment is attempted, one result line is
  printed per environment, and the command exits non-zero if any of
  them failed.

* ``--secret`` -- the same as ``--type SENSITIVE``. When
  set (or when ``--type SENSITIVE`` is supplied), the value is read
  through :func:`secret_prompt` from a no-echo TTY prompt or a
  piped stdin instead of being passed on the command line; the
  resulting variable is stored as a Secret.
* ``--type {PLAINTEXT, SENSITIVE}`` -- explicit ``EnvVarType`` enum
  selector matching the Smithy contract. It defaults to
  ``PLAINTEXT``, so ``KEY VALUE`` stores a plaintext variable.
* ``--comment <text>`` -- optional ``EnvVarComment`` forwarded to
  the wire. ``None`` causes the field to be omitted from the
  request body.

Variables whose Key matches an integration-contributed Key are
always rejected -- they are owned by the integration and cannot be
overridden through ``amplifygen3 var set``. The integration-collision
check sits before :meth:`VariableBackend.set_variable` so a colliding
write never reaches the wire. Local validation
(:func:`validate_key_and_value`) runs after the value is resolved
(prompt or positional) and before the collision check, mirroring the
Smithy ``EnvVarKey`` / ``EnvVarValue`` constraints for fast-fail UX.
"""

import sys

from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.app.utils import (
    resolve_app_name,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.exceptions import (
    ValidationError,
)
from awscli.customizations.amplifygen3.var.backend import VariableBackend
from awscli.customizations.amplifygen3.var.backend_refs import (
    backend_only_warning,
    backend_references,
    read_config,
)
from awscli.customizations.amplifygen3.var.collisions import (
    detect_integration_collisions,
    raise_collision_error,
)
from awscli.customizations.amplifygen3.var.prompts import secret_prompt
from awscli.customizations.amplifygen3.var.public_prefix import (
    public_prefix,
    public_secret_warning,
)
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    MultiEnvOutcome,
    collect_multi_env,
    multi_env_results_payload,
    run_multi_env,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.var.utils import (
    multi_env_arg_table_entry,
    app_arg_table_entry,
    resolve_region,
    resolve_target_envs,
    validate_key_and_value,
)


class VarSetCommand(AmplifyBaseCommand):
    NAME = 'set'
    DESCRIPTION = (
        'Set one environment variable, replacing it if it already '
        'exists. Pass --secret to store it as a secret: the value is '
        'then read from a hidden prompt, or from standard input when '
        'piped, so it never appears in your shell history. Repeat -e to '
        'set the variable in several environments at once.\n'
        '\n'
        'A variable with the same name as one provided by an '
        'integration cannot be set, because its value comes from the '
        'integration.\n'
        '\n'
        'When the backend settings in amplify.jsonc reference the '
        'variable as ${env:NAME} (a secret in backend.auth, for example) '
        'and it ends up with scope ALL, the command warns that the build '
        'and the runtime receive it too, and shows the command that sends '
        'it to the backend only.\n'
        '\n'
        'A secret whose name starts with ``VITE_``, ``NEXT_PUBLIC_``, '
        '``NUXT_PUBLIC_`` or ``PUBLIC_`` also gets a warning when it ends '
        'up with scope ALL: '
        'frameworks expose those names to browser code, so the build can '
        'put the value in your public JavaScript.'
    )
    # ``key`` and ``value`` are positionals; ``value`` is optional
    # (nargs='?') because ``--secret`` / ``--type SENSITIVE`` reads
    # the value from a hidden prompt or piped stdin instead. The
    # shared ``--app`` / ``-a`` and repeatable ``--env`` / ``-e``
    # bindings are spliced in by ``_build_arg_table``.
    ARG_TABLE = [
        {
            'name': 'key',
            'positional_arg': True,
            'cli_type_name': 'string',
            'help_text': (
                'Name of the variable. Starts with a letter and '
                'contains only letters, digits, and underscores, up to '
                '128 characters.'
            ),
        },
        {
            'name': 'value',
            'positional_arg': True,
            'nargs': '?',
            # The synopsis does not bracket a positional on its own.
            'synopsis': '[<value>]',
            'default': None,
            'cli_type_name': 'string',
            'help_text': (
                'Value of the variable, up to 4096 characters. Leave it '
                'out with --secret; the value is then read from a '
                'hidden prompt or from standard input.'
            ),
        },
        {
            'name': 'secret',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Store the variable as a secret. Its value is read from '
                'a hidden prompt, or from standard input when piped, '
                'and is never displayed after it is stored. Same as '
                '--type SENSITIVE.'
            ),
        },
        {
            'name': 'type',
            'choices': ['PLAINTEXT', 'SENSITIVE'],
            'default': None,
            'required': False,
            'help_text': (
                "'PLAINTEXT' (the default) or 'SENSITIVE'. 'SENSITIVE' "
                'is the same as --secret.'
            ),
        },
        {
            'name': 'comment',
            'default': None,
            'required': False,
            'cli_type_name': 'string',
            'help_text': (
                'Note to store with the variable, up to 1024 characters.'
            ),
        },
        {
            'name': 'scope',
            'choices': ['ALL', 'BACKEND'],
            'default': None,
            'required': False,
            'help_text': (
                'Where the variable is delivered. A new variable '
                "defaults to 'ALL' (the build and the runtime). "
                "'BACKEND' sends it only to the app's backend, never "
                'to the build or the runtime, which is what an auth '
                'config needs to reference it as ${env:NAME} (with '
                '--secret). Left out, an existing variable keeps the '
                'scope it already has.'
            ),
        },
    ]

    def _build_arg_table(self):
        arg_table = super()._build_arg_table()
        name, app_arg = app_arg_table_entry()
        arg_table[name] = app_arg
        name, env_arg = multi_env_arg_table_entry(
            help_text=(
                'Environment to set the variable in. Defaults to '
                'preview. Repeat the flag for several environments, for '
                'example -e preview -e production. Shorthand: -e.'
            ),
        )
        arg_table[name] = env_arg
        # ``key`` is a required positional, but argparse rejects
        # ``required`` on a positional, so flag it for the docs to show
        # [required] like other commands' required arguments.
        arg_table['key']._DOCUMENT_AS_REQUIRED = True
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        # ``--env`` is repeatable, so this is a list (``['preview']``
        # when the flag is omitted). Resolved before the value /
        # validation work so a malformed ``--env`` fails before a
        # secret prompt appears.
        envs = resolve_target_envs(parsed_args)
        key = parsed_args.key
        # --type defaults to PLAINTEXT when neither flag is set;
        # --secret is the same as --type SENSITIVE.
        # When both flags are present they agree (both -> SENSITIVE).
        sensitive = parsed_args.secret or (parsed_args.type == 'SENSITIVE')
        if sensitive:
            # Reject the combination of a positional value with
            # --secret / --type SENSITIVE before any prompt, stdin
            # read, or backend call. This guards against silently
            # discarding the positional value (which is in the
            # user's shell history) in favour of a different value
            # typed at the prompt.
            if parsed_args.value is not None:
                raise ValidationError(
                    'Cannot combine a positional value argument '
                    'with --secret / --type SENSITIVE. Remove the '
                    'positional value and re-run; the value will '
                    'be read from a secure prompt (or from stdin '
                    'when piped).'
                )
            # secret_prompt branches on isatty: hidden TTY prompt
            # or stdin pipe. KeyboardInterrupt / EOFError propagate
            # to the standard envelope.
            value = secret_prompt(key)
        else:
            if parsed_args.value is None:
                raise ValidationError(
                    'A value is required when --secret is not set.'
                )
            value = parsed_args.value
        # Local fast-fail validation against the Smithy shapes. Runs
        # before any wire call so invalid input never reaches the
        # backend.
        validate_key_and_value(key, value)
        backend = self._make_backend(parsed_globals, parsed_args)
        config = read_config()
        # Environments where a variable the backend settings reference was
        # stored with scope ALL, for the warning once every write is done.
        stored_for_all = []
        # Environments where a secret named with a public prefix was stored
        # with scope ALL, which the build receives.
        exposed_in = []

        def write_to(env):
            # Collision check sits before set_variable so a rejected
            # write never touches the backend. Integration-contributed
            # Keys are owned by the integration and cannot be
            # overridden through this command. The check is
            # per-environment because an integration may be connected
            # to only some of the targeted environments.
            integration_vars = backend.list_integration_variables(env)
            collisions = detect_integration_collisions(
                integration_vars,
                [key],
            )
            if collisions:
                raise_collision_error(collisions, 'set')
            backend.set_variable(
                env,
                key,
                value,
                sensitive=sensitive,
                comment=parsed_args.comment,
                scope=parsed_args.scope,
            )
            referenced = key in backend_references(config, env)
            exposed = sensitive and public_prefix(key) is not None
            if (referenced or exposed) and (
                self._stored_scope(backend, env, key, parsed_args.scope)
                == 'ALL'
            ):
                if referenced:
                    stored_for_all.append(env)
                if exposed:
                    exposed_in.append(env)

        # The warning is about writes that already happened, so it is
        # said even when another environment's write failed and raised.
        try:
            if wants_structured_output(parsed_globals):
                return self._set_structured(
                    envs,
                    write_to,
                    key,
                    sensitive,
                    parsed_args,
                    parsed_globals,
                )

            if len(envs) == 1:
                write_to(envs[0])
                # The value is deliberately NOT echoed, for either Type. A
                # SENSITIVE value must never reach terminal output or
                # scrollback, and withholding it unconditionally means
                # that guarantee does not depend on reading ``sensitive``
                # correctly here.
                sys.stdout.write(
                    f'{CHECK_MARK} Set {key} in {envs[0]} environment\n'
                )
                return 0
            # Multi-environment: attempt every environment even if an
            # earlier one fails, print one result line per environment,
            # and return 0 only when all of them succeeded. Writes already
            # applied are not rolled back -- each environment's variables
            # are independent, so a partial success is a real (and
            # reported) outcome rather than something to undo.
            return run_multi_env(envs, write_to)
        finally:
            self._warn_stored_for_all(key, stored_for_all, sensitive)
            if exposed_in:
                sys.stderr.write(public_secret_warning(key))

    @staticmethod
    def _stored_scope(backend, env, key, requested):
        """The scope ``key`` now has in ``env``, or None when it cannot be told.

        ``--scope`` is the answer when it was passed. Otherwise a new
        variable is ``ALL`` and an existing one keeps the scope it had, so
        the stored variable is read back. A failed read says nothing: the
        warning is advice and must not turn a successful write into an
        error.
        """
        if requested is not None:
            return requested
        try:
            stored = backend.get_variable(env, key)
        except Exception:
            return None
        if not stored:
            return None
        return stored.get('Scope') or 'ALL'

    @staticmethod
    def _warn_stored_for_all(key, environments, sensitive):
        if environments:
            sys.stderr.write(
                backend_only_warning(key, environments, sensitive)
            )

    def _set_structured(
        self,
        envs,
        write_to,
        key,
        sensitive,
        parsed_args,
        parsed_globals,
    ):
        """Report the write as one document instead of result lines.

        Exit codes match the text path: a single environment's failure
        raises to the standard error envelope; with several, every
        environment is attempted and each one's outcome is listed. The
        value is left out for either Type, as in the text output.
        """
        if len(envs) == 1:
            write_to(envs[0])
            outcome = MultiEnvOutcome(((envs[0], True, None),), (), ())
        else:
            outcome = collect_multi_env(envs, write_to)
        payload = {
            'AppName': self._app_name,
            'Key': key,
            'Type': 'SENSITIVE' if sensitive else 'PLAINTEXT',
        }
        if parsed_args.scope is not None:
            payload['Scope'] = parsed_args.scope
        if parsed_args.comment is not None:
            payload['Comment'] = parsed_args.comment
        payload['Environments'] = multi_env_results_payload(outcome.results)
        self._display_structured(payload, parsed_globals)
        return outcome.finish()

    def _make_backend(self, parsed_globals, parsed_args=None):
        # set consults list_integration_variables, which builds an
        # EnvironmentArn from region + account_id. Resolve both up
        # front so the backend can serve both the collision-check
        # path and the set_variable path. ``parsed_globals.region``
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
