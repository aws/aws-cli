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
"""Shared helpers for the ``aws amplifygen3 network`` subcommand group.

This module hosts the client-side shape validators used by ``network
create`` and ``network edit`` to fail fast with a specific,
human-readable message before any request is sent. The
constraints mirror the service's Smithy model so the CLI rejects the
same inputs the server would, but with a friendlier error and no
network latency:

======================= ====================================================
Field                   Constraint
======================= ====================================================
NetworkConnectorName    length 1-64, ``^[a-zA-Z0-9]([a-zA-Z0-9_-]*[a-zA-Z0-9])?$``
SubnetId                length 15-24, ``^subnet-[a-z0-9]+$``
SecurityGroupId         length 11-20, ``^sg-[a-z0-9]+$``
SubnetIdList            1-16 items
SecurityGroupIdList     1-5 items
NetworkConnectorRoleArn length 20-2048, IAM role ARN pattern
======================= ====================================================

The validators are small and single-purpose so both ``create`` (which
validates every field) and ``edit`` (which validates only the subnets /
security groups the user actually supplied) can reuse them.
:func:`validate_create_inputs` and :func:`validate_edit_inputs` compose
the per-command validation from those pieces.

Each validator returns the normalized (stripped) value on success and
raises :class:`~awscli.customizations.amplifygen3.exceptions.ValidationError`
on failure.

Beyond shape, :func:`precheck_operator_role` checks the operator role
itself: a role that does not exist, or whose trust policy does not let
Amplify assume it, is accepted by the service and only fails
minutes later as ``CREATE_FAILED``. One ``iam:GetRole`` call turns both
into an immediate error. It fails only on a positive finding -- no
permission to look, or a trust policy it cannot read, skips the check.

The module also hosts the connector rendering helpers used by ``network
get`` (and reused by ``network create`` / ``network edit`` under
``--watch``): a human-readable text renderer and a ``--output json``
passthrough that strips botocore transport metadata. No read API
populates ``StatusReason`` today, so the text renderer emits it only
when the response actually carries it.

It also owns the ``--stage`` vocabulary shared by ``network connect``
and ``network disconnect``: the :class:`Stage` enum plus
:func:`parse_stages` / :func:`order_stages` / :func:`stage_wire_params`.
The enum is the single source of truth for the accepted spellings, the
wire-param mapping, the ``ConnectionTypes`` translation, and the
deterministic ``build``-before-``runtime`` output order, since the
token is used across parsing, both write paths, both renderers, and
``get``'s ``ConnectionTypes`` rendering.

Both renderers optionally take the connector's attachments -- the
``ConnectorReferenceSummary`` list returned by
``GetEnvironmentsForNetworkConnector`` -- and render an "Attached to"
section for ``network get``. The parameter defaults to ``None`` so
``create`` / ``edit --watch`` / ``connect``, which render a connector
they just wrote without performing the reverse lookup, keep their
existing output.
"""

import fnmatch
import json
import re
import sys
from enum import Enum
from urllib.parse import unquote

from awscli.customizations.amplifygen3.api import resolve_sts_region
from awscli.customizations.amplifygen3.clients import create_aux_client
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _parse_arn_region_account,
)
from awscli.customizations.amplifygen3.prompts import (  # noqa: F401
    is_headless,
    prompt_for_required_option,
    split_list_reply,
)
from awscli.customizations.amplifygen3.waiter import wait_for_status
from awscli.customizations.amplifygen3.output import (
    data_lines,
    strip_response_metadata,
    write_structured,
)


# ---------------------------------------------------------------------------
# Shape constants
# ---------------------------------------------------------------------------

# NetworkConnectorName: 1-64 chars; alphanumeric start/end, with
# ``_`` and ``-`` allowed in the interior. A single alphanumeric char is
# valid (the optional group covers the >=2 char case).
CONNECTOR_NAME_MIN_LEN = 1
CONNECTOR_NAME_MAX_LEN = 64
_CONNECTOR_NAME_PATTERN = re.compile(
    r'^[a-zA-Z0-9]([a-zA-Z0-9_-]*[a-zA-Z0-9])?$'
)

# SubnetId / SecurityGroupId: ``<prefix>-<lowercase hex/id>``.
_SUBNET_ID_MIN_LEN = 15
_SUBNET_ID_MAX_LEN = 24
_SUBNET_ID_PATTERN = re.compile(r'^subnet-[a-z0-9]+$')

_SG_ID_MIN_LEN = 11
_SG_ID_MAX_LEN = 20
_SG_ID_PATTERN = re.compile(r'^sg-[a-z0-9]+$')

# List cardinality bounds.
SUBNET_LIST_MIN = 1
SUBNET_LIST_MAX = 16
SECURITY_GROUP_LIST_MIN = 1
SECURITY_GROUP_LIST_MAX = 5

# NetworkConnectorRoleArn: 20-2048 chars, IAM role ARN. The partition
# group tolerates ``aws``, ``aws-cn``, ``aws-us-gov`` (and future
# ``aws-*`` variants); the resource portion is ``role/`` (optionally
# with a path) followed by the role name using the standard IAM
# role-name character class.
ROLE_ARN_MIN_LEN = 20
ROLE_ARN_MAX_LEN = 2048
_ROLE_ARN_PATTERN = re.compile(
    r'^arn:(aws[a-zA-Z-]*)?:iam::\d{12}:role/[A-Za-z0-9+=,.@_/-]+$'
)


# ---------------------------------------------------------------------------
# Single-field validators
# ---------------------------------------------------------------------------


