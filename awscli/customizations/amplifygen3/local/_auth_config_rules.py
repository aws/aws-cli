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
"""The cross-member auth config rules the service refuses a deployment for.

The JSON Schema states each member's own rules; these span members, or judge
a value against lists the schema cannot hold. The service checks them when a
deployment runs, a minute or more after the upload, so ``deploy`` and
``env create`` / ``env edit --auth-config`` check them first
(``service_refusals``), in the service's words.

Each copies one of the service's rules. Where the service judges against
something the CLI cannot know locally, the CLI checks only what it can, so it
never refuses a config the service accepts:

* a wildcard trusted origin: the floors, the IP-address rule and the shared
  host suffixes are checked here. The service also refuses a wildcard directly
  over a Public Suffix List entry (``https://*.vercel.app``), which needs the
  list, and one over or under the zone backends are served from, which needs
  that zone; both are left to the service.
* the session cookie domain (``advanced.crossSubDomainCookies.domain``): the
  service keeps only the backend's own host, or a host the branch answers on
  (its associated domains) or a parent of one. The CLI knows neither host, so
  it refuses only a domain the service refuses whatever they are: a single
  label, a shared hosting suffix, or a zone other customers' hosts share.

The test vectors in testdata/*_vectors.json cover each rule.
"""

import re
import unicodedata

# The most characters of a customer's value (an origin, a providerId) a message
# shows, as the service cuts them.
MAX_SHOWN_CHARS = 64

# The suffixes under which different customers own hosts. ``amplify.app`` is not
# on the Public Suffix List, the other two are.
AMPLIFY_APP_SUFFIX = 'amplify.app'
SHARED_HOST_SUFFIXES = (AMPLIFY_APP_SUFFIX, 'amplifyapp.com', 'cloudfront.net')
# The shared suffixes the Public Suffix List also lists, so that a cookie domain
# equal to one is refused as a public suffix, as the service words it.
_LISTED_SHARED_SUFFIXES = frozenset({'amplifyapp.com', 'cloudfront.net'})
# The fewest literal labels a wildcard host needs after its last wildcard.
MIN_LITERAL_LABELS = 2

_ASCII_LOWER = str.maketrans(
    'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'
)
_ASCII_DIGITS = frozenset('0123456789')


def _lower(text):
    """``text`` with only ASCII letters lowercased, as the service compares hosts."""
    return text.translate(_ASCII_LOWER)


_ESCAPES = {
    '\0': '\\0',
    '\t': '\\t',
    '\r': '\\r',
    '\n': '\\n',
    '\\': '\\\\',
    "'": "\\'",
    '"': '\\"',
}


def shown(text, max_chars=MAX_SHOWN_CHARS):
    """``text`` as a message names it: escaped onto one line and cut at
    ``max_chars`` characters, as the service shows a customer's value."""
    out = []
    for i, char in enumerate(text[:max_chars]):
        if char in _ESCAPES:
            out.append(_ESCAPES[char])
        elif (not char.isprintable() and char != ' ') or (
            # A combining mark is escaped where it starts the text, which it
            # would otherwise join to the quote before it.
            i == 0 and unicodedata.category(char) in ('Mn', 'Me')
        ):
            out.append(f'\\u{{{ord(char):x}}}')
        else:
            out.append(char)
    if len(text) > max_chars:
        out.append('...')
    return ''.join(out)


def _member(config, *path):
    node = config
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _bool(value):
    return value if isinstance(value, bool) else None


def _int(value):
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool)
        else None
    )


# ---------------------------------------------------------------------------
# Password length range


def password_length_problem(config):
    """A ``minPasswordLength`` above ``maxPasswordLength``, which no password
    meets. Checked only when both are set."""
    low = _int(_member(config, 'emailAndPassword', 'minPasswordLength'))
    high = _int(_member(config, 'emailAndPassword', 'maxPasswordLength'))
    if low is not None and high is not None and low > high:
        return f'minPasswordLength ({low}) must not exceed maxPasswordLength ({high})'
    return None


# ---------------------------------------------------------------------------
# Email verification

EMAIL_VERIFICATION_NO_LINK_SENT = (
    'emailAndPassword.requireEmailVerification is true, but '
    'emailVerification.sendOnSignUp and sendOnSignIn are both false, so new '
    'users would never get a verification link. Set one of them to true, or '
    'leave it unset.'
)
EMAIL_VERIFICATION_SEND_ON_SIGN_IN_UNUSED = (
    'emailVerification.sendOnSignIn applies only when emailAndPassword.enabled '
    'and requireEmailVerification are both true. Set them, or remove '
    'sendOnSignIn.'
)


def email_verification_rule(
    password_enabled, require_verification, send_on_sign_up, send_on_sign_in
):
    """The email-verification rule over its four switches (each True, False or
    None when unset): no required verification without a way to send the
    link, and no ``sendOnSignIn`` that cannot apply."""
    required = password_enabled and require_verification is True
    if required and send_on_sign_up is False and send_on_sign_in is False:
        return EMAIL_VERIFICATION_NO_LINK_SENT
    if not required and send_on_sign_in is True:
        return EMAIL_VERIFICATION_SEND_ON_SIGN_IN_UNUSED
    return None


