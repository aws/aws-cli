# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import contextlib
import dataclasses
import datetime
import hashlib
import json
import re
import secrets
import socket
import urllib.parse

PROTOCOL_VERSION = 1
VERSION = '0.0.0-mock'
MAX_LINE_BYTES = 1024 * 1024

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
DOMAIN_ERROR = -32000
# What credsd refuses while the caller's configuration doesn't
# validate. credential/describe is one too, which the fake doesn't have.
CONFIG_CHECKED_METHODS = (
    'credential/get',
    'credential/list',
    'credential/tag',
)

LOGIN_METHOD = 'credential/login'
# Sign-In's client for --remote, which the credential daemon sends in the
# authorize URL.
CROSS_DEVICE = urllib.parse.quote(
    'arn:aws:signin:::devtools/cross-device', safe=''
)
# Methods that can send progress notifications and wait for answers.
SIGN_IN_METHODS = ('credential/bootstrap', LOGIN_METHOD)
DEFAULT_MFA_DURATION = 12 * 3600
# Real credsd's CALLBACK_PORT_MIN (oauth/callback.rs).
AWS_LOGIN_MIN_CALLBACK_PORT = 1024
# Access key IDs the fake's STS doesn't recognize: credential/get refuses
# them with PROVIDER_REFUSED and STS's message.
UNRECOGNIZED_KEY_PREFIX = 'AKIAINVALID'
# STS's refusal of an MFA code, in its own words: credsd sends the
# provider's text without its category (dispatch.rs provider_failure).
WRONG_MFA_CODE_MESSAGE = (
    'MultiFactorAuthentication failed with invalid MFA one time pass code.'
)
# credsd's text when STS refuses GetCallerIdentity after an aws login
# sign-in (aws_login.rs caller_identity), before STS's message.
CALLER_UNCONFIRMED = (
    'sign-in completed but STS could not confirm who signed in; nothing '
    'was saved: '
)
# The kind credential/list sends for every credential the CLI uses.
MATERIAL_KIND = 'session_credentials'

# credential/import's statuses and skip reason, in credsd's words
# (credsd-core rpc/methods.rs ImportStatus, import.rs decide).
IMPORT_IMPORTED = 'imported'
IMPORT_SKIPPED = 'skipped'
ALREADY_EXISTS = 'a credential with this name already exists'
# The credential daemon's source of each credential the CLI uses. The fake
# keeps it as Credential.kind, and list rows carry it as source.
KIND_LOGIN = 'aws_login'
# The aws login identity field for the account's home region (a working
# name: the credential daemon doesn't return one yet).
LOGIN_HOME_REGION = 'home_region'
# The aws login provider field for the OIDC prompt, and the values it
# takes: "create" opens account creation (aws signup).
LOGIN_PROMPT = 'prompt'
LOGIN_PROMPTS = ('create',)
PROMPT_OVER_EXISTING = 'prompt_over_existing_credential'
KIND_IAM_USER = 'aws_iam_user'
KIND_SSO = 'aws_idc_sso'
PROVIDER_KINDS = {
    'aws_iam_user': KIND_IAM_USER,
    'aws_login': KIND_LOGIN,
    'aws_idc_sso': KIND_SSO,
}

