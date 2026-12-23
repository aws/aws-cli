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
"""``aws amplifygen3 integration edit`` — mutate an existing integration.

Thin plugin-dispatching orchestrator. Pre-flight-GETs the current
integration and resolves the plugin from
``current['IntegrationTypeId']`` (the plugin drives the env-var
capability gate and the success rendering). Every mutation the command
accepts -- env-var overrides, prefix renames, tag merge -- is
type-agnostic.

The resource configuration is immutable once an integration is
created: ``edit`` either omits ``ResourceConfiguration`` entirely
(env-var-only PATCH) or echoes back the current record's value.
``--id`` / ``--arn`` stay registered only to reject them with an
actionable error -- to point an integration at a different resource,
delete it and create a new one.

With no mutation flag supplied: headless (``CI`` set) keeps the usage
error below; otherwise an interactive field picker (the same
cursor-select menu ``env edit``/``network edit`` use) lets the user
pick which of prefix and (only on a customer-env-var type)
environment variables to change, prompts for each, and rejoins the
flag-driven path with the resolved values. Unlike those commands'
fields, this picker's two fields ARE independent -- prefix and env
vars can be freely combined -- so it is a multi-select, not
the single-outcome menu ``domain edit`` uses. Secrets
(``--integ-secret-env-var``/``--integ-secret-env-file``) are flag-only:
their value comes from a dotenv file with no natural interactive
prompt, so the picker's env-var field only offers plaintext add/update
and remove.
"""