def validate_connector_name(value):
    """Validate the ``NetworkConnectorName`` shape locally.

    Returns the stripped name on success. Raises :class:`AmplifyError`
    with a specific message on failure. Check order is fixed so the
    error points at the most specific failing constraint: empty, then
    length, then pattern.
    """
    stripped = (value or '').strip()
    if not stripped:
        raise ValidationError('--name must be a non-empty string.')
    if len(stripped) > CONNECTOR_NAME_MAX_LEN:
        raise ValidationError(
            f'--name exceeds the {CONNECTOR_NAME_MAX_LEN}-character limit '
            f'(got {len(stripped)} chars).'
        )
    if not _CONNECTOR_NAME_PATTERN.match(stripped):
        raise ValidationError(
            f"--name must be 1-{CONNECTOR_NAME_MAX_LEN} characters, start "
            f"and end with a letter or digit, and contain only letters, "
            f"digits, underscores, and hyphens (got '{stripped}')."
        )
    return stripped


def _validate_id(value, *, flag, kind, pattern, min_len, max_len, example):
    """Validate an EC2-style identifier (subnet / security group).

    Shared implementation for the ``<prefix>-<id>`` shapes. Returns
    the stripped id on success; raises :class:`AmplifyError` with a
    ``flag``-specific message on failure. Length is checked before the
    pattern so an obviously-too-short/long value gets a length message,
    while a well-sized but malformed value gets a format message.
    """
    stripped = (value or '').strip()
    if not stripped:
        raise ValidationError(f'{flag} must be a non-empty {kind} id.')
    if len(stripped) < min_len or len(stripped) > max_len:
        raise ValidationError(
            f'{flag} must be {min_len}-{max_len} characters '
            f'(got {len(stripped)}): {stripped!r}.'
        )
    if not pattern.match(stripped):
        raise ValidationError(
            f'{flag} must be a valid {kind} id like {example!r} '
            f'(got {stripped!r}).'
        )
    return stripped


def validate_subnet_id(value):
    """Validate a single ``SubnetId`` (``^subnet-[a-z0-9]+$``, len 15-24)."""
    return _validate_id(
        value,
        flag='--subnet',
        kind='subnet',
        pattern=_SUBNET_ID_PATTERN,
        min_len=_SUBNET_ID_MIN_LEN,
        max_len=_SUBNET_ID_MAX_LEN,
        example='subnet-0abc1234',
    )


def validate_security_group_id(value):
    """Validate a single ``SecurityGroupId`` (``^sg-[a-z0-9]+$``, len 11-20)."""
    return _validate_id(
        value,
        flag='--security-group',
        kind='security group',
        pattern=_SG_ID_PATTERN,
        min_len=_SG_ID_MIN_LEN,
        max_len=_SG_ID_MAX_LEN,
        example='sg-0abc1234',
    )


def validate_operator_role_arn(value):
    """Validate the ``NetworkConnectorRoleArn`` shape locally.

    Returns the stripped ARN on success. Raises :class:`AmplifyError` on
    an empty value, a length outside 20-2048, or a value that does not
    match the IAM role ARN pattern. This is the fast client-side mirror
    of the service's ARN check; the service still enforces
    account ownership.
    """
    stripped = (value or '').strip()
    if not stripped:
        raise ValidationError(
            '--operator-role-arn must be a non-empty IAM role ARN.'
        )
    if len(stripped) < ROLE_ARN_MIN_LEN or len(stripped) > ROLE_ARN_MAX_LEN:
        raise ValidationError(
            f'--operator-role-arn must be {ROLE_ARN_MIN_LEN}-'
            f'{ROLE_ARN_MAX_LEN} characters (got {len(stripped)}).'
        )
    if not _ROLE_ARN_PATTERN.match(stripped):
        raise ValidationError(
            f'--operator-role-arn must be a valid IAM role ARN like '
            f"'arn:aws:iam::123456789012:role/MyRole' (got '{stripped}')."
        )
    return stripped


# ---------------------------------------------------------------------------
# List validators (format + cardinality)
# ---------------------------------------------------------------------------


def validate_subnet_ids(values):
    """Validate a subnet id list: 1-16 items, each a valid subnet id.

    Returns a new list of stripped subnet ids on success. Raises
    :class:`AmplifyError` when the count is out of range or any element is
    malformed. The count is checked first so ``0`` or ``>16`` items yields
    a cardinality message before any per-item format message.
    """
    items = list(values or [])
    if len(items) < SUBNET_LIST_MIN or len(items) > SUBNET_LIST_MAX:
        raise ValidationError(
            f'--subnet requires between {SUBNET_LIST_MIN} and '
            f'{SUBNET_LIST_MAX} subnets (got {len(items)}).'
        )
    return [validate_subnet_id(item) for item in items]


def validate_security_group_ids(values):
    """Validate a security group id list: 1-5 items, each a valid sg id.

    Returns a new list of stripped security group ids on success. Raises
    :class:`AmplifyError` when the count is out of range or any element is
    malformed. The count is checked first so ``0`` or ``>5`` items yields
    a cardinality message before any per-item format message.
    """
    items = list(values or [])
    if (
        len(items) < SECURITY_GROUP_LIST_MIN
        or len(items) > SECURITY_GROUP_LIST_MAX
    ):
        raise ValidationError(
            f'--security-group requires between {SECURITY_GROUP_LIST_MIN} '
            f'and {SECURITY_GROUP_LIST_MAX} security groups '
            f'(got {len(items)}).'
        )
    return [validate_security_group_id(item) for item in items]


# ---------------------------------------------------------------------------
# Composed, per-command validators
# ---------------------------------------------------------------------------


def validate_create_inputs(name, subnet_ids, security_group_ids, role_arn):
    """Validate every ``network create`` input up front.

    Returns a dict of the normalized values ready to hand to
    ``create_network_connector``::

        {
            'name': <str>,
            'subnet_ids': [<str>, ...],
            'security_group_ids': [<str>, ...],
            'role_arn': <str>,
        }

    Raises :class:`ValidationError` at the first failing constraint.
    """
    return {
        'name': validate_connector_name(name),
        'subnet_ids': validate_subnet_ids(subnet_ids),
        'security_group_ids': validate_security_group_ids(security_group_ids),
        'role_arn': validate_operator_role_arn(role_arn),
    }


