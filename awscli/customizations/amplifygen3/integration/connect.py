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
"""``aws amplifygen3 integration connect`` — register and wire
integrations.

One command, two resolution modes. The integration type is a
subcommand-like positional generated from the plugin registry and acts
as the registration gate:

* ``connect --name <n>`` — pure wiring of an existing integration
  (idempotent; already-connected environments report success).
* ``connect <type> --name <n> [--arn ...]`` — register the resource
  as a new integration, then wire it (``created``). Resource-backed
  types require an identifier; a type with no backing resource
  (``custom``) registers on its env vars alone.

Registering never creates the backing AWS resource: the customer
brings a resource that already exists, and ``created`` refers to the
integration itself.

A typed invocation on a name that already exists reuses that
integration instead of failing -- connecting the same integration to a
second environment is the common intent. The registration step is
skipped, the run reports ``connected`` rather than ``created``, and the
renderers say so explicitly so the customer can't mistake a reuse for
a fresh registration.

Reuse is only safe when the request describes the integration on
record, so a typed invocation still fails when it asks for something
the existing integration is not: a different type, a different
resource, or a configuration change (``--prefix``/``--tags``/``--tag``/
env vars) that ``connect`` would have to silently drop.
"""

import functools
import sys
import textwrap
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
    ReportedFailure,
    ValidationError,
    UnexpectedResponseError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.customizations.amplifygen3.integration.env_vars import (
    DEPLOYED_KEY_FIELD,
    UPSERT_FLAG_DESTS,
    build_env_var_inputs,
    parse_customer_env_vars,
)
from awscli.customizations.amplifygen3.integration.type_plugins import (
    REGISTRY,
    build_raw_config,
)
from awscli.customizations.amplifygen3.integration.types import (
    compute_env_overrides,
    validate_prefix_shape,
)
from awscli.customizations.amplifygen3.arn_utils import build_environment_arn
from awscli.customizations.amplifygen3.integration.utils import (
    EFFECT_PENDING,
    _ShortAliasArgument,
    _descriptors_for_type,
    _is_resource_conflict,
    _parse_arn_region_account,
    _validate_connect_name,
    parse_connect_envs_strict,
    render_env_var_summary,
    full_mode_steps,
    render_full_mode_note,
    render_redeploy_note,
    parse_tags_string,
    resolve_resource_region,
)
from awscli.customizations.amplifygen3.output import (
    wants_structured_output,
    write_structured,
)
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    CROSS_MARK,
    build_repeatable_env_argument,
)
from awscli.customizations.amplifygen3.app.utils import (
    resolve_app_name,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.resource_tags import (
    build_tag_argument,
    parse_tag_args,
)


# Message the API layer raises for a service ``ResourceConflictException`` on
# ``CreateIntegrationConnection``. Matched as a fallback when the cause
# chain is unavailable (see :func:`_is_already_connected`).
_ALREADY_CONNECTED_MESSAGE = (
    'Integration is already connected to this environment.'
)

#: Usage error for a registered shorthand found past the first argument.
#: ``SubCommandArgParser`` dispatches a subcommand token from any
#: position, so without this a wiring call would silently upgrade to
#: create mode.
#:
#: Every message in this module follows one shape: the failure on its own
#: line, a blank line, then the command that resolves it indented on its
#: own line. The blank line is what makes the failure stand out from the
#: remediation, and keeping the command unwrapped and alone on its line
#: makes it copy-pasteable.
_TYPE_TOKEN_NOT_FIRST_ERROR = (
    "Integration type '{token}' must be the first argument.\n"
    "\n"
    "Run:\n"
    "  aws amplifygen3 integ connect {token} --name <n>"
)


def _shorthand_for_type_id(type_id):
    """Return the CLI shorthand for ``type_id``, else ``type_id`` --
    a service record can carry a type this CLI version has no plugin for,
    and a message should still name the type rather than fail.
    """
    try:
        return REGISTRY.get(type_id).shorthand
    except AmplifyError:
        return type_id


def _format_resource_config(resource_configuration):
    """Render a wire ``ResourceConfiguration`` as one flat line.

    Union-agnostic ``Key=value`` pairs drawn from the tagged union's
    single member, so a new type needs no edit here. Returns
    ``'(no resource)'`` for the env-var-only shape.
    """
    fields = []
    for member in (resource_configuration or {}).values():
        if not isinstance(member, dict):
            continue
        fields.extend(f'{key}={value}' for key, value in member.items())
    return ', '.join(fields) or '(no resource)'


def type_mismatch_error(name, existing_type_id, requested_shorthand):
    """Pinned error for a typed ``connect`` on a name of another type
    -- reuse would connect the app to the wrong resource entirely.
    """
    return (
        f"Integration '{name}' already exists, and it is a "
        f"{_shorthand_for_type_id(existing_type_id)} integration, not "
        f"{requested_shorthand}.\n"
        f"\n"
        f"To connect the existing integration to an environment, run:\n"
        f"  aws amplifygen3 integ connect --name {name} [-e <env>]\n"
        f"\n"
        f"To register a {requested_shorthand} integration instead, pick "
        f"a different --name."
    )


def resource_mismatch_error(name, existing_resource, requested_resource):
    """Pinned error for a typed ``connect`` naming another resource.
    Both configurations are echoed since the difference is the whole
    content of the failure.
    """
    return (
        f"Integration '{name}' already exists, and it references a "
        f"different resource.\n"
        f"\n"
        f"  existing:  {_format_resource_config(existing_resource)}\n"
        f"  requested: {_format_resource_config(requested_resource)}\n"
        f"\n"
        f"To connect the existing integration to an environment, run:\n"
        f"  aws amplifygen3 integ connect --name {name} [-e <env>]\n"
        f"\n"
        f"To register the requested resource instead, pick a different "
        f"--name."
    )


def unappliable_flags_error(name, flags):
    """Pinned error for configuration flags on an existing name.
    ``connect`` reuses the stored configuration verbatim, so these
    flags have nowhere to land -- dropping them silently would leave
    the customer believing a rename, tag, or env var took effect.
    """
    rendered = ', '.join(flags)
    return (
        f"Integration '{name}' already exists, so connect cannot apply "
        f"{rendered}.\n"
        f"\n"
        f"To connect the existing integration to an environment, run:\n"
        f"  aws amplifygen3 integ connect --name {name} [-e <env>]\n"
        f"\n"
        f"To change the existing integration, run:\n"
        f"  aws amplifygen3 integ edit --name {name} {flags[0]} ..."
    )


def not_found_error(name):
    """Pinned error for a bare ``connect`` on an unknown name."""
    return (
        f"Integration '{name}' not found.\n"
        f"\n"
        f"To create it, pass the integration type:\n"
        f"  aws amplifygen3 integ connect <type> --name {name}"
    )


def unknown_type_error(token):
    """Pinned error for a leading token that is not a plugin shorthand.
    No single command resolves this, so the registered types are
    listed instead.
    """
    available = ', '.join(REGISTRY.shorthands()) or '(none)'
    return (
        f"Unknown integration type '{token}'.\n\nAvailable types: {available}"
    )


@dataclass
class ConnectOutcome:
    """Everything the renderers need about a completed connect run."""

    action: str
    name: str
    service_response: Dict[str, Any]
    plugin: Optional[Any] = None
    env_var_spec: Optional[Any] = None
    env_overrides: Optional[List[Dict[str, str]]] = None
    results: List[Dict[str, Any]] = field(default_factory=list)
    #: True when a typed invocation resolved to an integration that
    #: already existed, so nothing was registered. Only the text
    #: renderer reads it -- ``action`` already carries the distinction
    #: for machine consumers.
    reused: bool = False


# ---------------------------------------------------------------------
# Argument tables
# ---------------------------------------------------------------------


def _build_shared_connect_args():
    """Return the flags every ``connect`` invocation accepts."""
    arg_table = OrderedDict()
    arg_table['name'] = _ShortAliasArgument(
        name='name',
        short_name='-n',
        help_text='Name of the integration. Shorthand: -n.',
        required=True,
    )
    arg_table['env'] = build_repeatable_env_argument(
        help_text=(
            'Environment to connect the integration to. Repeat the '
            'flag for several environments, for example -e preview '
            '-e production. Defaults to preview. Shorthand: -e.'
        ),
        required=False,
    )
    arg_table['app'] = _ShortAliasArgument(
        name='app',
        short_name='-a',
        help_text=(
            'App name. If omitted, the name is read from the config '
            'file (amplify.jsonc by default, see --config), then '
            'package.json in the current directory, then the current '
            'directory name. Shorthand: -a.'
        ),
        required=False,
    )
    arg_table['config'] = _ShortAliasArgument(
        name='config',
        short_name='-c',
        help_text=(
            'Path to the configuration file to read the app name from '
            'when --app is not passed. Defaults to amplify.jsonc in the '
            'current directory. Shorthand: -c.'
        ),
        required=False,
    )
    return arg_table


def _build_identifier_args(plugin):
    """Return ``--id``/``--arn`` for ``plugin``. ``--id`` is registered
    only when the plugin declares ``id_flag_help``; ``--arn`` is
    universal.
    """
    arg_table = OrderedDict()
    accepts_id = plugin.id_flag_help is not None
    if accepts_id:
        arg_table['id'] = CustomArgument(
            name='id',
            help_text=plugin.id_flag_help,
            required=False,
        )
    arn_help = plugin.arn_flag_help or (
        'ARN of the existing AWS resource the integration points to.'
    )
    if accepts_id:
        arn_help += ' Pass this or --id.'
    arg_table['arn'] = CustomArgument(
        name='arn',
        help_text=arn_help,
        required=False,
    )
    return arg_table


def _build_creation_args():
    """Return the type-agnostic ``--prefix``/``--tags``/``--tag`` flags."""
    arg_table = OrderedDict()
    arg_table['prefix'] = CustomArgument(
        name='prefix',
        help_text=(
            'Prefix added to the name of every environment variable '
            'the integration passes to your app, so KEY is deployed as '
            'PREFIX_KEY. Start with an uppercase letter, then use '
            'uppercase letters, digits, and underscores. Two '
            'integrations connected to the same '
            'environment cannot pass a variable with the same name, so '
            'give one of them a prefix.'
        ),
        required=False,
    )
    arg_table['tags'] = CustomArgument(
        name='tags',
        help_text=(
            'Tags to add to the integration, as comma-separated '
            'key=value pairs. The resource itself is not tagged. Tags '
            'cannot be changed after the integration is created.'
        ),
        required=False,
    )
    arg_table['tag'] = build_tag_argument(
        'integration',
        note=(
            'The resource itself is not tagged. Can be combined with '
            '--tags, but a key can be given only once.'
        ),
    )
    return arg_table


# ---------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------


class _ConnectCommandBase(AmplifyBaseCommand):
    """Shared frame for the bare command and every typed subcommand.

    ``_plugin`` is ``None`` on the bare frame (wiring only) and the
    resolved :class:`IntegrationTypePlugin` on a typed subcommand.
    """

    _plugin = None

    def _execute(self, parsed_args, parsed_globals):
        return resolve_and_connect(
            self._session,
            parsed_args,
            parsed_globals,
            plugin=self._plugin,
        )


class TypedConnectCommand(_ConnectCommandBase):
    """``connect <type>`` — one generic class parameterized by plugin."""

    def __init__(self, session, plugin):
        super().__init__(session)
        self._plugin = plugin
        # BasicHelp reads NAME / DESCRIPTION / EXAMPLES off the command
        # object, so the per-type help page is fully plugin-owned.
        self.NAME = plugin.shorthand
        self.DESCRIPTION = plugin.connect_description()
        self.EXAMPLES = plugin.connect_examples() or ''

    def _build_arg_table(self):
        arg_table = _build_shared_connect_args()
        arg_table.update(_build_identifier_args(self._plugin))
        arg_table.update(_build_creation_args())
        arg_table.update(self._plugin.connect_arg_table())
        return arg_table


class IntegrationConnectCommand(_ConnectCommandBase):
    NAME = 'connect'
    DESCRIPTION = (
        'Connect an integration to one or more environments of an app. '
        'To register a resource as a new integration, pass its type '
        'first, for example ``aws amplifygen3 integration connect s3 '
        '--name assets --id my-bucket``. Run ``aws amplifygen3 '
        'integration connect TYPE help`` for the flags of a type. The '
        'resource must already exist; this command never creates it.\n'
        '\n'
        'Without a type, the command connects an integration that '
        'already exists. Passing a type with the name of an existing '
        'integration also connects that integration rather than '
        'creating a second one, but it fails if the type or the '
        'resource is different, or if you pass --prefix, --tags, --tag, '
        'or an environment-variable flag. Change an existing integration '
        'with ``aws amplifygen3 integration edit``. Connecting to an '
        'environment that is already connected does nothing.\n'
        '\n'
        'If the integration is registered but connecting it fails, the '
        'integration is kept; fix the problem and run the command '
        'again, or change the integration with ``aws amplifygen3 '
        'integration edit`` if the fix is to the integration itself. '
        'The app gets the integration\'s environment variables '
        'and access the next time the environment is deployed.'
    )
    EXAMPLES = (
        'Register an existing S3 bucket and connect it to preview::\n'
        '\n'
        '    $ aws amplifygen3 integ connect s3 --name assets '
        '--id my-bucket\n'
        '\n'
        'Register any other AWS resource as a custom integration. '
        'The environment must use the full role permissions mode::\n'
        '\n'
        '    $ aws amplifygen3 integ connect custom --name orders-queue \\\n'
        '        --arn arn:aws:sqs:us-east-1:123456789012:orders \\\n'
        '        --integ-env-var QUEUE_URL=https://sqs.us-east-1.'
        'amazonaws.com/123456789012/orders\n'
        '\n'
        'Wire an existing integration to two environments::\n'
        '\n'
        '    $ aws amplifygen3 integ connect --name assets -e preview '
        '-e production\n'
    )

    @property
    def SUBCOMMANDS(self):
        """One :class:`TypedConnectCommand` per registered plugin,
        built from the registry at call time so registering a plugin
        adds its ``connect <type>`` subcommand and help page with no
        edit here.
        """
        return [
            {
                'name': shorthand,
                'command_class': functools.partial(
                    TypedConnectCommand,
                    plugin=REGISTRY.get_by_shorthand(shorthand),
                ),
            }
            for shorthand in REGISTRY.shorthands()
        ]

    def _build_arg_table(self):
        # Creation flags do not exist here, so "bare connect never
        # creates" is structural rather than a runtime check.
        return _build_shared_connect_args()

    def __call__(self, args, parsed_globals):
        # SubCommandArgParser dispatches a subcommand token found
        # anywhere in argv, and the bare frame declares no positional,
        # so both a misplaced type token and an unregistered one need
        # intercepting before the framework sees them.
        token, position = _type_token_candidate(args)
        if token is None or token == 'help':
            return super().__call__(args, parsed_globals)
        # __call__ overrides BasicCommand.__call__ and runs outside
        # _run_main, so an exception here would escape to the driver
        # rather than the renderer -- these two write and return the
        # client-side validation code directly.
        if token not in REGISTRY.shorthands():
            sys.stderr.write(f'{unknown_type_error(token)}\n')
            return PARAM_VALIDATION_ERROR_RC
        if position != 0:
            sys.stderr.write(
                f'{_TYPE_TOKEN_NOT_FIRST_ERROR.format(token=token)}\n'
            )
            return PARAM_VALIDATION_ERROR_RC
        return super().__call__(args, parsed_globals)


def _type_token_candidate(args):
    """Return ``(token, position)`` of the first positional in ``args``,
    or ``(None, -1)`` when every token is a flag or a flag value.

    The bare connect frame declares no ``store_true`` flags and every
    short flag is one character, so a flag token is self-contained
    when it carries an inline ``=`` or an attached short-option value
    (``-nx``); otherwise it consumes the token after it.
    """
    index = 0
    while index < len(args):
        token = str(args[index])
        if token.startswith('-'):
            self_contained = '=' in token or (
                not token.startswith('--') and len(token) > 2
            )
            index += 1 if self_contained else 2
            continue
        return token, index
    return None, -1


# ---------------------------------------------------------------------
# Resolution core
# ---------------------------------------------------------------------


def resolve_and_connect(session, parsed_args, parsed_globals, *, plugin):
    """Resolve the invocation to one of the three modes and wire it.

    ``plugin`` is ``None`` for the bare frame. Returns 0 when every
    requested environment connected; failures raise ``AmplifyError``,
    rendered by the base command envelope with the exception's own
    exit code.
    """
    name = _validate_connect_name(parsed_args.name)
    envs = parse_connect_envs_strict(
        getattr(parsed_args, 'env', None),
    )

    try:
        app_name = resolve_app_name(
            getattr(parsed_args, 'app', None),
            getattr(parsed_args, 'config', None) or 'amplify.jsonc',
        )
    except AmplifyError as e:
        raise ValidationError(
            'Could not resolve app name. Pass --app, run '
            "from a directory with amplify.jsonc, or run 'aws amplifygen3 "
            "create' first."
        ) from e

    validate_aws_credentials(session, parsed_globals)

    api = AmplifyApiClient(
        session,
        region_name=parsed_globals.region,
        endpoint_url=parsed_globals.endpoint_url,
        parsed_globals=parsed_globals,
    )
    current = api.get_integration_configuration(name)

    if current is not None:
        if plugin is None:
            outcome = ConnectOutcome(
                action='connected',
                name=name,
                service_response=current,
            )
        else:
            outcome = reuse_integration(
                parsed_args,
                plugin,
                current,
                name=name,
            )
        return _wire_and_render(
            api,
            parsed_globals,
            outcome,
            envs=envs,
            app_name=app_name,
            session=session,
        )

    if plugin is None:
        raise AmplifyResourceNotFoundError(not_found_error(name))

    env_var_spec = (
        parse_customer_env_vars(parsed_args)
        if plugin.supports_customer_env_vars
        else None
    )
    raw_config = build_raw_config(parsed_args, plugin)

    # A plugin that can identify a resource without an ARN needs the
    # region from the frame, since the ARN is normally what carries it.
    if 'region' in plugin.accepted_config_keys():
        raw_config['region'] = resolve_resource_region(
            parsed_globals,
            session,
        )

    # Every typed invocation registers a new integration, whether or
    # not it names a backing resource; the plugin's own validator
    # decides whether an empty resource config is legal for its type.
    outcome = register_integration(
        api,
        parsed_args,
        plugin,
        raw_config,
        env_var_spec,
        name=name,
    )

    return _wire_and_render(
        api,
        parsed_globals,
        outcome,
        envs=envs,
        app_name=app_name,
        session=session,
    )


#: ``(parsed_args attribute, flag)`` pairs for the configuration flags
#: a typed ``connect`` accepts but a reuse cannot honor. The env-var
#: flags are derived from :data:`UPSERT_FLAG_DESTS` so this list cannot
#: drift from the flags ``custom`` registers.
_CONFIGURATION_FLAGS = (
    ('prefix', '--prefix'),
    ('tags', '--tags'),
    ('tag', '--tag'),
) + tuple((dest, f"--{dest.replace('_', '-')}") for dest in UPSERT_FLAG_DESTS)


def _unappliable_flags(parsed_args):
    """Return the configuration flags supplied on this invocation,
    ordered as :data:`_CONFIGURATION_FLAGS` is, for a deterministic
    error message.
    """
    return [
        flag
        for dest, flag in _CONFIGURATION_FLAGS
        if getattr(parsed_args, dest, None)
    ]


def _describes_another_resource(requested, existing):
    """Return True when ``requested`` diverges from ``existing``,
    comparing only the fields the plugin actually built -- a field
    the service populates on its own but the CLI never sends must not read
    as a conflict.
    """
    for member, fields in requested.items():
        existing_fields = existing.get(member)
        if existing_fields is None:
            return True
        for key, value in fields.items():
            if existing_fields.get(key) != value:
                return True
    return False


def reuse_integration(parsed_args, plugin, current, *, name):
    """Resolve a typed ``connect`` onto the existing integration.

    Returns the ``connected`` outcome for ``current`` -- registration
    is skipped entirely, so the service sees no Create call. The plugin
    rides along so the renderers can echo the stored resource and the
    type's advisories.

    Reuse is keyed on the name alone, so this raises when the
    invocation asks for an integration other than the one on record
    (a guard against quietly binding an app to a resource or
    configuration the customer didn't ask for).
    """
    existing_type_id = current.get('IntegrationTypeId')
    if existing_type_id and existing_type_id != plugin.type_id:
        raise AmplifyResourceConflictError(
            type_mismatch_error(
                name,
                existing_type_id,
                plugin.shorthand,
            )
        )
    unappliable = _unappliable_flags(parsed_args)
    if unappliable:
        raise ValidationError(unappliable_flags_error(name, unappliable))

    existing_resource = current.get('ResourceConfiguration') or {}
    raw_config = build_raw_config(parsed_args, plugin)
    # An invocation that names no resource is asking for the stored one
    # by definition, and building from an empty raw_config would raise
    # the plugin's own "identifier required" error instead.
    if raw_config:
        requested_resource = (
            plugin.build_resource_configuration_from_user_values(
                raw_config,
                existing_resource,
            )
        )
        if _describes_another_resource(
            requested_resource,
            existing_resource,
        ):
            raise AmplifyResourceConflictError(
                resource_mismatch_error(
                    name,
                    existing_resource,
                    requested_resource,
                )
            )
    return ConnectOutcome(
        action='connected',
        name=name,
        service_response=current,
        plugin=plugin,
        reused=True,
    )


def _requested_tags(parsed_args):
    """Return the tags of ``--tags`` and ``--tag`` as one map.

    ``{}`` when neither is passed, as ``parse_tags_string`` gives for an
    omitted ``--tags``. A key that both flags give is refused, since the
    two values could differ.
    """
    tags = parse_tags_string(getattr(parsed_args, 'tags', None))
    tag_flag = parse_tag_args(getattr(parsed_args, 'tag', None)) or {}
    for key, value in tag_flag.items():
        if key in tags:
            raise ValidationError(
                f"Tag key '{key}' is given in both --tags and --tag. Pass "
                f'each key once.'
            )
        tags[key] = value
    return tags


def register_integration(
    api,
    parsed_args,
    plugin,
    raw_config,
    env_var_spec,
    *,
    name,
):
    """Register an integration with the service.

    The plugin validates the merged ``raw_config`` and produces the
    wire ``ResourceConfiguration`` payload; ``raw_config`` carries the
    resource identifier and is empty for a resource-less type.
    """
    resource_config = plugin.build_resource_configuration_from_user_values(
        raw_config,
    )
    env_overrides = resolve_environment_variables(
        api,
        parsed_args,
        plugin,
        env_var_spec,
    )
    tags = _requested_tags(parsed_args)

    response = api.create_integration_configuration(
        integration_name=name,
        integration_type=plugin.type_id,
        resource_configuration=resource_config,
        environment_variables=env_overrides,
        tags=tags,
    )
    # CreateIntegrationConfiguration returns only IntegrationArn, but
    # the renderers and the JSON contract below read IntegrationName,
    # IntegrationTypeId and ResourceConfiguration off service_response, so
    # the record is read back to give the 'created' path the same full
    # shape the 'connected' path already gets from its GET.
    #
    # Best-effort: the integration exists either way, so a failed read
    # must not fail the connect. Falling back to the create response
    # keeps IntegrationArn, which is what wire_integration needs.
    try:
        record = api.get_integration_configuration(name)
    except AmplifyError:
        record = None
    service_response = record or response
    if record is not None:
        # Preserve the ARN even if the read-back somehow omits it.
        service_response.setdefault(
            'IntegrationArn',
            response.get('IntegrationArn'),
        )
    return ConnectOutcome(
        action='created',
        name=name,
        service_response=service_response,
        plugin=plugin,
        env_var_spec=env_var_spec,
        env_overrides=env_overrides,
    )


def resolve_environment_variables(api, parsed_args, plugin, env_var_spec):
    """Return the ``EnvironmentVariables`` list to send, or ``None``.

    Two disjoint sources, selected by the plugin's capability flag:
    customer-supplied variables (with ``--prefix`` folded into each
    entry's deployed-key field), or the computed ``--prefix`` override
    path that reads the service catalog.
    """
    if plugin.supports_customer_env_vars:
        prefix = getattr(parsed_args, 'prefix', None)
        if env_var_spec is None or env_var_spec.is_empty():
            if prefix:
                raise ValidationError(
                    f"--prefix alone cannot rename env vars for "
                    f"'{plugin.type_id}' integrations: their env "
                    f"vars are customer-supplied. Pass them with "
                    f"--integ-env-var/--integ-secret-env-var/"
                    f"--integ-secret-env-file plus --prefix."
                )
            return None
        return build_env_var_inputs(env_var_spec, prefix) or None
    return compute_prefix_env_overrides(
        api,
        parsed_args,
        plugin.type_id,
    )


def compute_prefix_env_overrides(api, parsed_args, type_id):
    """Compute ``EnvironmentVariables`` overrides from ``--prefix``,
    or ``None`` when absent. The prefix shape is validated before the
    catalog round-trip so a malformed value fails fast.
    """
    prefix = getattr(parsed_args, 'prefix', None)
    if not prefix:
        return None
    validate_prefix_shape(prefix)
    catalog = api.list_integration_types()
    return compute_env_overrides(
        prefix,
        _descriptors_for_type(catalog, type_id),
    )


# ---------------------------------------------------------------------
# Wire step
# ---------------------------------------------------------------------


def _wire_and_render(
    api,
    parsed_globals,
    outcome,
    *,
    envs,
    app_name,
    session,
):
    """Fan out over ``envs``, render the result, return the exit code.

    A partial failure is reported as unclassified (``GENERAL_ERROR_RC``)
    rather than with a narrower code. The detail is in the rendered lines
    and in ``--output json``; the per-env errors ride on the
    :class:`ReportedFailure` so telemetry can attribute them.
    """
    outcome.results, failures = wire_integration(
        api,
        outcome.service_response,
        envs=envs,
        app_name=app_name,
        name=outcome.name,
    )
    render_connect_result(parsed_globals, outcome, session=session)
    if failures:
        raise ReportedFailure(GENERAL_ERROR_RC, errors=failures)
    return 0


def wire_integration(api, service_response, *, envs, app_name, name):
    """Connect the integration to every env.

    Returns ``(results, failures)``, as :func:`connect_integration_to_envs`
    does.

    The region and account of each ``EnvironmentArn`` come from the
    integration's own ARN, so a connection target is always in the same
    region and account as the integration it binds.
    """
    integration_arn = service_response.get('IntegrationArn')
    region, account_id = _parse_arn_region_account(integration_arn)
    if not region or not account_id:
        message = (
            f"Integration '{name}' exists, but its ARN could not be "
            f"parsed to build the environment target. Retry with "
            f"'aws amplifygen3 integ connect --name {name}'."
        )
        results = [
            {'env': env, 'connection': None, 'error': message} for env in envs
        ]
        # The ARN came back from the service, so one that cannot be
        # parsed is the service's failure, not the customer's.
        return results, [UnexpectedResponseError(message)]

    return connect_integration_to_envs(
        api,
        integration_arn=integration_arn,
        region=region,
        account_id=account_id,
        app_name=app_name,
        envs=envs,
    )


def _is_already_connected(service_error):
    """Return True when ``service_error`` reports an existing connection.
    Prefers the cause chain (the service error code survives the API
    layer's message rewrite) and falls back to the mapped message for
    errors raised without a cause.
    """
    return (
        _is_resource_conflict(service_error)
        or str(service_error) == _ALREADY_CONNECTED_MESSAGE
    )


def connect_integration_to_envs(
    api,
    *,
    integration_arn,
    region,
    account_id,
    app_name,
    envs,
):
    """Connect an integration to each environment, collecting results.

    Each env is attempted independently -- one failing does not abort
    the rest. An already-connected environment is recorded as
    connected rather than failed, since wiring is idempotent and a
    re-run should converge instead of erroring.

    Returns ``(results, failures)``: the ordered list of
    ``{'env', 'connection', 'error'}`` dicts, and the ``AmplifyError``
    each failed env raised.
    """
    results = []
    failures = []
    for env in envs:
        environment_arn = build_environment_arn(
            region=region,
            account_id=account_id,
            app_name=app_name,
            env_name=env,
        )
        try:
            response = api.create_integration_connection(
                integration_arn=integration_arn,
                environment_arn=environment_arn,
            )
            results.append({'env': env, 'connection': response, 'error': None})
        except AmplifyError as e:
            if _is_already_connected(e):
                results.append({'env': env, 'connection': None, 'error': None})
                continue
            failures.append(e)
            results.append({'env': env, 'connection': None, 'error': str(e)})
    return results, failures


# ---------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------


def _type_display_name(plugin):
    """Return the headline label for ``plugin``: short shorthands are
    acronyms (``s3`` -> ``S3``, ``dsql`` -> ``DSQL``); longer ones are
    words (``bedrock`` -> ``Bedrock``).
    """
    shorthand = plugin.shorthand
    if len(shorthand) <= 4:
        return shorthand.upper()
    return shorthand.capitalize()


def _resource_detail(service_response):
    """Return the resource ARN inside the wire ``ResourceConfiguration``,
    union-agnostic (the first ARN-valued member field wins), or ``''``
    when none is present.
    """
    resource = service_response.get('ResourceConfiguration') or {}
    for member in resource.values():
        if not isinstance(member, dict):
            continue
        for key, value in member.items():
            if key.endswith('Arn') and isinstance(value, str) and value:
                return value
    return ''


def _integration_type_shorthand(outcome):
    """Return the CLI shorthand for the outcome's integration type."""
    if outcome.plugin is not None:
        return outcome.plugin.shorthand
    return _shorthand_for_type_id(
        outcome.service_response.get('IntegrationTypeId', ''),
    )


def render_reuse_note(name, stream):
    """Write the advisory for a typed ``connect`` that reused a record
    -- the headline already says "existing", but a typed invocation
    is how an integration is registered, so this states outright that
    nothing was created or changed.
    """
    stream.write(
        f"\nNote: integration '{name}' already existed, so it was "
        f"connected as-is \u2014 no new integration was created and its "
        f"configuration is unchanged.\n"
    )


def _headline(outcome):
    """Return the action-discriminating headline line.

    When no environment connected, the headline must not claim
    success: a ``created`` outcome says the integration exists but is
    unconnected, and a ``connected`` outcome says nothing was wired.
    A partial failure keeps the success headline, since the per-env
    lines that follow name exactly which environments failed.
    """
    nothing_connected = bool(outcome.results) and all(
        r['error'] is not None for r in outcome.results
    )
    if outcome.action == 'connected':
        if nothing_connected:
            return (
                f"{CROSS_MARK} Could not connect integration "
                f"'{outcome.name}' to any environment"
            )
        if outcome.reused:
            return (
                f'{CHECK_MARK} Connected existing '
                f'{_type_display_name(outcome.plugin)} integration '
                f"'{outcome.name}'"
            )
        return f"{CHECK_MARK} Connected integration '{outcome.name}'"
    detail = _resource_detail(outcome.service_response)
    suffix = f' ({detail})' if detail else ''
    if nothing_connected:
        return (
            f'{CROSS_MARK} Created {_type_display_name(outcome.plugin)} '
            f"integration '{outcome.name}'{suffix}, but could not "
            f'connect it to any environment'
        )
    return (
        f'{CHECK_MARK} Created {_type_display_name(outcome.plugin)} '
        f"integration '{outcome.name}'{suffix}"
    )


def render_unconnected_note(name, stream):
    """Write the follow-up for a ``created`` integration that no
    environment accepted: the configuration exists, so say how to
    finish wiring it or remove it, rather than leaving an orphan the
    customer does not know about.

    The ``integ edit`` line covers fixes to the integration itself,
    such as a new ``--prefix`` after an env-var key collision. A typed
    ``connect`` on an existing name refuses ``--prefix``/``--tags``/
    env-var flags, so re-running the original command with the fix
    would fail.
    """

    def _para(text):
        return (
            textwrap.fill(
                text,
                width=79,
                break_on_hyphens=False,
            )
            + '\n'
        )

    stream.write(
        '\n'
        + _para(
            f"Note: integration '{name}' was created but is not "
            f'connected to any environment. If the fix is to the '
            f'integration itself (for example a different prefix after '
            f'an env-var key collision), change it with:'
        )
        + f'  aws amplifygen3 integ edit --name {name} --prefix <PREFIX>\n'
        + 'Once the errors above are fixed, connect it with:\n'
        + f'  aws amplifygen3 integ connect --name {name} --env <env>\n'
        + 'or remove it with:\n'
        + f'  aws amplifygen3 integ delete --name {name}\n'
    )


def build_connect_payload(outcome):
    """Return the JSON contract for a completed connect run:
    ``{integration: {name, type, resource}, action, connections}`` --
    one object for every mode, emitted after the fan-out so consumers
    parse a single contract including partial failures.
    """
    connections = []
    for result in outcome.results:
        entry = {
            'env': result['env'],
            'status': ('connected' if result['error'] is None else 'failed'),
        }
        if result['error'] is not None:
            entry['error'] = result['error']
        connections.append(entry)
    return {
        'integration': {
            'name': (
                outcome.service_response.get('IntegrationName') or outcome.name
            ),
            'type': _integration_type_shorthand(outcome),
            'resource': outcome.service_response.get(
                'ResourceConfiguration',
            ),
        },
        'action': outcome.action,
        'connections': connections,
    }


def render_connect_result(
    parsed_globals,
    outcome,
    *,
    session,
    stdout=None,
    stderr=None,
):
    """Render a completed connect run.

    Structured mode emits :func:`build_connect_payload` once through
    the shared ``awscli.formatter`` path. Text mode emits the action
    headline, then (typed invocations) the plugin detail block,
    env-var summary, reuse advisory and FULL-permissions advisory,
    then one line per environment -- successes on stdout, failures on
    stderr. ``session`` lets the ``output`` config variable
    participate in format resolution.
    """
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr

    if wants_structured_output(parsed_globals):
        write_structured(
            build_connect_payload(outcome),
            parsed_globals,
            session=session,
            stream=out,
        )
        out.flush()
        return

    connected_envs = [r['env'] for r in outcome.results if r['error'] is None]
    nothing_connected = bool(outcome.results) and not connected_envs
    # A total failure is a failure: its headline goes to stderr with
    # the per-env errors. stdout is flushed before each stderr write
    # so the two streams keep their order on a shared terminal.
    # The detail block belongs to the headline, so it follows it to
    # stderr on a total failure rather than being stranded on stdout.
    headline_stream = err if nothing_connected else out
    headline_stream.write(f'{_headline(outcome)}\n')
    plugin = outcome.plugin
    if plugin is not None:
        detail = headline_stream
        plugin.render_resource_reference(outcome.service_response, detail)
        render_env_var_summary(outcome.env_var_spec, detail)
        # "Connected as-is" would contradict a total-failure headline.
        if outcome.reused and not nothing_connected:
            render_reuse_note(outcome.name, detail)
        if outcome.env_overrides and not plugin.supports_customer_env_vars:
            detail.write('  Env vars (renamed):\n')
            for override in outcome.env_overrides:
                detail.write(
                    f"    {override['Key']} \u2192 "
                    f"{override[DEPLOYED_KEY_FIELD]}\n"
                )
        # The FULL-mode advisory is about environments the app can
        # reach the resource from, so it names only the connected
        # ones. A failed connect already carries the service's reason.
        if connected_envs:
            render_full_mode_note(plugin, connected_envs, out)

    for result in outcome.results:
        if result['error'] is None:
            out.write(f"{CHECK_MARK} Connected to {result['env']}\n")
        else:
            out.flush()
            err.write(f"{CROSS_MARK} {result['env']}: {result['error']}\n")
    # A connection is only read when its environment is deployed, so
    # say so for the environments that actually connected. Failed ones
    # have nothing to apply, and when none connected there is nothing
    # to redeploy at all.
    if connected_envs:
        render_redeploy_note(
            out,
            envs=connected_envs,
            effect=EFFECT_PENDING,
            # The FULL-mode advisory above names why; its env edit is a
            # next step, before the deploy that picks it up.
            first_steps=(
                full_mode_steps(plugin, connected_envs) if plugin else ()
            ),
        )
    elif nothing_connected and outcome.action == 'created':
        render_unconnected_note(outcome.name, err)
    out.flush()