# credsd's SessionStatus values, as credential/list sends them. Only an active
# or expiring credential is usable.
ACTIVE = 'active'
EXPIRING = 'expiring'
EXPIRED = 'expired'
SIGN_IN_REQUIRED = 'sign_in_required'
NO_SESSION = 'no_session'
CORRUPT = 'corrupt'
UNREADABLE = 'unreadable'
DECRYPT_FAILED = 'decrypt_failed'
UNKNOWN = 'unknown'
STATUSES = (
    ACTIVE,
    EXPIRING,
    EXPIRED,
    SIGN_IN_REQUIRED,
    NO_SESSION,
    CORRUPT,
    UNREADABLE,
    DECRYPT_FAILED,
    UNKNOWN,
)
USABLE_STATUSES = (ACTIVE, EXPIRING)
# The sources credential/logout signs out.
SIGN_IN_SOURCES = (KIND_LOGIN, KIND_SSO, 'aws_web_identity')
# credential/logout's provider values.
SSO_LOGOUT_ENDED = 'ended'
SSO_LOGOUT_TOKEN_REJECTED = 'token_rejected'
SSO_LOGOUT_FAILED = 'failed'
LOGOUT_LOCAL_ONLY = 'local_only'
LOGOUT_NONE = 'none'
SSO_LOGOUT_OUTCOMES = (
    SSO_LOGOUT_ENDED,
    SSO_LOGOUT_TOKEN_REJECTED,
    SSO_LOGOUT_FAILED,
)
# The start URL a failed SSO logout names for a seeded SSO credential,
# which has none of its own.
DEFAULT_START_URL = 'https://d-1234567890.awsapps.com/start'
# set_sso_logout's default: the session's own end.
_SESSION_END = object()

DEFAULT_ACCOUNT_ID = '123456789012'
DEFAULT_PRINCIPAL = (
    f'arn:aws:sts::{DEFAULT_ACCOUNT_ID}:assumed-role/Admin/alice'
)
DEFAULT_IAM_USER_PRINCIPAL = f'arn:aws:iam::{DEFAULT_ACCOUNT_ID}:user/alice'
DEFAULT_ROLES = (
    {
        'account_id': '123456789012',
        'account_name': 'dev',
        'role_name': 'Admin',
    },
    {
        'account_id': '123456789012',
        'account_name': 'dev',
        'role_name': 'ReadOnly',
    },
    {
        'account_id': '555555555555',
        'account_name': 'prod',
        'role_name': 'ReadOnly',
    },
)

_NAME_RE = re.compile(r'^(?!\.)[A-Za-z0-9._-]{1,64}$')
# credsd's credential tag rules (credsd-core tags.rs).
_TAG_KEY_RE = re.compile(r'[a-z0-9][a-z0-9._-]{0,62}')
_TAG_VALUE_RE = re.compile(r'[\x20-\x7e]{0,256}')
MAX_TAGS = 32
_FOLD = str.maketrans(
    'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'
)
_NAME_PREFIX_RE = re.compile(r'^(?!\.)[A-Za-z0-9._-]{1,32}$')
_DISALLOWED_NAME_CHARACTER = re.compile(r'[^A-Za-z0-9._-]')
NAME_MAX_LENGTH = 64
_NAME_HASH_LENGTH = 8
_BASE64_RE = re.compile(r'[A-Za-z0-9+/]*|[A-Za-z0-9_-]*')
_SECRET_FIELDS = frozenset(
    [
        'access_key_id',
        'secret_access_key',
        'session_token',
        'token',
        'selection',
        'refresh_token',
    ]
)
_PARAMS = {
    'system/health': (),
    'credential/list': ('tags',),
    'credential/get': (
        'credential',
        'account_id',
        'role_name',
        'request_id',
    ),
    'credential/import': (
        'credential',
        'access_key_id',
        'secret_access_key',
        'region',
    ),
    'credential/logout': ('credential',),
    'credential/remove': ('credential',),
    'credential/bootstrap': (
        'credential',
        'name_prefix',
        'provider',
        'creator',
        'tags',
    ),
    'credential/tag': ('credential', 'set', 'unset'),
    'credential/accounts': ('credential',),
    'credential/roles': ('credential', 'account_id'),
    'credential/bootstrap/respond': ('selection',),
    LOGIN_METHOD: ('credential',),
}
_PROVIDER_PARAMS = {
    KIND_LOGIN: ('type', 'region', 'remote', 'callback_port', LOGIN_PROMPT),
    KIND_SSO: (
        'type',
        'start_url',
        'sso_region',
        'remote',
        'callback_port',
        'account_id',
        'role_name',
        'allowed_roles',
    ),
    KIND_IAM_USER: (
        'type',
        'access_key_id',
        'secret_access_key',
        'region',
        'mfa_serial',
        'duration_seconds',
    ),
}