def validate_edit_inputs(
    subnet_ids=None,
    security_group_ids=None,
    role_arn=None,
):
    """Validate only the ``network edit`` fields the user supplied.

    ``edit`` uses whole-set-replace semantics: a field the user did not
    pass (``None``) is left unchanged and therefore not validated, while a
    supplied field is validated for both format and cardinality (<=16
    subnets, <=5 security groups). ``role_arn`` is a single value rather
    than a list and gets the same shape check ``create`` applies. The
    command layer separately enforces that at least one field is
    supplied; this helper does not.

    Returns a dict containing only the keys that were supplied, mapping to
    their normalized values. Raises :class:`ValidationError` on the first
    failing constraint.
    """
    validated = {}
    if subnet_ids is not None:
        validated['subnet_ids'] = validate_subnet_ids(subnet_ids)
    if security_group_ids is not None:
        validated['security_group_ids'] = validate_security_group_ids(
            security_group_ids
        )
    if role_arn is not None:
        validated['role_arn'] = validate_operator_role_arn(role_arn)
    return validated


# ---------------------------------------------------------------------------
# Operator-role preflight (existence + trust policy)
# ---------------------------------------------------------------------------

# The service principal Amplify assumes the operator role with.
CONNECTOR_SERVICE_PRINCIPAL = 'network-connectors.amplifygen3.amazonaws.com'

# Amplify's own non-public service principals all live under this suffix
# and are not enumerable from here, so any one of them counts as plausibly
# Amplify. Customers never see them; accepting them only keeps the check
# from rejecting a role that works.
_INTERNAL_PRINCIPAL_SUFFIX = '.aws.internal'

_ASSUME_ROLE_ACTION = 'sts:assumerole'

# IAM spells "no such role" with either code depending on the endpoint.
_NO_SUCH_ENTITY_CODES = frozenset({'NoSuchEntity', 'NoSuchEntityException'})


def parse_role_arn(role_arn):
    """Return ``(account_id, role_name)`` for an IAM role ARN.

    ``role_name`` is the last path segment, which is what IAM's
    ``GetRole`` takes: a role at ``role/team/a/MyRole`` is fetched as
    ``MyRole``. Returns ``(None, None)`` for anything that is not an IAM
    role ARN, so callers can skip rather than guess.
    """
    parts = (role_arn or '').split(':')
    if len(parts) < 6 or parts[2] != 'iam':
        return (None, None)
    resource = parts[5]
    if not resource.startswith('role/'):
        return (None, None)
    role_name = resource.split('/')[-1]
    return (parts[4] or None, role_name or None)


def precheck_operator_role(iam, role_arn):
    """Raise :class:`ValidationError` when the operator role plainly
    cannot be used, before ``CreateNetworkConnector`` is called.

    A role that does not exist, or whose trust policy does not let
    Amplify assume it, is accepted by the service and then fails
    asynchronously minutes later with ``CREATE_FAILED``. Both are
    observable from here with one ``iam:GetRole`` call, which turns that
    into an immediate, specific error.

    Only a positive finding fails the create. Not being able to look --
    no ``iam:GetRole`` permission, a throttle, an unparseable trust
    policy -- skips the check silently, because the role may well be
    fine and the service validates it regardless.
    """
    account_id, role_name = parse_role_arn(role_arn)
    if not role_name:
        return
    try:
        role = iam.get_role(RoleName=role_name).get('Role')
    except Exception as e:
        if _error_code(e) in _NO_SUCH_ENTITY_CODES:
            raise ValidationError(
                f'--operator-role-arn names an IAM role that does not '
                f'exist in account {account_id}: {role_name}. Check the '
                f'role name, or create the role first. If you created it '
                f'moments ago, retry in a few seconds -- IAM may not have '
                f'replicated it yet.'
            ) from e
        return
    if not isinstance(role, dict):
        return
    verdict = trust_policy_allows_connector_service(
        role.get('AssumeRolePolicyDocument')
    )
    if verdict is False:
        raise ValidationError(
            f'--operator-role-arn names an IAM role Amplify cannot '
            f'assume: the trust policy of {role_name} does not allow '
            f'{CONNECTOR_SERVICE_PRINCIPAL} to call sts:AssumeRole. Add '
            f'that service principal to the role\'s trust policy and '
            f'retry.'
        )


def precheck_operator_role_for_caller(session, role_arn, parsed_globals=None):
    """Pre-check the operator role before the create or edit round-trip.

    Two findings are reachable from the client, and both otherwise
    cost the user a failed provisioning attempt:

      * the ARN names another account -- caught by comparing it to
        STS ``GetCallerIdentity``, mirroring the service's own guard;
      * the role does not exist, or its trust policy does not let
        Amplify assume it -- caught by ``iam:GetRole``. The service
        accepts both and the connector fails asynchronously
        (``CREATE_FAILED`` or ``UPDATE_FAILED``) minutes later.

    Convenience only, in both halves: whenever the client cannot
    positively establish a problem -- STS or IAM unavailable, no
    permission to call them, fields missing -- the check is skipped
    rather than blocking an otherwise-valid create or edit. The service
    validates the role regardless.
    """
    _precheck_operator_role_account(session, role_arn, parsed_globals)
    _precheck_operator_role_trust(session, role_arn, parsed_globals)