def email_verification_problem(config):
    """``email_verification_rule`` over a parsed config. Password auth counts as
    on only when ``emailAndPassword.enabled`` is ``true``."""
    return email_verification_rule(
        _member(config, 'emailAndPassword', 'enabled') is True,
        _bool(_member(config, 'emailAndPassword', 'requireEmailVerification')),
        _bool(_member(config, 'emailVerification', 'sendOnSignUp')),
        _bool(_member(config, 'emailVerification', 'sendOnSignIn')),
    )


# ---------------------------------------------------------------------------
# Wildcard trusted origins

# A trusted origin's refusal classes (the names the test vectors use).
TOO_FEW_LITERAL_LABELS = 'too-few-literal-labels'
IP_ADDRESS = 'ip-address'
UNDER_BACKEND_ZONE = 'under-backend-zone'
SHARED_HOST_SUFFIX = 'shared-host-suffix'
PUBLIC_SUFFIX = 'public-suffix'


def _origin_reason(refusal, detail):
    if refusal == TOO_FEW_LITERAL_LABELS:
        return (
            'a wildcard needs at least two literal labels after it, as in '
            'https://*.app.example.com, so that it stays under one domain'
        )
    if refusal == IP_ADDRESS:
        return (
            'a wildcard in an IP address matches the addresses of other '
            'machines; list each origin exactly'
        )
    if refusal == UNDER_BACKEND_ZONE:
        return (
            "a wildcard over or under the domain every backend's origin is "
            "served from matches other customers' backends; the backend's own "
            'origin is always trusted and needs no entry'
        )
    if refusal == SHARED_HOST_SUFFIX and detail == AMPLIFY_APP_SUFFIX:
        return (
            f'a wildcard directly over {detail} matches hosts other customers '
            f'own; name your app, as in https://*--<app-id>.{detail}'
        )
    return (
        f'a wildcard directly over {detail} matches hosts other customers own; '
        'list each origin exactly, or use a domain you own'
    )


def _without_port(text, wildcard_port):
    host, sep, port = text.rpartition(':')
    allowed = _ASCII_DIGITS | ({'*'} if wildcard_port else set())
    if sep and port and all(c in allowed for c in port):
        return host
    return text


def _judged_host(entry):
    """The text a trusted origin's wildcard is judged by, or None for an entry
    with a scheme other than http or https, which is kept."""
    scheme, sep, rest = entry.partition('://')
    if sep and '*' not in scheme:
        if _lower(scheme) not in ('http', 'https'):
            return None
        return _without_port(re.split(r'[/?#]', rest, maxsplit=1)[0], True)
    return _without_port(entry, False)


def names_one_amplify_app(label):
    """Whether ``label`` is the per-app form ``<prefix>--<app-id>``: a non-empty
    app id with no wildcard after its last ``--``."""
    _, sep, app_id = label.rpartition('--')
    return bool(sep) and bool(app_id) and '*' not in app_id


def wildcard_reaches_zone(tail, zone):
    """Whether a wildcard over ``tail`` can match a host under ``zone``."""
    zone = _lower(zone.strip('.'))
    tail = _lower(tail)

    def under(name, parent):
        return name == parent or name.endswith('.' + parent)

    return bool(zone) and (under(tail, zone) or under(zone, tail))


def trusted_origin_refusal(entry, zone=None):
    """Why the service refuses the trusted origin ``entry``, as ``(class,
    detail)``, or None when the CLI keeps it.

    ``zone`` is the domain backends are served from, which only tests give:
    the CLI does not know it. A wildcard directly over a Public Suffix List
    entry is not judged here (the CLI holds no copy of the list), so it is kept
    and left to the service.
    """
    host = _judged_host(entry)
    if host is None:
        return None
    labels = host.split('.')
    wild = [i for i, label in enumerate(labels) if '*' in label]
    if not wild:
        return None
    wildcard_label = labels[wild[-1]]
    literal = [label for label in labels[wild[-1] + 1 :] if label]
    if len(literal) < MIN_LITERAL_LABELS:
        return TOO_FEW_LITERAL_LABELS, None
    if all(c in _ASCII_DIGITS for c in literal[-1]):
        return IP_ADDRESS, None
    tail = _lower('.'.join(literal))
    if zone is not None and wildcard_reaches_zone(tail, zone):
        return UNDER_BACKEND_ZONE, None
    if tail in SHARED_HOST_SUFFIXES:
        if tail == AMPLIFY_APP_SUFFIX and names_one_amplify_app(
            wildcard_label
        ):
            return None
        return SHARED_HOST_SUFFIX, tail
    return None


