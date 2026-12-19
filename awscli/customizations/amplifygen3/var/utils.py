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
"""Shared helpers for the ``aws amplifygen3 var`` subcommand group.

Hosts the shared ``--env`` / ``-e`` plumbing used by every leaf command
(``download``, ``get``, ``list``, ``set``, ``unset``, ``upload``) plus
:func:`resolve_target_env`, the single defaulting site that resolves an
omitted ``--env`` flag to ``'preview'``, and :func:`validate_key_and_value`,
the local fast-fail validator that mirrors the Smithy ``EnvVarKey`` /
``EnvVarValue`` shapes for ``amplifygen3 var set``.

Two flavors of the ``--env`` binding live here:

* :func:`env_arg_table_entry` / :func:`resolve_target_env` -- the
  scalar, single-environment pair used by the read commands (``get``,
  ``list``, ``download``). A repeated ``-e`` or a comma-separated list
  is a usage error there rather than last-one-wins or a not-found.
* :func:`multi_env_arg_table_entry` / :func:`resolve_target_envs` --
  the repeatable pair used by the write commands (``set``, ``unset``,
  ``upload``), where ``-e`` may appear more than once
  (``-e preview -e production``) to apply one change to several
  environments. Both default an omitted ``--env`` to ``'preview'``.

The optional ``--app`` / ``-a`` override every leaf accepts is the
same idea, but its binding lives in ``app.utils`` next to
``resolve_app_name`` (the chain it overrides) and is re-exported
here so a leaf command imports its whole arg-table vocabulary from one
module.
"""

import argparse
import re

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    iter_env_segments,
)
from awscli.customizations.amplifygen3.multi_env import (
    build_repeatable_env_argument,
)

# Re-exported so the var leaf commands import their whole arg-table
# vocabulary (``--app``, ``--env``) from one module. The flag lives
# next to ``resolve_app_name``, the chain it overrides.
from awscli.customizations.amplifygen3.app.utils import (  # noqa: F401
    app_arg_table_entry,
)


PREVIEW_ENV = 'preview'

# Smithy ``EnvVarKey`` shape: pattern ``^[a-zA-Z][a-zA-Z0-9_]*$`` with
# length 1-128. Compiled once at module import; reused for every
# ``amplifygen3 var set`` invocation. ``\A`` / ``\Z`` are used in addition
# to ``^`` / ``$`` so embedded newlines cannot pass the check.
_ENV_VAR_KEY_PATTERN = re.compile(r'\A[a-zA-Z][a-zA-Z0-9_]*\Z')
_ENV_VAR_KEY_MIN_LENGTH = 1
_ENV_VAR_KEY_MAX_LENGTH = 128

# Smithy ``EnvVarValue`` shape: ``@length(min: 1, max: 4096)``. Empty
# values are rejected locally so the user sees an attributable error
# rather than a generic ``BadRequestException`` after the wire round
# trip.
_ENV_VAR_VALUE_MIN_LENGTH = 1
_ENV_VAR_VALUE_MAX_LENGTH = 4096


_ONE_ENV_ONLY = (
    'This command reads one environment; run it once per environment.'
)


