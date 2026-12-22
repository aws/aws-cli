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
"""Auth configuration assets and validation for ``aws amplifygen3 local``.

The service's ``AuthConfiguration`` shape is the source of truth; two
artifacts derived from it ship alongside this module rather than being
reimplemented:

* ``default-backend-auth.jsonc`` -- the service's default auth config: what a
  backend whose ``amplify.jsonc`` sets no ``backend.auth`` runs. A project keeps
  its own auth config in ``backend.auth`` in ``amplify.jsonc``, which is what
  ``local run`` and ``deploy`` read; a JSONC file holding the same object is what
  ``env create`` / ``env edit --auth-config`` read, wherever it lives and
  whatever it is named.
* ``auth-config.schema.json`` -- the JSON Schema derived from the shape.
  ``aws amplifygen3 local run`` validates the customer's file against it locally, so
  an invalid config fails before Docker boots.

To avoid pulling a new third-party dependency into the AWS CLI, the schema is evaluated by ``schema_errors`` here,
not by ``jsonschema``, which the AWS CLI does not ship. It implements exactly the
JSON Schema keywords the bundled schema uses (``VALIDATION_KEYWORDS``). The unit
tests hold it to ``jsonschema``'s results, except that a pattern's ``$`` follows
the auth server's ECMA-262 regex (``_ecma_regex``), and fail when a refreshed
schema starts using a keyword it does not implement. The local image's auth server still
enforces its own copy of the rules at boot, and that copy can differ from this one
(it is the image's), so ``local run`` also proves a changed config boots before it
replaces a running stack.
"""

import functools
import json
import re
from collections import namedtuple
from pathlib import Path

from awscli.customizations.amplifygen3 import _localfs
from awscli.customizations.amplifygen3.config import _strip_jsonc_comments

DEFAULT_BACKEND_AUTH_FILENAME = "default-backend-auth.jsonc"
AUTH_CONFIG_SCHEMA_FILENAME = "auth-config.schema.json"


_ASSET_DIR = Path(__file__).parent


def strip_jsonc_comments_strictly(text):
    """``text`` without its JSONC comments, read the way the backend reads it
    (see ``_strip_comments``), for another file the local image parses."""
    return _strip_comments(text)


def _strip_comments(text):
    """``text`` without its JSONC comments, read the way the backend reads it.

    Strict mode: no trailing-comma repair, and an unterminated block comment
    raises ``ValueError``.
    """
    return _strip_jsonc_comments(text, strict=True)[0]


def default_auth_config():
    """Return the contents of the default ``backend.auth`` (``default-backend-auth.jsonc``)."""
    return (_ASSET_DIR / DEFAULT_BACKEND_AUTH_FILENAME).read_text()


def auth_config_schema():
    """Return the JSON Schema derived from the ``AuthConfiguration`` shape."""
    return json.loads((_ASSET_DIR / AUTH_CONFIG_SCHEMA_FILENAME).read_text())


def load_auth_config(path):
    """Parse a JSONC auth config file (``backend.auth``'s shape) into the dict the API's ``authConfig`` expects.

    The file's keys ARE the ``AuthConfiguration`` member names, so the parsed
    mapping needs no translation. An empty or all-comments file parses to ``{}``
    -- the deliberate reset path (every member is optional).

    Assumes the file exists and parses -- call ``validate_auth_config`` first so
    a malformed file is reported rather than raised from here.
    """
    return parse_auth_config_text(
        _localfs.read_text(_localfs.localfs(), path, encoding="utf-8")
    )


def parse_auth_config_text(text):
    """Parse auth config JSONC text as :func:`load_auth_config` parses a file."""
    stripped = _strip_comments(text).strip()
    if not stripped:
        return {}
    return json.loads(stripped) or {}


