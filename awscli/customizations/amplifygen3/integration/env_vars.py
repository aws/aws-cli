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
"""Customer environment-variable flags for ``amplifygen3 integration``.

Parses, validates and maps the ``--integ-env-var`` / ``--integ-secret-env-var``
/ ``--integ-secret-env-file`` / ``--integ-env-var-unset`` flags shared by
``integration connect custom`` and ``integration edit`` into the
``EnvironmentVariableInput`` shapes the service expects.

Public surface:

* ``parse_customer_env_vars(parsed_args)`` → :class:`EnvVarSpec` — the
  command-frame entry point: maps a missing
  ``--integ-secret-env-file`` to a usage error, then delegates to
  ``parse_env_var_flags``.
* ``parse_env_var_flags(parsed_args)`` → :class:`EnvVarSpec` — the
  ordered, fully validated set of variables to upsert.
* ``unsupported_env_var_flags_message(type_id)`` → the pinned error
  for env-var flags on a type whose env vars Amplify computes.
* ``build_env_var_inputs(spec, prefix=None)`` → list of wire dicts
  ``{Key, Value, Type[, KeyOverride]}``.
* ``build_prefix_rename_inputs(current_env_vars, skip_keys, ...)`` →
  metadata-only ``{Key, KeyOverride}`` entries implementing
  whole-set ``--prefix`` / ``--no-prefix`` renames on ``edit``.
* ``parse_remove_env_var_flags(parsed_args)`` → list of keys for
  ``RemoveEnvironmentVariableKeys`` (edit only).
* ``validate_no_upsert_remove_overlap(spec, remove_keys)`` — edit
  guard against setting and removing the same key.
* ``env_var_flags_present(parsed_args)`` — cheap predicate for the
  command frames' capability gate and no-op guard.

Secret values are never accepted on the command line:
``--integ-secret-env-var`` takes a bare key and the value is looked up in
the ``--integ-secret-env-file`` dotenv file, so secrets never land in shell
history or agent transcripts.

Ordering is deterministic and load-bearing (tests pin it):
``--integ-env-var`` occurrences in flag order, then ``--integ-secret-env-var``
occurrences in flag order. The ``--integ-secret-env-file`` dotenv
file is read only for the named secret keys; other keys in it are
ignored (a project ``.env`` can be passed safely).

Pure apart from reading ``--integ-secret-env-file`` via the shared
strict dotenv parser: no service calls, no ``amplify.jsonc`` access. Every
validation failure raises :class:`ValidationError` (RC 252).
"""

import os
from dataclasses import dataclass
from typing import Tuple

from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.integration.types import (
    ENV_VAR_KEY_MAX_LEN,
    ENV_VAR_KEY_PATTERN,
    ENV_VAR_KEY_RE,
    validate_deployed_key,
    validate_prefix_shape,
)
from awscli.customizations.amplifygen3.var.dotenv import parse_dotenv


# Wire field carrying the deployed (prefixed) env-var name.
DEPLOYED_KEY_FIELD = 'KeyOverride'

PLAINTEXT = 'PLAINTEXT'
SENSITIVE = 'SENSITIVE'

# EnvironmentVariableValue length constraint: 1-4096 chars. The service
# model sets min length 1, so an empty value can never be sent.
ENV_VAR_VALUE_MIN_LEN = 1
ENV_VAR_VALUE_MAX_LEN = 4096

# EnvironmentVariableInputList bound.
MAX_ENV_VARS = 50

# ``parsed_args`` attribute names for the flags this module owns.
# ``UPSERT_FLAG_DESTS`` is public: the command frames enumerate the
# env-var flags too, and deriving their lists from this one keeps them
# in step with the flags registered here.
UPSERT_FLAG_DESTS = (
    'integ_env_var',
    'integ_secret_env_var',
    'integ_secret_env_file',
)
_REMOVE_FLAG_DEST = 'integ_env_var_unset'


