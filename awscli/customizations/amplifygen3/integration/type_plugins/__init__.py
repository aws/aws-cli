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
"""Integration-type plugin interface, registry, and command helpers.

One :class:`IntegrationTypePlugin` per integration type. Each plugin
owns the type-specific concerns of ``connect``/``edit``/``get``: its
own ``connect <shorthand>`` flag table, ``--id``/``--arn`` validation,
wire ``ResourceConfiguration`` construction, and the resource-reference
rendering. Adding a new type is pure-additive: a new
``type_plugins/<service>.py`` module plus one :meth:`register` call on
the module-level :data:`REGISTRY` -- the ``connect <shorthand>``
subcommand is derived from the registry, so no command module needs
editing.

Error convention: usage errors raise :class:`ValidationError`; runtime
errors raise plain :class:`AmplifyError`. The command frame catches
``ValidationError`` first so user-input errors get the usage exit code.
"""

import abc
import re
from collections import OrderedDict
from typing import Any, Dict, List, Optional, TextIO

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
    InternalCLIError,
)
from awscli.customizations.amplifygen3.output import detail_lines


# ``namespace:category:name`` lowercase form, or a bare lowercase
# name for catalog types with no namespace (``custom``).
# Namespace-agnostic so non-AWS plugins (third-party services, external auth) can
# register.
_TYPE_ID_PATTERN = re.compile(r'^[a-z][a-z0-9-]*(:[a-z0-9-]+:[a-z0-9-]+)?$')

# The integration summary block is written a line at a time (each type
# plugin writes its own resource lines), so its label column is fixed at
# the longest label the block has, the update time's.
# shortcut: a plugin label longer than 'UpdatedAt' would push its value
# right; have the plugins return rows instead of writing lines if one does.
_DETAIL_LABEL_WIDTH = len('UpdatedAt:')


def detail_line(label, value):
    """One ``  Label:  value`` line of the integration summary block, in
    the detail views' format (:func:`~amplifygen3.output.detail_lines`)."""
    return (
        detail_lines(
            [(label, value)],
            indent='  ',
            label_width=_DETAIL_LABEL_WIDTH,
        )[0]
        + '\n'
    )