# The settings that make signing up or signing in wait on an auth email, each as the
# switches that must all be `true` for the auth server to send it (the last one
# is the member named) and what a user meets when the email is never delivered. Password reset,
# change-email and delete-account also send email, but none stops a sign-in, and
# `emailVerification.sendOnSignUp` alone sends one that blocks nothing.
_EMAIL_SIGN_IN_SETTINGS = (
    (
        (
            "emailAndPassword.enabled",
            "emailAndPassword.requireEmailVerification",
        ),
        "new email/password users cannot verify their address, so they cannot sign in",
    ),
    (
        ("plugins.magicLink.enabled",),
        "users who sign in with a magic link get no link",
    ),
    (
        ("plugins.emailOtp.enabled",),
        "users who sign in with an email code get no code",
    ),
    (
        ("plugins.twoFactor.enabled", "plugins.twoFactor.otp.enabled"),
        "users who choose the emailed two-factor code get no code (an authenticator app "
        "or a backup code still works)",
    ),
)


def _member(config, path):
    """The value at the dotted ``path`` of a parsed config, or None when absent or
    when a parent on the way is not an object."""
    node = config
    for key in path.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def email_sign_in_settings(config):
    """The members of ``config``, a parsed backend.auth (None when amplify.jsonc sets
    none), that make signing up or signing in wait on an auth email, as ``(member,
    what breaks without it)`` pairs.

    Empty when ``platform.customEmail.smtp`` is set (the auth server then sends
    through that server, never the local mail catcher). No config, or an empty one,
    boots the shipped default, so that is what is read then.
    """
    try:
        if not config:
            config = load_auth_config(
                _ASSET_DIR / DEFAULT_BACKEND_AUTH_FILENAME
            )
    except (OSError, ValueError):
        return []
    if not isinstance(config, dict) or isinstance(
        _member(config, "platform.customEmail.smtp"), dict
    ):
        return []
    return [
        (switches[-1], effect)
        for switches, effect in _EMAIL_SIGN_IN_SETTINGS
        if all(_member(config, s) is True for s in switches)
    ]


def validate_auth_config(path):
    """Validate a JSONC auth config file (``backend.auth``'s shape) against the derived schema.

    Returns a list of human-readable problems, empty when the file is valid. A
    missing file is not an error: auth config is optional, and both the auth
    server and the service fall back to the shipped default.

    Each problem names the member by its path in the file and the rule it breaks,
    never the value: a pattern can guard a secret (``OAuthClientSecret`` takes only
    a ``${env:NAME}`` reference), and the value may be one pasted by mistake.
    """
    fs = _localfs.localfs()
    if not fs.is_file(path):
        return []

    try:
        stripped = _strip_comments(
            _localfs.read_text(fs, path, encoding="utf-8")
        ).strip()
    except ValueError as e:
        return [f"not valid JSONC: {e}"]

    # An empty or all-comments file is the same as no config at all.
    if not stripped:
        return []

    try:
        parsed = json.loads(stripped)
    except ValueError as e:
        return [f"not valid JSONC: {e}"]

    return auth_config_problems(parsed)


def auth_config_problems(config):
    """Problems with a parsed auth config, as ``validate_auth_config`` words them.

    For a config read out of another document, such as ``backend.auth`` in
    ``amplify.jsonc``, which ``deploy`` checks before it uploads.
    """
    if not isinstance(config, dict):
        return [
            f"expected a JSON object at the top level, found {type(config).__name__}"
        ]

    problems = sorted(
        f"{_error_location(e)}: {e.message}" for e in schema_errors(config)
    )
    # Cross-field rule the JSON Schema cannot express, enforced identically by the
    # service and the auth server: a passkey rpID must suffix every origin, so
    # origins spanning more than one host require an explicit plugins.passkey.rpId.
    problems.extend(_check_passkey_rp(config))
    return problems


# The JSON Schema (draft 7) keywords ``schema_errors`` evaluates: every validation
# keyword the bundled schema uses. Any other keyword in the schema is not checked.
VALIDATION_KEYWORDS = frozenset(
    {
        "$ref",
        "type",
        "enum",
        "properties",
        "additionalProperties",
        "required",
        "items",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "pattern",
        "minimum",
        "maximum",
    }
)
# Keywords that state no rule.
ANNOTATION_KEYWORDS = frozenset(
    {"$schema", "title", "description", "definitions"}
)

