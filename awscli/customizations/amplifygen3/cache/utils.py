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
"""Shared helpers for the ``aws amplifygen3 cache`` subcommand group.

Helpers reused by the ``cache/purge.py`` and ``cache/revalidate.py``
command modules live here so the command modules stay focused on their
own orchestration. This module holds the local (pre-network) input
validators, the deployment resolver, the wire-request builder, and the
argument-table builders shared by both subcommands.

All shapes and constraints are taken from the Amplify service's
Smithy model (``service-2.json``):

* ``DeploymentId``            : string, min 10, max 10, pattern ``[a-z0-9]{10}``
* ``CacheTag``                : string, min 1, max 256
* ``CacheTagList``            : list<CacheTag>, min 1, max 128
* ``ExpirationPeriodSeconds`` : integer, min 0 (StartCacheRevalidation
  only, optional)
"""

import re
import sys
from collections import OrderedDict

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.api import check_deployment_environment
from awscli.customizations.amplifygen3.app.utils import APP_ARG_HELP_TEXT
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.multi_env import IN_PROGRESS_MARK


# DeploymentId shape per the Smithy ``DeploymentId`` constraint:
# exactly 10 characters, each a lowercase letter (a-z) or digit (0-9).
_DEPLOYMENT_ID_RE = re.compile(r'^[a-z0-9]{10}$')

# CacheTag length bounds per the Smithy ``CacheTag`` @length constraint.
_TAG_MIN, _TAG_MAX = 1, 256

# CacheTagList occurrence bounds per the Smithy ``CacheTagList`` @length
# constraint (the repeatable ``--tag`` option accepts 1..128 values).
_TAG_COUNT_MIN, _TAG_COUNT_MAX = 1, 128


def validate_deployment_id(value):
    """Validate the Smithy ``DeploymentId`` shape locally.

    ``value`` is the raw ``-d`` / ``--deployment-id`` option value.

    Returns the stripped id on success. Raises
    :class:`~awscli.customizations.amplifygen3.exceptions.ValidationError`
    with a message that names the offending value when the id is empty,
    whitespace-only, or does not match exactly 10 lowercase alphanumeric
    characters (``[a-z0-9]{10}``).
    """
    stripped = (value or '').strip()
    if not stripped:
        raise ValidationError(
            '--deployment-id must be a non-empty string of 10 lowercase '
            'alphanumeric characters (a-z, 0-9).'
        )
    if not _DEPLOYMENT_ID_RE.match(stripped):
        raise ValidationError(
            "--deployment-id must be exactly 10 lowercase alphanumeric "
            f"characters (a-z, 0-9) (got '{stripped}')."
        )
    return stripped


def validate_cache_tags(tags):
    """Validate the repeatable ``--tag`` option locally.

    ``tags`` is the raw ``--tag`` list (or ``None`` when the option was
    never supplied). Returns the validated list on success.

    Raises
    :class:`~awscli.customizations.amplifygen3.exceptions.ValidationError`
    when:

    * fewer than one tag is supplied (at least one ``--tag`` is
      required),
    * more than 128 tags are supplied (the message names the limit and
      the given count),
    * any tag is an empty or whitespace-only string (the message names
      the offending tag), or
    * any tag exceeds 256 characters (the message names the offending
      tag and its length).

    The check order is fixed so the most specific failure fires first:
    count-too-low, then count-too-high, then per-tag emptiness, then
    per-tag length.
    """
    tag_list = list(tags or [])
    if len(tag_list) < _TAG_COUNT_MIN:
        raise ValidationError('at least one --tag is required')
    if len(tag_list) > _TAG_COUNT_MAX:
        raise ValidationError(
            f'--tag accepts at most {_TAG_COUNT_MAX} values '
            f'(got {len(tag_list)}).'
        )
    for tag in tag_list:
        if not tag or not tag.strip():
            raise ValidationError(
                f'--tag values must be non-empty strings (got {tag!r}).'
            )
        if len(tag) > _TAG_MAX:
            raise ValidationError(
                f"--tag value exceeds the {_TAG_MAX}-character limit "
                f"(got {len(tag)} chars: {tag!r})."
            )
    return tag_list


