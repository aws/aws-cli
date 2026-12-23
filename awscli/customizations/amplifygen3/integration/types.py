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
"""Pure helpers for ``aws amplifygen3 integration`` type resolution.

* ``validate_prefix_shape(prefix)`` — regex check on ``--prefix``,
  called before the service catalog fetch so a malformed prefix fails fast.
* ``validate_deployed_key(prefix, key)`` — post-concatenation guard on
  a single ``<PREFIX>_<Key>`` name, shared with
  ``integration/env_vars.py`` so customer-supplied and catalog-declared
  env vars are validated identically.
* ``compute_env_overrides(prefix, descriptors)`` — validates the prefix
  and each effective ``<PREFIX>_<Key>`` name against the wire's
  ``EnvironmentVariableKey`` model, returning ``{Key, KeyOverride}``
  dicts for a ``CreateIntegrationConfigurationRequest``.

Pure module: no I/O, no service calls. Every failure raises
:class:`ValidationError`.

``compute_env_overrides`` takes a prefix, not per-key overrides: keys
stay equal to the catalog defaults (so server-side validation always
succeeds) and ``KeyOverride`` carries the renamed delivered name.
"""

import re

from awscli.customizations.amplifygen3.exceptions import ValidationError


# Uppercase snake_case starting with a letter. The prefix becomes the
# start of every deployed key, and the service's EnvironmentVariableKey
# pattern requires a leading letter, so a leading digit or underscore
# can never produce a valid key.
_ENV_PREFIX_RE = re.compile(r'^[A-Z][A-Z0-9_]*$')

# Post-concatenation guard, applied to each computed
# <PREFIX>_<default-key> so a bad prefix fails before any request is sent.
# Must match the service model's EnvironmentVariableKey pattern
# exactly: a laxer pattern lets a key pass here and fail server-side,
# which defeats the pre-check.
ENV_VAR_KEY_PATTERN = r'^[a-zA-Z][a-zA-Z0-9_]*$'
ENV_VAR_KEY_RE = re.compile(ENV_VAR_KEY_PATTERN)

# EnvironmentVariableKey length constraint: 1-128 chars.
ENV_VAR_KEY_MAX_LEN = 128

# Pre-existing private spellings, kept as aliases for in-tree callers.
_ENV_VAR_KEY_RE = ENV_VAR_KEY_RE
_ENV_VAR_KEY_MAX_LEN = ENV_VAR_KEY_MAX_LEN


def validate_prefix_shape(prefix):
    """Validate the ``--prefix`` shape in isolation (pure, catalog-free),
    raising :class:`ValidationError` as a usage error before any
    downstream call rather than letting it surface as a runtime error.
    """
    if not _ENV_PREFIX_RE.match(prefix):
        raise ValidationError(
            f"--prefix must be uppercase snake_case starting with a letter "
            f"(got '{prefix}')."
        )


def validate_deployed_key(prefix, key):
    """Validate the concatenated ``<prefix>_<key>`` deployed name.

    Shared by :func:`compute_env_overrides` and
    ``integration/env_vars.py`` so the pattern/length guard has one
    implementation and one error wording. Returns the validated name,
    or raises :class:`ValidationError`.
    """
    effective = f'{prefix}_{key}'
    if not ENV_VAR_KEY_RE.match(effective):
        raise ValidationError(
            f"Invalid env-var prefix '{prefix}': produces "
            f"'{effective}', which violates pattern "
            f"{ENV_VAR_KEY_PATTERN}."
        )
    if len(effective) > ENV_VAR_KEY_MAX_LEN:
        raise ValidationError(
            f"Invalid env-var prefix '{prefix}': produces "
            f"'{effective}', which violates max length "
            f"{ENV_VAR_KEY_MAX_LEN}."
        )
    return effective


def compute_env_overrides(prefix, descriptors):
    """Compute the ``EnvironmentVariables`` list for the request body.

    ``descriptors`` is the catalog entry's ``EnvironmentVariables`` list
    (each with at least a ``Key``); the prefix is validated up front so
    a bad prefix always fails fast, even for an empty descriptor list.
    Returns a list of ``{Key, KeyOverride}`` dicts in input order, or
    raises :class:`ValidationError`.
    """
    validate_prefix_shape(prefix)

    overrides = []
    for d in descriptors:
        key = d['Key']
        effective = validate_deployed_key(prefix, key)
        overrides.append({'Key': key, 'KeyOverride': effective})
    return overrides