def trusted_origin_problems(config):
    """Each refused ``trustedOrigins`` and ``plugins.passkey.origins`` entry, in
    the service's words."""
    problems = []
    for setting, origins in (
        ('trustedOrigins', _member(config, 'trustedOrigins')),
        (
            'plugins.passkey.origins',
            _member(config, 'plugins', 'passkey', 'origins'),
        ),
    ):
        if not isinstance(origins, list):
            continue
        for i, origin in enumerate(origins):
            if not isinstance(origin, str):
                continue
            refusal = trusted_origin_refusal(origin)
            if refusal is not None:
                problems.append(
                    f'{setting}[{i}] "{shown(origin)}" is refused: '
                    f'{_origin_reason(*refusal)}'
                )
    return problems


# ---------------------------------------------------------------------------
# Generic OAuth providers


def generic_oauth_problems(config):
    """Each ``plugins.genericOAuth.providers`` entry no one can sign in with: a
    ``providerId`` an earlier entry has, or neither a ``discoveryUrl`` nor both
    ``authorizationUrl`` and ``tokenUrl``. One problem per entry."""
    providers = _member(config, 'plugins', 'genericOAuth', 'providers')
    if not isinstance(providers, list):
        return []
    problems = []
    seen = {}
    for i, provider in enumerate(providers):
        if not isinstance(provider, dict):
            continue
        provider_id = provider.get('providerId')
        if not isinstance(provider_id, str):
            continue
        setting = f'plugins.genericOAuth.providers[{i}]'
        if provider_id in seen:
            problems.append(
                f'{setting}.providerId "{shown(provider_id)}" is also '
                f"providers[{seen[provider_id]}]'s; each provider needs its own "
                'providerId'
            )
            continue
        seen[provider_id] = i
        endpoints = (
            provider.get('authorizationUrl') is not None
            and provider.get('tokenUrl') is not None
        )
        if provider.get('discoveryUrl') is None and not endpoints:
            problems.append(
                f'{setting} ("{shown(provider_id)}") sets neither discoveryUrl '
                'nor both authorizationUrl and tokenUrl, so no one can sign in '
                'with it; set discoveryUrl, or authorizationUrl and tokenUrl'
            )
    return problems


# ---------------------------------------------------------------------------
# Session cookie domain

# A cookie domain's refusal classes (the names the test vectors use).
ABOVE_BRANCH_HOST = 'above-branch-host'
NOT_A_BRANCH_HOST = 'not-a-branch-host'
SHARED_ZONE = 'shared-zone'

COOKIE_DOMAIN_REASONS = {
    ABOVE_BRANCH_HOST: (
        "it is a parent of the backend's own host, which other backends "
        "share; use the backend's host or a domain of your app"
    ),
    PUBLIC_SUFFIX: (
        "it is a public suffix, which other people's sites share; use a domain "
        'you own'
    ),
    NOT_A_BRANCH_HOST: (
        "it is not the backend's host, one of the branch's associated domains, "
        "or a parent of one; add the domain to the branch's associated "
        'domains, or use one of them'
    ),
    SHARED_ZONE: (
        "it is a zone other customers' hosts share; use a domain of your app, "
        'as in <branch>--<app-id>.amplify.app or a domain you own'
    ),
}


def _is_shared_zone(domain):
    """A shared hosting suffix or a parent of one, or a name under amplify.app
    with no ``<prefix>--<app-id>`` label naming one app."""
    if any(
        domain == suffix or suffix.endswith('.' + domain)
        for suffix in SHARED_HOST_SUFFIXES
    ):
        return True
    suffix = '.' + AMPLIFY_APP_SUFFIX
    if not domain.endswith(suffix):
        return False
    return not any(
        names_one_amplify_app(label)
        for label in domain[: -len(suffix)].split('.')
    )


def cookie_domain_refusal(domain):
    """Why the service refuses ``domain`` as the session cookie domain whatever
    the backend's host and the branch's associated domains are, as a class of
    ``COOKIE_DOMAIN_REASONS``, or None when only those hosts can decide.

    A backend's own host is never a single label nor in a shared zone, so a
    domain refused here is refused on every backend, though the service may
    give another reason: it names a parent of the backend's host as that first,
    and a shared zone none of the branch's hosts is under as not one of them.
    """
    lowered = _lower(domain.strip())
    d = lowered[1:] if lowered.startswith('.') else lowered
    if '.' not in d or d in _LISTED_SHARED_SUFFIXES:
        return PUBLIC_SUFFIX
    if _is_shared_zone(d):
        return SHARED_ZONE
    return None


def cookie_domain_problem(config):
    domain = _member(config, 'advanced', 'crossSubDomainCookies', 'domain')
    if not isinstance(domain, str):
        return None
    refusal = cookie_domain_refusal(domain)
    if refusal is None:
        return None
    return (
        'advanced.crossSubDomainCookies.domain is refused: '
        f'{COOKIE_DOMAIN_REASONS[refusal]}'
    )


def service_refusals(config):
    """Every rule here that ``config``, a parsed auth config object, breaks, in
    the order the service checks them."""
    problems = []
    for problem in (
        password_length_problem(config),
        email_verification_problem(config),
    ):
        if problem:
            problems.append(problem)
    problems.extend(trusted_origin_problems(config))
    problems.extend(generic_oauth_problems(config))
    cookie = cookie_domain_problem(config)
    if cookie:
        problems.append(cookie)
    return problems