class RpcError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data

    def to_dict(self):
        error = {'code': self.code, 'message': self.message}
        if self.data is not None:
            error['data'] = self.data
        return error


class DomainError(RpcError):
    """A credential daemon domain error: code -32000 with ``data.code``."""

    def __init__(self, data_code, message, **data):
        super().__init__(DOMAIN_ERROR, message, dict(data, code=data_code))


class InvalidParams(RpcError):
    def __init__(self, message):
        super().__init__(INVALID_PARAMS, message)


def prompt_over_existing_error(name):
    """credsd's refusal of a prompt on a credential that already exists,
    before the sign-in starts."""
    return DomainError(
        'VALIDATION_ERROR',
        f"credential '{name}' already exists, so this bootstrap cannot ask "
        'for account creation: it would create an account and only then '
        'ask for approval to move the credential to it. Nothing was '
        'started. Bootstrap with name_prefix to create an account under a '
        'new credential, or omit prompt to sign in again.',
        reason=PROMPT_OVER_EXISTING,
    )


@contextlib.contextmanager
def after_account_creation(provider, account=None):
    """Add credsd's account-created note to a refusal raised inside, for a
    ``provider`` with prompt "create": naming ``account``, else a hedge."""
    try:
        yield
    except RpcError as e:
        if provider.get(LOGIN_PROMPT) != 'create':
            raise
        if account is not None:
            note = (
                f'AWS account {account} was created by this sign-in and '
                'credsd stored nothing for it; re-running this bootstrap '
                'creates another account. Re-run without prompt to store '
                'the account that now exists.'
            )
            data = dict(e.data or {}, account_created=account)
        else:
            note = (
                'This sign-in asked Sign-In for account creation and credsd '
                'cannot tell whether an account was created; credsd stored '
                'nothing. Check for a new AWS account before re-running '
                'with prompt, which asks for another.'
            )
            data = e.data
        message = f"{e.message.rstrip('.')}. {note}"
        raise RpcError(e.code, message, data) from e


@dataclasses.dataclass
class Credential:
    name: str
    kind: str
    principal: str = None
    account_id: str = None
    status: str = ACTIVE
    session_expires_at: datetime.datetime = None
    provider: dict = dataclasses.field(default_factory=dict)
    # What the credential daemon seals. Nothing here leaves the fake.
    secrets: dict = dataclasses.field(default_factory=dict, repr=False)
    # The MFA device stored at import, and the MFA session it started.
    mfa_serial: str = None
    mfa_duration: int = DEFAULT_MFA_DURATION
    mfa_expires_at: datetime.datetime = None
    tags: dict = dataclasses.field(default_factory=dict)

    def current_status(self, now):
        if self.status in USABLE_STATUSES and (
            self.session_expires_at is not None
            and now >= self.session_expires_at
        ):
            return EXPIRED
        return self.status

    def describe(self, now):
        row = {
            'credential': self.name,
            'kind': MATERIAL_KIND,
            'source': self.kind,
            'status': self.current_status(now),
            'tags': dict(self.tags),
        }
        return row


def _check_params(method, params):
    unknown = set(params) - set(_PARAMS[method])
    if unknown:
        raise InvalidParams(f'Unknown params for {method}: {sorted(unknown)}')


def _tag_error(name, detail):
    if name is None:
        return InvalidParams(detail)
    return InvalidParams(f"credential '{name}': {detail}")


def _fold_tag_keys(tags, name=None):
    """``tags`` with each key folded to lowercase (``A-Z`` only), as
    credsd does. Two spellings of one key are refused."""
    if not isinstance(tags, dict):
        raise _tag_error(name, 'tags must be an object')
    folded = {}
    spelled = {}
    for key, value in tags.items():
        low = key.translate(_FOLD)
        if low in spelled:
            raise _tag_error(
                name,
                f'tag keys {spelled[low]!r} and {key!r} are the same key '
                'once folded to lowercase',
            )
        spelled[low] = key
        folded[low] = value
    return folded