# One broken rule. ``path`` is the location of the value the rule applies to (keys
# and list indexes, as ``jsonschema`` reports it), ``keyword`` the rule's keyword,
# and ``member`` the member a ``required`` or ``additionalProperties`` rule names.
SchemaError = namedtuple(
    "SchemaError", ["path", "keyword", "message", "member"]
)

_JSON_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    # Draft 7: an integer is any number with no fractional part (so 1.0 is one).
    "integer": lambda v: (
        isinstance(v, int)
        and not isinstance(v, bool)
        or isinstance(v, float)
        and v.is_integer()
    ),
    "number": lambda v: (
        isinstance(v, (int, float)) and not isinstance(v, bool)
    ),
    "null": lambda v: v is None,
}


def _json_type_name(value):
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    for name in ("object", "array", "string", "null"):
        if _JSON_TYPES[name](value):
            return name
    return type(value).__name__


def _article(word):
    return f"an {word}" if word[0] in "aeiou" else f"a {word}"


def _resolve_ref(root, ref):
    """The subschema a local ``#/...`` JSON Pointer names, or None."""
    if not isinstance(ref, str) or not ref.startswith("#"):
        return None
    node = root
    for token in ref[1:].split("/")[1:]:
        token = token.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, dict) or token not in node:
            return None
        node = node[token]
    return node if isinstance(node, dict) else None


def schema_errors(instance, schema=None):
    """Every rule of ``schema`` (default: the bundled one) that ``instance`` breaks."""
    root = auth_config_schema() if schema is None else schema
    errors = []
    _collect_errors(instance, root, root, (), errors)
    return errors


def _collect_errors(value, schema, root, path, errors):
    def broken(keyword, message, member=None):
        errors.append(SchemaError(path, keyword, message, member))

    if "$ref" in schema:
        # Draft 7: a $ref replaces the rest of its schema.
        target = _resolve_ref(root, schema["$ref"])
        if target is not None:
            _collect_errors(value, target, root, path, errors)
        return

    if "type" in schema:
        types = (
            schema["type"]
            if isinstance(schema["type"], list)
            else [schema["type"]]
        )
        if not any(_JSON_TYPES.get(t, lambda v: True)(value) for t in types):
            wanted = " or ".join(_article(t) for t in types)
            broken(
                "type",
                f"must be {wanted}, not {_article(_json_type_name(value))}",
            )

    if "enum" in schema and not any(
        _same_json(value, v) for v in schema["enum"]
    ):
        broken(
            "enum",
            "must be one of "
            + ", ".join(json.dumps(v) for v in schema["enum"]),
        )

    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for name in schema.get("required", []):
            if name not in value:
                broken("required", "is required", name)
        for name, member in value.items():
            if name in properties:
                _collect_errors(
                    member, properties[name], root, path + (name,), errors
                )
            elif schema.get("additionalProperties") is False:
                known = ", ".join(sorted(properties)) or "none"
                broken(
                    "additionalProperties",
                    f"is not a known member (the members here are: {known})",
                    name,
                )
            elif isinstance(schema.get("additionalProperties"), dict):
                _collect_errors(
                    member,
                    schema["additionalProperties"],
                    root,
                    path + (name,),
                    errors,
                )

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            broken(
                "minItems",
                f"must have at least {schema['minItems']} item(s), found {len(value)}",
            )
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            broken(
                "maxItems",
                f"must have at most {schema['maxItems']} item(s), found {len(value)}",
            )
        if isinstance(schema.get("items"), dict):
            for index, item in enumerate(value):
                _collect_errors(
                    item, schema["items"], root, path + (index,), errors
                )

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            broken(
                "minLength",
                f"must be at least {schema['minLength']} characters long, found {len(value)}",
            )
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            broken(
                "maxLength",
                f"must be at most {schema['maxLength']} characters long, found {len(value)}",
            )
        if "pattern" in schema and not _ecma_search(schema["pattern"], value):
            broken("pattern", f"must match the pattern {schema['pattern']}")

    if _JSON_TYPES["number"](value):
        if "minimum" in schema and value < schema["minimum"]:
            broken(
                "minimum",
                f"must be at least {schema['minimum']}, found {json.dumps(value)}",
            )
        if "maximum" in schema and value > schema["maximum"]:
            broken(
                "maximum",
                f"must be at most {schema['maximum']}, found {json.dumps(value)}",
            )