class IntegrationTypePlugin(abc.ABC):
    """CLI-side plugin for one integration type.

    Subclasses declare :attr:`type_id` and implement the abstract
    methods. :attr:`shorthand` defaults to the middle segment of
    :attr:`type_id`; override with a class attribute when the
    user-facing CLI value diverges from the catalog identifier.

    A plugin is reached with an empty ``raw_config`` when the user
    passes no identifier;
    :meth:`build_resource_configuration_from_user_values` decides
    whether that's a resource-less integration or a
    :class:`ValidationError` naming the required identifier.

    Plugins with a structured config schema set
    :attr:`RAW_CONFIG_TYPE` to a plugin-local ``TypedDict``; the
    default :meth:`accepted_config_keys` derives its keyset from
    that. Plugins without one must override :meth:`accepted_config_keys`.
    """

    #: Optional plugin-local ``TypedDict`` declaring the
    #: ``raw_config`` schema; when set, the default
    #: :meth:`accepted_config_keys` derives its keys from it.
    RAW_CONFIG_TYPE: Optional[type] = None

    #: Whether ``edit`` may change this type's
    #: ``ResourceConfiguration``. Dormant: no current type stores an
    #: editable resource field, so this defaults False.
    supports_resource_config_edit: bool = False

    #: Whether this type takes customer-provided environment
    #: variables (``Value`` + ``Type``) on ``connect``/``edit``. Gates
    #: the ``--integ-env-var``/``--integ-secret-env-var``/
    #: ``--integ-secret-env-file``/``--integ-env-var-unset`` flags.
    #: First-party types compute their own env vars, so this defaults
    #: False and only ``--prefix`` (KeyOverride) applies to them.
    supports_customer_env_vars: bool = False

    #: Whether apps can only access this type's resource when the
    #: connected environment's role permissions mode is FULL (a
    #: session policy can't be synthesized for a SCOPED fragment of
    #: this type, so the app would get AccessDenied at runtime). The
    #: ``connect`` frame prints an advisory pointing at ``env edit
    #: --role-permissions-mode full`` when this is set.
    requires_full_permissions_mode: bool = False

    #: Help text for ``--id`` on ``connect <shorthand>``. ``None``
    #: means the plugin does not accept ``--id`` at all.
    id_flag_help: Optional[str] = None

    #: Help text for ``--arn`` on ``connect <shorthand>``. ``None``
    #: falls back to the generic wording.
    arn_flag_help: Optional[str] = None

    @property
    @abc.abstractmethod
    def type_id(self) -> str:
        """Full service catalog id, e.g. ``'aws:s3:bucket'``."""

    @property
    def shorthand(self) -> str:
        """Lowercase CLI token naming the ``connect <shorthand>``
        subcommand. Defaults to the middle segment of ``type_id``.
        Plugins whose ``type_id`` has no middle segment MUST override
        with a class attribute. Does not key the
        ``ResourceConfiguration`` union -- see :attr:`wire_member`.
        """
        return self.type_id.split(':')[1]

    @property
    def wire_member(self) -> str:
        """Member name this type takes in the wire
        ``ResourceConfiguration`` union.

        Separate from :attr:`shorthand`, which diverged from it when
        the union members were capitalised (``s3`` -> ``S3``). Each
        plugin declares this explicitly rather than deriving it from
        ``shorthand``, since a casing rule that works for today's
        types would silently produce a wrong member for one that
        doesn't fit it.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def build_resource_configuration_from_user_values(
        self,
        raw_config: Dict[str, Any],
        current_resource_configuration: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build a wire ``ResourceConfiguration`` from user-supplied
        identifiers.

        ``raw_config`` is the merged dict :func:`build_raw_config`
        produces from ``--id``/``--arn``, the plugin's own flags, and
        the frame-resolved ``region`` for plugins that accept one.
        Reserved keys (``id``, ``arn``, ``region``) and unknown keys
        are already handled before this is called.

        ``current_resource_configuration`` is the existing record when
        invoked from ``edit``, else ``None``. Plugins with multi-field
        config shapes use it to backfill omitted fields; plugins with
        a single reference field can ignore it.

        Returns ``{<wire_member>: {...}}``. Raises
        :class:`ValidationError` on user-input failure.
        """

    @abc.abstractmethod
    def render_resource_reference(
        self,
        service_response: Dict[str, Any],
        stream: TextIO,
    ) -> None:
        """Write the ``  Label:  value`` line(s), through
        :func:`detail_line`, echoing the resource this integration
        references. Called by ``connect``, ``edit``, and ``get``.
        """

    def connect_arg_table(self) -> 'OrderedDict[str, CustomArgument]':
        """Return this type's flags for ``connect <shorthand>``.
        Default: empty, for a type that takes no configuration beyond
        ``--id``/``--arn``.
        """
        return OrderedDict()

    def raw_config_from_args(self, parsed_args) -> Dict[str, Any]:
        """Collect this type's flag values into the ``raw_config``
        dict.

        Default: maps every :meth:`connect_arg_table` key to the
        same-named ``raw_config`` key, skipping ``None``/``False`` so
        an unsupplied flag stays absent. Plugins whose flags aren't
        1:1 with their ``raw_config`` keys override this.
        """
        raw: Dict[str, Any] = {}
        for flag_name in self.connect_arg_table():
            value = getattr(
                parsed_args,
                flag_name.replace('-', '_'),
                None,
            )
            if value is None or value is False:
                continue
            raw[flag_name] = value
        return raw

    def connect_description(self) -> str:
        """Return the ``connect <shorthand>`` DESCRIPTION text."""
        return (
            f'Register an existing {self.shorthand} resource as an '
            f'integration and connect it to an app environment.'
        )

    def connect_examples(self) -> Optional[str]:
        """Return the ``connect <shorthand>`` EXAMPLES text, or
        ``None`` when the type has none."""
        return None

    def accepted_config_keys(self) -> 'frozenset[str]':
        """Return the keys this plugin accepts in ``raw_config``.

        Must include ``'id'`` and ``'arn'`` even if the plugin
        rejects them downstream -- the top-level flags route through
        :func:`build_raw_config` to reach the plugin.

        Default: derives from :attr:`RAW_CONFIG_TYPE` when set.
        """
        if self.RAW_CONFIG_TYPE is None:
            raise NotImplementedError(
                f"Plugin {type(self).__name__} must either declare "
                f"RAW_CONFIG_TYPE (a TypedDict) or override "
                f"accepted_config_keys()."
            )
        return frozenset(self.RAW_CONFIG_TYPE.__annotations__.keys())