def _check_tag_key(key, name=None):
    if not _TAG_KEY_RE.fullmatch(key):
        raise _tag_error(
            name,
            f'tag key {key!r} must be 1-63 of a-z 0-9 . _ - starting with '
            'a-z or 0-9',
        )


def _check_tag_value(key, value, name=None):
    # Never echoes the value, as credsd doesn't.
    if not isinstance(value, str) or not _TAG_VALUE_RE.fullmatch(value):
        raise _tag_error(
            name,
            f'tag {key!r} value must be at most 256 bytes of printable ASCII',
        )


def _checked_tags(tags, name=None):
    """A credential's tags, folded and checked as credsd does."""
    tags = _fold_tag_keys(tags, name)
    if len(tags) > MAX_TAGS:
        raise _tag_error(name, f'{len(tags)} tags; the maximum is {MAX_TAGS}')
    for key, value in tags.items():
        _check_tag_key(key, name)
        _check_tag_value(key, value, name)
    return tags


def _tag_filter(wanted):
    """A credential/list ``tags`` filter, folded and checked. A ``null``
    value needs only the key."""
    if wanted is None:
        return {}
    wanted = _fold_tag_keys(wanted)
    for key, value in wanted.items():
        _check_tag_key(key)
        if value is not None:
            _check_tag_value(key, value)
    return wanted


def _tags_match(tags, wanted):
    return all(
        key in tags and (value is None or tags[key] == value)
        for key, value in wanted.items()
    )


def _require_str(params, key):
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise InvalidParams(f'{key} must be a non-empty string')
    return value


def _require_region(params):
    # credsd's words for a missing region; any string is a region to it.
    if 'region' not in params:
        raise InvalidParams('missing field `region`')
    if not isinstance(params['region'], str):
        raise InvalidParams('region must be a string')


def _callback_port(provider):
    port = provider.get('callback_port', 0)
    if isinstance(port, bool) or not isinstance(port, int):
        raise InvalidParams('callback_port must be an integer')
    if 'callback_port' in provider and not 1 <= port <= 65535:
        raise InvalidParams('callback_port must be between 1 and 65535')
    return port


# The SSO settings credsd stores; ``remote`` and ``callback_port`` aren't.
SSO_STORED_SETTINGS = (
    'start_url',
    'sso_region',
    'account_id',
    'role_name',
    'allowed_roles',
)
AUTH_CODE_REFUSED = 'auth_code_refused'
REDIRECT_TIMEOUT = 'redirect_timeout'
_ACCOUNT_ID_RE = re.compile(r'[0-9]{12}')
_ROLE_NAME_RE = re.compile(r'[A-Za-z0-9+=,.@_-]{1,64}')


def _sso_flow(provider):
    """Validate the SSO provider's ``remote`` and callback port."""
    remote = provider.get('remote', False)
    if not isinstance(remote, bool):
        raise InvalidParams('remote must be a boolean')
    if provider.get('callback_port') is None:
        return remote, 0
    if remote:
        raise InvalidParams(
            'remote and callback_port cannot be used together: the '
            'device-code flow binds no listener'
        )
    port = _callback_port(provider)
    if port < AWS_LOGIN_MIN_CALLBACK_PORT:
        raise InvalidParams(
            f'callback_port must be {AWS_LOGIN_MIN_CALLBACK_PORT}\u201365535; '
            'omit the field for an ephemeral port'
        )
    return remote, port


def _check_account_id(account_id):
    if not isinstance(account_id, str) or not _ACCOUNT_ID_RE.fullmatch(
        account_id
    ):
        raise InvalidParams('account_id must be twelve ASCII digits')


def _check_role_name(role_name):
    if not isinstance(role_name, str) or not _ROLE_NAME_RE.fullmatch(
        role_name
    ):
        raise InvalidParams('role_name is not a valid IAM role name')