def _precheck_operator_role_account(session, role_arn, parsed_globals=None):
    """Confused-deputy half of :func:`precheck_operator_role_for_caller`.

    Compares the operator-role ARN's account id to the caller's own
    account (STS ``GetCallerIdentity``) and raises on a definite
    mismatch. Any inability to positively determine the caller
    account (STS unavailable / error, missing fields) skips the check.
    """
    _, role_account = _parse_arn_region_account(role_arn)
    if not role_account:
        return
    try:
        sts = create_aux_client(
            session,
            'sts',
            parsed_globals,
            region_name=resolve_sts_region(session),
        )
        caller_account = sts.get_caller_identity().get('Account')
    except Exception:
        # Best-effort only; the service still enforces account ownership.
        return
    if caller_account and role_account != caller_account:
        raise ValidationError(
            f'--operator-role-arn must reference an IAM role in your '
            f'own AWS account ({caller_account}); the supplied ARN '
            f'targets account {role_account}.'
        )


def _precheck_operator_role_trust(session, role_arn, parsed_globals=None):
    """Existence / trust half of :func:`precheck_operator_role_for_caller`.

    Builds the IAM client and hands it to
    :func:`precheck_operator_role`, which raises ``ValidationError``
    on a role that does not exist or plainly does not trust Amplify.
    No region is passed: IAM is a global endpoint, so the session's
    own resolution is correct and ``--region`` (the service's)
    would be misleading here.
    """
    try:
        iam = create_aux_client(session, 'iam', parsed_globals)
    except Exception:
        # Best-effort only; the service still validates the role.
        return
    precheck_operator_role(iam, role_arn)


def trust_policy_allows_connector_service(document):
    """Can Amplify assume a role with this trust policy?

    Returns ``True`` when some statement allows an Amplify service
    principal to call ``sts:AssumeRole``, ``False`` when the whole
    document was understood and none of them does, and ``None`` when any
    part of it could not be read -- an encoding this function does not
    know, an inverted ``NotPrincipal`` match, a principal type it cannot
    reason about.

    The three-way answer exists so the caller can fail only on ``False``.
    This is a convenience check, not a policy evaluator: ``Deny``
    statements and condition keys are ignored, so it can answer ``True``
    for a role the service still cannot assume. It never answers
    ``False`` for one it can.
    """
    if isinstance(document, (bytes, str)):
        document = _load_trust_policy(document)
    if not isinstance(document, dict):
        return None
    statements = document.get('Statement')
    if isinstance(statements, dict):
        statements = [statements]
    if not isinstance(statements, list) or not statements:
        return None
    unreadable = False
    for statement in statements:
        verdict = _statement_allows_connector_service(statement)
        if verdict is True:
            return True
        if verdict is None:
            unreadable = True
    return None if unreadable else False


def _load_trust_policy(document):
    """Parse a trust policy that arrived as text.

    ``GetRole`` returns the document URL-encoded, and botocore's
    ``after-call.iam`` handler normally decodes and parses it into a
    dict. This covers a client without that handler; an unparseable
    value yields ``None`` so the caller treats it as unreadable.
    """
    if isinstance(document, bytes):
        try:
            document = document.decode('utf-8')
        except UnicodeDecodeError:
            return None
    try:
        return json.loads(unquote(document))
    except ValueError:
        return None


def _statement_allows_connector_service(statement):
    """Three-way verdict for one trust-policy statement."""
    if not isinstance(statement, dict):
        return None
    if 'NotPrincipal' in statement or 'NotAction' in statement:
        return None
    effect = statement.get('Effect')
    if not isinstance(effect, str):
        return None
    if effect.lower() != 'allow':
        return False
    covers_assume_role = _covers_assume_role(statement.get('Action'))
    if covers_assume_role is not True:
        return covers_assume_role
    return _principal_is_connector_service(statement.get('Principal'))


def _covers_assume_role(action):
    """Three-way verdict on whether an ``Action`` covers
    ``sts:AssumeRole``.

    IAM actions may be globbed (``*``, ``sts:*``, ``sts:Assume*``), so
    each entry is matched as a pattern against the literal action. An
    ``Action`` that is neither a string nor a list is unreadable
    (``None``) rather than a miss.
    """
    if isinstance(action, str):
        action = [action]
    if not isinstance(action, list):
        return None
    return any(
        isinstance(entry, str)
        and fnmatch.fnmatch(_ASSUME_ROLE_ACTION, entry.lower())
        for entry in action
    )


def _principal_is_connector_service(principal):
    """Three-way verdict for one statement's ``Principal`` block."""
    if isinstance(principal, str):
        # ``"Principal": "*"`` is the only legal string form.
        return True if principal.strip() == '*' else None
    if not isinstance(principal, dict):
        return None
    named = []
    for key in ('Service', 'AWS'):
        entry = principal.get(key)
        if isinstance(entry, str):
            named.append(entry)
        elif isinstance(entry, list):
            named.extend(item for item in entry if isinstance(item, str))
    if not named:
        # Federated / CanonicalUser only, or a shape not modelled here.
        return None
    return any(_is_connector_principal(name) for name in named)


def _is_connector_principal(name):
    """Is this one principal plausibly Amplify's network-connector
    service?

    An ``AWS`` principal reaches here too: an account or role ARN is not
    the service, so it correctly fails to match.
    """
    principal = name.strip().lower()
    if principal == '*':
        return True
    if principal == CONNECTOR_SERVICE_PRINCIPAL:
        return True
    return principal.endswith(_INTERNAL_PRINCIPAL_SUFFIX)


def _error_code(exc):
    """Extract the AWS error code from any ``ClientError``-shaped
    exception.

    Duck-types on ``response`` because the CLI ships a vendored botocore
    alongside the installed one, and the two define distinct
    ``ClientError`` classes that a single ``except`` would not both
    catch.
    """
    response = getattr(exc, 'response', None)
    if isinstance(response, dict):
        return response.get('Error', {}).get('Code', '')
    return ''


# ---------------------------------------------------------------------------
# Prompting / headless handling for missing required options
# ---------------------------------------------------------------------------