class IntegrationTypePluginRegistry:
    """Registry of :class:`IntegrationTypePlugin` instances, keyed by
    both ``type_id`` (service catalog lookups) and ``shorthand`` (the
    ``connect <shorthand>`` subcommand name).
    """

    def __init__(self) -> None:
        self._by_id: Dict[str, IntegrationTypePlugin] = {}
        self._by_shorthand: Dict[str, IntegrationTypePlugin] = {}

    def register(self, plugin: IntegrationTypePlugin) -> None:
        """Register ``plugin`` under both its id and shorthand.
        Raises :class:`AmplifyError` on a duplicate id, an invalid
        id pattern, or a duplicate shorthand.
        """
        if plugin.type_id in self._by_id:
            raise InternalCLIError(
                f"Duplicate integration type plugin registration: "
                f"'{plugin.type_id}'.",
            )
        if not _TYPE_ID_PATTERN.match(plugin.type_id):
            raise InternalCLIError(
                f"Plugin type_id '{plugin.type_id}' violates "
                f"pattern {_TYPE_ID_PATTERN.pattern}.",
            )
        if plugin.shorthand in self._by_shorthand:
            existing_type_id = self._by_shorthand[plugin.shorthand].type_id
            raise InternalCLIError(
                f"Duplicate shorthand '{plugin.shorthand}' — "
                f"already registered by '{existing_type_id}'.",
            )
        self._by_id[plugin.type_id] = plugin
        self._by_shorthand[plugin.shorthand] = plugin

    def unregister(self, plugin: IntegrationTypePlugin) -> None:
        """Remove ``plugin`` from both lookup tables. Idempotent;
        intended for test ``tearDown`` cleanup.
        """
        self._by_id.pop(plugin.type_id, None)
        self._by_shorthand.pop(plugin.shorthand, None)

    def get(self, type_id: str) -> IntegrationTypePlugin:
        """Return the plugin for ``type_id``, else raise
        :class:`AmplifyError`."""
        try:
            return self._by_id[type_id]
        except KeyError:
            available = ', '.join(sorted(self._by_id.keys())) or '(none)'
            # Reached when the service returns an integration of a type
            # this CLI version predates, so it stays a customer error
            # (the fix is upgrading the CLI) rather than an InternalCLIError.
            raise AmplifyError(
                f"Integration type '{type_id}' is not supported by "
                f"this CLI version. Available types: {available}."
            )

    def get_by_shorthand(
        self,
        shorthand: str,
    ) -> IntegrationTypePlugin:
        """Return the plugin for ``shorthand``, else raise
        :class:`AmplifyError`."""
        try:
            return self._by_shorthand[shorthand]
        except KeyError:
            available = (
                ', '.join(sorted(self._by_shorthand.keys())) or '(none)'
            )
            raise ValidationError(
                f"Unsupported integration type '{shorthand}'. "
                f"Available types: {available}."
            )

    def ids(self) -> List[str]:
        """Return registered ``type_id`` values, sorted."""
        return sorted(self._by_id.keys())

    def shorthands(self) -> List[str]:
        """Return registered shorthands, sorted."""
        return sorted(self._by_shorthand.keys())

    def __iter__(self):
        """Yield plugins in alphabetical ``type_id`` order."""
        for type_id in self.ids():
            yield self._by_id[type_id]


