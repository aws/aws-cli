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
"""Shared helpers for the ``aws amplifygen3 integration`` subcommand
group.

Used by two or more of the per-command modules (list, get, delete,
connect, edit) so each stays focused on its own orchestration.

:class:`~awscli.customizations.amplifygen3.multi_env._ShortAliasArgument`
is re-exported here; it lives in ``multi_env`` alongside the repeatable
``--env`` builder that depends on it.
"""

import json
import os
import sys
import textwrap
from collections import OrderedDict

from botocore.exceptions import ClientError

from awscli.customizations.amplifygen3.api import configured_region
from awscli.customizations.amplifygen3.arn_utils import parse_environment_arn
from awscli.customizations.amplifygen3.config import AmplifyConfigWriter
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.type_plugins import (
    detail_line,
)
from awscli.customizations.amplifygen3.multi_env import _ShortAliasArgument
from awscli.customizations.amplifygen3.output import (
    NextStep,
    next_steps_text,
    time_rows,
)


def _build_name_arg_table(help_text):
    """Return an OrderedDict ARG_TABLE binding ``name`` / ``-n``, shared
    by ``IntegrationGetCommand`` and ``IntegrationDeleteCommand`` so the
    short-alias wiring stays in sync between them.
    """
    arg_table = OrderedDict()
    arg_table['name'] = _ShortAliasArgument(
        name='name',
        short_name='-n',
        help_text=help_text,
        required=True,
    )
    return arg_table


def _is_resource_conflict(service_error):
    """Return True when ``service_error`` wraps a service
    ``ResourceConflictException``, read from the cause chain (the API
    wrapper always raises ``AmplifyError(...) from e``) rather than a
    message substring, which the API layer rewrites.
    """
    cause = getattr(service_error, '__cause__', None)
    if not isinstance(cause, ClientError):
        return False
    return (
        cause.response.get('Error', {}).get('Code')
        == 'ResourceConflictException'
    )


def _resolve_local_app_name():
    """Return the local app name, or ``None`` if it can't be resolved.

    Resolution order (first non-empty wins): ``name`` in
    ``amplify.jsonc``, then ``name`` in ``package.json`` (``@scope/``
    prefix stripped). Used only for the ``(current)`` UX hint in the
    connections list, so it deliberately does NOT fall through to the
    cwd basename -- a spurious match there would produce a false
    "(current)" annotation. Any read/parse error yields ``None``.
    """
    try:
        data = AmplifyConfigWriter('amplify.jsonc').read()
    except AmplifyError:
        data = {}
    # Only a string can name the app; anything else is treated as unset
    # rather than raised, since this only labels the "(current)" row.
    name = data.get('name') if isinstance(data, dict) else None
    if name and isinstance(name, str):
        return name

    package_json = os.path.join(os.getcwd(), 'package.json')
    if os.path.exists(package_json):
        try:
            with open(package_json, encoding='utf-8') as f:
                pkg = json.load(f)
            pkg_name = pkg.get('name', '') if isinstance(pkg, dict) else ''
            if pkg_name and isinstance(pkg_name, str):
                if pkg_name.startswith('@') and '/' in pkg_name:
                    pkg_name = pkg_name.split('/', 1)[1]
                return pkg_name
        except (json.JSONDecodeError, OSError):
            pass

    return None


def _parse_arn_region_account(arn):
    """Return ``(region, account_id)`` from a standard
    ``arn:partition:service:region:account:resource`` ARN, or
    ``(None, None)`` if it has fewer than six segments.
    """
    parts = (arn or '').split(':')
    if len(parts) < 6:
        return (None, None)
    return (parts[3] or None, parts[4] or None)


# --- connect helpers ---
#
# Pure validators for ``aws amplifygen3 integration connect``.


class _UsageError(ValidationError):
    """Raised for usage errors; message goes verbatim to stderr.

    A :class:`ValidationError` subclass so it carries the client-side
    ``252`` exit code and renders through the shared error path like
    every other error. Kept as its own class because several commands'
    tests assert on this specific type.
    """