@dataclass(frozen=True)
class EnvVar:
    """One resolved environment variable. ``type`` is :data:`PLAINTEXT`
    or :data:`SENSITIVE`.
    """

    key: str
    value: str
    type: str


@dataclass(frozen=True)
class EnvVarSpec:
    """The validated, ordered set of variables to upsert."""

    variables: Tuple[EnvVar, ...] = ()

    def keys(self):
        """All keys, in wire order."""
        return [v.key for v in self.variables]

    def secret_keys(self):
        """Keys whose value is SENSITIVE, in wire order."""
        return [v.key for v in self.variables if v.type == SENSITIVE]

    def is_empty(self):
        """``True`` when no env-var flags contributed a variable."""
        return not self.variables


def env_var_flags_present(parsed_args, include_remove=True):
    """Report whether any env-var flag was supplied.

    Used by the command frames both for the plugin capability gate
    (reject env-var flags on types that take no customer env vars)
    and the ``edit`` no-op guard -- neither needs the flags to parse
    cleanly first.

    :param include_remove: also consider ``--integ-env-var-unset``
        (``edit`` only).
    """
    dests = list(UPSERT_FLAG_DESTS)
    if include_remove:
        dests.append(_REMOVE_FLAG_DEST)
    return any(getattr(parsed_args, dest, None) for dest in dests)


def parse_env_var_flags(parsed_args):
    """Resolve the env-var flags on *parsed_args* into an
    :class:`EnvVarSpec`.

    Consumes ``--integ-env-var`` (repeatable ``KEY=VALUE``),
    ``--integ-secret-env-var`` (repeatable bare ``KEY``) and
    ``--integ-secret-env-file`` (a strict dotenv file). The file is
    read **only** for the keys named via ``--integ-secret-env-var``;
    every other key in it is ignored, so pointing the flag at a
    project ``.env`` cannot bulk-upload variables.

    :returns: :class:`EnvVarSpec` — empty when no flag was given.
    :raises ValidationError: on any grammar, shape, duplicate or
        size violation, or when the file/secret flags are given
        without their counterpart.
    :raises AmplifyError: if ``--integ-secret-env-file`` is malformed
        (raised by the dotenv parser).
    """
    secret_env_file = getattr(
        parsed_args,
        'integ_secret_env_file',
        None,
    )
    variables = []
    # key -> the flag that first introduced it, for duplicate errors.
    origin = {}

    for raw in _flag_values(parsed_args, 'integ_env_var'):
        key, value = _split_assignment(raw)
        _validate_key(key)
        _validate_value(key, value)
        _register_key(origin, key, '--integ-env-var')
        variables.append(EnvVar(key, value, PLAINTEXT))

    secret_keys = []
    for raw in _flag_values(parsed_args, 'integ_secret_env_var'):
        if '=' in raw:
            named = raw.split('=', 1)[0]
            raise ValidationError(
                'Secret values are not accepted on the command '
                f'line. Put {named} in a dotenv file and pass it '
                'via --integ-secret-env-file.'
            )
        _validate_key(raw)
        _register_key(origin, raw, '--integ-secret-env-var')
        secret_keys.append(raw)

    if secret_keys and not secret_env_file:
        raise ValidationError(
            '--integ-secret-env-var requires '
            '--integ-secret-env-file to supply the value.'
        )
    if secret_env_file and not secret_keys:
        raise ValidationError(
            '--integ-secret-env-file is read only for the keys '
            'named via --integ-secret-env-var. Name the secret '
            'keys, and pass plaintext variables with '
            '--integ-env-var.'
        )

    file_vars = parse_dotenv(secret_env_file) if secret_env_file else {}

    for key in secret_keys:
        value = file_vars.get(key)
        # An empty value counts as absent: `var download` writes
        # SENSITIVE entries as `KEY=` placeholders, so accepting ''
        # here would silently ship an empty secret.
        if not value:
            raise ValidationError(
                f"Secret env var '{key}' has no value. Add it to "
                'the file passed via --integ-secret-env-file.'
            )
        _validate_value(key, value)
        variables.append(EnvVar(key, value, SENSITIVE))

    if len(variables) > MAX_ENV_VARS:
        raise ValidationError(
            f'Too many environment variables ({len(variables)}); '
            f'the limit is {MAX_ENV_VARS} per integration.'
        )
    return EnvVarSpec(tuple(variables))