# :func:`is_headless`, :func:`prompt_for_required_option` and
# :func:`split_list_reply` live in :mod:`amplifygen3.prompts`, shared with
# the backend, branch and db commands; they are re-exported here for the
# network commands that import them from this module.


# ---------------------------------------------------------------------------
# Deployment stages -- ``--stage`` on connect / disconnect
# ---------------------------------------------------------------------------


class Stage(str, Enum):
    """A deployment stage an environment can attach a connector to.

    Members are declared in the order output must render them --
    ``build`` before ``runtime`` -- so ordering is declaration order
    rather than a hand-maintained sort. Each member is the single source
    of truth for the three things that must not drift apart from its
    user-facing token:

    * the member value (and ``str()``) is the ``--stage`` token itself,
      so comparison and rendering need no conversion table;
    * :attr:`wire_param` is the ``AmplifyApiClient.update_environment``
      keyword that stage writes -- ``build`` maps to the ``Build...``
      field and ``runtime`` to the ``Compute...`` field;
    * :attr:`connection_type` is the ``ConnectionTypes`` value the service
      returns for that stage, which ``network get`` translates back into
      the ``--stage`` vocabulary.
    """

    BUILD = ('build', 'build_network_connector_name', 'BUILD')
    RUNTIME = ('runtime', 'compute_network_connector_name', 'COMPUTE')

    def __new__(cls, token, wire_param, connection_type):
        member = str.__new__(cls, token)
        member._value_ = token
        member.wire_param = wire_param
        member.connection_type = connection_type
        return member

    def __str__(self):
        return self.value

    @classmethod
    def from_connection_type(cls, value):
        """Return the stage for a ``ConnectionTypes`` value.

        ``BUILD`` maps to ``build`` and ``COMPUTE`` to ``runtime``;
        comparison is whitespace-tolerant and case-insensitive because
        this reads service output, not user input. Returns ``None`` for
        anything unrecognized (e.g. a future enum member) so callers can
        decide whether to drop or pass it through rather than having it
        silently coerced.
        """
        normalized = str(value or '').strip().upper()
        for stage in cls:
            if stage.connection_type == normalized:
                return stage
        return None


# The closed token set, in output order. Exposed for the two leaf
# commands' ``--stage`` help text so it cannot drift from the enum.
STAGE_TOKENS = tuple(stage.value for stage in Stage)

_STAGE_BY_TOKEN = {stage.value: stage for stage in Stage}
_ACCEPTED_TOKENS_TEXT = ' and '.join(f"'{token}'" for token in STAGE_TOKENS)
_LOWERCASE_HINT = ' The accepted stage tokens are lowercase.'


def order_stages(stages):
    """Return ``stages`` de-duplicated in ``build``-before-``runtime`` order.

    The requested stages are an unordered set, so duplicates collapse and
    supply order is irrelevant; output ordering is the enum's declaration
    order.
    """
    requested = set(stages or ())
    return tuple(stage for stage in Stage if stage in requested)


def parse_stages(values):
    """Resolve the repeatable ``--stage`` values into :class:`Stage` members.

    ``values`` is the raw list argparse collected (``None`` when the flag
    was never supplied). Each value is whitespace-stripped and then
    matched case-sensitively against the closed token set ``{build,
    runtime}``. An absent or empty list means both stages, which keeps
    every pre-``--stage`` invocation behaving exactly as before.

    Returns a tuple of members ordered ``build`` before ``runtime``, with
    duplicates collapsed.

    Raises :class:`ValidationError` when any value is rejected, naming
    every rejected value in the order supplied alongside the two accepted
    tokens, and noting that the tokens are lowercase when a rejected
    value differs from an accepted one only by letter case. Callers must
    resolve the stage set before their first API call so a rejected token
    costs zero round-trips and changes no state.
    """
    tokens = [str(value).strip() for value in (values or [])]
    if not tokens:
        return tuple(Stage)

    rejected = [token for token in tokens if token not in _STAGE_BY_TOKEN]
    if rejected:
        raise ValidationError(_format_rejected_stages(rejected))

    return order_stages(_STAGE_BY_TOKEN[token] for token in tokens)


def _format_rejected_stages(rejected):
    """Build the error message for one or more rejected ``--stage`` values.

    Every rejected value is listed in the order supplied -- reporting only
    the first would make a caller re-run once per typo. The lowercase hint
    is appended only when some rejected value would have matched but for
    its letter case, so it points at the actual mistake instead of
    appearing on every failure.
    """
    listed = ', '.join(f"'{token}'" for token in rejected)
    message = (
        f'--stage accepts only {_ACCEPTED_TOKENS_TEXT} (rejected: {listed}).'
    )
    if any(token.lower() in _STAGE_BY_TOKEN for token in rejected):
        message += _LOWERCASE_HINT
    return message


def stage_wire_params(stages, value):
    """Map each requested stage to its ``update_environment`` keyword.

    Returns kwargs such as ``{'build_network_connector_name': <value>}``
    so neither ``connect`` nor ``disconnect`` hardcodes the token ->
    wire param mapping.

    Only requested stages appear. An unrequested stage is therefore left
    at the client's ``UNSET`` default, which omits its wire field from the
    request body entirely -- it must never be sent as ``''``, since on
    ``OptionalNetworkConnectorArn`` that means *remove* and would silently
    detach a stage the caller never named.
    """
    return {stage.wire_param: value for stage in order_stages(stages)}


# ---------------------------------------------------------------------------
# Connector rendering helpers
# ---------------------------------------------------------------------------