_CONNECT_NAME_MAX = 140


def _validate_connect_name(raw):
    """Strip ``raw``; reject empty, slash-bearing, or >140 chars.
    Returns the stripped value or raises :class:`_UsageError`.
    """
    value = (raw or '').strip()
    if not value:
        raise _UsageError('--name must be a non-empty string.')
    if '/' in value:
        raise _UsageError(f"--name must not contain '/' (got '{value}').")
    if len(value) > _CONNECT_NAME_MAX:
        raise _UsageError(
            f'--name exceeds the 140-character limit (got {len(value)} chars).'
        )
    return value


def _validate_connect_env(raw):
    """Strip ``raw``; reject empty or slash-bearing. No length cap --
    the service enforces the EnvironmentArn length constraint already.
    Returns the stripped value or raises :class:`_UsageError`.
    """
    value = (raw or '').strip()
    if not value:
        raise _UsageError('--env must be a non-empty string.')
    if '/' in value:
        raise _UsageError(f"--env must not contain '/' (got '{value}').")
    return value


def iter_env_segments(raw):
    """Yield the comma-split segments of a str or list-of-str ``--env``.

    Normalizes the spellings a repeatable ``-e``/``--env`` flag can
    produce (``None``, ``'a,b'``, ``['a', 'b']``, or a mix) into one
    flat stream of raw, un-stripped segments; the caller owns
    stripping and validation.
    """
    if raw is None:
        values = []
    elif isinstance(raw, (list, tuple)):
        values = raw
    else:
        values = [raw]
    for value in values:
        yield from str(value).split(',')


def _parse_connect_envs(raw):
    """Parse a repeated and/or comma-separated ``--env`` into a list.

    Both spellings -- and a mix of them -- normalize to the same
    ordered list via :func:`iter_env_segments`, validated per segment
    with :func:`_validate_connect_env`. Rejects empty segments (e.g. a
    trailing or double comma) and duplicate environments as usage
    errors rather than silently dropping them. Order of first
    appearance is preserved.

    Returns the list of environment names or raises
    :class:`_UsageError`.
    """
    envs = []
    seen = set()
    for segment in iter_env_segments(raw):
        env = _validate_connect_env(segment)
        if env in seen:
            raise _UsageError(f"--env contains duplicate environment '{env}'.")
        seen.add(env)
        envs.append(env)
    if not envs:
        # Defensive: callers gate on a falsy --env before calling, so
        # this just keeps "nothing supplied" a usage error rather than
        # a silent zero-environment run.
        raise _UsageError('--env must be a non-empty string.')
    return envs


# Environment targeted when ``--env`` is omitted on connect. Kept as a
# literal rather than importing ``env.utils.PREVIEW_ENV``, which would
# close an import cycle (``env.utils`` imports from this module).
DEFAULT_CONNECT_ENV = 'preview'


def parse_connect_envs_strict(raw):
    """Parse a repeatable-only ``--env`` into an ordered list.

    The strict counterpart of :func:`_parse_connect_envs` for
    ``integration connect``: each ``-e``/``--env`` occurrence carries
    exactly one environment, so a value containing ``,`` is a usage
    error rather than a list. Omitting ``--env`` yields
    ``[DEFAULT_CONNECT_ENV]`` -- the single defaulting site. Only an
    absent flag defaults; a supplied-but-empty value (including a bare
    ``''``) is a usage error.

    Returns the list of environment names or raises
    :class:`_UsageError`.
    """
    if raw is None or (isinstance(raw, (list, tuple)) and not raw):
        return [DEFAULT_CONNECT_ENV]
    values = raw if isinstance(raw, (list, tuple)) else [raw]
    envs = []
    seen = set()
    for value in values:
        text = str(value)
        if ',' in text:
            raise _UsageError(
                '--env takes one environment per flag; repeat '
                f"-e/--env to target several (got '{text}')."
            )
        env = _validate_connect_env(text)
        if env in seen:
            raise _UsageError(f"--env contains duplicate environment '{env}'.")
        seen.add(env)
        envs.append(env)
    return envs