def _allowed_roles(provider):
    """Validate the provider's ``allowed_roles``."""
    if 'allowed_roles' not in provider:
        return
    pairs = provider['allowed_roles']
    if not isinstance(pairs, list):
        raise InvalidParams('allowed_roles must be a list')
    for pair in pairs:
        if not isinstance(pair, dict) or set(pair) != {
            'account_id',
            'role_name',
        }:
            raise InvalidParams(
                'allowed_roles entries must have account_id and role_name'
            )
        _check_account_id(pair['account_id'])
        _check_role_name(pair['role_name'])


def _check_bootstrap_pair(provider):
    """Validate an SSO bootstrap's ``account_id`` and ``role_name``."""
    account_id = provider.get('account_id')
    role_name = provider.get('role_name')
    if account_id is not None:
        _check_account_id(account_id)
    if role_name is not None:
        _check_role_name(role_name)
    if (account_id is None) != (role_name is None):
        raise InvalidParams(
            'aws_idc_sso needs both account_id and role_name, or neither'
        )


def _requested_sso_settings(provider, stored):
    """The SSO settings a sign-in stores, from the provider over ``stored``."""
    stored = stored or {}
    settings = {}
    for key in SSO_STORED_SETTINGS:
        if provider.get(key) is not None:
            settings[key] = provider[key]
        else:
            settings[key] = stored.get(key)
    if settings['allowed_roles'] is None:
        settings['allowed_roles'] = []
    settings['allowed_roles'] = _kept_allowed_roles(
        settings['allowed_roles'],
        settings['account_id'],
        settings['role_name'],
    )
    return settings


def _kept_allowed_roles(pairs, account_id, role_name):
    """``pairs`` less the pair the credential is served for, which credsd
    never stores in its own allowed list."""
    return [
        pair
        for pair in pairs
        if (pair.get('account_id'), pair.get('role_name'))
        != (account_id, role_name)
    ]


def _is_sso_reauth(settings, stored):
    """As credsd's gate: all settings equal; ``allowed_roles`` only if it
    doesn't grow."""
    for key in SSO_STORED_SETTINGS:
        if key != 'allowed_roles' and settings[key] != stored[key]:
            return False

    def pairs(settings):
        return {
            (pair.get('account_id'), pair.get('role_name'))
            for pair in settings['allowed_roles']
        }

    return pairs(settings) <= pairs(stored)


def _aws_login_callback_port(provider):
    # Real credsd's range and words for aws-login (bootstrap.rs, 066082d).
    port = provider.get('callback_port')
    if (
        isinstance(port, int)
        and not isinstance(port, bool)
        and not AWS_LOGIN_MIN_CALLBACK_PORT <= port <= 65535
    ):
        raise InvalidParams(
            f'callback_port must be {AWS_LOGIN_MIN_CALLBACK_PORT}\u201365535; '
            f'omit the field for an ephemeral port'
        )
    return _callback_port(provider)


def _is_base64(text):
    # The credential daemon takes the standard or URL-safe alphabet, padded or
    # not.
    body = text.rstrip('=')
    if len(body) % 4 == 1:
        return False
    return _BASE64_RE.fullmatch(body) is not None


def _port_in_use(port, error):
    # credsd's words for both sign-ins (oauth/callback.rs), with no
    # data.reason.
    return DomainError(
        'PROVIDER_UNAVAILABLE',
        f'could not bind callback port {port}: {error.strerror}',
    )


@contextlib.contextmanager
def _redirect_listener(port):
    """Listen on 127.0.0.1 for the browser's redirect, and yield the port."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        try:
            listener.bind(('127.0.0.1', port))
        except OSError as e:
            raise _port_in_use(port, e)
        listener.listen(1)
        yield listener.getsockname()[1]
    finally:
        listener.close()


def _reauth_detail(credential):
    # credsd's ReauthInput: a code for keys with an MFA device, else the
    # browser.
    if credential.kind == KIND_IAM_USER and credential.mfa_serial:
        return f'enter your MFA code for {credential.mfa_serial}'
    return 'complete SSO sign-in in a browser'


def _reauth_required(name, detail):
    """credsd's REAUTH_REQUIRED for a credential: its message, and
    ``credential`` and ``remediation`` in ``data``. credsd says "complete SSO
    sign-in in a browser" for every sign-in source, aws login included."""
    return DomainError(
        'REAUTH_REQUIRED',
        f"credential '{name}' requires re-authentication ({detail})",
        credential=name,
        remediation=f'creds login --credential {name}',
    )