# Text-form field labels, in the fixed display order: name, status,
# subnets, security groups, operator role. ``VpcId`` is not shown: the
# field is being removed from the model, and the subnets already
# identify the VPC. ``StatusReason`` is
# intentionally NOT in this list -- it is rendered immediately after the
# status line and only when the response carries it, since no read API
# populates it today and the renderer must degrade gracefully when it is
# absent.
_STATUS_REASON_LABEL = 'Status reason'
_DETAIL_FIELDS = (
    # (label, response key, is_list)
    ('Status', 'Status', False),
    ('Subnets', 'SubnetIds', True),
    ('Security groups', 'SecurityGroupIds', True),
    ('Operator role', 'NetworkConnectorRoleArn', False),
)

# Placeholder for a scalar field the response omits. Every field in
# ``_DETAIL_FIELDS`` is required on the response, so this only surfaces
# on a malformed / partial payload -- but rendering a dash rather than
# raising keeps ``get`` resilient (consistent with the defensive
# ``.get(...)`` style in ``env get``).
_MISSING_SCALAR = '-'
# An empty list reads as a missing value does: the CLI's one placeholder
# for "nothing here", in tables and blocks alike.
_EMPTY_LIST = _MISSING_SCALAR

# ---------------------------------------------------------------------------
# "Attached to" section (reverse lookup)
# ---------------------------------------------------------------------------

# Label / trailer for the attachment section fed by
# ``GetEnvironmentsForNetworkConnector`` (``ConnectorReferenceSummary``
# items: ``EnvironmentName``, ``EnvironmentArn``, ``AppName``,
# ``AppArn``, ``ConnectionTypes``). An environment is attached when
# either its build or its compute connector references this connector --
# ``ConnectionTypes`` records which of the two apply.
_ATTACHMENTS_LABEL = 'Attached to'
_NOT_ATTACHED = '(not attached to any environment)'

# ``--output json`` key holding the reverse-lookup result. Deliberately
# NOT the wire name (``ConnectorReferences``): the JSON view is a
# passthrough of the ``GetNetworkConnector`` response, and this list comes
# from a different operation, so a distinct, descriptive key keeps the
# two apart for scripted callers.
_ATTACHMENTS_JSON_KEY = 'AttachedEnvironments'

# The ``ConnectorReferenceSummary`` key carrying the stage(s) an
# attachment covers. Its wire values (``BUILD`` / ``COMPUTE``) are
# translated into the ``--stage`` vocabulary everywhere they surface --
# text and ``--output json`` alike -- so a token a caller reads can be fed
# straight back to ``--stage``.
_CONNECTION_TYPES_KEY = 'ConnectionTypes'


def stage_tokens_for_connection_types(connection_types):
    """Return the ``--stage`` tokens a ``ConnectionTypes`` list stands for.

    ``ConnectionTypes`` is 1-2 items over the service's ``ConnectionType`` enum
    (``BUILD``, ``COMPUTE``); each is translated through :class:`Stage`
    into the vocabulary ``connect`` / ``disconnect`` accept -- ``BUILD`` ->
    ``build``, ``COMPUTE`` -> ``runtime`` -- so no raw wire spelling
    reaches output and every token shown can be passed straight back to
    ``--stage``. The enum is the only mapping; a second local table here
    is exactly the drift this consolidates away.

    Duplicates collapse and the result is ordered ``build`` before
    ``runtime`` -- enum declaration order -- whatever order the service
    returned.

    A value :meth:`Stage.from_connection_type` does not recognize (a
    future enum member) is kept, normalized to upper case and appended
    after the known tokens, sorted. Dropping it would hide an attachment
    the CLI is too old to name, and lowercasing it would dress an
    unusable value up as a ``--stage`` token.

    Returns a tuple of strings; empty when ``connection_types`` is empty
    or missing.
    """
    stages = set()
    unknown = set()
    for item in connection_types or []:
        text = str(item).strip()
        if not text:
            continue
        stage = Stage.from_connection_type(text)
        if stage is None:
            unknown.add(text.upper())
        else:
            stages.add(stage)
    return tuple(
        [stage.value for stage in order_stages(stages)] + sorted(unknown)
    )


def format_connection_types(connection_types):
    """Return the display string for a ``ConnectionTypes`` list.

    The values are rendered in the ``--stage`` vocabulary -- ``build`` /
    ``runtime``, ``build`` first, deduplicated -- via
    :func:`stage_tokens_for_connection_types`. An empty / missing list
    renders :data:`_MISSING_SCALAR`.
    """
    tokens = stage_tokens_for_connection_types(connection_types)
    return ', '.join(tokens) if tokens else _MISSING_SCALAR


def format_attachment(reference):
    """Return the one-line display form of a ``ConnectorReferenceSummary``.

    Shape::

        <app-name> (env <environment>) -- <build[, runtime]>

    so a reader sees the app, which of its environments, and which
    stage(s) the connector serves for it -- named in the ``--stage``
    vocabulary, never the raw ``ConnectionTypes`` spelling. Missing names
    degrade to :data:`_MISSING_SCALAR` rather than raising (all three
    fields are required upstream, so this only guards a partial payload).
    """
    reference = reference or {}
    env_name = reference.get('EnvironmentName') or _MISSING_SCALAR
    app_name = reference.get('AppName') or _MISSING_SCALAR
    usage = format_connection_types(reference.get('ConnectionTypes'))
    return f'{app_name} (env {env_name}) -- {usage}'


def sort_attachments(attachments):
    """Return the attachments ordered for display.

    Sorted by app then environment name so attachments spanning
    several apps group together and repeated runs render identically
    (the service does not promise an order).
    """
    return sorted(
        attachments or [],
        key=lambda ref: (
            (ref or {}).get('AppName') or '',
            (ref or {}).get('EnvironmentName') or '',
        ),
    )