# Module-level singleton, populated via the late import at the bottom.
REGISTRY = IntegrationTypePluginRegistry()


# Shared command-side helpers. Plugin-registry-driven, not
# type-specific.


def _validate_config_keys(
    plugin: IntegrationTypePlugin,
    raw_config: Dict[str, Any],
) -> None:
    """Raise :class:`ValidationError` if ``raw_config`` contains a
    key the plugin does not accept. Single source of truth for
    unknown-key rejection.
    """
    accepted = plugin.accepted_config_keys()
    unknown = set(raw_config.keys()) - accepted
    if unknown:
        accepted_str = ', '.join(sorted(accepted))
        raise ValidationError(
            f"Unknown key '{sorted(unknown)[0]}' for integration "
            f"type '{plugin.type_id}'. "
            f"Accepted keys: {accepted_str}."
        )


#: ``raw_config`` keys the connect frame owns. A plugin's
#: :meth:`~IntegrationTypePlugin.raw_config_from_args` must not emit
#: them -- they carry the ``--id``/``--arn`` values and the resolved
#: resource region, so a plugin contribution would silently overwrite
#: what the frame resolved.
_FRAME_OWNED_RAW_CONFIG_KEYS = frozenset({'id', 'arn', 'region'})


def build_raw_config(
    parsed_args,
    plugin: IntegrationTypePlugin,
) -> Dict[str, Any]:
    """Merge ``--id``/``--arn`` and the plugin's own flags into the
    ``raw_config`` dict consumed by the plugin.

    Enforces ``--id``/``--arn`` mutual exclusion, the frame's
    ownership of the ``id``/``arn``/``region`` keys, and the plugin's
    accepted-key schema. Raises :class:`ValidationError` on any
    violation. The connect frame injects the resolved ``region`` key
    after this returns, so the frame-owned-key check here runs only
    on the plugin's own output.
    """
    id_value = getattr(parsed_args, 'id', None)
    arn_value = getattr(parsed_args, 'arn', None)
    if id_value and arn_value:
        raise ValidationError('--id and --arn are mutually exclusive.')
    raw: Dict[str, Any] = {}
    if arn_value:
        raw['arn'] = arn_value
    elif id_value:
        raw['id'] = id_value
    plugin_raw = plugin.raw_config_from_args(parsed_args)
    # Reject before merging: a plugin-emitted 'id'/'arn' would
    # replace the identifier the frame just resolved.
    reserved = _FRAME_OWNED_RAW_CONFIG_KEYS & set(plugin_raw)
    if reserved:
        raise ValidationError(
            f"Plugin '{plugin.type_id}' must not emit reserved "
            f"raw_config key '{sorted(reserved)[0]}'; --id / --arn "
            f"are owned by the connect frame."
        )
    raw.update(plugin_raw)
    _validate_config_keys(plugin, raw)
    return raw


# Late import — s3.py imports IntegrationTypePlugin from this module,
# so registration must happen after the class is defined.
from awscli.customizations.amplifygen3.integration.type_plugins.bedrock import (  # noqa: E402,E501
    BedrockIntegrationPlugin,
)
from awscli.customizations.amplifygen3.integration.type_plugins.custom import (  # noqa: E402,E501
    CustomIntegrationPlugin,
)
from awscli.customizations.amplifygen3.integration.type_plugins.dsql import (  # noqa: E402,E501
    DsqlIntegrationPlugin,
)
from awscli.customizations.amplifygen3.integration.type_plugins.s3 import (  # noqa: E402,E501
    S3IntegrationPlugin,
)

REGISTRY.register(BedrockIntegrationPlugin())
REGISTRY.register(CustomIntegrationPlugin())
REGISTRY.register(DsqlIntegrationPlugin())
REGISTRY.register(S3IntegrationPlugin())