def _not_found():
    """credsd's CREDENTIAL_NOT_FOUND: the same message whatever the name."""
    return DomainError('CREDENTIAL_NOT_FOUND', 'credential not found')


def _require_name(params, key='name'):
    name = params.get(key)
    _validate_name(name)
    return name


def _validate_name(name):
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise InvalidParams(
            f'Invalid credential name {name!r}: use up to 64 of '
            f'A-Z a-z 0-9 . _ - and don\'t start with "."'
        )


def identity_credential_name(prefix, principal):
    """The name the credential daemon gives a ``name_prefix`` aws-login
    credential, as credsd's ``name_under`` and ``normalize_name`` do.

    ``login.`` and ``arn:aws:sts::111111111111:assumed-role/Admin/alice`` give
    ``login.111111111111-role-Admin``, whatever the session. An IAM user
    gives ``login.<account>-user-<user name>`` and the root user
    ``login.<account>-root``. A name with characters the credential daemon
    doesn't take, or longer than 64, is cleaned up.
    """
    identity = identity_record(principal)
    kind = identity['kind']
    account = identity['account']
    if kind == 'role':
        raw = f'{prefix}{account}-role-{identity["name"]}'
    elif kind == 'user':
        raw = f'{prefix}{account}-user-{identity["name"].rsplit("/", 1)[-1]}'
    elif kind == 'root':
        raw = f'{prefix}{account}-root'
    else:
        raw = f'{prefix}{principal}'
    if _NAME_RE.match(raw):
        return raw
    converted = _DISALLOWED_NAME_CHARACTER.sub('-', raw)
    converted = converted[: NAME_MAX_LENGTH - _NAME_HASH_LENGTH - 1]
    converted = converted.lstrip('.')
    digest = hashlib.sha256(raw.encode('utf-8')).hexdigest()
    return f'{converted}-{digest[:_NAME_HASH_LENGTH]}'


def identity_record(principal):
    """The identity credsd records for an aws login sign-in, from the
    caller ARN.

    A role ARN gives ``kind`` ``role`` with the role and session names, an
    IAM user ``user`` with the user's path and name, and the root user
    ``root``. credsd refuses any other ARN; the fake keeps it, with an
    empty ``kind``.
    """
    identity = {
        'arn': principal,
        'partition': '',
        'account': '',
        'kind': '',
        'name': '',
        'session': '',
    }
    parts = principal.split(':', 5) if isinstance(principal, str) else []
    if len(parts) != 6 or parts[0] != 'arn':
        return identity
    _, partition, service, _, account, resource = parts
    identity['partition'] = partition
    identity['account'] = account
    if service == 'sts' and resource.startswith('assumed-role/'):
        role, _, session = resource[len('assumed-role/') :].partition('/')
        if role and session:
            identity.update(kind='role', name=role, session=session)
    elif service == 'iam' and resource.startswith('user/'):
        name = resource[len('user/') :]
        if name:
            identity.update(kind='user', name=name)
    elif service == 'iam' and resource == 'root':
        identity['kind'] = 'root'
    return identity


def principal_of(principal):
    """The principal credsd compares for an aws login sign-in: partition,
    account, kind and role or user name, without the session. None for no
    principal, or one credsd can't read."""
    identity = identity_record(principal)
    if not identity['kind']:
        return None
    return tuple(
        identity[key] for key in ('partition', 'account', 'kind', 'name')
    )


def _iam_user_settings(fields):
    """The settings credsd compares for an aws_iam_user replace. One left
    out is none, not the stored value."""
    return {
        key: fields.get(key)
        for key in ('region', 'mfa_serial', 'duration_seconds')
    }