# Display string for an env var whose value the service withholds because it
# is sensitive. Deliberately not ``var/masking.MASK_TOKEN`` ('******'):
# that token is the value-only mask for the `var` family, whereas
# env-var detail views need the "why" annotation as well.
SENSITIVE_VALUE_DISPLAY = '******** (SENSITIVE)'


def render_env_var_lines(entries, indent='  '):
    """Render wire env-var entries as aligned ``KEY = VALUE`` lines.

    Shared by ``integration get`` and ``deployment get`` so the two
    detail views mask and align identically.

    Each entry is a wire ``EnvironmentVariable``/``EnvVarOutput``:
    ``{Key, Value?, Type?, KeyOverride?}``. Keys are
    left-padded to the longest ``Key``.

      * ``Type == 'SENSITIVE'`` -- the value is omitted; render
        :data:`SENSITIVE_VALUE_DISPLAY`.
      * ``Value`` present -- render it verbatim.
      * neither -- render the bare key (1P descriptors carry no value;
        Amplify computes it at deploy time).

    A ``[→ <deployed>]`` suffix is appended only when the deployed name
    is present and differs from ``Key``.

    Returns a list of lines without trailing newlines.
    """
    entries = entries or []
    width = max((len(entry.get('Key', '')) for entry in entries), default=0)
    lines = []
    for entry in entries:
        key = entry.get('Key', '')
        if entry.get('Type') == 'SENSITIVE':
            tail = f'= {SENSITIVE_VALUE_DISPLAY}'
        elif entry.get('Value') is not None:
            tail = f"= {entry['Value']}"
        else:
            tail = ''
        deployed = entry.get('KeyOverride')
        if deployed and deployed != key:
            suffix = f'[\u2192 {deployed}]'
            tail = f'{tail} {suffix}' if tail else suffix
        if tail:
            lines.append(f'{indent}{key.ljust(width)} {tail}')
        else:
            lines.append(f'{indent}{key}')
    return lines


def render_env_var_summary(spec, stream):
    """Write the ``  Env vars:   A, B (secret)`` line, aligned with the
    resource line above it; a no-op for an empty spec. Secret keys carry
    a ``(secret)`` suffix; values are never rendered.
    """
    if spec is None or spec.is_empty():
        return
    secrets = set(spec.secret_keys())
    rendered = ', '.join(
        f'{key} (secret)' if key in secrets else key for key in spec.keys()
    )
    stream.write(detail_line('Env vars', rendered))


def render_full_mode_note(plugin, connect_envs, stream):
    """Write the FULL-permissions advisory for types that need it.

    Emitted after a successful ``connect`` when the plugin sets
    ``requires_full_permissions_mode``: apps can only access the
    resource from environments running with
    ``--role-permissions-mode full`` (a session policy can't be scoped
    down to an arbitrary resource). The ``env edit`` command that sets
    it is a next step (:func:`full_mode_steps`), written in the Next
    section after the redeploy note. Text mode only -- JSON output
    stays the service response.
    """
    if not getattr(plugin, 'requires_full_permissions_mode', False):
        return
    stream.write(
        f"\nNote: apps can access a {plugin.shorthand} integration's "
        'resource only from environments whose role permissions '
        'mode is FULL.\n'
    )


def full_mode_steps(plugin, connect_envs):
    """The next steps that set FULL mode, one per env (``<env>`` when not
    known), for a type that needs it; ``[]`` otherwise."""
    if not getattr(plugin, 'requires_full_permissions_mode', False):
        return []
    return [
        NextStep(
            f"Set {env}'s role permissions mode to FULL",
            f'aws amplifygen3 env edit --env {env} '
            f'--role-permissions-mode full',
        )
        for env in connect_envs or ['<env>']
    ]