import re
import sys
from collections import OrderedDict

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
    SelectionCancelled,
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.env_vars import (
    DEPLOYED_KEY_FIELD,
    build_env_var_inputs,
    build_prefix_rename_inputs,
    env_var_flags_present,
    parse_customer_env_vars,
    parse_remove_env_var_flags,
    unsupported_env_var_flags_message,
    validate_no_upsert_remove_overlap,
)
from awscli.customizations.amplifygen3.integration.type_plugins import (
    REGISTRY,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.integration.utils import (
    EFFECT_UPDATED,
    _ShortAliasArgument,
    print_integration_detail,
    render_redeploy_note,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.app.utils import _is_ci_mode
from awscli.customizations.amplifygen3.prompts import select


# ---------------------------------------------------------------------
# `integration edit` helpers
# ---------------------------------------------------------------------


# Splits a comma-separated ``KEY=VALUE`` reply from the interactive
# env-var prompt. Commas only, not whitespace: a VALUE may legitimately
# contain spaces (e.g. ``GREETING=hello world``), unlike a bare-key list.
_ENV_VAR_ASSIGNMENT_SPLIT = re.compile(r'\s*,\s*')

# Splits a comma- or whitespace-separated bare-key reply (the env-var
# *removal* prompt, which only ever takes keys, no values).
_ENV_VAR_KEY_SPLIT = re.compile(r'[,\s]+')


def split_env_var_reply(reply):
    """Split one typed reply into ``KEY=VALUE`` entries (comma-only).
    Used by the interactive picker's env-var upsert prompt; empty
    entries from stray commas are dropped.
    """
    return [
        entry
        for entry in _ENV_VAR_ASSIGNMENT_SPLIT.split(reply or '')
        if entry
    ]


def split_env_var_keys_reply(reply):
    """Split one typed reply into bare keys (comma- or whitespace-
    separated). Used by the interactive picker's env-var removal
    prompt, which has no value half that could contain a space.
    """
    return [tok for tok in _ENV_VAR_KEY_SPLIT.split(reply or '') if tok]


def _reject_resource_reference_flags(parsed_args):
    """Reject ``--id``/``--arn`` on edit: the resource reference is
    immutable after create. Both flags stay registered purely so this
    actionable error surfaces instead of a generic "unknown option".
    Raises :class:`ValidationError`.
    """
    if getattr(parsed_args, 'arn', None) or getattr(
        parsed_args,
        'id',
        None,
    ):
        raise ValidationError(
            "--arn/--id cannot be changed on edit: an "
            "integration's resource reference is immutable. Delete "
            "and recreate the integration to point it at a "
            "different resource."
        )


def _reject_conflicting_edit_flags(parsed_args):
    """Enforce the mutually-exclusive flag pair, raising
    :class:`ValidationError` on a violation.
    """
    if parsed_args.prefix and parsed_args.no_prefix:
        raise ValidationError(
            '--prefix and --no-prefix are mutually exclusive.'
        )


def _require_at_least_one_edit_mutation(parsed_args):
    """Enforce the no-op guard: raises :class:`ValidationError` when
    no mutation flag is set. Runs before the pre-flight GET even for
    a custom integration, since the env-var flags count as mutations.
    """
    if not (
        parsed_args.prefix
        or parsed_args.no_prefix
        or env_var_flags_present(parsed_args)
    ):
        raise ValidationError(
            'No changes requested. Pass --prefix, '
            '--no-prefix, --integ-env-var, '
            '--integ-secret-env-var, --integ-secret-env-file, or --integ-env-var-unset.'
        )


def _build_env_var_payload(
    plugin,
    current,
    spec,
    remove_keys,
    parsed_args,
):
    """Compose the ``EnvironmentVariables`` list for an edit, from two
    sources:

    * **Upserts** from the env-var flags (customer-env-var types
      only), with ``--prefix`` folded into each entry's deployed key
      (``--no-prefix`` pins it to the bare key, since the service keeps
      a stored ``KeyOverride`` when the field is omitted -- clearing
      must be explicit).
    * **Whole-set renames**: when ``--prefix``/``--no-prefix`` is
      given, every stored variable not upserted or removed in the
      same call gets a metadata-only ``{Key, KeyOverride}`` entry, so
      deployed names are renamed without re-sending values (omitted
      ``Value``/``Type`` are kept, secrets included). Renames come
      from the stored record rather than the variables the type
      declares: an all-models Bedrock integration declares
      BEDROCK_MODEL_ID but has none, and naming it would add a stray
      empty variable.

    ``--prefix``/``--no-prefix`` with nothing to rename is a pinned
    usage error rather than a silent no-op.

    Returns the composed entry list, or ``None`` when no env-var
    mutation was requested. Raises :class:`ValidationError` on a bad
    prefix shape, a prefixed key violating the key pattern/max
    length, or a rename with nothing to rename.
    """
    entries = []
    if spec is not None and not spec.is_empty():
        entries = build_env_var_inputs(spec, parsed_args.prefix)
        if parsed_args.no_prefix:
            for entry in entries:
                entry[DEPLOYED_KEY_FIELD] = entry['Key']
    if parsed_args.prefix or parsed_args.no_prefix:
        skip_keys = set(remove_keys)
        if spec is not None:
            skip_keys |= set(spec.keys())
        entries.extend(
            build_prefix_rename_inputs(
                current.get('EnvironmentVariables'),
                skip_keys,
                prefix=parsed_args.prefix,
                clear=parsed_args.no_prefix,
            )
        )
        if not entries:
            flag = '--no-prefix' if parsed_args.no_prefix else '--prefix'
            hint = (
                ' Add variables with --integ-env-var/'
                '--integ-secret-env-var/--integ-secret-env-file.'
                if plugin.supports_customer_env_vars
                else ''
            )
            raise ValidationError(
                f"{flag}: integration '{parsed_args.name}' has no "
                f"environment variables to rename.{hint}"
            )
    return entries or None


def _build_edit_arg_table():
    """Return the ARG_TABLE OrderedDict for ``integration edit``:
    ``name`` (with ``-n`` alias), ``id``, ``arn``, the customer
    env-var flags, ``prefix`` and ``no-prefix``.

    ``--id``/``--arn`` are registered as **reject-on-use** flags: the
    resource reference is immutable after create, so passing either
    raises an actionable error instead of a generic "unknown option".

    Built from :attr:`IntegrationEditCommand.ARG_TABLE`, the single
    source of the flags and their help text. ``--name`` gets its ``-n``
    short form here, and each ``action='append'`` flag has its
    ``argument_model`` cleared: it collects a list, and a scalar-string
    model would make BasicCommand's schema validation reject it (see
    cache/utils.py). env_vars.py validates the entries instead.
    """
    arg_table = OrderedDict()
    for spec in IntegrationEditCommand.ARG_TABLE:
        spec = dict(spec)
        name = spec.pop('name')
        if name == 'name':
            argument = _ShortAliasArgument(name=name, short_name='-n', **spec)
        else:
            argument = CustomArgument(name=name, **spec)
        if spec.get('action') == 'append':
            argument.argument_model = None
        arg_table[name] = argument
    return arg_table


class IntegrationEditCommand(AmplifyBaseCommand):
    """``aws amplifygen3 integration edit`` — mutate an existing config.

    The editing counterpart to ``connect``. Requires ``--name`` plus
    at least one mutation flag; calls ``GetIntegrationConfiguration``
    as a pre-flight to resolve the integration's type and backfill
    omitted fields, then ``UpdateIntegrationConfiguration`` on the
    composed payload.
    """

    NAME = 'edit'
    DESCRIPTION = (
        'Change an existing integration. Use --prefix or --no-prefix '
        'to rename the environment variables it passes to your app; '
        'this is the only change for s3, dsql, and bedrock '
        'integrations. For custom integrations you can also add, '
        'change, or remove the variables themselves; variables you do '
        'not mention stay as they are. The app gets the changes the '
        'next time each connected environment is deployed.\n'
        '\n'
        'With no change flags, the command lets you pick what to change '
        'interactively; in CI (CI=true), where it cannot prompt, it '
        'fails instead. The interactive prompt changes the prefix and '
        'plaintext variables only. To set a secret, pass '
        '--integ-secret-env-var with --integ-secret-env-file.\n'
        '\n'
        'The resource an integration points to and its tags cannot be '
        'changed. To use a different resource, delete the integration '
        'and connect a new one.'
    )
    EXAMPLES = (
        'Add or update plaintext variables (unmentioned variables '
        'are left untouched)::\n'
        '\n'
        '    $ aws amplifygen3 integration edit --name my-queue \\\n'
        '        --integ-env-var BATCH_SIZE=20\n'
        '\n'
        'Rotate a secret: name the key, supply the new value in a '
        'dotenv file (only the named keys are read from the '
        'file)::\n'
        '\n'
        '    $ aws amplifygen3 integration edit --name my-queue \\\n'
        '        --integ-secret-env-var DLQ_WEBHOOK \\\n'
        '        --integ-secret-env-file .env.local\n'
        '\n'
        'Delete a variable::\n'
        '\n'
        '    $ aws amplifygen3 integration edit --name my-queue \\\n'
        '        --integ-env-var-unset QUEUE_URL\n'
        '\n'
        'Rename the deployed name of every variable in one call '
        '(values are not re-sent; BATCH_SIZE deploys as '
        'BACKEND_BATCH_SIZE), or reset the names with '
        '--no-prefix::\n'
        '\n'
        '    $ aws amplifygen3 integration edit --name my-queue --prefix BACKEND\n'
        '    $ aws amplifygen3 integration edit --name my-queue --no-prefix\n'
    )
    ARG_TABLE = [
        {
            'name': 'name',
            'help_text': 'Name of the integration to edit. Shorthand: -n.',
            'required': True,
        },
        {
            'name': 'id',
            'help_text': (
                'Not editable: an integration always points to the '
                'resource it was created with. To use a different '
                'resource, delete the integration and connect a new '
                'one.'
            ),
            'required': False,
        },
        {
            'name': 'arn',
            'help_text': (
                'Not editable: an integration always points to the '
                'resource it was created with. To use a different '
                'resource, delete the integration and connect a new '
                'one.'
            ),
            'required': False,
        },
        {
            'name': 'prefix',
            'help_text': (
                'Prefix added to the name of every environment variable '
                'the integration passes to your app, so KEY is deployed '
                'as PREFIX_KEY. Start with an uppercase letter, then '
                'use uppercase letters, digits, and underscores. Values '
                'are not changed. Cannot be '
                'combined with --no-prefix.'
            ),
            'required': False,
        },
        {
            'name': 'no-prefix',
            'help_text': (
                'Remove the prefix, so every environment variable goes '
                'back to its original name. Cannot be combined with '
                '--prefix.'
            ),
            'action': 'store_true',
            'default': False,
            'required': False,
        },
        {
            'name': 'integ-env-var',
            'help_text': (
                'Add or change a plaintext environment variable, as '
                'KEY=VALUE. VALUE cannot be empty. Repeat the flag for '
                'more. Custom integrations only.'
            ),
            'action': 'append',
            'required': False,
        },
        {
            'name': 'integ-secret-env-var',
            'help_text': (
                'Add or change a secret environment variable, by name. '
                'Repeat the flag for more. The value is read from the '
                'file given with --integ-secret-env-file, so it never '
                'appears in your shell history. Custom integrations '
                'only.'
            ),
            'action': 'append',
            'required': False,
        },
        {
            'name': 'integ-secret-env-file',
            'help_text': (
                'Path to a dotenv file, one KEY=VALUE per line (the '
                'same format as ``aws amplifygen3 var upload``). Only '
                'the keys named with --integ-secret-env-var are read; '
                'other keys are ignored. Custom integrations only.'
            ),
            'required': False,
        },
        {
            'name': 'integ-env-var-unset',
            'help_text': (
                'Remove an environment variable, by name. Repeat the '
                'flag for more. A variable cannot be set and removed in '
                'the same command. Custom integrations only.'
            ),
            'action': 'append',
            'required': False,
        },
    ]

    def _build_arg_table(self):
        return _build_edit_arg_table()

    def _execute(self, parsed_args, parsed_globals):
        _reject_resource_reference_flags(parsed_args)
        _reject_conflicting_edit_flags(parsed_args)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # Pre-flight GET. The wrapper returns None on 404, so an
        # absent integration is reported here rather than by the
        # translated wire error.
        current = api.get_integration_configuration(
            parsed_args.name,
        )
        if current is None:
            raise AmplifyResourceNotFoundError(
                f"Integration '{parsed_args.name}' not found."
            )

        # Resolve the plugin from the fetched integration's type,
        # needed before the mutation check so the interactive picker
        # knows whether to offer the env-var field.
        plugin = REGISTRY.get(current['IntegrationTypeId'])

        # No mutation flag supplied: headless (CI set) keeps the
        # usage-error rejection; otherwise open the interactive field
        # picker, which resolves the same flags a mutation-flag
        # combination would have supplied and rejoins this method.
        if not env_var_flags_present(parsed_args) and not (
            parsed_args.prefix or parsed_args.no_prefix
        ):
            if _is_ci_mode():
                _require_at_least_one_edit_mutation(parsed_args)
            if not self._run_interactive(parsed_args, current, plugin):
                sys.stdout.write('No changes.\n')
                return 0

        return self._continue_edit(
            parsed_args,
            parsed_globals,
            api,
            current,
            plugin,
        )

    def _run_interactive(self, parsed_args, current, plugin):
        """Interactive flow when no mutation flag is supplied.

        Lets the user pick which of prefix and (only on a
        customer-env-var type) environment variables to change via the
        shared cursor-select multi-select menu, prompts for each
        chosen field, and mutates the matching ``parsed_args``
        attributes in place so :meth:`_continue_edit` can't tell the
        difference from a flag-driven invocation.

        Reuses ``current``/``plugin`` from the pre-flight GET
        :meth:`_execute` already performed, so opening the picker
        costs no extra round-trip.

        Returns ``True`` when at least one attribute was actually
        set; ``False`` otherwise (selecting nothing, or replying blank
        to every prompt) is reported by the caller as "No changes."
        rather than falling through to the usage error.
        """
        row_to_field = self._generate_select_rows(current, plugin)
        try:
            # pick_cursor_if_empty=False: unlike env/network edit's
            # "pick at least one" pickers, selecting nothing here is a
            # legitimate outcome (the user opened the menu just to
            # look). Cancelling raises SelectionCancelled, caught so both
            # paths land on the same "No changes." result.
            chosen_rows = select(
                'Select fields to edit:',
                list(row_to_field),
                multi=True,
            )
        except SelectionCancelled:
            return False
        chosen_fields = [
            field for row, field in row_to_field.items() if row in chosen_rows
        ]

        changed = False

        if 'prefix' in chosen_fields:
            new_prefix = self._prompt_text(
                'New env-var prefix (blank to clear all renames)',
            )
            if new_prefix:
                parsed_args.prefix = new_prefix
            else:
                parsed_args.no_prefix = True
            changed = True

        if 'env_vars' in chosen_fields:
            upsert = self._prompt_text(
                'Plaintext vars to add/update, KEY=VALUE '
                '(comma-separated, blank for none)',
            )
            if upsert:
                parsed_args.integ_env_var = split_env_var_reply(upsert)
                changed = True
            remove = self._prompt_text(
                'Keys to remove (comma- or space-separated, blank for none)',
            )
            if remove:
                parsed_args.integ_env_var_unset = split_env_var_keys_reply(
                    remove
                )
                changed = True

        return changed

    def _generate_select_rows(self, current, plugin):
        """Build the picker rows and map each back to its field name
        (``'prefix'``/``'env_vars'``). The env-var row is
        offered only on a customer-env-var type
        (``supports_customer_env_vars``); a catalog type's env vars
        are computed and only change via ``--prefix``/``--no-prefix``,
        already covered by the prefix row.
        """
        rows = OrderedDict()
        renamed = [
            var.get('KeyOverride')
            for var in current.get(
                'EnvironmentVariables',
                [],
            )
            or []
            if var.get('KeyOverride')
        ]
        prefix_current = ', '.join(renamed) if renamed else '(not set)'
        rows[f'--prefix: {prefix_current}'] = 'prefix'

        if plugin.supports_customer_env_vars:
            keys = [
                var.get('Key')
                for var in current.get(
                    'EnvironmentVariables',
                    [],
                )
                or []
                if var.get('Key')
            ]
            env_vars_current = ', '.join(keys) if keys else '-'
            rows[f'env vars: {env_vars_current}'] = 'env_vars'

        return rows

    def _prompt_text(self, label):
        """Write a prompt and read one line of typed input, stripped."""
        sys.stdout.write(f'{label}: ')
        sys.stdout.flush()
        return input().strip()

    def _continue_edit(
        self, parsed_args, parsed_globals, api, current, plugin
    ):
        # Rejoins here whether reached from a flag-driven invocation
        # or from _run_interactive: both leave every mutation-flag
        # attribute on parsed_args resolved, so this re-check simply
        # confirms the interactive picker's selections landed before
        # any wire call.
        _require_at_least_one_edit_mutation(parsed_args)

        # The plugin is only known after the pre-flight GET, so this
        # is the earliest point the env-var flags can be accepted or
        # rejected for this integration's type.
        env_var_flags = env_var_flags_present(parsed_args)
        env_var_spec = None
        remove_env_var_keys = []
        if plugin.supports_customer_env_vars:
            env_var_spec = parse_customer_env_vars(parsed_args)
            remove_env_var_keys = parse_remove_env_var_flags(
                parsed_args,
            )
            validate_no_upsert_remove_overlap(
                env_var_spec,
                remove_env_var_keys,
            )
        elif env_var_flags:
            raise ValidationError(
                unsupported_env_var_flags_message(plugin.type_id)
            )

        # ResourceConfiguration is immutable after create, so the only
        # two shapes are: omit it entirely on an env-var-only edit (a
        # PATCH-style merge leaves the stored config untouched), or
        # echo back the current record's value.
        if env_var_flags or (
            plugin.supports_customer_env_vars
            and (parsed_args.prefix or parsed_args.no_prefix)
        ):
            resource_config = None
        else:
            resource_config = current['ResourceConfiguration']

        env_vars = _build_env_var_payload(
            plugin,
            current,
            env_var_spec,
            remove_env_var_keys,
            parsed_args,
        )

        response = api.update_integration_configuration(
            integration_name=parsed_args.name,
            integration_type=plugin.type_id,
            resource_configuration=resource_config,
            environment_variables=env_vars,
            remove_environment_variable_keys=(remove_env_var_keys or None),
        )

        # The env-var advisory is flag-driven, not a diff against the
        # pre-flight record, so it fires whenever the user asked to
        # change env vars even if the effective list is identical.
        if plugin.supports_customer_env_vars and env_var_flags:
            env_var_note = 'env vars changed'
        elif parsed_args.prefix is not None or parsed_args.no_prefix:
            env_var_note = 'env-var names changed'
        else:
            env_var_note = None
        self._render(
            parsed_args,
            parsed_globals,
            response,
            env_var_note,
            plugin,
        )
        return 0

    def _render(
        self,
        parsed_args,
        parsed_globals,
        response,
        env_var_note,
        plugin,
    ):
        """Emit the success output. Delegates the resource-identifier
        line to ``plugin.render_resource_reference`` via
        :func:`print_integration_detail`. ``env_var_note`` is the
        short phrase for the redeploy advisory, or ``None`` when no
        env-var flag was supplied.
        """
        if wants_structured_output(parsed_globals):
            response.pop("ResponseMetadata", None)  # Remove AWS call metadata
            self._display_structured(response, parsed_globals)
            return

        sys.stdout.write(
            f"{CHECK_MARK} Edited integration '{parsed_args.name}'\n"
        )
        sys.stdout.write('\n')
        # Update response carries no connections list — pass [] so
        # the renderer emits an empty "Referenced by:" section.
        print_integration_detail(
            response,
            connections=[],
            local_app=None,
            plugin=plugin,
        )
        if env_var_note:
            render_redeploy_note(
                sys.stdout,
                change_note=env_var_note,
                effect=EFFECT_UPDATED,
            )