def _same_iam_user_settings(credential, settings):
    """credsd's ``same_provider_source`` for aws_iam_user."""
    return credential.kind == KIND_IAM_USER and credential.provider == settings


def _same_principal(credential, principal):
    """Whether STS names the principal ``credential`` records. One with no
    record (in the fake, no principal) never matches."""
    recorded = principal_of(credential.principal)
    return recorded is not None and recorded == principal_of(principal)


def _same_login_source(credential, region):
    """Whether ``credential`` is an aws login session in ``region``, as
    credsd's ``same_provider_source``. A seeded one has no region, and
    counts as any."""
    if credential.kind != KIND_LOGIN:
        return False
    stored = (credential.provider or {}).get('region')
    return stored is None or region is None or stored == region


def _identity_digest(params_digest, recorded, current):
    """What an identity-change approval is bound to, as credsd's
    ``identity_bound_digest``: the params, the principal on record (or
    none) and the one that signed in."""
    text = json.dumps(
        ['aws-login-identity', params_digest, recorded, current],
        separators=(',', ':'),
    )
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _who(principal):
    identity = identity_record(principal)
    return (
        f'{identity["kind"]} {identity["name"]} in account '
        f'{identity["account"]} ({identity["partition"]})'
    )


# credsd's remediation for a bootstrap its gate holds; {id} is the request.
# The region both targets seed a credential with.
SEED_REGION = 'us-west-2'
RERUN_AFTER_APPROVAL = (
    'sudo creds request approve {id}, then re-run the same bootstrap'
)


def _describe_identity_change(name, kind, recorded, principal):
    """credsd's ``describe_identity_change`` challenge text. ``kind`` is
    the provider as ``_provider_kind`` names it."""
    if principal_of(recorded) is None:
        was = 'it has no identity on record'
    else:
        was = f'it was for {_who(recorded)}'
    return (
        f"replace existing credential '{name}' with a new {kind} for "
        f'{_who(principal)}; {was}'
    )


def _identity_change_remediation(recorded):
    """credsd's remediation for a held identity change: why nothing was
    saved, then how to approve it."""
    if principal_of(recorded) is None:
        return (
            'the credential has no identity on record yet, so nothing was '
            f'saved. {RERUN_AFTER_APPROVAL}'
        )
    return (
        'the new credential is for a different account, user or role than '
        f'the one on record, so nothing was saved. {RERUN_AFTER_APPROVAL} '
        'with a credential for the same account, user or role'
    )


def _describe_overwrite(name, kind, sso_change=''):
    """credsd's ``describe_overwrite`` challenge text."""
    return (
        f"replace existing credential '{name}' (source and sealed "
        f'material) with a new {kind}{sso_change}'
    )


def _provider_kind(kind, provider, settings=None):
    """The provider as credsd's ``provider_kind`` names it in a challenge.
    ``settings`` are the SSO settings the sign-in runs on."""
    if kind == KIND_IAM_USER:
        return f'iam-user (access key {provider["access_key_id"]})'
    if kind == KIND_LOGIN:
        return f'aws-login (region {provider["region"]})'

    def chosen(value):
        return value or 'chosen at sign-in'

    also = ''.join(
        f'; also allowing account {pair["account_id"]}, role '
        f'{pair["role_name"]}'
        for pair in settings['allowed_roles']
    )
    return (
        f'aws-idc-sso ({settings["start_url"]} \u2192 account '
        f'{chosen(settings["account_id"])}, role '
        f'{chosen(settings["role_name"])}{also})'
    )