#: Direction of a change, selecting the wording in :data:`_EFFECTS`.
#: After ``connect`` the variables are not there yet, while after
#: ``disconnect`` they are still there -- a single direction-neutral
#: sentence would be wrong for one of the two.
EFFECT_PENDING = 'pending'  # connect: not in the app yet
EFFECT_REMOVED = 'removed'  # disconnect: still in the app
EFFECT_UPDATED = 'updated'  # edit: app still has the old values

#: What a change does (or does not do) to a running app, per direction.
#: Named here rather than at the call sites so ``connect``/``edit``/
#: ``disconnect`` cannot drift apart on the explanation.
_EFFECTS = {
    EFFECT_PENDING: (
        "this integration's environment variables and session policy are "
        'not available to the app until the environment is deployed again'
    ),
    EFFECT_REMOVED: (
        "this integration's environment variables and session policy stay "
        'in place on the running app until the environment is deployed '
        'again'
    ),
    EFFECT_UPDATED: (
        'the app keeps the previous environment variables and session '
        'policy until the environment is deployed again'
    ),
}

#: Column budget for the wrapped advisory. 79 keeps a full line inside the
#: conventional terminal width.
_NOTE_WRAP_WIDTH = 79

# The environment ``deploy`` targets when ``--env`` is omitted.
_DEPLOY_DEFAULT_ENV = 'preview'


def _deploy_command(env):
    """The ``deploy`` command for ``env``: no ``--env`` for the default one,
    since a plain ``deploy`` already targets it and the flag would read as if
    the default were something else."""
    if env == _DEPLOY_DEFAULT_ENV:
        return 'aws amplifygen3 deploy'
    return f'aws amplifygen3 deploy --env {env}'


def render_redeploy_note(
    stream,
    envs=None,
    change_note=None,
    effect=EFFECT_PENDING,
    first_steps=(),
):
    """Write the "applies on the next deployment" advisory.

    An integration's env vars and session policy are resolved into an
    app only when the environment is deployed, so a connect/edit/
    disconnect has no effect on a running app until the next deploy.
    Shared by ``connect``, ``edit`` and ``disconnect`` so the three
    renderers can't drift apart. Named explicitly (not just "changes
    take effect") because the connection record itself is written and
    visible in the console immediately -- what actually waits for the
    deployment is the variables and the policy.

    ``effect`` selects the wording for the direction of change -- see
    :data:`EFFECT_PENDING`/:data:`EFFECT_REMOVED`/:data:`EFFECT_UPDATED`.
    ``change_note`` is an optional short phrase naming what changed.
    ``envs`` pre-fills one runnable ``deploy`` command per environment;
    omitted when the caller doesn't know which environments reference
    the integration. ``first_steps`` go before the deploys in the Next
    section (``connect``'s FULL-mode step). Text mode only.
    """
    lead = f'{change_note} \u2014 ' if change_note else ''
    body = f'Note: {lead}{_EFFECTS[effect]}.'
    if not envs:
        body += ' Redeploy the environments that reference this integration.'
    stream.write(
        '\n'
        + textwrap.fill(
            body,
            width=_NOTE_WRAP_WIDTH,
            # 'env-var' and similar must not be split across lines.
            break_on_hyphens=False,
        )
        + '\n'
    )
    # The deploy that applies it is the next step: a Next section, as
    # every command writes one.
    if envs:
        stream.write(
            '\n'
            + next_steps_text(
                [
                    *first_steps,
                    *(
                        NextStep(
                            f'Deploy {env} to apply it',
                            _deploy_command(env),
                        )
                        for env in envs
                    ),
                ]
            )
        )