def attachment_json(reference):
    """Return the ``--output json`` form of a ``ConnectorReferenceSummary``.

    A shallow copy of ``reference`` with ``ConnectionTypes`` restated in
    the ``--stage`` vocabulary (``build`` / ``runtime``, ``build`` first).
    The JSON view is machine-readable output, so the same rule applies as
    to the text view: a stage token a caller reads there must be one it
    can pass straight to ``--stage``, never a raw ``BUILD`` / ``COMPUTE``,
    and multiple tokens are ordered ``build`` before ``runtime``.

    Every other key -- ``EnvironmentName``, ``EnvironmentArn``,
    ``AppName``, ``AppArn`` -- passes through untouched, and the
    caller's dict is not mutated. ``ConnectionTypes`` is left absent when
    the summary omits it rather than being materialized as an empty list.
    """
    payload = dict(reference or {})
    if _CONNECTION_TYPES_KEY in payload:
        payload[_CONNECTION_TYPES_KEY] = list(
            stage_tokens_for_connection_types(payload[_CONNECTION_TYPES_KEY])
        )
    return payload


# Guidance appended to the enumerated delete-conflict message. The delete
# is refused while any environment still references the connector, so
# the remedy is to disconnect each listed environment first.
_CONFLICT_DISCONNECT_HINT = (
    "Run 'aws amplifygen3 network disconnect' on each of those environments "
    "first, then retry the delete."
)


def format_attachment_conflict(name, attachments):
    """Return the enumerated "still attached" conflict message.

    Used by ``network delete`` when the service refuses the delete with
    ``ResourceConflictException``: instead of the generic reason (which
    does not name anything), the reverse-lookup result is listed so the
    user sees exactly what blocks the delete::

        Network connector 'my-connector' is still attached to 2
        environments:
          my-app (env dev) -- runtime
          my-app (env prod) -- build, runtime
        Run 'aws amplifygen3 network disconnect' on each of those
        environments first, then retry the delete.

    ``attachments`` is a non-empty list of ``ConnectorReferenceSummary``
    items; entries are ordered and formatted by :func:`sort_attachments` /
    :func:`format_attachment` so the conflict message and ``network get``
    present attachments identically. Returns the message string -- the
    caller rewords the caught ``AmplifyResourceConflictError`` with it.
    """
    references = sort_attachments(attachments)
    count = len(references)
    plural = '' if count == 1 else 's'
    lines = [
        f"Network connector '{name}' is still attached to {count} "
        f"environment{plural}:"
    ]
    lines.extend(f'  {format_attachment(ref)}' for ref in references)
    lines.append(_CONFLICT_DISCONNECT_HINT)
    return '\n'.join(lines)


def strip_transport_metadata(response):
    """Return a shallow copy of ``response`` minus botocore transport data.

    Removes the ``ResponseMetadata`` envelope (request id, HTTP status,
    retry info) that botocore attaches to every response, leaving a plain
    passthrough of the connector fields for ``--output json``.

    A copy is returned so the caller's original response dict is left
    untouched. ``None`` is tolerated and yields an empty dict.

    Kept as the network-local name for
    :func:`~awscli.customizations.amplifygen3.output.strip_response_metadata`,
    which every other command uses, so there is one implementation.
    """
    return strip_response_metadata(response)


def render_connector_json(
    response, parsed_globals, session, stream=None, attachments=None
):
    """Render the full ``GetNetworkConnector`` response as JSON.

    Emits the connector fields with transport metadata stripped (see
    :func:`strip_transport_metadata`).

    ``parsed_globals`` and ``session`` are forwarded to
    :func:`~awscli.customizations.amplifygen3.output.write_structured`, so
    ``--query`` and ``--output`` -- including the ``output`` config
    variable -- apply the same way they do for command methods going
    through ``AmplifyBaseCommand._display_structured``. Every caller is a
    command method, so ``session`` is ``self._session``.

    ``attachments`` is the reverse-lookup result
    (``ConnectorReferenceSummary`` items). Pass ``None`` -- the default,
    used by ``create`` / ``edit --watch`` -- to omit the key entirely; pass
    a list (including an empty one, meaning "attached to nothing") to
    include it under ``AttachedEnvironments``, ordered the same way the
    text view orders it and with each entry's ``ConnectionTypes`` restated
    in the ``--stage`` vocabulary (see :func:`attachment_json`) so the JSON
    view speaks the same stage tokens the text view does.

    Writes to ``stream`` (default ``sys.stdout``) and returns the payload
    dict so callers/tests can assert on it directly.
    """
    stream = stream if stream is not None else sys.stdout
    payload = strip_transport_metadata(response)
    if attachments is not None:
        payload[_ATTACHMENTS_JSON_KEY] = [
            attachment_json(reference)
            for reference in sort_attachments(attachments)
        ]
    write_structured(payload, parsed_globals, session=session, stream=stream)
    return payload


def _format_detail_value(response, key, is_list):
    """Return the display string for one connector detail field.

    List fields (subnets / security groups) are joined with ``', '`` and
    render :data:`_EMPTY_LIST` when empty; scalar fields render
    :data:`_MISSING_SCALAR` when absent. Defensive by design so a partial
    payload never raises.
    """
    if is_list:
        items = response.get(key) or []
        return ', '.join(items) if items else _EMPTY_LIST
    value = response.get(key)
    return value if value else _MISSING_SCALAR