def parse_customer_env_vars(parsed_args):
    """Parse the customer env-var flags, mapping a bad
    ``--integ-secret-env-file`` path to a usage error.

    :func:`parse_env_var_flags` delegates file reading to the shared
    dotenv parser, which raises ``AmplifyError`` (RC 255) for a
    missing file. A typo'd path is a usage error instead, so the
    existence check happens here as ``ValidationError`` (RC 252);
    malformed *content* still lands on the RC-255 runtime path.
    """
    integ_secret_env_file = getattr(parsed_args, 'integ_secret_env_file', None)
    if integ_secret_env_file and not os.path.isfile(integ_secret_env_file):
        raise ValidationError(
            f'--integ-secret-env-file not found: {integ_secret_env_file}.'
        )
    return parse_env_var_flags(parsed_args)


def unsupported_env_var_flags_message(type_id):
    """Return the pinned error for env-var flags on a 1P type --
    a client-side mirror of the service's ``BadRequestException`` so the
    user fails fast (RC 252) without a round-trip.
    """
    return (
        f"Environment variable flags are not supported for "
        f"'{type_id}' integrations. Env vars for this type are "
        f"computed by Amplify; use --prefix to rename them."
    )


def build_env_var_inputs(spec, prefix=None):
    """Map *spec* onto the service's ``EnvironmentVariableInput`` list.

    :param spec: an :class:`EnvVarSpec` from
        :func:`parse_env_var_flags`.
    :param prefix: the ``--prefix`` value, or ``None``. When set,
        each entry gains the deployed key ``<PREFIX>_<KEY>`` under
        :data:`DEPLOYED_KEY_FIELD`, validated with the same
        post-concatenation guard the 1P prefix path uses.
    :returns: list of ``{Key, Value, Type[, KeyOverride]}`` dicts in
        the spec's order.
    :raises ValidationError: if the prefix shape is invalid or a
        deployed key violates the key pattern / max length.
    """
    if prefix:
        validate_prefix_shape(prefix)
    inputs = []
    for var in spec.variables:
        entry = {'Key': var.key, 'Value': var.value, 'Type': var.type}
        if prefix:
            entry[DEPLOYED_KEY_FIELD] = validate_deployed_key(
                prefix,
                var.key,
            )
        inputs.append(entry)
    return inputs


def build_prefix_rename_inputs(
    current_env_vars,
    skip_keys,
    prefix=None,
    clear=False,
):
    """Metadata-only rename entries for a stored variable set.

    Implements whole-set ``--prefix`` / ``--no-prefix`` on
    ``integration edit`` for every integration type: every stored
    variable not being upserted or removed in the same call gets a
    ``{Key, DEPLOYED_KEY_FIELD}`` entry with **no** ``Value`` or
    ``Type``. The service's PATCH merge is field-level (an omitted field
    keeps its stored value, including SENSITIVE values the wire never
    returns), so deployed names are renamed without re-sending values.

    ``KeyOverride`` cannot be *removed* by omission -- the merge keeps
    the stored one -- so clearing (``--no-prefix``) sets the deployed
    key equal to the key itself; renderers already suppress the
    suffix when the two match.

    :param current_env_vars: the ``EnvironmentVariables`` list from
        the pre-flight GET (entries may omit ``Value`` for secrets).
    :param skip_keys: keys already covered by upsert entries or
        scheduled for removal in the same call.
    :param prefix: rename to ``<PREFIX>_<KEY>`` (validated with the
        same guards as the upsert path).
    :param clear: rename each deployed key back to the bare key.
    :returns: list of ``{Key, DEPLOYED_KEY_FIELD}`` dicts in stored
        order.
    :raises ValidationError: if the prefix shape is invalid or a
        prefixed key violates the key pattern / max length.
    """
    if prefix:
        validate_prefix_shape(prefix)
    inputs = []
    for var in current_env_vars or []:
        key = var.get('Key')
        if not key or key in skip_keys:
            continue
        if clear:
            deployed = key
        else:
            deployed = validate_deployed_key(prefix, key)
        inputs.append({'Key': key, DEPLOYED_KEY_FIELD: deployed})
    return inputs


