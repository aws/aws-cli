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
"""``aws amplifygen3 var upload`` -- bulk-upload variables from a dotenv file.

Reads a local dotenv file via :func:`parse_dotenv`, resolves which
keys should be stored as Secrets (either via ``--secrets`` or the
interactive :func:`select_secret_keys` prompt), and writes the
parsed entries to each target environment in a single
``PutEnvironmentVariables`` wire call per environment.

``-e`` is repeatable, as on ``var set``. Steps 4 and 5 below run for
every environment before anything is written, the secret selection
in step 7 runs once for all of them, and the writes then follow
``var set``'s continue-on-failure convention: one result line per
environment and RC 0 only when every write succeeded.

Semantics are additive merge/upsert keyed by Variable Key, matching
the wire's ``PutEnvironmentVariables``:

* Keys in the file but not in the env -> added.
* Keys in both -> replaced (Value and Type updated from the file).
* Keys in the env but not in the file -> kept as is.

Integration-contributed Keys (those returned by
:meth:`VariableBackend.list_integration_variables`) are never
uploaded by this command. Every parsed Key that collides with an
integration variable is silently skipped before the wire call, and
a notice naming each skipped Key alongside its contributing
integration is written to stderr. The remaining (non-colliding)
Keys upload normally and the run exits RC 0. If every parsed Key
is integration-contributed, nothing is uploaded and the wire call
is suppressed entirely.

Pre-flight order is load-bearing for several correctness properties:

1. ``parse_dotenv`` must succeed and return at least one key --
   otherwise the command aborts before printing anything or
   touching the backend.
2. Any parsed entry whose value is the empty string is rejected
   locally. This mirrors the wire's ``EnvVarValue @length(min: 1)``
   constraint so the most common failure mode -- re-uploading a
   file produced by ``amplifygen3 var download`` with secret
   entries (which emits ``KEY=`` for each Secret) -- fails fast
   with an attributable, key-named error rather than a generic
   ``BadRequestException`` after a round-trip.
3. ``--secrets`` is checked against the parsed keys, and a CI-mode
   invocation that omits ``--secrets`` on a non-TTY stdin is
   rejected. Both read only the parsed file and the environment,
   so they run before the backend is touched: neither read below
   happens on those failure paths, and the resulting
   ``PARAM_VALIDATION_ERROR_RC`` is truthful about never having
   called the service.
4. ``existing_secret_keys`` is fetched from the env so the
   interactive prompt can pre-select keys that are already stored
   as Secrets (in any target environment, when there are several).
5. Integration variables are fetched and any Key in the parsed
   file that collides with one is dropped from the upload list.
   The notice is written to stderr before the parsed-key list is
   printed so the user sees the discrepancy in stream order.
6. Only after the integration filter has been applied does the
   command print the parsed key list -- the keys printed here are
   exactly the keys that will be sent on the wire, giving the user
   a window to Ctrl-C out before the PUT lands.
7. Secret selection runs (``--secrets`` short-circuit or
   interactive prompt), then the resolved variables list is sent
   in a single ``bulk_upload_variables`` PUT. When the integration
   filter empties the upload list entirely, the wire call is
   suppressed (the wire's ``EnvVarInputList`` is ``@length(min: 1)``).
"""

import sys