def _describe_sso_change(old, new):
    """credsd's ``describe_sso_change``: what an SSO sign-in over an SSO
    credential changes, and what it keeps."""
    clauses = [
        f'change {key} from {old[key] or ""} to {new[key] or ""}'
        for key in ('start_url', 'sso_region', 'account_id', 'role_name')
        if old[key] != new[key]
    ]
    if old['allowed_roles'] != new['allowed_roles']:
        clauses.append(
            'change allowed_roles from '
            f'{_role_pairs(old["allowed_roles"])} to '
            f'{_role_pairs(new["allowed_roles"])}'
        )
    if not clauses:
        return ''
    kept = []
    if (
        old['start_url'] != new['start_url']
        or old['sso_region'] != new['sso_region']
    ):
        same_account = old['account_id'] == new['account_id']
        same_role = old['role_name'] == new['role_name']
        if same_account and same_role:
            kept.append(f'account {old["account_id"]} role {old["role_name"]}')
        elif same_account:
            kept.append(f'account {old["account_id"]}')
        elif same_role:
            kept.append(f'role {old["role_name"]}')
        if (
            old['allowed_roles']
            and old['allowed_roles'] == new['allowed_roles']
        ):
            kept.append(f'allowed_roles {_role_pairs(old["allowed_roles"])}')
    kept = f' (kept on the new sign-in: {", ".join(kept)})' if kept else ''
    return f'; {"; ".join(clauses)}{kept}'


def _role_pairs(pairs):
    if not pairs:
        return 'none'
    return ' and '.join(
        f'{pair["account_id"]}/{pair["role_name"]}' for pair in pairs
    )


def _identity_mismatch(name, recorded, principal):
    """credsd's ``login_identity_check`` error, for a ``credential/login``
    that signed in as another principal."""
    if principal_of(recorded) is None:
        was = 'it has no recorded sign-in'
    else:
        identity = identity_record(recorded)
        was = (
            f'it is recorded for {identity["kind"]} {identity["name"]} in '
            f'account {identity["account"]}'
        )
    now = identity_record(principal)
    return DomainError(
        'IDENTITY_MISMATCH',
        f"credential '{name}' signed in as {now['kind']} {now['name']} in "
        f"account {now['account']}, but {was}; nothing was saved. Signing "
        'in as another account or role replaces the credential, which '
        "needs approval: re-run 'creds bootstrap --credential "
        f"{name}' with its aws-login provider",
    )


def _account_from_arn(arn):
    parts = arn.split(':') if isinstance(arn, str) else []
    if len(parts) > 4 and parts[4]:
        return parts[4]
    return DEFAULT_ACCOUNT_ID


def _session_credentials():
    return {
        'type': 'session_credentials',
        'access_key_id': 'ASIA' + secrets.token_hex(8).upper(),
        'secret_access_key': secrets.token_urlsafe(30),
        'session_token': 'FakeSessionToken/' + secrets.token_urlsafe(48),
    }


def _fake_secrets(kind):
    if kind == KIND_IAM_USER:
        return {
            'access_key_id': 'AKIA' + secrets.token_hex(8).upper(),
            'secret_access_key': secrets.token_urlsafe(30),
        }
    return {'refresh_token': 'FakeRefreshToken/' + secrets.token_urlsafe(32)}


def _redact(value):
    if isinstance(value, dict):
        return {
            key: '<redacted>' if key in _SECRET_FIELDS else _redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def approval_data(description, request_id=None):
    """The ``data`` of an ``APPROVAL_REQUIRED`` error, as the credential
    daemon sends it: a ``challenge`` object (``Challenge`` in credsd-core
    presence.rs) and a ``remediation`` string, its own instructions for
    approving.
    """
    request_id = request_id or f'req-{_nonce()}'
    return {
        'challenge': {
            'id': request_id,
            'digest': '0' * 64,
            'description': description,
            'expires_in_secs': 900,
            'accepts': 'any',
            'presence_key': None,
        },
        'remediation': f'sudo creds request approve {request_id}',
    }


def _params_digest(params):
    """A digest of a request's params, as credsd binds an approval to the
    exact request. ``creator`` isn't one of credsd's bootstrap params."""
    signed = {key: value for key, value in params.items() if key != 'creator'}
    text = json.dumps(signed, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _nonce():
    return secrets.token_urlsafe(8)


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(value):
    return value.astimezone(datetime.timezone.utc).strftime(
        '%Y-%m-%dT%H:%M:%SZ'
    )
