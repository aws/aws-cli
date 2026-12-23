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
"""Shared helpers for the ``aws amplifygen3 domain`` subcommand group.

Used by ``domain/add.py``, ``edit.py``, ``get.py``, ``list.py``,
``remove.py``, and ``verify.py`` so each leaf stays focused on its own
orchestration.
"""

import re
import time
from collections import OrderedDict
from urllib.parse import urlsplit

from botocore.exceptions import BotoCoreError, ClientError

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.ci_wait import (
    parse_duration as _parse_duration,
)
from awscli.customizations.amplifygen3.app.utils import resolve_app_name
from awscli.customizations.amplifygen3.exceptions import (
    ConfigError,
    AmplifyError,
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.clients import create_aux_client
from awscli.customizations.amplifygen3.output import table_lines


# User-facing lowercase choices for ``--dns-type`` mapped to the wire's
# ``DnsManagementType`` enum.
DNS_TYPE_CHOICES = ('route53', 'manual', 'ns-delegation')
_DNS_TYPE_TO_ENUM = {
    'route53': 'ROUTE_53',
    'manual': 'MANUAL',
    'ns-delegation': 'NS_DELEGATION',
}

# ``CustomDomainName`` shape: length 4-64, lowercase DNS-compliant
# labels. The service does not accept wildcard domains (``*.example.com``).
_DOMAIN_PATTERN = re.compile(r'^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$')
_DOMAIN_MAX_LEN = 64

# Domain statuses that map to the ``error`` verify word / failed UX.
_FAILED_STATUSES = frozenset(
    {'CREATE_FAILED', 'UPDATE_FAILED', 'DELETE_FAILED'}
)

_APP_RESOLUTION_FAILURE_MESSAGE = (
    "Could not resolve app name. Pass --app, run from a "
    "directory with amplify.jsonc, or run 'aws amplifygen3 create' first."
)

# Matches a URI scheme prefix (e.g. ``https://``) so an already-prefixed
# ``--redirect-to`` value is left untouched.
_SCHEME_RE = re.compile(r'^[a-zA-Z][a-zA-Z0-9+.\-]*://')

# ``add`` polls GetDomainAssociation after create because the DNS records
# are usually generated a few seconds later and absent from the create
# response. Bounded so the command stays responsive.
_RECORDS_POLL_INITIAL_SECONDS = 1.0
_RECORDS_POLL_BACKOFF_FACTOR = 1.5
_RECORDS_POLL_MAX_SECONDS = 3.0
RECORDS_POLL_TIMEOUT_SECONDS = 15.0

# Alias ARN shape: arn:aws<partition>:amplifygen3:{region}:{account}:
#   app/{app}/environment/{env}/alias/{alias}
# Partition-safe.
_ALIAS_ARN_RE = re.compile(
    r'^arn:aws[a-z-]*:amplifygen3:[^:]*:[^:]*:'
    r'app/[^/]+/environment/(?P<env>[^/]+)/alias/[^/]+$'
)

# Default status code for a *new* redirect with no prior code to carry
# forward. ``StatusCode`` is @required on the wire, so a value is always
# sent. NOT the only accepted value -- 301/302/307/308 all round-trip --
# so an edit to an existing redirect must pass its current code or this
# default will silently downgrade/upgrade it.
_DEFAULT_REDIRECT_STATUS_CODE = '301'

# The ``--status-code`` vocabulary: bare HTTP codes, as the console shows
# them. The ``RedirectStatusCode`` wire enum spells each one with an
# ``HTTP_`` prefix (``HTTP_301``), so values are translated at the wire
# boundary by status_code_to_wire / status_code_from_wire.
REDIRECT_STATUS_CODE_CHOICES = ('301', '302', '307', '308')
_WIRE_STATUS_CODE_PREFIX = 'HTTP_'


def status_code_to_wire(status_code):
    """Return the ``RedirectStatusCode`` enum member for a CLI code."""
    if status_code is None:
        return None
    return f'{_WIRE_STATUS_CODE_PREFIX}{status_code_from_wire(status_code)}'


def status_code_from_wire(status_code):
    """Return the CLI spelling (``'301'``) of a wire ``StatusCode``.

    Idempotent, so a value already in CLI form passes through unchanged,
    and ``None`` stays ``None``.
    """
    if isinstance(status_code, str) and status_code.startswith(
        _WIRE_STATUS_CODE_PREFIX
    ):
        return status_code[len(_WIRE_STATUS_CODE_PREFIX) :]
    return status_code


def validate_domain_name(raw):
    """Validate and normalize the ``CustomDomainName`` shape locally.

    Returns the cleaned (lowercased, stripped) name. Raises
    :class:`ValidationError` before any service call, including for a
    wildcard domain, which the service does not support.
    """
    cleaned = (raw or '').strip().lower()
    if not cleaned:
        raise ValidationError("'' is not a valid domain name.")
    if cleaned.startswith('*.'):
        raise ValidationError(
            'Wildcard domains are not supported. Provide a specific '
            f"domain name instead of '{cleaned}'."
        )
    if len(cleaned) > _DOMAIN_MAX_LEN:
        raise ValidationError(
            f"'{cleaned}' exceeds the {_DOMAIN_MAX_LEN}-character "
            f"domain-name limit (got {len(cleaned)} chars)."
        )
    if not _DOMAIN_PATTERN.match(cleaned):
        raise ValidationError(f"'{cleaned}' is not a valid domain name.")
    return cleaned


def status_to_word(domain_status):
    """Map a wire ``DomainAssociationStatus`` to a short status word."""
    if domain_status == 'ACTIVE':
        return 'active'
    if domain_status in _FAILED_STATUSES:
        return 'error'
    if domain_status == 'DELETING':
        return 'deleting'
    return 'verifying'


def resolve_env_alias_arn(api, app_name, env):
    """Return the ARN of the ``Type == 'ENVIRONMENT'`` (leader) alias for
    ``env``. Raises :class:`AmplifyResourceNotFoundError` if none exists.
    """
    aliases = api.list_aliases(app_name, env)
    for alias in aliases:
        if alias.get('Type') == 'ENVIRONMENT':
            arn = alias.get('AliasArn')
            if arn:
                return arn
    raise AmplifyResourceNotFoundError(
        f"Could not resolve the environment alias for '{env}' in "
        f"app '{app_name}'."
    )


def parse_env_from_alias_arn(arn):
    """Return the ``{env}`` segment of an alias ARN, or ``None`` if it
    doesn't match. Used by ``list``/``get`` to show the environment.
    """
    match = _ALIAS_ARN_RE.match(arn or '')
    return match.group('env') if match else None


def build_routing(api, app_name, env, redirect_to, status_code=None):
    """Build the wire ``Routing`` union dict from the CLI flags.

    ``redirect_to`` wins and builds a ``redirect`` routing, using
    ``status_code`` or falling back to the default for a brand-new
    redirect. Otherwise builds an ``alias`` routing for the target
    environment's leader alias.
    """
    if redirect_to:
        target = with_scheme(redirect_to.strip())
        return {
            'redirect': {
                'TargetUrl': target,
                'StatusCode': status_code_to_wire(
                    status_code or _DEFAULT_REDIRECT_STATUS_CODE
                ),
            }
        }

    return {'alias': {'AliasArn': resolve_env_alias_arn(api, app_name, env)}}


def current_redirect(api, app_name, domain):
    """Return ``domain``'s current ``redirect`` routing member, or ``{}``
    if it serves an environment instead.

    Reads both ``TargetUrl`` and ``StatusCode`` from one call/snapshot,
    since the wire requires both together. Errors propagate rather than
    degrading to ``{}`` -- treating a failed read as "no redirect" could
    silently promote an existing 302 to a permanent 301.
    """
    association = api.get_domain_association(app_name, domain)
    routing = (association or {}).get('Routing') or {}
    return routing.get('redirect') or {}


def current_redirect_status_code(api, app_name, domain):
    """Return ``domain``'s current redirect ``StatusCode`` in CLI form
    (``'302'``), or ``None`` if it isn't redirecting. Thin wrapper over
    :func:`current_redirect`.
    """
    return status_code_from_wire(
        current_redirect(api, app_name, domain).get('StatusCode')
    )


_PROTOCOL_PREFIXES = ('https://', 'http://')


def strip_protocol(url):
    """Drop a leading ``https://`` / ``http://`` from ``url`` for display
    (the console renders bare hostnames; the wire always carries a scheme).
    """
    for prefix in _PROTOCOL_PREFIXES:
        if url.startswith(prefix):
            return url[len(prefix) :]
    return url


def with_scheme(url):
    """``url`` with ``https://`` when it carries no scheme: the inverse of
    :func:`strip_protocol`, for a bare host a flag or the service gives.
    """
    return url if _SCHEME_RE.match(url) else f'https://{url}'


def format_status_code_suffix(status_code):
    """Return ``' (302)'`` for a status code (wire or CLI form), or ``''``
    when there is none. Shared by ``get`` and ``edit`` so a redirect is
    annotated the same way in both.
    """
    return f' ({status_code_from_wire(status_code)})' if status_code else ''


def validate_redirect_target(api, app_name, target):
    """Verify ``target`` is an ``ACTIVE`` domain already in ``app_name``
    (you cannot redirect to a domain that isn't set up or serving yet).

    Raises :class:`AmplifyResourceNotFoundError` if ``target`` is not a
    domain in the app, or :class:`AmplifyResourceConflictError` if it
    exists but isn't active yet.
    """
    target_name = (target or '').strip().lower()
    match = None
    for domain in api.list_domain_associations(app_name):
        if (domain.get('DomainName') or '').strip().lower() == target_name:
            match = domain
            break
    if match is None:
        raise AmplifyResourceNotFoundError(
            f"Redirect target '{target}' is not a domain in app "
            f"'{app_name}'. Add it first with 'aws amplifygen3 domain add "
            f"{target}', then retry."
        )
    if match.get('DomainStatus') != 'ACTIVE':
        raise AmplifyResourceConflictError(
            f"Redirect target '{target}' is not active (status: "
            f"{status_to_word(match.get('DomainStatus'))}). A redirect "
            f"target must be an active domain."
        )


def redirect_target_host(target_url):
    """Return the bare, lowercased host of a redirect ``TargetUrl``.

    ``TargetUrl`` may carry a path/query (e.g. ``.../landing``), so the
    host is parsed out via :func:`urllib.parse.urlsplit` rather than
    just stripping the scheme, keeping the comparison robust to those
    shapes. A schemeless input is given one first since ``urlsplit``
    needs it to parse the host correctly. Returns ``''`` if unparseable.
    """
    raw = (target_url or '').strip()
    if not raw:
        return ''
    return urlsplit(with_scheme(raw)).hostname or ''


def find_redirect_dependents(api, app_name, domain):
    """Return every domain in ``app_name`` that redirects to ``domain``.

    The inverse of :func:`validate_redirect_target`: walks the app's
    domains and matches each one's redirect target host (via
    :func:`redirect_target_host`) against ``domain``, case-insensitively
    and ignoring scheme/path. ``domain`` itself is excluded.

    Used by ``domain remove`` to find (and cascade-delete) domains that
    would otherwise be left redirecting to a target that no longer
    resolves. Propagates :class:`AmplifyError` on a listing failure
    rather than degrading to "no dependents" -- a cascade check that
    can't vouch for itself must not be silently skipped.
    """
    target_name = (domain or '').strip().lower()
    dependents = []
    for candidate in api.list_domain_associations(app_name):
        candidate_name = (candidate.get('DomainName') or '').strip().lower()
        if candidate_name == target_name:
            continue
        redirect = (candidate.get('Routing') or {}).get('redirect') or {}
        if redirect_target_host(redirect.get('TargetUrl')) == target_name:
            dependents.append(candidate)
    return dependents


def resolve_dns_type(
    parsed_dns_type, domain, session, region, parsed_globals=None
):
    """Resolve the ``DnsManagementType`` to send on the wire.

    An explicit ``--dns-type`` is mapped straight through. Otherwise
    auto-detects via a Route 53 walk-up: the most-specific matching
    public hosted zone wins ``ROUTE_53``, else ``MANUAL``.
    ``NS_DELEGATION`` is never auto-selected. Best-effort: a failed
    Route 53 lookup falls back to ``MANUAL`` rather than raising.
    """
    if parsed_dns_type:
        return _DNS_TYPE_TO_ENUM[parsed_dns_type]

    # NOTE: the client-side Route 53 walk-up below is provisional and
    # may change (e.g. move server-side).
    lookup = domain.strip('.').lower()
    try:
        zone_names = _list_public_hosted_zone_names(
            session, region, parsed_globals
        )
    except (BotoCoreError, ClientError):
        return 'MANUAL'

    best = ''
    for name in zone_names:
        zone = name.rstrip('.').lower()
        if not zone:
            continue
        if lookup == zone or lookup.endswith('.' + zone):
            if len(zone) > len(best):
                best = zone
    return 'ROUTE_53' if best else 'MANUAL'


def _list_public_hosted_zone_names(session, region, parsed_globals=None):
    """Return the names of every public (non-private) Route 53 hosted
    zone, paginating through ``list_hosted_zones``.
    """
    client = create_aux_client(
        session, 'route53', parsed_globals, region_name=region
    )
    names = []
    kwargs = {}
    while True:
        page = client.list_hosted_zones(**kwargs)
        for zone in page.get('HostedZones', []):
            config = zone.get('Config') or {}
            if config.get('PrivateZone'):
                continue
            names.append(zone.get('Name', ''))
        if page.get('IsTruncated') and page.get('NextMarker'):
            kwargs = {'Marker': page['NextMarker']}
        else:
            break
    return names


def render_dns_records(response):
    """Render a wire response's ``DnsRecords`` as a copy-paste block.

    Non-nameserver records render as an aligned TYPE/NAME/VALUE table;
    ``NAMESERVER_DELEGATION`` records render as a plain list with
    registrar instructions. Returns ``''`` for an empty/absent list.
    """
    records = (response or {}).get('DnsRecords') or []
    if not records:
        return ''

    ns_records = [
        r for r in records if r.get('Purpose') == 'NAMESERVER_DELEGATION'
    ]
    table_records = [
        r for r in records if r.get('Purpose') != 'NAMESERVER_DELEGATION'
    ]

    sections = []
    if table_records:
        sections.append(_render_record_table(table_records))
    if ns_records:
        is_active = (response or {}).get('DomainStatus') == 'ACTIVE'
        sections.append(_render_nameserver_list(ns_records, is_active))
    return '\n\n'.join(section for section in sections if section)


def _render_record_table(records):
    """Return the aligned ``TYPE/NAME/VALUE`` table for ``records``."""
    return '\n'.join(
        table_lines(
            ('TYPE', 'NAME', 'VALUE'),
            [
                (r.get('Type', ''), r.get('Name', ''), r.get('Value', ''))
                for r in records
            ],
        )
    )


def _render_nameserver_list(records, is_active=False):
    """Return the registrar nameserver list for delegation records.

    Header is an action item ("configure these") while still delegating,
    and a verification hint once the domain is already ``ACTIVE``.
    """
    if is_active:
        header = (
            'Verify NS records in your domain registrar match these records.'
        )
    else:
        header = (
            'Configure the following nameservers at your domain registrar:'
        )
    lines = [header, '']
    for record in records:
        lines.append(f"  {record.get('Value', '')}")
    return '\n'.join(lines)


def poll_for_dns_records(
    api, app_name, domain, timeout_seconds=RECORDS_POLL_TIMEOUT_SECONDS
):
    """Poll ``GetDomainAssociation`` until its ``DnsRecords`` are
    populated, so ``add`` can print them without a follow-up ``get``.

    Best-effort and bounded: returns the records as soon as non-empty,
    or ``[]`` once ``timeout_seconds`` elapses. Errors are treated as
    transient and retried until the deadline -- the create already
    succeeded, so a failed read here must never fail the command.
    """
    deadline = time.monotonic() + timeout_seconds
    interval = _RECORDS_POLL_INITIAL_SECONDS
    while time.monotonic() < deadline:
        # Sleep first: the caller only polls when the create response had
        # no records, so an immediate re-read would almost always be empty.
        time.sleep(interval)
        try:
            response = api.get_domain_association(app_name, domain)
        except AmplifyError:
            # Throttling, a transport blip, or a read-after-write miss on
            # the just-created association. Retry until the deadline.
            response = {}
        records = response.get('DnsRecords') or []
        if records:
            return records
        interval = min(
            interval * _RECORDS_POLL_BACKOFF_FACTOR, _RECORDS_POLL_MAX_SECONDS
        )
    return []


def parse_duration(value):
    """Parse a ``<int>{s|m|h}`` duration string into seconds.

    Re-exported from :mod:`ci_wait` so every ``--timeout`` in the
    customization shares one grammar; callers/tests import it from here.
    Raises :class:`ValidationError` on an unparseable value.
    """
    return _parse_duration(value)


def _resolve_app_or_exit(parsed_args):
    """Resolve the app name or raise :class:`ConfigError`.

    Single defaulting site so every leaf picks up the same fallback
    message. Mirrors ``env/utils._resolve_app_or_exit``.
    """
    app_arg = getattr(parsed_args, 'app', None)
    config = getattr(parsed_args, 'config', None) or 'amplify.jsonc'
    try:
        resolved = resolve_app_name(app_arg, config)
    except AmplifyError as e:
        raise ConfigError(_APP_RESOLUTION_FAILURE_MESSAGE) from e
    if not resolved:
        raise ConfigError(_APP_RESOLUTION_FAILURE_MESSAGE)
    return resolved


def _build_domain_arg(help_text):
    """Return the positional ``<domain>`` arg-table fragment.

    The domain is a required positional, but argparse rejects
    ``required`` on a positional, so it is flagged for the docs to show
    [required] like other commands' required arguments.
    """
    arg_table = OrderedDict()
    arg_table['domain'] = CustomArgument(
        name='domain',
        positional_arg=True,
        cli_type_name='string',
        help_text=help_text,
    )
    arg_table['domain']._DOCUMENT_AS_REQUIRED = True
    return arg_table


def _build_status_code_arg(help_text):
    """Return the shared ``--status-code`` arg-table fragment.

    ``choices`` is built from :data:`REDIRECT_STATUS_CODE_CHOICES`, the
    same tuple used for help text, so the two can't drift apart.
    """
    arg_table = OrderedDict()
    arg_table['status-code'] = CustomArgument(
        name='status-code',
        help_text=(
            'HTTP status code of the redirect: '
            + ', '.join(REDIRECT_STATUS_CODE_CHOICES[:-1])
            + ', or '
            + REDIRECT_STATUS_CODE_CHOICES[-1]
            + '. '
            + help_text
        ),
        choices=list(REDIRECT_STATUS_CODE_CHOICES),
        default=None,
        required=False,
    )
    return arg_table


def _build_app_config_args():
    """Return the shared ``-a``/``--app`` and ``-c``/``--config``
    arg-table fragment used by every leaf.
    """
    arg_table = OrderedDict()
    arg_table['app'] = _ShortAliasArgument(
        name='app',
        short_name='-a',
        required=False,
        help_text=(
            'App name. If omitted, the name is read from the config '
            'file (amplify.jsonc by default, see --config), then '
            'package.json in the current directory, then the current '
            'directory name. Shorthand: -a.'
        ),
    )
    arg_table['config'] = _ShortAliasArgument(
        name='config',
        short_name='-c',
        required=False,
        help_text=(
            'Path to the configuration file to read the app name from '
            'when --app is not passed. Defaults to amplify.jsonc in the '
            'current directory. Shorthand: -c.'
        ),
    )
    return arg_table