class _SingleEnvAction(argparse.Action):
    """argparse ``store`` that accepts exactly one environment.

    Rejects the two spellings of several environments that the write
    commands accept (see :func:`resolve_target_envs`):

    * a second occurrence of the flag. Plain ``store`` keeps the last
      one, so ``-e preview -e production`` would quietly read only
      ``production``. The marker attribute records that the flag was
      given, because the value alone cannot tell an explicit
      ``-e preview`` from the ``preview`` default.
    * a comma-separated list, which would otherwise reach the service
      as one environment name and fail as not found.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        marker = f'_{self.dest}_given'
        if getattr(namespace, marker, False):
            raise argparse.ArgumentError(
                self,
                f"given more than once ('{getattr(namespace, self.dest)}', "
                f"then '{values}'). {_ONE_ENV_ONLY}",
            )
        if ',' in values:
            raise argparse.ArgumentError(
                self,
                f"got a comma-separated list ('{values}'). {_ONE_ENV_ONLY}",
            )
        setattr(namespace, marker, True)
        setattr(namespace, self.dest, values)


class _EnvArgument(CustomArgument):
    """``--env`` / ``-e`` binding, default ``'preview'``.

    Mirrors :class:`awscli.customizations.amplifygen3.multi_env.
    _ShortAliasArgument` to bind two option strings (``--env`` and
    ``-e``) to the same argparse ``dest`` on a single
    ``add_argument`` call so the user can supply either form.
    Defaulting to ``'preview'`` is the load-bearing behavior across
    every var subcommand. Unless an explicit ``action`` is given, the
    flag takes exactly one environment (:class:`_SingleEnvAction`).
    """

    def add_to_parser(self, parser):
        # Mirror CustomArgument.add_to_parser but pass both the long
        # (``--env``) and short (``-e``) forms so argparse treats
        # them as aliases for the same dest.
        cli_name = self.cli_name
        kwargs = {'action': self._action or _SingleEnvAction}
        if self._dest is not None:
            kwargs['dest'] = self._dest
        if self._default is not None:
            kwargs['default'] = self._default
        if self._choices:
            kwargs['choices'] = self._choices
        if self._required is not None:
            kwargs['required'] = self._required
        if self._nargs is not None:
            kwargs['nargs'] = self._nargs
        if self._const is not None:
            kwargs['const'] = self._const
        parser.add_argument(cli_name, '-e', **kwargs)


def env_arg_table_entry(help_text=None):
    """Return the ``(name, _EnvArgument)`` pair for the shared env arg.

    Used by every leaf command's ``_build_arg_table`` override so the
    ``--env`` / ``-e`` flag is registered identically in one place.
    ``help_text`` lets a leaf say what the environment is used for.
    """
    return (
        'env',
        _EnvArgument(
            name='env',
            help_text=help_text
            or ('Environment to use. Defaults to preview. Shorthand: -e.'),
            default=PREVIEW_ENV,
            required=False,
        ),
    )


def multi_env_arg_table_entry(help_text=None):
    """Return the ``(name, arg)`` pair for a repeatable ``--env`` / ``-e``.

    The multi-env counterpart of :func:`env_arg_table_entry`, used by
    the var subcommands that can apply one operation to several
    environments in a single call (``set``, ``unset``, ``upload``).
    Built on the shared
    :func:`~awscli.customizations.amplifygen3.multi_env.\
build_repeatable_env_argument` so ``-e``/``--env`` repeats identically
    across every Amplify command group.

    Unlike :func:`env_arg_table_entry` this carries no argparse
    ``default``: argparse's append action copies the current value
    before appending, so a scalar ``'preview'`` default would blow up
    with ``AttributeError: 'str' object has no attribute 'append'`` on
    the first ``-e``. The preview-environment fallback therefore lives
    in :func:`resolve_target_envs` instead, keeping an omitted
    ``--env`` equivalent to ``-e preview``.
    """
    return (
        'env',
        build_repeatable_env_argument(
            help_text=help_text
            or (
                'Environment to use. Defaults to preview. Repeat the '
                'flag for several environments, for example -e preview '
                '-e production. Shorthand: -e.'
            ),
            required=False,
        ),
    )


def resolve_target_env(parsed_args):
    """Return ``parsed_args.env`` or :data:`PREVIEW_ENV`.

    Single defaulting site so every command picks up the same
    preview-environment fallback. Validation of the env name is
    deferred to the backend / wire layer.
    """
    return getattr(parsed_args, 'env', None) or PREVIEW_ENV


def resolve_target_envs(parsed_args):
    """Return the ordered list of environments ``parsed_args`` targets.

    The multi-env counterpart of :func:`resolve_target_env`, for
    commands wired with :func:`multi_env_arg_table_entry`. An omitted
    ``--env`` resolves to ``[PREVIEW_ENV]`` so the preview-environment
    fallback is identical to the single-env path, and a single
    ``-e prod`` is just the one-element case.

    Accepts either the list argparse's append action builds
    (``['preview', 'production']``) or a bare string, and -- like the
    integration wiring commands -- also splits a comma-separated value
    so ``-e preview,production`` and ``-e preview -e production`` mean
    the same thing.

    Empty, slash-bearing, and duplicated environment names are
    rejected as :class:`AmplifyError` so the failure is attributable
    locally instead of surfacing as a wire-level not-found. Validation
    of whether the environment actually exists stays with the backend.
    """
    raw = getattr(parsed_args, 'env', None)
    if not raw:
        return [PREVIEW_ENV]
    envs = []
    seen = set()
    for segment in iter_env_segments(raw):
        env = segment.strip()
        if not env:
            raise ValidationError('--env must be a non-empty string.')
        if '/' in env:
            raise ValidationError(f"--env must not contain '/' (got '{env}').")
        if env in seen:
            raise ValidationError(
                f"--env contains duplicate environment '{env}'."
            )
        seen.add(env)
        envs.append(env)
    return envs


def resolve_region(session, parsed_globals):
    """Return the region for Amplify service calls and ARNs.

    Delegates to
    :func:`awscli.customizations.amplifygen3.integration.utils.\
resolve_resource_region`, the single source of truth for the service's
    region policy: the explicit ``--region`` flag, else the caller's
    configured region (``AWS_REGION`` / ``AWS_DEFAULT_REGION``, the
    profile). That one region is the SigV4 signing region of the service
    call and the region the ``EnvironmentArn`` for integration-variable lookups
    names, so the two always agree.
    """
    # Imported lazily to avoid any import-ordering coupling between the
    # var and integration packages -- var/utils.py is imported by every
    # var leaf command.
    from awscli.customizations.amplifygen3.integration.utils import (
        resolve_resource_region,
    )

    return resolve_resource_region(parsed_globals, session)


def validate_key_and_value(key, value):
    """Validate ``key`` and ``value`` against the Smithy shapes.

    Mirrors the ``EnvVarKey`` and ``EnvVarValue`` constraints locally
    so ``amplifygen3 var set`` fails fast with an attributable,
    user-facing error rather than relying on a generic
    ``BadRequestException`` from the wire.

    Constraints enforced:

    * ``key`` length is 1-128 and matches
      ``^[a-zA-Z][a-zA-Z0-9_]*$`` -- the leading character must be
      an ASCII letter, so leading underscores, leading digits,
      hyphens, dots, and any non-``[a-zA-Z0-9_]`` characters are
      rejected.
    * ``value`` length is 1-4096; the empty string is rejected.

    Raises:
        AmplifyError: when either constraint is violated.
    """
    validate_key(key)
    if not isinstance(value, str) or len(value) < _ENV_VAR_VALUE_MIN_LENGTH:
        raise ValidationError(
            f"A value is required for variable '{key}'. "
            f"Empty values are not accepted."
        )
    if len(value) > _ENV_VAR_VALUE_MAX_LENGTH:
        raise ValidationError(
            f"Variable value for '{key}' exceeds "
            f"{_ENV_VAR_VALUE_MAX_LENGTH} characters."
        )


def validate_key(key):
    """Validate ``key`` alone against the Smithy ``EnvVarKey`` shape.

    The key half of :func:`validate_key_and_value`, for a caller that
    has to check the key before the value is known: ``var set`` reads
    the stored variable before it prompts for a secret value, and a key
    the service would reject should fail before that read.
    """
    if (
        not isinstance(key, str)
        or len(key) < _ENV_VAR_KEY_MIN_LENGTH
        or len(key) > _ENV_VAR_KEY_MAX_LENGTH
        or not _ENV_VAR_KEY_PATTERN.match(key)
    ):
        raise ValidationError(
            f"Invalid variable key '{key}'. Must match "
            f"^[a-zA-Z][a-zA-Z0-9_]*$ and be between "
            f"{_ENV_VAR_KEY_MIN_LENGTH} and "
            f"{_ENV_VAR_KEY_MAX_LENGTH} characters."
        )