def validate_expiration_period(value):
    """Validate the revalidate-only ``--expiration-period`` option.

    Returns the value as an ``int`` when supplied, or ``None`` when the
    option was not supplied (``value`` is ``None``). From the command
    line ``value`` is the raw option string, since the option has no
    argument model to convert it first. Only invoked by the revalidate
    command; it is a local check made before any network call when
    ``--expiration-period`` is supplied.

    Raises
    :class:`~awscli.customizations.amplifygen3.exceptions.ValidationError`
    naming the invalid value when it is negative, non-numeric, or
    fractional (i.e. not a non-negative integer).
    """
    if value is None:
        return None
    try:
        # ``int`` accepts int and numeric strings; reject floats and
        # fractional numeric strings by comparing against the parsed
        # value below. bool is an int subclass but harmless here.
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValidationError(
            f'--expiration-period must be a non-negative integer '
            f'(got {value!r}).'
        )
    # Reject fractional values (e.g. 1.5 or '1.5'): int() would either
    # truncate a float or raise on a fractional string, so guard the
    # float case explicitly to catch a truncated fractional input.
    if isinstance(value, float) and value != parsed:
        raise ValidationError(
            f'--expiration-period must be a non-negative integer '
            f'(got {value!r}).'
        )
    if parsed < 0:
        raise ValidationError(
            f'--expiration-period must be a non-negative integer '
            f'(got {value!r}).'
        )
    return parsed


def build_cache_request(
    app_name, environment, deployment_id, tags, expiration_period=None
):
    """Build the wire request dict for a cache operation.

    A pure, total mapping from a resolved cache target to the JSON body
    of a ``ResetCache`` / ``StartCacheRevalidation`` request. Performs no I/O
    and makes no client calls.

    The returned dict always contains exactly these keys:

    * ``app_name``    — the resolved app name,
    * ``environment``     — the target environment (``--env`` or
      ``preview``),
    * ``deployment_id``   — the resolved 10-char deployment id, and
    * ``cache_tags``      — the supplied ``tags`` list, passed through
      unchanged (no normalization, case-folding, addition, or
      reordering).

    When ``expiration_period`` is not ``None`` (only the revalidate
    command supplies it), the returned dict additionally includes an
    ``expiration_period`` key equal to that value. When it is ``None``
    the key is omitted entirely, so the purge command (which never
    passes it) never carries ``expiration_period``.
    """
    request = {
        'app_name': app_name,
        'environment': environment,
        'deployment_id': deployment_id,
        'cache_tags': tags,
    }
    if expiration_period is not None:
        request['expiration_period'] = expiration_period
    return request


