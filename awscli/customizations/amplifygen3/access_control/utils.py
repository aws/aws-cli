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
"""Helpers for the ``aws amplifygen3 access-control`` command group."""

import json
import sys
import textwrap

from botocore.exceptions import ClientError

from awscli.customizations.amplifygen3.api import (
    IDP_WIRE_MEMBER_TO_TYPE,
    split_access_control_rule,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.output import (
    time_rows,
    write_detail,
    write_table,
)
from awscli.customizations.amplifygen3.multi_env import (
    build_repeatable_env_argument,
    render_multi_env_results,
    run_multi_env,
)
from awscli.customizations.amplifygen3.app.utils import resolve_app_name
from awscli.customizations.amplifygen3.waiter import (
    WaitTimeout,
    wait_for_access_control,
)
from awscli.customizations.amplifygen3.clients import create_aux_client

# ``build_env_argument`` / ``run_multi_env`` / ``render_multi_env_results``
# live in the shared ``multi_env`` module so command groups other than
# access-control (``var set``, the integration wiring commands) can adopt
# the same repeatable --env convention. The builder is re-exported here
# under the name the access-control call sites use.
build_env_argument = build_repeatable_env_argument

#: The environment ``enable``, ``edit`` and ``get`` act on when -e is
#: omitted, as ``var``, ``env edit`` and ``logs-config`` do. ``disable``
#: has no default: it makes deployments public without a prompt, so it
#: needs the environment named.
PREVIEW_ENV = 'preview'


def target_envs(parsed_args):
    """The environments a repeatable ``-e`` names, or ``[PREVIEW_ENV]``
    when it was omitted."""
    return list(parsed_args.env) if parsed_args.env else [PREVIEW_ENV]


RULE_ANY_AUTHENTICATED_USER = 'ANY_AUTHENTICATED_USER'
RULE_USER_CLAIMS = 'USER_CLAIMS'

# Bounds for the default-path confirm (see confirm_access_control). A deadline
# rather than a delay: the confirm returns as soon as the status settles.
#
# Measured against a live environment: a scope change is synchronous and is
# already on the record when the accept returns (settled at 0.24s), while a
# rule change runs through the async worker and reached ENABLED at 1.43s /
# 2.18s / 2.98s / 3.41s / 3.57s across five runs. So the deadline does expire
# on some successful rule edits, which is a reported state and not a failure:
# the env renders as still-provisioning, naming `access-control get`, and the
# call exits IN_PROGRESS_RC (10) -- defined as "nothing is wrong, wait or pass
# --watch" and kept well clear of the error range for exactly this case.
# --watch is the way to insist on a terminal verdict.
#
# A rollout that actually fails costs none of this budget: a terminal *_FAILED
# is reported on sight.
CONFIRM_TIMEOUT_SECONDS = 3
CONFIRM_POLL_INTERVAL_SECONDS = 0.5

# CLI value spellings -> service wire enums. These tables are
# the single source of truth for the scope/rule/operator vocabulary; the
# CLI surfaces the human-friendly spelling and translates on the way to
# the wire, reversing it when rendering ``get`` / ``list`` output.
SCOPE_CLI_TO_WIRE = {
    'all': 'ALL_DEPLOYMENTS',
    'non-active': 'NON_ACTIVE_DEPLOYMENTS',
}
RULE_CLI_TO_WIRE = {
    'any-authenticated-user': 'ANY_AUTHENTICATED_USER',
    'user-claims': 'USER_CLAIMS',
}
OPERATOR_CLI_TO_WIRE = {
    'equals': 'EQUALS',
    'contains': 'CONTAINS',
    'begins-with': 'BEGINS_WITH',
    'ends-with': 'ENDS_WITH',
}

# Reverse maps (wire enum -> CLI spelling) for rendering.
SCOPE_WIRE_TO_CLI = {wire: cli for cli, wire in SCOPE_CLI_TO_WIRE.items()}
RULE_WIRE_TO_CLI = {wire: cli for cli, wire in RULE_CLI_TO_WIRE.items()}
OPERATOR_WIRE_TO_CLI = {
    wire: cli for cli, wire in OPERATOR_CLI_TO_WIRE.items()
}

# Plain-English effect of each --scope / --rule value, so an edit says
# what it actually changes rather than echoing an enum back. Sourced from
# the service model's own AccessControlScope documentation: ALL_DEPLOYMENTS
# "gates every deployment", NON_ACTIVE_DEPLOYMENTS "gates all deployments
# except the one serving the environment URL".
SCOPE_EFFECTS = {
    'all': (
        'every deployment requires sign-in, including the active deployment'
    ),
    'non-active': (
        'every deployment requires sign-in except the active '
        'deployment, which stays public'
    ),
}
RULE_EFFECTS = {
    'any-authenticated-user': (
        'any user who signs in through the app identity provider is allowed'
    ),
    'user-claims': (
        'only users whose token claims match any one of the conditions are allowed'
    ),
}

# Trailing paragraphs each command appends to its change summary (the
# ``notes`` argument of render_access_control_change). Kept here rather
# than at the three call sites so what a check mark means is stated in
# consistent terms -- and so the difference between the commands is
# visible side by side: edit and enable read the record back, disable
# does not.
EDIT_ASYNC_NOTE = (
    'The update is asynchronous; each environment below is confirmed once '
    'the record carries the new values.'
)
ENABLE_ASYNC_NOTE = (
    'Provisioning is asynchronous; each environment below is confirmed '
    'once it reaches a terminal state.'
)
DISABLE_NOTES = (
    'Every deployment becomes publicly reachable again; no sign-in will be '
    'required. The app identity provider is left configured, so access '
    'control can be re-enabled later with '
    "'aws amplifygen3 access-control enable'.",
    'An environment that does not have access control enabled succeeds '
    'silently. Removal is asynchronous and is not confirmed by this '
    "command; check the result with 'aws amplifygen3 access-control list'.",
)

_CONDITION_FIELDS = ('key', 'operator', 'value')
_MAX_CONDITIONS = 25  # AccessRuleConditionList @length(max: 25)

#: Column budget for the wrapped effect text in
#: :func:`render_access_control_change`. 79 keeps a full line inside the
#: conventional terminal width once the label/value prefix is counted.
_EFFECT_WRAP_WIDTH = 79

# Identity-provider config fields that must never be echoed in any output
# path. The service omits the secret on the wire, but the renderer
# and the ``--output json`` scrubber defend against ever printing it.
_SECRET_FIELDS = frozenset({'ClientSecret'})

# Order in which IdP config fields are rendered when present. Fields not
# listed here are appended afterwards (sorted) so a service-side addition is
# still surfaced rather than silently dropped.
_OIDC_FIELD_ORDER = (
    'IssuerUrl',
    'ClientId',
    'ClientSecretArn',
    'TokenType',
    'AuthorizationEndpoint',
    'TokenEndpoint',
    'GrantType',
    'RefreshTokenStrategy',
)
_IDC_FIELD_ORDER = ('InstanceArn', 'GroupId')


def _map_value(cli, mapping, label):
    """Translate a CLI value via ``mapping`` or raise ``ValidationError``.

    The error names the offending value and lists the valid CLI spellings
    so the failure is attributable to a specific flag.
    """
    try:
        return mapping[cli]
    except KeyError:
        valid = ', '.join(sorted(mapping))
        raise ValidationError(
            f"Invalid {label} '{cli}'. Valid values: {valid}."
        ) from None


def map_scope(cli):
    """Translate a CLI ``--scope`` spelling to its wire enum."""
    return _map_value(cli, SCOPE_CLI_TO_WIRE, 'scope')


def map_rule(cli):
    """Translate a CLI ``--rule`` spelling to its wire enum."""
    return _map_value(cli, RULE_CLI_TO_WIRE, 'rule')


def _user_claims_key(conditions):
    """Order-insensitive comparison key for a ``UserClaims`` condition list.

    Keyed on the ``Key``/``Operator``/``Value`` triple so a reordered echo of
    a multi-condition rule still matches what was submitted.
    """
    if not isinstance(conditions, list):
        return conditions
    return sorted(
        (c.get('Key'), c.get('Operator'), c.get('Value'))
        if isinstance(c, dict)
        else (c,)
        for c in conditions
    )


def access_control_converged(response, expected):
    """True when ``response`` carries every field in ``expected``.

    ``expected`` holds only the wire fields the user submitted (``Scope`` and
    the ``Rule`` union), so untouched fields are never compared. The record
    read back before an update still carries the old values and so fails this
    check, which is what keeps a pre-update read from passing as the update's
    own terminal state.
    """
    for field, value in expected.items():
        got = response.get(field)
        if field == 'Rule':
            # Compare the union member and its body; a UserClaims list is
            # compared without regard to order.
            if not isinstance(got, dict) or got.keys() != value.keys():
                return False
            for member, body in value.items():
                if _user_claims_key(got[member]) != _user_claims_key(body):
                    return False
        elif got != value:
            return False
    return True


def read_access_control_or_none(api, app_name, env):
    """Best-effort pre-flight read of an environment's access control.

    Returns the ``GetAccessControl`` response, or ``None`` if the read failed.
    The read exists only so ``wait_for_status`` can tell a failure verdict this
    update caused from one the record already carried (its ``prior``), so it
    must never turn an otherwise fine edit into a failed command -- a throttle
    or an eventual-consistency miss just costs the attribution, not the update.
    """
    try:
        return api.get_access_control(app_name, env)
    except AmplifyError:
        return None


def confirm_access_control(
    api, app_name, env, *, expected=None, **waiter_overrides
):
    """Bounded confirm of an async access-control change for one env.

    Shared by the default (no ``--watch``) path of ``edit`` and ``enable``.
    ``UpdateAccessControl`` / ``EnableAccessControl`` are always asynchronous,
    so a 2xx accept does not mean the change took effect. Poll the terminal
    state briefly (settle is typically sub-second). ``*_FAILED`` makes the
    waiter raise, so the env is a failure. On a timeout, re-raise
    :class:`WaitTimeout` with an actionable message so :func:`run_multi_env`
    reports the env as in-progress -- never a false success -- and points the
    user at the read-only get.

    ``expected`` is the ``edit`` gate: the environment is already ``ENABLED``
    before an update, so a terminal status alone does not distinguish this
    update's outcome from the record as it stood beforehand. It is turned into
    the ``success_predicate`` ``wait_for_status`` expects (see
    :func:`access_control_converged`). ``enable`` omits it -- it seeds a row
    before returning, so its own status is the first thing a poll can see.

    Accepts the same keyword overrides as ``wait_for_status`` (``prior``,
    ``interval``, ``timeout``, ``_sleep``, ``_now``, ...). ``edit`` passes
    ``prior`` so a failure the record already carried is not attributed to this
    update; a test passes ``_sleep`` because ``wait_for_status`` captures
    ``_sleep=time.sleep`` as a default at definition time, so patching
    ``time.sleep`` cannot reach it.
    """
    waiter_overrides.setdefault('timeout', CONFIRM_TIMEOUT_SECONDS)
    waiter_overrides.setdefault('interval', CONFIRM_POLL_INTERVAL_SECONDS)
    predicate = None
    if expected:

        def predicate(response):
            return access_control_converged(response, expected)

    try:
        wait_for_access_control(
            api,
            app_name,
            env,
            success_predicate=predicate,
            **waiter_overrides,
        )
    except WaitTimeout as e:
        raise WaitTimeout(
            f"'{env}' is still provisioning after {CONFIRM_TIMEOUT_SECONDS}s "
            f"(last status: {e.last_status or 'unknown'}). Check with "
            f"'aws amplifygen3 access-control get --env {env}'.",
            last_status=e.last_status,
        ) from e


def reverse_scope(wire):
    """Translate a wire ``Scope`` enum back to its CLI spelling."""
    return _map_value(wire, SCOPE_WIRE_TO_CLI, 'scope')


def reverse_rule(wire):
    """Translate a wire ``Rule`` enum back to its CLI spelling."""
    return _map_value(wire, RULE_WIRE_TO_CLI, 'rule')


def _safe_reverse(wire, mapping):
    """Reverse-map a wire enum to its CLI spelling for rendering.

    Unlike :func:`reverse_scope` / :func:`reverse_rule`, this never raises:
    an unrecognized (e.g. newly added service) enum is rendered verbatim so
    ``get`` output degrades gracefully rather than crashing.
    """
    if wire in (None, ''):
        return ''
    return mapping.get(wire, wire)


def _rule_for_display(item):
    """Decode ``item['Rule']`` (the wire union) for rendering.

    Returns ``(rule_spelling, conditions)``: the CLI spelling of the rule
    kind (``''`` when absent, the raw member name when unrecognized) and
    the ``UserClaims`` condition list (``None`` otherwise).
    """
    rule, conditions = split_access_control_rule(item.get('Rule'))
    return _safe_reverse(rule, RULE_WIRE_TO_CLI), conditions


def _conditions_for_display(conditions):
    """Reverse-map wire conditions to the CLI shape ``--rule-conditions`` takes.

    Each wire condition (``Key`` / ``Operator`` / ``Value`` with a wire
    operator enum) becomes the lowercase ``key`` / ``operator`` / ``value``
    form with the operator in CLI spelling, so ``get`` output parses back
    into ``edit`` / ``enable``. An unrecognized operator renders verbatim
    via :func:`_safe_reverse` rather than crashing.
    """
    return [
        {
            'key': c.get('Key', ''),
            'operator': _safe_reverse(
                c.get('Operator', ''), OPERATOR_WIRE_TO_CLI
            ),
            'value': c.get('Value', ''),
        }
        for c in conditions
    ]


def parse_rule_conditions(raw):
    """Parse ``--rule-conditions`` JSON into a wire ``AccessRuleConditionList``.

    The CLI surface accepts a JSON list of objects with lowercase
    ``key``, ``operator``, and ``value`` keys. Operators are
    restricted to ``equals`` / ``contains`` / ``begins-with`` /
    ``ends-with`` and translated to their wire enums; each element is
    emitted in the wire shape (``Key`` /
    ``Operator`` / ``Value``). Returns the list to pass as
    ``rule_conditions`` to the API client. This only validates element
    shape; call ``validate_rule_and_conditions`` afterward to enforce the
    rule/conditions cross-field contract.
    """
    try:
        conditions = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as e:
        raise ValidationError(
            f'--rule-conditions is not valid JSON: {e}'
        ) from e
    if not isinstance(conditions, list):
        raise ValidationError('--rule-conditions must be a JSON array.')
    if len(conditions) > _MAX_CONDITIONS:
        raise ValidationError(
            f'--rule-conditions accepts at most {_MAX_CONDITIONS} '
            f'conditions (got {len(conditions)}).'
        )
    wire_conditions = []
    for i, condition in enumerate(conditions):
        if not isinstance(condition, dict):
            raise ValidationError(
                f'--rule-conditions[{i}] must be an object with '
                f'key, operator, and value.'
            )
        missing = [f for f in _CONDITION_FIELDS if not condition.get(f)]
        if missing:
            raise ValidationError(
                f'--rule-conditions[{i}] is missing or empty required '
                f'field(s): ' + ', '.join(missing) + '.'
            )
        # Forwarded to the service as they are, so a number or an array
        # here would surface as a botocore type error, which reads as a CLI
        # defect, instead of this customer error.
        not_strings = [
            f for f in _CONDITION_FIELDS if not isinstance(condition[f], str)
        ]
        if not_strings:
            raise ValidationError(
                f'--rule-conditions[{i}] field(s) must be strings: '
                + ', '.join(not_strings)
                + '.',
                hint='Quote the value, for example "value": "123".',
            )
        operator = condition['operator']
        if operator not in OPERATOR_CLI_TO_WIRE:
            valid = ', '.join(sorted(OPERATOR_CLI_TO_WIRE))
            raise ValidationError(
                f"--rule-conditions[{i}] has invalid operator "
                f"'{operator}'. Valid operators: {valid}."
            )
        wire_conditions.append(
            {
                'Key': condition['key'],
                'Operator': OPERATOR_CLI_TO_WIRE[operator],
                'Value': condition['value'],
            }
        )
    return wire_conditions


def validate_rule_and_conditions(rule, conditions):
    """Enforce the rule/conditions cross-field contract.

    ``USER_CLAIMS`` requires a non-empty conditions list;
    ``ANY_AUTHENTICATED_USER`` (and the unset default) forbid conditions.
    Raises ``ValidationError`` on a mismatch.
    """
    if rule == RULE_USER_CLAIMS:
        if not conditions:
            raise ValidationError(
                '--rule USER_CLAIMS requires --rule-conditions.'
            )
    elif conditions:
        raise ValidationError(
            '--rule-conditions is only valid with --rule USER_CLAIMS.'
        )


def _region_from_arn(arn):
    """Return the region segment of an ARN, or ``None`` when unparseable.

    A Secrets Manager ARN is
    ``arn:aws:secretsmanager:<region>:<account>:secret:<name>``; the
    region is the 4th colon-delimited field.
    """
    parts = (arn or '').split(':')
    if len(parts) >= 4 and parts[0] == 'arn':
        return parts[3] or None
    return None


def resolve_client_secret(
    session, secret_arn, region_name=None, parsed_globals=None
):
    """Resolve a Secrets Manager ARN to its raw ``SecretString`` value.

    The wire's ``OidcConfig.ClientSecret`` is a ``@required`` raw secret
    string with no ARN field, so ``access-control edit --type oidc``
    resolves ``--client-secret-arn`` to the underlying value here before
    assembling the OIDC config. The resolved value is transmitted only in
    the ``Put`` request body over TLS; it is never logged or echoed.

    A missing or access-denied secret is surfaced as an attributable
    :class:`AmplifyError` raised *before* any ``Put`` call, so an
    unreachable secret never leaves the identity provider partially
    written. The region is taken from ``region_name`` when supplied, else
    parsed from the ARN, else the configured region.
    """
    region = region_name or _region_from_arn(secret_arn)
    client = create_aux_client(
        session, 'secretsmanager', parsed_globals, region_name=region
    )
    try:
        response = client.get_secret_value(SecretId=secret_arn)
    except ClientError as e:
        code = e.response.get('Error', {}).get('Code', '')
        if code == 'ResourceNotFoundException':
            raise AmplifyError(
                f"Could not resolve --client-secret-arn '{secret_arn}': "
                f"the secret does not exist. Verify the ARN."
            ) from e
        if code == 'AccessDeniedException':
            raise AmplifyError(
                f"Access denied resolving --client-secret-arn "
                f"'{secret_arn}'. The caller needs "
                f"secretsmanager:GetSecretValue on this secret."
            ) from e
        raise AmplifyError(
            f"Failed to resolve --client-secret-arn '{secret_arn}'"
            + (f": {code}." if code else '.')
        ) from e
    secret = response.get('SecretString')
    if not secret:
        raise AmplifyError(
            f"--client-secret-arn '{secret_arn}' has no SecretString "
            f"value; a binary secret cannot be used as the OIDC client "
            f"secret."
        )
    return secret


def resolve_app_or_raise(app_arg):
    """Resolve the app name from ``--app`` or local ``amplify.jsonc``.

    Mirrors the rest of the amplifygen3 family: ``--app`` wins, else the
    ``name`` from ``amplify.jsonc`` / ``package.json`` / cwd basename.
    Raises ``ValidationError`` when no name can be resolved, matching
    ``app delete`` on the identical message and condition, so the
    six access-control leaves that share this helper report the same
    code as the rest of the app family.
    """
    app_name = resolve_app_name(app_arg, 'amplify.jsonc')
    if not app_name:
        raise ValidationError(
            'Could not resolve an app name. Pass --app or run '
            'from a directory with an amplify.jsonc / package.json.'
        )
    return app_name


def render_access_control_detail(response, stream=None):
    """Render a single access-control config as aligned key/value text.

    Used by ``enable``, ``get``, and ``update`` for the default
    (non-JSON) output. ``RuleConditions`` is rendered compactly as JSON
    when present (it is omitted from list summaries — see ``get`` for the
    full rule). ``Scope`` and ``Rule`` are reverse-mapped from the wire
    enum to their CLI spelling via :func:`_safe_reverse` so ``get --env``
    speaks the same vocabulary as ``list`` / ``edit``; unknown service
    enums render verbatim rather than crashing.
    """
    out = stream or sys.stdout
    rule, conditions = _rule_for_display(response)
    scope = response.get('Scope', '')
    rows = [
        ('Environment', response.get('EnvironmentName', '')),
        ('Provider', response.get('ProviderType', '')),
        ('Rule', rule or ''),
        ('Scope', _safe_reverse(scope, SCOPE_WIRE_TO_CLI) if scope else scope),
        ('Status', response.get('Status', '')),
    ]
    reason = response.get('StatusReason')
    if reason:
        rows.append(('Status reason', reason))

    if conditions:
        rows.append(
            (
                'Rule conditions',
                json.dumps(_conditions_for_display(conditions), default=str),
            )
        )

    # EnabledAt is when access control was enabled. Both times are
    # optional, so a missing one gets no row.
    rows += time_rows(response, ('EnabledAt', 'UpdatedAt'))

    write_detail(out, rows)


def reverse_spellings(item):
    """Return a copy of ``item`` with ``Scope``/``Rule`` in CLI spellings.

    Reverse-maps only the ``Scope`` and ``Rule`` fields (wire enum -> CLI
    spelling) via :func:`_safe_reverse`, so every rendering speaks the
    vocabulary the user typed. Unknown/new service enums render verbatim
    rather than crashing. Every other field, and the dict key order, is
    preserved; fields that are absent are left absent.

    Applies to a single ``ListAccessControls`` summary or a whole
    ``GetAccessControl`` detail response -- both carry the same two
    fields. The human renderers reverse these fields inline, so the
    structured paths have to call this to agree with them.
    """
    copy = dict(item)
    if 'Scope' in copy:
        copy['Scope'] = _safe_reverse(copy['Scope'], SCOPE_WIRE_TO_CLI)
    if 'Rule' in copy:
        # The wire carries a union; the structured output keeps the flat
        # form scripts already consume: Rule spelling + RuleConditions.
        rule, conditions = _rule_for_display(copy)
        copy['Rule'] = rule
        if conditions is not None:
            copy['RuleConditions'] = _conditions_for_display(conditions)
    return copy


def reverse_summary_spellings(summaries):
    """Return copies of ``summaries`` with ``Scope``/``Rule`` in CLI spellings.

    List form of :func:`reverse_spellings`; see it for the mapping rules.
    """
    return [reverse_spellings(summary) for summary in summaries]


def render_access_control_table(summaries, stream=None):
    """Render ``ListAccessControls`` summaries as an aligned table.

    Columns: ENVIRONMENT / PROVIDER / RULE / SCOPE / STATUS.
    ``Scope`` and ``Rule`` are rendered in CLI spellings (reverse-mapped
    from the wire enum) so ``list`` matches ``edit`` / ``get``.
    List summaries do not carry ``RuleConditions`` — use ``get`` for the
    full rule. Prints a short notice when there are no enabled
    environments.

    ``EnabledAt`` is deliberately not a column: an ENABLED heading over
    timestamps sat next to a STATUS column whose values include
    ``ENABLED``, so the two read as the same thing. The timestamp is
    still available from ``get`` and from ``--output json``.
    """
    out = stream or sys.stdout
    if not summaries:
        out.write('No environments have access control enabled.\n')
        return

    headers = ('ENVIRONMENT', 'PROVIDER', 'RULE', 'SCOPE', 'STATUS')
    rows = []
    for s in summaries:
        rows.append(
            (
                s.get('EnvironmentName', '-'),
                s.get('ProviderType', '-'),
                _rule_for_display(s)[0] or '-',
                _safe_reverse(s.get('Scope'), SCOPE_WIRE_TO_CLI) or '-',
                s.get('Status', '-'),
            )
        )

    write_table(out, headers, rows)


def scrub_secrets(value):
    """Return a deep copy of ``value`` with every secret field removed.

    Recursively strips keys in ``_SECRET_FIELDS`` (e.g. ``ClientSecret``)
    from any nested dict, including the ``IdentityProviderConfig.{oidc|
    idc}`` body. Used to defend the ``--output json`` path so a secret is
    never echoed even if a (request-shaped) response carries one — the
    same distrust the text renderer applies via :func:`_config_rows`.
    """
    if isinstance(value, dict):
        return {
            k: scrub_secrets(v)
            for k, v in value.items()
            if k not in _SECRET_FIELDS
        }
    if isinstance(value, list):
        return [scrub_secrets(item) for item in value]
    return value


def _config_rows(idp_type, config):
    """Return ordered (label, value) rows for an IdP config block.

    ``ClientSecret`` (and any other secret field) is never included. Each
    row is labelled with the service's field name (``IssuerUrl``), the key
    ``--output json`` shows, so a field the service adds later reads like
    the others.
    """
    if not isinstance(config, dict):
        return []
    order = _IDC_FIELD_ORDER if idp_type == 'idc' else _OIDC_FIELD_ORDER
    seen = set()
    rows = []
    for key in order:
        if key in _SECRET_FIELDS:
            continue
        if config.get(key) not in (None, ''):
            rows.append((key, config[key]))
            seen.add(key)
    for key in sorted(config):
        if key in _SECRET_FIELDS or key in seen:
            continue
        value = config[key]
        if value in (None, ''):
            continue
        # Dict/list sub-fields (e.g. AuthorizeRequestParams) are rendered
        # compactly so the secret-omitting guarantee still holds and the
        # line stays single-row.
        if isinstance(value, (dict, list)):
            value = json.dumps(value, default=str)
        rows.append((key, value))
    return rows


def _idp_variant(response):
    """Return ``(idp_type, variant_body)`` from an IdP config response.

    ``IdentityProviderConfig`` is a tagged union
    (``{'Oidc': {...}}`` or ``{'IamIdentityCenter': {...}}``).

    The member present IS the discriminator: the response carries no
    ``Type`` field. The returned ``idp_type`` is mapped to the CLI's
    internal token (``oidc`` / ``idc``), the one callers and the
    field-order tables below use.
    """
    config = response.get('IdentityProviderConfig', {}) or {}
    if isinstance(config, dict):
        for member, token in IDP_WIRE_MEMBER_TO_TYPE.items():
            variant = config.get(member)
            if isinstance(variant, dict):
                return token, variant
    return '', {}


#: What the app and environment views say when the app has no identity provider.
NO_IDENTITY_PROVIDER_TEXT = (
    'No identity provider is configured for this app.\n'
    "Run 'aws amplifygen3 access-control edit --type <oidc|team> ...' "
    'to configure one.\n'
)


def identity_provider_type(response):
    """Return the configured IdP type token, or ``''`` when unset.

    Replaces reads of the removed ``Type`` response field.
    """
    return _idp_variant(response or {})[0]


#: Display label for each internal IdP token. The response carries no
#: display string, so the CLI supplies one. These match the
#: ``ProviderType`` values (``IAM_IDENTITY_CENTER`` for ``idc``) so the
#: IdP detail view and the access-control
#: views name the same provider the same way.
_IDP_TYPE_DISPLAY = {
    'oidc': 'OIDC',
    'idc': 'IAM_IDENTITY_CENTER',
}


def _idp_type_display(idp_type):
    """Return the user-facing label for an internal IdP token."""
    return _IDP_TYPE_DISPLAY.get(idp_type, idp_type or '')


def render_identity_provider_detail(response, stream=None):
    """Render an IdP config response as aligned key/value text.

    Used by the app-scope ``get`` / ``edit`` views for the default
    (non-JSON) output. ``ClientSecret`` is never printed — the config
    block is rendered through :func:`_config_rows`, which drops every
    field in ``_SECRET_FIELDS``.
    """
    out = stream or sys.stdout
    idp_type, variant = _idp_variant(response)

    # Two groups, rendered separately: the record's own identity and
    # timestamps, then the provider's configuration fields indented under
    # a header. Rendered as one flat block they were indistinguishable --
    # 'Issuer' sat flush against 'provider name' with nothing to say the
    # former describes the provider and the latter the record. The header
    # + indent pairing matches the 'Access control enabled on:' list in
    # render_app_access_control_view.
    rows = [
        ('App name', response.get('AppName', '')),
        ('Provider name', response.get('IdentityProviderName', '')),
        # Derived from the union member: the response has no Type field.
        ('Type', _idp_type_display(idp_type)),
        ('Status', response.get('Status', '')),
    ]
    reason = response.get('StatusReason')
    if reason:
        rows.append(('Status reason', reason))
    rows += time_rows(response, ('CreatedAt', 'UpdatedAt'))

    # Each group aligns within itself, so the indented block's own
    # columns line up without being padded to the widest record label.
    write_detail(out, rows)

    config = _config_rows(idp_type, variant)
    if config:
        out.write('\nProvider config:\n')
        write_detail(out, config, indent='  ')


def describe_identity_provider(idp_response):
    """Return one line naming how users will sign in, or ``None``.

    Used by ``enable`` to say *who* the gate admits, from the identity
    provider record its pre-flight already fetched -- so the line costs no
    extra call. ``None`` when no provider is configured, which is a
    separate error the caller raises rather than something to narrate.
    """
    idp_type, variant = _idp_variant(idp_response or {})
    if not idp_type:
        return None
    label = _idp_type_display(idp_type)
    if idp_type == 'oidc':
        issuer = variant.get('IssuerUrl')
        if issuer:
            return f'Users sign in through {label} at {issuer}.'
    return f'Users sign in through {label}.'


def render_access_control_change(
    app_name,
    envs,
    *,
    action='Updating',
    scope=None,
    rule=None,
    conditions=None,
    notes=(),
    stream=None,
):
    """Explain an access-control change before it is applied.

    ``run_multi_env`` reports only ``\u2713 <env>`` per environment, which
    confirms *that* something happened but not what. This states the app
    and environments being changed, each field's new value with its
    plain-English effect, and whatever ``notes`` the caller needs after
    that -- so the check marks below read as something specific.

    ``action`` is the present participle heading the summary (``Updating``
    / ``Enabling`` / ``Disabling``). ``scope`` and ``rule`` are CLI
    spellings, not wire enums; a field the caller did not pass is omitted,
    since a command only writes what it was given and listing untouched
    fields would misreport the result. ``notes`` are paragraphs written
    after the rows, each wrapped to the same width as the effect text.

    What a check mark means differs per command -- ``enable`` and ``edit``
    read the record back, ``disable`` does not -- so that claim belongs in
    ``notes`` rather than being asserted here for every caller.
    """
    out = stream or sys.stdout
    env_list = list(envs or [])

    rows = []
    if scope is not None:
        rows.append(('Scope', scope, SCOPE_EFFECTS.get(scope)))
    if rule is not None:
        rows.append(('Rule', rule, RULE_EFFECTS.get(rule)))
    if conditions is not None:
        count = len(conditions)
        rows.append(
            (
                'Conditions',
                f'{count} condition{"" if count == 1 else "s"}',
                'replaces the existing condition list on each environment',
            )
        )

    # The colon introduces the field rows; ``disable`` has none (it takes
    # no scope/rule flags, it removes the whole config), so the heading
    # ends as a sentence rather than dangling into nothing.
    target = 'environment' if len(env_list) == 1 else 'environments'
    out.write(
        f"{action} access control on {target} "
        f"{', '.join(env_list)} of app '{app_name}'"
        f"{':' if rows else '.'}\n"
    )

    # Three columns: the label, as the detail views write it (``Scope:``),
    # the value, and its effect wrapped in a column of its own, so this
    # keeps its own layout rather than the two-column detail writer's.
    label_width = max((len(label) + 1 for label, _, _ in rows), default=0)
    value_width = max((len(str(value)) for _, value, _ in rows), default=0)
    for label, value, effect in rows:
        prefix = (
            f'  {(label + ":").ljust(label_width)}  '
            f'{str(value).ljust(value_width)}  '
        )
        if not effect:
            out.write(prefix.rstrip() + '\n')
            continue
        # Wrap the effect with a hanging indent aligned to its own column,
        # so a long explanation stays a readable block instead of relying
        # on the terminal to fold it mid-sentence.
        out.write(
            textwrap.fill(
                effect,
                width=_EFFECT_WRAP_WIDTH,
                initial_indent=prefix,
                subsequent_indent=' ' * len(prefix),
                # 'non-active' / 're-enabled' must not be split across
                # lines: the fragments read as separate words.
                break_on_hyphens=False,
            )
            + '\n'
        )

    for note in notes:
        out.write(
            '\n'
            + textwrap.fill(
                note,
                width=_EFFECT_WRAP_WIDTH,
                break_on_hyphens=False,
            )
            + '\n'
        )


def render_app_access_control_view(idp_response, ac_summaries, stream=None):
    """Render the app-scope ``get`` view.

    Combines the app-level identity provider config with the list of
    AC-enabled environments. Scope/rule are rendered in **CLI spellings**
    (reverse-mapped from the wire enum) so ``get`` and ``edit`` speak the
    same vocabulary. The OIDC client secret is never printed.

    When no identity provider is configured (``idp_response`` is falsy or
    carries no recognised ``IdentityProviderConfig`` union member), prints
    the "not configured" guidance directing the user to
    ``amplifygen3 access-control edit --type <oidc|team> ...``.
    """
    out = stream or sys.stdout

    if not identity_provider_type(idp_response):
        out.write(NO_IDENTITY_PROVIDER_TEXT)
        return

    render_identity_provider_detail(idp_response, stream=out)

    out.write('\nAccess control enabled on:\n')
    if not ac_summaries:
        out.write('  (no environments have access control enabled)\n')
        return

    rows = []
    for summary in ac_summaries:
        rows.append(
            (
                summary.get('EnvironmentName', '-'),
                _safe_reverse(summary.get('Scope'), SCOPE_WIRE_TO_CLI) or '-',
                _rule_for_display(summary)[0] or '-',
                summary.get('Status', '-'),
            )
        )

    # Column headings rather than an inline 'Scope: x  Rule: y' label per
    # row: repeating the labels on every line cost more width than the
    # values and left the values themselves unscannable down the column.
    write_table(
        out, ('ENVIRONMENT', 'SCOPE', 'RULE', 'STATUS'), rows, indent='  '
    )