def render_connector_detail(response, stream=None, attachments=None):
    """Render the human-readable ``network get`` detail view.

    Field order is fixed::

        Connector: <name>
          Status:          <status>
          Status reason:   <reason>          # only when present
          Subnets:         <id>, <id>, ...
          Security groups: <id>, <id>, ...
          Operator role:   <role-arn>
          Attached to:     <app-name> (env <env>) -- build, runtime
                           <app-name> (env <env>) -- build

    ``StatusReason`` is emitted immediately after ``Status`` and only
    when the response actually carries a non-empty value -- no read API
    populates it today, so the renderer must not assume it exists. The
    lines are :func:`~awscli.customizations.amplifygen3.output.data_lines`,
    as every key/value block is: values in one column, one space after the
    longest label, and a second attachment continuing in that column.

    ``attachments`` is the reverse-lookup result
    (``ConnectorReferenceSummary`` items, from
    ``GetEnvironmentsForNetworkConnector``):

    * ``None`` (default) -- omit the section. Used by ``create`` /
      ``edit --watch`` / ``connect``, which render a connector they just
      wrote and do not perform the reverse lookup.
    * ``[]`` -- render an explicit "not attached" line, so the reader can
      tell "no attachments" apart from "not looked up".
    * non-empty -- render one line per attachment (environment, owning
      app, and how the connector is used) in the value column.

    Writes to ``stream`` (default ``sys.stdout``); returns ``None``.
    """
    stream = stream if stream is not None else sys.stdout
    name = response.get('NetworkConnectorName') or _MISSING_SCALAR

    # The fields in display order, splicing the optional status-reason
    # line in right after the status line.
    fields = {}
    for label, key, is_list in _DETAIL_FIELDS:
        fields[label] = _format_detail_value(response, key, is_list)
        if label == 'Status':
            status_reason = response.get('StatusReason')
            if status_reason:
                fields[_STATUS_REASON_LABEL] = status_reason

    # Attachments are one more field: one per line, every line in the
    # value column, or the explicit "not attached" value.
    if attachments is not None:
        fields[_ATTACHMENTS_LABEL] = (
            '\n'.join(
                format_attachment(reference)
                for reference in sort_attachments(attachments)
            )
            or _NOT_ATTACHED
        )

    lines = [f'Connector: {name}', *data_lines(fields, '  ')]

    stream.write('\n'.join(lines) + '\n')


# ---------------------------------------------------------------------------
# ``--watch`` poller
# ---------------------------------------------------------------------------

# Customer-visible terminal states for a NetworkConnector, per operation.
# A connector created via ``CreateNetworkConnector`` starts in ``CREATING``
# and settles into either ``ACTIVE`` (success) or ``CREATE_FAILED``; an
# ``UpdateNetworkConnector`` moves it through ``UPDATING`` to either
# ``ACTIVE`` (success) or ``UPDATE_FAILED`` -- in which case the connector
# keeps serving its prior configuration. Anything not listed here is
# transient and keeps polling. These mirror the waiter module's
# access-control status frozensets so ``network`` reuses that established
# pattern rather than reimplementing a polling loop.
CREATE_SUCCESS = frozenset({'ACTIVE'})
# ``NetworkConnectorStatus``'s create-failure value is ``CREATE_FAILED``.
# Missing it would leave a genuine create failure looking transient, so
# ``--watch`` would poll to timeout instead of reporting it.
CREATE_FAILURE = frozenset({'CREATE_FAILED'})
EDIT_SUCCESS = frozenset({'ACTIVE'})
EDIT_FAILURE = frozenset({'UPDATE_FAILED'})


def wait_for_network_connector_create(api, name, **kwargs):
    """Poll ``GetNetworkConnector`` until ``ACTIVE`` (``CREATE_FAILED``/timeout).

    Thin ``network create --watch`` wrapper that delegates to the shared
    :func:`~awscli.customizations.amplifygen3.waiter.wait_for_status` poller so
    the network family reuses the same bounded polling (interval + overall
    timeout), case-insensitive status comparison, and ``_sleep`` / ``_now``
    test injection as the access-control commands.

    Returns the final ``GetNetworkConnector`` response when the connector
    reaches ``ACTIVE``. Raises
    :class:`~awscli.customizations.amplifygen3.exceptions.AmplifyError` when it
    reaches ``CREATE_FAILED`` -- surfacing ``StatusReason`` only if the
    response carries one, since no read API populates it today, so the
    shared poller degrades to a "no reason provided" fallback -- or when
    the timeout elapses.

    ``KeyboardInterrupt`` (Ctrl+C) is intentionally NOT caught here: it
    propagates out of the blocking ``time.sleep`` so the base command
    envelope (``AmplifyBaseCommand._run_main``) returns the standard
    interrupt RC without cancelling the in-flight provisioning. Accepts
    the same keyword overrides as ``wait_for_status`` (``interval``,
    ``timeout``, ``_sleep``, ``_now``, ...).
    """
    kwargs.setdefault('operation_label', 'network connector creation')
    return wait_for_status(
        lambda: api.get_network_connector(name),
        CREATE_SUCCESS,
        CREATE_FAILURE,
        **kwargs,
    )


def wait_for_network_connector_edit(api, name, **kwargs):
    """Poll ``GetNetworkConnector`` until ``ACTIVE`` (or
    ``UPDATE_FAILED``/timeout).

    Thin ``network edit --watch`` wrapper that delegates to the shared
    :func:`~awscli.customizations.amplifygen3.waiter.wait_for_status` poller (see
    :func:`wait_for_network_connector_create` for the rationale on reuse).

    Returns the final ``GetNetworkConnector`` response when the connector
    reaches ``ACTIVE``. Raises
    :class:`~awscli.customizations.amplifygen3.exceptions.AmplifyError` when it
    reaches ``UPDATE_FAILED`` -- surfacing ``StatusReason`` only if the
    response carries one (fallback as above) -- or when the timeout
    elapses. On ``UPDATE_FAILED`` the connector keeps serving its prior
    configuration.

    ``KeyboardInterrupt`` (Ctrl+C) is intentionally NOT caught here: it
    propagates so the base command envelope returns the standard
    interrupt RC without cancelling the in-flight update. Accepts the
    same keyword overrides as ``wait_for_status``.
    """
    kwargs.setdefault('operation_label', 'network connector update')
    return wait_for_status(
        lambda: api.get_network_connector(name),
        EDIT_SUCCESS,
        EDIT_FAILURE,
        **kwargs,
    )