def print_integration_detail(config, connections, local_app, plugin):
    """Emit the human-readable detail view for ``integration get``.

    Rendered format::

        Integration '<name>'
          Type:       <type>
          <plugin.render_resource_reference output>
          CreatedAt:  <time>
          UpdatedAt:  <time>                 # only when the service sends one

        Environment variables (resolved at deploy time):
          <one render_env_var_lines() line per EnvironmentVariables entry>

        Referenced by:
          <app> [(current)]
            <env>

    The resource-identifier line comes from
    ``plugin.render_resource_reference``. Connections are grouped by
    app (preserving first-appearance order); ``(current)`` marks
    the app matching ``local_app``. A connection whose
    ``EnvironmentArn`` fails to parse is grouped under
    ``(unknown app)`` so it stays visible.

    Each environment is listed by name alone -- the connection wire
    shape carries no per-environment status to render.
    """
    name = config.get('IntegrationName', '')
    itype = config.get('IntegrationTypeId', '')
    sys.stdout.write(f"Integration '{name}'\n")
    sys.stdout.write(detail_line('Type', itype))
    plugin.render_resource_reference(config, sys.stdout)
    # The creation time always has a line; the update time only when sent.
    for label, value in time_rows(
        config,
        ('CreatedAt', 'UpdatedAt'),
        always=('CreatedAt',),
    ):
        sys.stdout.write(detail_line(label, value))
    sys.stdout.write('\n')

    sys.stdout.write('Environment variables (resolved at deploy time):\n')
    for line in render_env_var_lines(config.get('EnvironmentVariables')):
        sys.stdout.write(f'{line}\n')
    sys.stdout.write('\n')

    sys.stdout.write('Referenced by:\n')
    grouped = {}
    order = []
    for conn in connections:
        app, env = parse_environment_arn(conn.get('EnvironmentArn'))
        app_key = app if app is not None else '(unknown app)'
        env_key = env if env is not None else conn.get('EnvironmentArn', '')
        if app_key not in grouped:
            grouped[app_key] = []
            order.append(app_key)
        grouped[app_key].append(env_key)

    for app_key in order:
        suffix = ' (current)' if app_key == local_app else ''
        sys.stdout.write(f'  {app_key}{suffix}\n')
        for env in grouped[app_key]:
            sys.stdout.write(f'    {env}\n')


def _descriptors_for_type(catalog, type_id):
    """Return the ``EnvironmentVariables`` list for ``type_id``, or
    ``[]`` for an unknown type or a catalog entry that declares none.
    """
    for entry in catalog:
        if entry.get('Id') == type_id:
            return entry.get('EnvironmentVariables', [])
    return []


# ---------------------------------------------------------------------
# Shared tag-parsing helper for `integration connect`
# ---------------------------------------------------------------------


def parse_tags_string(raw):
    """Parse a ``k=v,k=v`` string into ``dict[str, str]``, or ``{}``
    for ``None``/empty. Keys and values are stripped.

    Raises :class:`ValidationError` on a malformed pair (missing
    ``=``), an empty key, or a duplicate key.
    """
    tags = {}
    if not raw:
        return tags
    seen = set()
    for pair in raw.split(','):
        if '=' not in pair:
            raise ValidationError(
                f"Invalid tag '{pair}'. Expected format: key=value."
            )
        key, value = pair.split('=', 1)
        key = key.strip()
        if not key:
            raise ValidationError('Tag key cannot be empty.')
        if key in seen:
            raise ValidationError(f"Duplicate tag key: '{key}'.")
        seen.add(key)
        tags[key] = value.strip()
    return tags


def resolve_resource_region(parsed_globals, session=None):
    """Resolve the AWS region for integration resources, ARNs, and
    connections -- the single source of truth used across every
    integration command and type plugin.

    Resolution order: the explicit ``--region`` flag, else the region the
    caller configured (``AWS_REGION`` / ``AWS_DEFAULT_REGION``, then the
    profile), as for any AWS CLI service. The service is regional, so
    the region the commands call is the one every generated ARN and
    connection belongs to.

    Raises ``ValidationError`` when no region is configured at all.
    """
    return configured_region(session, parsed_globals)