def parse_remove_env_var_flags(parsed_args):
    """Resolve ``--integ-env-var-unset`` occurrences into a key list.

    Repeated occurrences of the same key are collapsed (removal is
    idempotent) while preserving first-seen order.

    :returns: list of keys for ``RemoveEnvironmentVariableKeys``.
    :raises ValidationError: on a ``KEY=VALUE`` argument or a key
        that violates the key pattern / max length.
    """
    keys = []
    for raw in _flag_values(parsed_args, _REMOVE_FLAG_DEST):
        if '=' in raw:
            raise ValidationError(
                '--integ-env-var-unset takes a key only, without a value '
                f"(got '{raw}')."
            )
        _validate_key(raw)
        if raw not in keys:
            keys.append(raw)
    return keys


def validate_no_upsert_remove_overlap(spec, remove_keys):
    """Reject a key that is both set and removed in one edit.

    :raises ValidationError: on the first overlapping key.
    """
    upserts = set(spec.keys())
    for key in remove_keys:
        if key in upserts:
            raise ValidationError(
                f"'{key}' cannot be both set and removed in the same edit."
            )


def _flag_values(parsed_args, dest):
    """Normalize a repeatable flag's ``parsed_args`` value to a list."""
    value = getattr(parsed_args, dest, None)
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    return list(value)


def _split_assignment(raw):
    """Split an ``--integ-env-var`` argument on its first ``=``."""
    key, sep, value = raw.partition('=')
    if not sep:
        raise ValidationError(
            f"--integ-env-var must be KEY=VALUE (got '{raw}')."
        )
    return key, value


def _validate_key(key):
    """Validate a key against the ``EnvironmentVariableKey`` pattern
    and length bound.
    """
    if not ENV_VAR_KEY_RE.match(key):
        raise ValidationError(
            f"Invalid environment variable key '{key}': must match "
            f'pattern {ENV_VAR_KEY_PATTERN}.'
        )
    if len(key) > ENV_VAR_KEY_MAX_LEN:
        raise ValidationError(
            f"Invalid environment variable key '{key}': violates "
            f'max length {ENV_VAR_KEY_MAX_LEN}.'
        )


def _validate_value(key, value):
    """Validate a value against the ``EnvironmentVariableValue``
    length bounds, so an out-of-range value fails here with a clear
    message instead of botocore's generic ParamValidation error.
    """
    if len(value) < ENV_VAR_VALUE_MIN_LEN:
        raise ValidationError(
            f"Value for environment variable '{key}' cannot be empty. "
            f'Give it a value, or leave the variable out. To remove '
            "an existing variable, use 'aws amplifygen3 integration edit "
            f"--integ-env-var-unset {key}'."
        )
    if len(value) > ENV_VAR_VALUE_MAX_LEN:
        raise ValidationError(
            f"Value for environment variable '{key}' violates max "
            f'length {ENV_VAR_VALUE_MAX_LEN} (got {len(value)}).'
        )


def _register_key(origin, key, flag):
    """Record *key* as introduced by *flag*, rejecting duplicates."""
    previous = origin.get(key)
    if previous is None:
        origin[key] = flag
        return
    if previous == flag:
        detail = f'given twice via {flag}'
    else:
        detail = f'given both via {previous} and {flag}'
    raise ValidationError(
        f"Duplicate environment variable key '{key}' ({detail})."
    )