def build_cache_arg_table(include_expiration=False):
    """Build the shared argument table for the cache subcommands.

    Returns an :class:`~collections.OrderedDict` ARG_TABLE shared by
    ``PurgeCommand`` and ``RevalidateCommand`` (via their
    ``_build_arg_table`` overrides), mirroring the construction style
    used by ``deploy/get.py``. The short-alias options are built with
    the existing
    :class:`~awscli.customizations.amplifygen3.multi_env._ShortAliasArgument`
    helper so both the long and short forms resolve to the same dest.

    Options (in registration order):

    * ``--deployment-id`` / ``-d`` — target a specific deployment,
      bypassing active-deployment resolution (string, optional).
    * ``--env`` / ``-e`` — target environment (string, default
      ``preview``).
    * ``--tag`` — repeatable (``action='append'``) cache-tag scope. The
      1..128 occurrence bound and 1..256 per-value length bound are
      enforced by :func:`validate_cache_tags`, not here.
    * ``--app`` / ``-a`` — app override; otherwise the app name
      is resolved from ``amplify.jsonc`` / ``package.json`` / cwd.

    When ``include_expiration`` is ``True`` (only the revalidate
    command passes it) an ``--expiration-period`` option is appended:
    an optional non-negative integer (default ``None``) forwarded to
    ``StartCacheRevalidation`` as ``ExpirationPeriodSeconds``. When
    ``include_expiration`` is ``False`` (the purge command) the option
    is absent entirely, so supplying it to ``purge`` fails argument
    parsing as an unknown option.
    """
    arg_table = OrderedDict()
    arg_table['deployment-id'] = _ShortAliasArgument(
        name='deployment-id',
        short_name='-d',
        help_text=(
            'Deployment to target instead of the active deployment. '
            'A deployment ID is 10 lowercase letters '
            'and digits, and the deployment must belong to the --env '
            'environment. Shorthand: -d.'
        ),
        required=False,
    )
    arg_table['env'] = _ShortAliasArgument(
        name='env',
        short_name='-e',
        help_text=(
            'Environment whose deployment is targeted. Defaults to '
            'preview. Shorthand: -e.'
        ),
        default='preview',
        required=False,
    )
    # ``--tag`` is repeatable via ``action='append'``, so argparse collects
    # its value into a list (e.g. ``['posts']``). A scalar-string
    # ``argument_model`` (which ``cli_type_name='string'`` would create) makes
    # BasicCommand's schema validation reject that list with
    # "Invalid type for parameter input, value: ['posts'], ... valid types:
    # str". Drop the argument_model so the appended list passes through
    # unvalidated at the CLI layer (mirroring how ``nargs``-based args skip
    # schema validation); the list is validated by ``validate_cache_tags``
    # inside the command instead.
    tag_arg = CustomArgument(
        name='tag',
        action='append',
        help_text=(
            'Cache tag to match, as assigned in your app. '
            'Entries with any of the given tags are affected. Repeat '
            'the flag for several tags, up to 128. Each tag is up to '
            '256 characters and case-sensitive.'
        ),
        required=False,
    )
    tag_arg.argument_model = None
    # Not required at the argparse layer (validate_cache_tags enforces
    # it with a clearer message), but always required, so document it.
    tag_arg._DOCUMENT_AS_REQUIRED = True
    arg_table['tag'] = tag_arg
    arg_table['app'] = _ShortAliasArgument(
        name='app',
        short_name='-a',
        help_text=APP_ARG_HELP_TEXT,
        required=False,
    )
    if include_expiration:
        expiration_arg = CustomArgument(
            name='expiration-period',
            cli_type_name='integer',
            default=None,
            required=False,
            help_text=(
                'How long, in seconds, the stale content can still be '
                'served while it rebuilds, from 0 to 31536000 (one '
                'year). After that, a request waits for the fresh copy. '
                'With 0, stale content is never served.'
            ),
        )
        expiration_arg.argument_model = None
        arg_table['expiration-period'] = expiration_arg
    return arg_table


def submission_document(request):
    """The ``--output`` / ``--query`` form of
    :func:`render_submission_confirmation`: the request that was
    submitted, from :func:`build_cache_request`, under the service's
    member names. ``ExpirationPeriodSeconds`` is present only when
    ``revalidate`` sent one. The service echoes nothing back, so the
    document says what was submitted, not that any entry was dropped.
    """
    document = {
        'AppName': request['app_name'],
        'EnvironmentName': request['environment'],
        'DeploymentId': request['deployment_id'],
        'CacheTags': list(request['cache_tags']),
    }
    if 'expiration_period' in request:
        document['ExpirationPeriodSeconds'] = request['expiration_period']
    return document


def render_submission_confirmation(
    action, deployment_id, cache_tags, stream=None
):
    """Write a submission confirmation to stdout and return the message.

    Both cache subcommands call this on success to confirm the
    submitted scope. ``action`` is the human-readable verb label
    (``'Purge'`` for the purge command, ``'Revalidate'`` for the
    revalidate command). ``deployment_id`` is the resolved 10-char
    target deployment id and ``cache_tags`` is the validated tag list.

    The confirmation names the resolved deployment id (so callers can
    confirm which deployment was targeted) and the number of tags in
    the submitted scope. The service accepts the request with a
    ``202`` and echoes it back; the CLI confirms *submission*, not
    per-entry completion.

    ``stream`` defaults to ``sys.stdout``; it is a parameter only to
    keep the helper testable. Returns the written message (without the
    trailing newline).
    """
    out = stream if stream is not None else sys.stdout
    tag_count = len(cache_tags)
    tag_word = 'tag' if tag_count == 1 else 'tags'
    message = (
        f"{IN_PROGRESS_MARK} {action} submitted for deployment "
        f"'{deployment_id}' ({tag_count} {tag_word})."
    )
    out.write(message + '\n')
    return message