@functools.cache
def _ecma_regex(pattern):
    """``pattern`` compiled with ECMA-262's ``$``, which the auth server's validator
    uses: the end of the string only. Python's ``$`` also matches before a final
    newline, which would accept ``"MyApp\\n"`` where the auth server refuses it."""
    translated, in_class, escaped = [], False, False
    for char in pattern:
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        elif char == "$" and not in_class:
            translated.append(r"\Z")
            continue
        translated.append(char)
    return re.compile("".join(translated))


def _ecma_search(pattern, value):
    return _ecma_regex(pattern).search(value) is not None


def _same_json(a, b):
    """JSON equality: true and 1 are different values, unlike in Python."""
    return isinstance(a, bool) == isinstance(b, bool) and a == b


# The display name the auth server shows when a config names none, and the shipped default's
# value.
DEFAULT_APP_NAME = "App"


# The warning for an auth config that names no app: the service accepts it and shows "App", so the
# CLI only recommends a name, as the console does.
APP_NAME_NOT_SET = (
    'sets no appName, so your users see "App" on the sign-in pages and in auth email. '
    'Set appName to a friendly app name (recommended).'
)


# The warning for an auth config that names the app "App", the shipped default's placeholder.
APP_NAME_IS_DEFAULT = (
    'sets appName to "App", the default, so your users see "App" on the sign-in pages and in '
    'auth email. Set appName to a friendly app name (recommended).'
)


# The warning for an auth config that sets nothing where the default auth settings then apply
# (the shipped default names the app "App").
APP_NAME_DEFAULT_CONFIG = (
    'sets nothing, so the backend uses the default auth settings and your users see "App" on '
    'the sign-in pages and in auth email. Add an appName to set a friendly app name '
    '(recommended).'
)


# The warning for an emailAndPassword block with no "enabled": password sign-in is on only when
# it is true, so the block's other settings apply to nothing. An explicit false is a choice and
# is not warned about.
PASSWORD_SIGN_IN_OFF = (
    'has an emailAndPassword block without "enabled": true, so email and password sign-in is '
    'off: sign-up answers EMAIL_PASSWORD_SIGN_UP_DISABLED and sign-in EMAIL_PASSWORD_DISABLED. '
    'Add "enabled": true to emailAndPassword to turn it on.'
)
NO_SIGN_IN_METHOD = (
    'turns on no sign-in method (no emailAndPassword, social provider or enabled sign-in '
    'plugin), so no one can sign in: sign-up answers EMAIL_PASSWORD_SIGN_UP_DISABLED and '
    'sign-in EMAIL_PASSWORD_DISABLED. Add "emailAndPassword": {"enabled": true} to turn on '
    'email and password sign-in.'
)
# The plugins that sign a user in and are registered only when their block sets
# "enabled": true. genericOAuth is on when it lists a provider; twoFactor is left out, as it
# only adds a step to another method.
SIGN_IN_PLUGINS = ("magicLink", "emailOtp", "passkey")


def _sets_sign_in_method(config):
    """Whether ``config`` (a non-empty parsed auth config) turns on a way to sign in: an
    ``emailAndPassword`` block (an explicit ``"enabled": false`` is a choice, so it counts),
    a social provider, a ``genericOAuth`` provider, or a sign-in plugin with
    ``"enabled": true``. A config that sets anything replaces the default whole, so one that
    sets none of these has no way in."""
    if "emailAndPassword" in config:
        return True
    social = config.get("socialProviders")
    if isinstance(social, dict) and social:
        return True
    plugins = config.get("plugins")
    if not isinstance(plugins, dict):
        return False
    generic = plugins.get("genericOAuth")
    if isinstance(generic, dict) and generic.get("providers"):
        return True
    return any(
        isinstance(plugins.get(name), dict)
        and plugins[name].get("enabled") is True
        for name in SIGN_IN_PLUGINS
    )