from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.app.utils import (
    _is_ci_mode,
    resolve_app_name,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.exceptions import (
    ConfigError,
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.var.backend import VariableBackend
from awscli.customizations.amplifygen3.var.collisions import (
    detect_integration_collisions,
)
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    collect_multi_env,
    multi_env_results_payload,
    run_multi_env,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.var.dotenv import parse_dotenv
from awscli.customizations.amplifygen3.var.prompts import select_secret_keys
from awscli.customizations.amplifygen3.var.utils import (
    multi_env_arg_table_entry,
    app_arg_table_entry,
    resolve_region,
    resolve_target_envs,
)


def _parse_secrets_flag(secrets_flag):
    """Return the Keys named by ``--secrets``, or ``None`` when the
    flag is absent.

    Shared by the up-front validation and the later selection so both
    read the flag the same way. An explicit empty value (``--secrets
    ''``) yields an empty set, which is distinct from ``None``: it
    means "no Secrets" rather than "prompt me".
    """
    if secrets_flag is None:
        return None
    return {k.strip() for k in secrets_flag.split(',') if k.strip()}


def _uploaded_entries(variables):
    return [{'Key': v['Key'], 'Type': v['Type']} for v in variables]


def _skipped_entries(skipped):
    return [
        {'Key': key, 'IntegrationName': entry['IntegrationName']}
        for key, entry in (skipped or {}).items()
    ]


class VarUploadCommand(AmplifyBaseCommand):
    NAME = 'upload'
    DESCRIPTION = (
        'Upload the variables in a local dotenv file to an environment. '
        'Variables in the file are added, or replace ones with the same '
        'name; variables in the environment that are not in the file '
        'are kept. Variables with the same name as one provided by an '
        'integration are skipped, and the command lists them. Every '
        'variable needs a value; the command fails on an empty one.\n'
        '\n'
        'You choose which variables to store as secrets, either in a '
        'prompt or with --secrets. In CI (CI=true), where it cannot '
        'prompt, you must pass --secrets.\n'
        '\n'
        'With several environments, every environment is read before '
        'any is written, so one that cannot be read stops the command '
        'before anything changes. One secret selection applies to all '
        'of them, and each environment gets its own result line.'
    )
    # ``file`` is an optional positional defaulting to ``.env``.
    # ``--secrets`` is a comma-separated list that short-circuits
    # the interactive prompt. The shared ``--app`` / ``-a`` and
    # ``--env`` / ``-e`` bindings are spliced in by
    # ``_build_arg_table``.
    ARG_TABLE = [
        {
            'name': 'file',
            'positional_arg': True,
            'nargs': '?',
            # The synopsis does not bracket a positional on its own.
            'synopsis': '[<file>]',
            'default': '.env',
            'cli_type_name': 'string',
            'help_text': (
                'Path of the dotenv file to upload, one KEY=VALUE per '
                'line (a shell-style export prefix, export KEY=VALUE, '
                'is accepted). Defaults to .env in the current directory.'
            ),
        },
        {
            'name': 'secrets',
            'default': None,
            'required': False,
            'cli_type_name': 'string',
            'help_text': (
                'Comma-separated names of the variables to store as '
                'secrets, for example API_KEY,DB_PASSWORD. Skips the '
                'prompt. Pass "" to store none of them as secrets.'
            ),
        },
        {
            'name': 'scope',
            'choices': ['ALL', 'BUILD', 'RUNTIME', 'BACKEND'],
            'default': None,
            'required': False,
            'help_text': (
                'Where the uploaded variables are delivered, applied '
                'to every variable in the file: a dotenv file has no '
                "syntax for a per-variable scope. A new variable "
                "defaults to 'ALL'. Left out, an existing variable "
                'keeps the scope it already has. To scope one variable '
                'on its own, use ``aws amplifygen3 var set --scope``.'
            ),
        },
    ]

    def _build_arg_table(self):
        arg_table = super()._build_arg_table()
        name, app_arg = app_arg_table_entry()
        arg_table[name] = app_arg
        name, env_arg = multi_env_arg_table_entry(
            help_text=(
                'Environment to upload the variables to. Defaults to '
                'preview. Repeat the flag for several environments, for '
                'example -e preview -e production. Shorthand: -e.'
            ),
        )
        arg_table[name] = env_arg
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        # ``--env`` is repeatable, so this is a list (``['preview']``
        # when the flag is omitted). Resolved first so a malformed
        # ``--env`` fails before the file is read.
        envs = resolve_target_envs(parsed_args)
        # parse_dotenv raises ConfigError on missing/unreadable/
        # malformed input. The empty-result check below covers the
        # "valid but no assignments" case.
        parsed = parse_dotenv(parsed_args.file)
        if not parsed:
            raise ConfigError(f'No variables found in {parsed_args.file}.')
        # Empty values are rejected by the wire (Smithy
        # ``EnvVarValue @length(min: 1)``). Failing here keeps the
        # error attributable to the offending key (the most common
        # cause is re-uploading a file produced by ``amplifygen3 var
        # download`` whose Secret entries emit ``KEY=``) rather than
        # surfacing as a generic ``BadRequestException`` after a
        # round trip. Runs before printing keys and before the
        # collision check so neither side effect happens on the
        # failure path.
        empty_keys = [k for k, v in parsed.items() if v == '']
        if empty_keys:
            sample = empty_keys[0]
            raise ValidationError(
                f"Variable '{sample}' has an empty value in "
                f"{parsed_args.file}. The Amplify service rejects "
                f"empty values; please supply a value (or rerun "
                f"'aws amplifygen3 var set {sample} --secret' for the "
                f"original secret)."
            )
        # Both remaining pre-flights read only the parsed file and
        # the environment, so they run before the backend is touched.
        # A request the CLI rejects outright never reaches the
        # service, which is what PARAM_VALIDATION_ERROR_RC asserts,
        # and the two reads below are skipped on the failure path.
        requested_secrets = _parse_secrets_flag(parsed_args.secrets)
        if requested_secrets is not None:
            # Validated against the original file contents, not the
            # post-filter remainder, so the flag is checked against
            # what the user wrote. Sorted for deterministic output.
            unknown = requested_secrets - set(parsed)
            if unknown:
                raise ValidationError(
                    f'--secrets references unknown keys: '
                    f'{sorted(unknown)}. '
                    f'Parsed keys: {sorted(parsed)}'
                )
        elif _is_ci_mode():
            # The interactive selection prompt cannot run here, and
            # it needs the env's existing Secret keys to render, so
            # the only place this is answerable without two wasted
            # reads is up front.
            #
            # Not conditioned on ``sys.stdin.isatty()``: agentic callers,
            # which ``base._enable_ci_for_agentic_caller`` puts into CI
            # mode from environment detection alone, commonly allocate a
            # pty, and a TTY check would leave the command blocking on
            # the prompt below. ``select_secret_keys`` rejects it too;
            # this stays as
            # the earlier of the two so the two ``list_variables`` reads
            # below are still skipped.
            raise ValidationError(
                'Cannot prompt for secret selection in CI mode. '
                'Pass --secrets explicitly.'
            )
        backend = self._make_backend(parsed_globals, parsed_args)
        # Every environment is read before any is written, so one
        # that cannot be read stops the command before anything
        # changes. The reads feed the one secret prompt that covers
        # every environment: a Key already stored as a Secret in ANY
        # of them is pre-selected, so a re-upload does not quietly
        # turn a Secret into plain text. Sensitive entries are
        # identified by ``Type == 'SENSITIVE'``.
        #
        # Integration-contributed Keys are never uploaded. Collisions
        # are per environment, because an integration may be
        # connected to only some of them. The skip notice is emitted
        # to stderr before printing the (filtered) parsed key list
        # so the user sees the discrepancy in stream order.
        existing_secret_keys = set()
        skipped_by_env = {}
        for env in envs:
            existing_secret_keys |= {
                v['Key']
                for v in backend.list_variables(env)
                if v.get('Type') == 'SENSITIVE'
            }
            skipped = detect_integration_collisions(
                backend.list_integration_variables(env),
                list(parsed),
            )
            if skipped:
                self._announce_skipped_collisions(
                    skipped,
                    env=env if len(envs) > 1 else None,
                )
            skipped_by_env[env] = skipped
        # The Keys that at least one environment will receive.
        keys = [
            k
            for k in parsed
            if any(k not in skipped for skipped in skipped_by_env.values())
        ]
        structured = wants_structured_output(parsed_globals)
        # Every Key that will be sent on the wire is printed before
        # the backend write so the user has a window to Ctrl-C out
        # before the PUT lands. Under --output the document reports
        # them instead, so stdout carries nothing else.
        if not structured:
            sys.stdout.write(
                f'Found {len(keys)} variables in {parsed_args.file}:\n'
            )
            for key in keys:
                sys.stdout.write(f'  {key}\n')
        if not keys:
            # Every parsed Key was integration-contributed and
            # filtered out. The wire's PutEnvironmentVariables
            # rejects an empty list (``@length(min: 1)``), so we
            # short-circuit here. The skip notice on stderr already
            # named each dropped Key.
            if not structured:
                sys.stdout.write('No user-managed variables to upload.\n')
            elif len(envs) == 1:
                self._display_upload(
                    envs[0],
                    parsed_args.file,
                    [],
                    skipped_by_env[envs[0]],
                    parsed_globals,
                )
            else:
                self._display_upload_each(
                    parsed_args.file,
                    [(env, True, None) for env in envs],
                    {env: [] for env in envs},
                    skipped_by_env,
                    parsed_globals,
                )
            return 0
        secret_keys = self._resolve_secret_selection(
            parsed_args.secrets,
            keys,
            existing_secret_keys,
            interactive=not structured,
        )

        def variables_for(env):
            # Assemble the EnvVarInput list with the resolved
            # ``Type`` per key. ``Comment`` is omitted (None) for
            # uploads -- the dotenv format does not carry comments
            # back to the wire. ``Scope`` is whatever --scope said,
            # the same for every key for the same reason, and None
            # when the flag was left out, which keeps each existing
            # key's stored scope rather than resetting it.
            return [
                {
                    'Key': k,
                    'Value': parsed[k],
                    'Type': 'SENSITIVE' if k in secret_keys else 'PLAINTEXT',
                    'Comment': None,
                    'Scope': parsed_args.scope,
                }
                for k in keys
                if k not in skipped_by_env[env]
            ]

        # Additive upsert: the wire's PutEnvironmentVariables is
        # merge/upsert keyed by Variable Key, so submitting the
        # parsed entries adds-or-replaces those Keys and leaves
        # any other env Keys untouched.
        if len(envs) > 1:
            uploaded = {}

            def upload_to(env):
                variables = variables_for(env)
                # Every Key may be integration-contributed in this
                # environment alone; the wire rejects an empty list.
                if variables:
                    backend.bulk_upload_variables(env, variables)
                uploaded[env] = variables

            # Every environment is attempted even if an earlier write
            # fails, with one result line per environment, as on
            # ``var set``. Writes already applied are not rolled back.
            if not structured:
                return run_multi_env(envs, upload_to)
            outcome = collect_multi_env(envs, upload_to)
            self._display_upload_each(
                parsed_args.file,
                outcome.results,
                uploaded,
                skipped_by_env,
                parsed_globals,
            )
            return outcome.finish()
        env = envs[0]
        variables = variables_for(env)
        backend.bulk_upload_variables(env, variables)
        if structured:
            self._display_upload(
                env,
                parsed_args.file,
                variables,
                skipped_by_env[env],
                parsed_globals,
            )
            return 0
        sys.stdout.write(
            f'{CHECK_MARK} Uploaded {len(variables)} variables '
            f'({len(secret_keys)} marked as secret)\n'
        )
        return 0

    def _display_upload(
        self,
        env,
        path,
        variables,
        skipped,
        parsed_globals,
    ):
        """Report the upload as one document.

        ``Uploaded`` lists each Key sent with its Type, and ``Skipped``
        each integration-contributed Key left out with the integration
        that owns it. No values: the text output never shows them
        either, and a SENSITIVE one must not reach stdout.
        """
        self._display_structured(
            {
                'AppName': self._app_name,
                'EnvironmentName': env,
                'File': path,
                'Uploaded': _uploaded_entries(variables),
                'Skipped': _skipped_entries(skipped),
            },
            parsed_globals,
        )

    def _display_upload_each(
        self,
        path,
        results,
        uploaded,
        skipped_by_env,
        parsed_globals,
    ):
        """Report a several-environment upload as one document.

        One ``Environments`` entry per environment, in order, with the
        shared multi-env ``Status`` / ``Error`` fields. ``Uploaded`` is
        only on a ``SUCCEEDED`` entry, since a failed write stored
        nothing; ``Skipped`` is on every entry.
        """
        entries = multi_env_results_payload(results)
        for entry in entries:
            env = entry['EnvironmentName']
            if entry['Status'] == 'SUCCEEDED':
                entry['Uploaded'] = _uploaded_entries(uploaded[env])
            entry['Skipped'] = _skipped_entries(skipped_by_env[env])
        self._display_structured(
            {
                'AppName': self._app_name,
                'File': path,
                'Environments': entries,
            },
            parsed_globals,
        )

    def _announce_skipped_collisions(self, skipped, env=None):
        """Print the skip notice for integration-contributed Keys.

        Stream order matters: the skip notice lands before the
        parsed-key list (on stdout) so a reader scrolling through
        the combined log sees the omitted Keys before the per-Key
        list of what is being uploaded. ``env`` names the environment
        when the upload targets several.
        """
        where = f' in {env}' if env else ''
        lines = [
            f'Skipping the following keys{where} -- contributed by '
            'integrations:',
        ]
        for key, entry in skipped.items():
            lines.append(
                f"  {key}: contributed by integration "
                f"'{entry['IntegrationName']}'"
            )
        lines.append('Use the integration owner to change these values.')
        sys.stderr.write('\n'.join(lines) + '\n')

    def _resolve_secret_selection(
        self,
        secrets_flag,
        all_keys,
        existing_secret_keys,
        *,
        interactive=True,
    ):
        """Return the set of Keys to mark as Secrets for this upload.

        Two sources, only one runs per invocation:

        * ``--secrets``: a comma-separated list parsed into a set.
          It was already validated against the full set of parsed
          Keys by the caller, before the backend was touched, so
          all that is left here is to intersect with the
          post-filter Keys: any Key the user listed that was
          collision-filtered is quietly dropped rather than
          rejected, so the flag continues to work transparently
          when some of its Keys would be skipped anyway.
        * Interactive prompt: rendered by :func:`select_secret_keys`
          with ``preselected = existing \u2229 all_keys`` (post-filter)
          so re-uploading an env keeps its existing Secret entries
          pre-checked, and the collision-filtered Keys are not
          preselected (they will not be uploaded). Keys already
          stored as Secrets but absent from the upload (``existing
          \\ all_keys``) are not relevant and are dropped from
          ``preselected``.
        """
        requested = _parse_secrets_flag(secrets_flag)
        if requested is not None:
            return requested & set(all_keys)
        # ``preselected`` is the intersection of the env's
        # existing Secret keys with the parsed key set. Keys in
        # ``existing_secret_keys \\ all_keys`` are silently
        # dropped because they are not part of this upload.
        try:
            return select_secret_keys(
                all_keys,
                preselected=existing_secret_keys & set(all_keys),
                interactive=interactive,
            )
        except EOFError:
            # A closed or empty stdin (a script, `< /dev/null`) has no answer
            # for the numeric fallback; name the flag rather than surface
            # "EOF when reading a line".
            raise ValidationError(
                'No secret selection could be read from stdin. '
                'Pass --secrets explicitly (--secrets "" marks none).'
            )

    def _make_backend(self, parsed_globals, parsed_args=None):
        # upload needs ``list_integration_variables``, which builds
        # an ``EnvironmentArn`` from region + account_id. Resolve
        # both up front so the backend can serve both the
        # integration-filter path and the bulk-upload path.
        # ``parsed_globals.region`` only carries an explicit
        # ``--region`` flag value; fall back to the session's
        # resolved region (covers ``~/.aws/config`` and
        # AWS_REGION / AWS_DEFAULT_REGION env vars) so users with
        # a default region configured don't have to pass
        # ``--region`` to every call. Mirrors VarSetCommand.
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