class DeploymentResolver:
    """Resolve the target deployment for a cache operation.

    Centralizes the ``-d`` / ``--deployment-id`` vs. active-deployment
    decision so the ``purge`` and ``revalidate`` commands stay
    consistent. Constructed with an injected
    :class:`~awscli.customizations.amplifygen3.api.AmplifyApiClient` (so it is
    testable against a mocked client), the resolved app name, and the
    target environment.

    Resolution mirrors the existing ``aws amplifygen3 deployment``
    subcommands and reuses the active-deployment extraction pattern from
    ``env/get.py`` (``_get_leader_url_and_active_deployment``): the active
    deployment is the ``RoutingConfig[0].DeploymentId`` of the alias whose
    ``Type == "ENVIRONMENT"``.
    """

    def __init__(self, api, app_name, environment):
        self._api = api
        self._app_name = app_name
        self._environment = environment

    def resolve(self, deployment_id=None):
        """Return the target deployment id, or raise if there is none.

        ``deployment_id`` is the value of the ``-d`` / ``--deployment-id``
        option.

        * When ``deployment_id`` is supplied, its format is validated
          locally via :func:`validate_deployment_id` (10-char
          ``[a-z0-9]``), then its existence is confirmed via
          ``api.get_deployment(app_name, environment, id)``. A missing
          deployment, or one of another environment, surfaces as
          :class:`~awscli.customizations.amplifygen3.exceptions.AmplifyResourceNotFoundError`
          naming the id (``get_deployment`` raises it on a 404, and
          ``check_deployment_environment`` on another environment). The
          active deployment is never consulted in this branch. The
          validated id is returned.

        * When ``deployment_id`` is omitted, the ``ENVIRONMENT`` alias's
          ``RoutingConfig`` is read via
          ``api.list_aliases(app_name, environment)`` and
          ``RoutingConfig[0].DeploymentId`` is returned. If there is no
          active deployment (no ``ENVIRONMENT`` alias, or an
          empty/absent ``RoutingConfig``), an
          :class:`~awscli.customizations.amplifygen3.exceptions.\
AmplifyResourceNotFoundError`
          naming the environment is raised.
        """
        if deployment_id is not None:
            validated_id = validate_deployment_id(deployment_id)
            # get_deployment raises AmplifyResourceNotFoundError on a 404,
            # naming the id/environment/app; let it propagate. It also
            # answers for another environment's id, so check the
            # environment it names. Active deployment resolution is
            # intentionally not consulted here.
            deployment = self._api.get_deployment(
                self._app_name,
                self._environment,
                validated_id,
            )
            check_deployment_environment(
                deployment,
                self._app_name,
                self._environment,
                validated_id,
            )
            return validated_id

        return self._resolve_active_deployment()

    def _resolve_active_deployment(self):
        """Return the environment's active deployment id or raise.

        Reads the ``ENVIRONMENT`` alias's ``RoutingConfig`` from
        ``list_aliases`` and returns ``RoutingConfig[0].DeploymentId``.
        Raises ``AmplifyResourceNotFoundError`` naming the environment when
        no active deployment can be resolved (no ``ENVIRONMENT`` alias, or
        an empty/absent ``RoutingConfig``).
        """
        aliases = self._api.list_aliases(
            self._app_name,
            self._environment,
        )
        for alias in aliases:
            if alias.get('Type') == 'ENVIRONMENT':
                routing = alias.get('RoutingConfig') or []
                deployment_id = (
                    routing[0].get('DeploymentId') if routing else None
                )
                if deployment_id:
                    return deployment_id
                break

        raise AmplifyResourceNotFoundError(
            f"No active deployment found for environment "
            f"'{self._environment}'. Deploy to this environment or "
            f"target a specific deployment with --deployment-id."
        )