def app_name_warning(config, default_applies=False):
    """The warning for a config whose users would see "App": ``APP_NAME_NOT_SET`` when
    ``config`` (a parsed auth config) has settings but no ``appName``, ``APP_NAME_IS_DEFAULT``
    when its ``appName`` is "App". For no config or an empty one, ``APP_NAME_DEFAULT_CONFIG``
    when ``default_applies`` (the caller boots or deploys the default auth settings for it),
    else None: a deploy with no ``backend.auth`` keeps the environment's current settings, so
    it is not warned about."""
    if config is None or config == {}:
        return APP_NAME_DEFAULT_CONFIG if default_applies else None
    if not isinstance(config, dict):
        return None
    if "appName" not in config:
        return APP_NAME_NOT_SET
    if config["appName"] == DEFAULT_APP_NAME:
        return APP_NAME_IS_DEFAULT
    return None


def password_sign_in_warning(config):
    """``PASSWORD_SIGN_IN_OFF`` when ``config`` (a parsed auth config) has an
    ``emailAndPassword`` object with no ``enabled`` member, ``NO_SIGN_IN_METHOD`` when it has
    settings but turns on no way to sign in (``_sets_sign_in_method``), else None. An empty
    config gets the default, which has password sign-in on."""
    if not isinstance(config, dict) or not config:
        return None
    block = config.get("emailAndPassword")
    if isinstance(block, dict) and "enabled" not in block:
        return PASSWORD_SIGN_IN_OFF
    if not _sets_sign_in_method(config):
        return NO_SIGN_IN_METHOD
    return None


def auth_config_warnings(config, default_applies=False):
    """Every warning for ``config``, a parsed auth config the caller found valid, in the order
    to print them. ``default_applies`` is as for :func:`app_name_warning`."""
    warnings = (
        app_name_warning(config, default_applies=default_applies),
        password_sign_in_warning(config),
    )
    return [warning for warning in warnings if warning]


def _error_location(error):
    """The broken member's path in the file, e.g. ``plugins.genericOAuth.providers[0].clientId``."""
    location = ""
    for part in error.path + (
        (error.member,) if error.member is not None else ()
    ):
        if isinstance(part, int):
            location += f"[{part}]"
        else:
            location += f".{part}" if location else str(part)
    return location or "(top level)"


def _origin_host(origin):
    """Host of an origin string ("scheme://host[:port][/...]"), matching the auth
    server's `new URL(o).hostname` (port + path stripped)."""
    if not isinstance(origin, str) or "://" not in origin:
        return ""
    after = origin.split("://", 1)[1]
    # Lowercased to match the auth server's `new URL(o).hostname`, which normalizes the
    # host, so case-only differences count as one host in all three enforcers.
    return after.split("/", 1)[0].split(":", 1)[0].lower()


def _check_passkey_rp(config):
    """The passkey rpId-required rule (see validate_auth_config). Origins for the check
    are the explicit `origins` if any, else `trustedOrigins`; wildcards are ignored.

    Runs after schema validation, which REPORTS (does not raise) type problems, so the
    document may still be mis-shaped here -- guard every access with isinstance rather
    than assume dicts/lists, or a `plugins: "foo"` turns a validation error into a crash.
    """
    plugins = config.get("plugins")
    if not isinstance(plugins, dict):
        return []
    passkey = plugins.get("passkey")
    if not isinstance(passkey, dict):
        return []
    if not passkey.get("enabled") or passkey.get("rpId"):
        return []
    # Fall back to trustedOrigins when origins is absent OR an empty list, matching the
    # Rust (`origins.is_empty()`) and auth-server (`explicit.length > 0`) semantics.
    origins = passkey.get("origins")
    if not isinstance(origins, list) or not origins:
        origins = config.get("trustedOrigins")
    if not isinstance(origins, list):
        origins = []
    hosts = sorted(
        {
            h
            for h in (
                _origin_host(o)
                for o in origins
                if isinstance(o, str) and "*" not in o
            )
            if h
        }
    )
    if len(hosts) > 1:
        return [
            "plugins.passkey.rpId is required when the passkey origins span multiple "
            f"hosts ({', '.join(hosts)}); set it to the shared registrable parent domain."
        ]
    return []
