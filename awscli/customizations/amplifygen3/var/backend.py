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
"""Wire-shape adapter for the ``aws amplifygen3 var`` family.

:class:`VariableBackend` is the seam between the six leaf commands
(``download``, ``get``, ``list``, ``set``, ``unset``, ``upload``) and
:class:`~awscli.customizations.amplifygen3.api.AmplifyApiClient`. It exposes
a per-key API to the leaves while composing the bulk-only wire
contract underneath: the Smithy model only ships
``ListEnvironmentVariables``, ``PutEnvironmentVariables``, and
``DeleteEnvironmentVariables``. The wire's ``PutEnvironmentVariables``
is merge/upsert keyed by Variable Key (the service applies submitted
entries on top of the env's existing collection; Keys absent from
the request body are left unchanged), so per-key writes (``set``)
are a single PUT carrying one ``EnvVarInput``. Full-collection
replacement (``upload``) is composed as ``delete_missing_variables``
followed by ``bulk_upload_variables``.

Two normalizations are applied at the boundary:

* Missing ``Value`` (omitted by the wire for ``SENSITIVE`` entries
  per the ``EnvVarOutput`` shape) is rewritten to ``None`` so
  consumers (display, dotenv writer, property-based generators)
  see a uniform shape regardless of the entry's ``Type``.
* Missing ``Comment`` (truly optional) is rewritten to ``None``.

The wire's ``Type`` field replaces the design's earlier ``IsSecret``
boolean. The single source of truth for "is this entry sensitive?"
is :func:`_is_sensitive`, which defaults to ``False`` when ``Type``
is missing -- the failure mode for a malformed wire payload is to
render the value as plaintext, which is loud rather than silent.
"""

import random
import time

from awscli.customizations.amplifygen3.arn_utils import build_environment_arn
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceConflictError,
)
from awscli.customizations.amplifygen3.var.integration_vars import (
    compute_integration_variables,
)

# The service keeps an environment's variables in one record, so two writes
# at once race for it. It retries that itself and, when it gives up, answers
# ``ConflictException`` "Environment variables for <env> were modified
# concurrently. Retry the request." All conflicts share that wire code, so
# the message is the only thing that tells this one from the others.
_CONCURRENT_WRITE_MESSAGE = 'were modified concurrently'

# Seconds to wait before each further attempt at a write that lost that
# race: four attempts in all, about two seconds at most. Each wait is
# jittered so writers that collided do not collide again in step.
_CONCURRENT_WRITE_RETRY_DELAYS = (0.25, 0.5, 1.0)


def _is_concurrent_write(error):
    """Whether ``error`` says the write lost the race for the environment's
    variables, which a retry can win. Other conflicts are not retried."""
    return isinstance(
        error, AmplifyResourceConflictError
    ) and _CONCURRENT_WRITE_MESSAGE in str(error)


def _retry_concurrent_write(write):
    """Run ``write()``, retrying it when it loses the race for the
    environment's variables, and return what it returns.

    Every write to an environment's variables (set, unset, upload) takes the
    same record under the same lock, so they lose the same race and share
    this. The loser changed nothing, so repeating the write is safe: after a
    short jittered wait, up to three more times
    (:data:`_CONCURRENT_WRITE_RETRY_DELAYS`). Any other error is raised at
    once.
    """
    for delay in (*_CONCURRENT_WRITE_RETRY_DELAYS, None):
        try:
            return write()
        except AmplifyResourceConflictError as e:
            if not _is_concurrent_write(e):
                raise
            if delay is None:
                # Out of attempts. Losing the race says nothing wrong with
                # the request, so running it again can win it: mark it
                # retryable for a caller that reads that (an agent), and say
                # the CLI has already tried, which the service's own "Retry
                # the request." does not.
                raise e.with_message(
                    str(e),
                    hint=(
                        'The CLI already retried this write '
                        f'{len(_CONCURRENT_WRITE_RETRY_DELAYS)} times. '
                        'Run the command again, or run the commands that '
                        "change this environment's variables one after "
                        'another.'
                    ),
                    retryable=True,
                )
            time.sleep(delay / 2 + random.uniform(0, delay / 2))


def _is_sensitive(variable):
    """Return ``True`` iff the variable's ``Type`` is ``'SENSITIVE'``.

    Centralizes the predicate so every consumer (the dotenv writer,
    the masking helper, the backend itself) consults a single
    definition. Defaults to ``False`` for missing or unknown
    ``Type`` values.
    """
    return variable.get('Type') == 'SENSITIVE'


def _normalize_output(variable):
    """Normalize a wire ``EnvVarOutput`` entry to the in-memory shape.

    The wire omits ``Value`` for ``SENSITIVE`` entries and may omit
    ``Comment`` for any entry. Both are rewritten to ``None`` so
    downstream code can rely on a uniform ``{Key, Value, Type,
    Comment, Scope}`` shape without ``KeyError``s or per-call
    branching.
    """
    return {
        'Key': variable['Key'],
        'Value': variable.get('Value'),
        'Type': variable.get('Type', 'PLAINTEXT'),
        'Comment': variable.get('Comment'),
        # ``Scope`` is optional on the wire and the model documents ALL as
        # its default, so an entry written before scopes existed reads as
        # ALL rather than as unknown.
        'Scope': variable.get('Scope') or 'ALL',
    }


def _to_envvar_input(variable):
    """Translate an in-memory variable dict to the wire's
    ``EnvVarInput`` shape.

    Wire shape per the Smithy model:
    ``{Key, Value, Type, Comment?, Scope?}``.
    ``Value`` is required (``@length(min: 1)``) -- callers must
    re-supply a value for ``SENSITIVE`` entries before invoking
    ``put_environment_variables``; the wire rejects missing or empty
    values. ``Comment`` is omitted from the request body when
    ``None`` so the service's ``@length(max: 1024)`` validation is not
    triggered for entries that simply have no comment.

    ``Scope`` (``BUILD`` | ``RUNTIME`` | ``ALL`` | ``BACKEND``) is
    omitted the same way, and omitting it is load-bearing rather than
    merely tidy: the service keeps the scope a key already has when the
    submitted entry carries none, and defaults a brand-new key to
    ``ALL``. So rewriting a value or a comment cannot silently move a
    ``BACKEND`` variable -- the one an auth config is allowed to
    reference -- to ``ALL``, which is what sending a default here
    would do.
    """
    body = {
        'Key': variable['Key'],
        'Value': variable['Value'],
        'Type': variable.get('Type', 'PLAINTEXT'),
    }
    comment = variable.get('Comment')
    if comment is not None:
        body['Comment'] = comment
    scope = variable.get('Scope')
    if scope is not None:
        body['Scope'] = scope
    return body


class VariableBackend:
    """Per-key adapter over :class:`AmplifyApiClient` for ``amplifygen3 var``.

    Constructed by each leaf command with the resolved app name
    and the API client for the active session/region. The optional
    ``region`` / ``account_id`` arguments are required only by
    :meth:`list_integration_variables`, which builds an
    ``EnvironmentArn`` for the
    :func:`~awscli.customizations.amplifygen3.var.integration_vars.\
compute_integration_variables` aggregator. Leaf commands that do not
    need integration-variable detection (``download``, ``get``,
    ``list``, ``unset``) may construct the backend without those
    fields.
    """

    def __init__(
        self,
        api_client,
        app_name,
        *,
        region=None,
        account_id=None,
    ):
        self._api = api_client
        self._app_name = app_name
        self._region = region
        self._account_id = account_id

    def _build_environment_arn(self, environment):
        """Return the ``EnvironmentArn`` for the given env.

        The service scopes ``IntegrationConnection``s by
        ``EnvironmentArn``, which has the canonical shape
        ``arn:aws:amplifygen3:<region>:<account>:app/<app>/
        environment/<env>``. Constructed locally so the backend can
        forward it to
        :func:`compute_integration_variables` without involving the
        leaf command in ARN plumbing.

        Raises :class:`ValueError` when ``region`` or ``account_id``
        was not supplied at construction time -- this signals a
        leaf-command bug (forgot to wire the resource-region /
        account into the backend) rather than a user error.
        """
        if self._region is None or self._account_id is None:
            raise ValueError(
                'VariableBackend was constructed without region / '
                'account_id; list_integration_variables requires both '
                'to build the EnvironmentArn.'
            )
        return build_environment_arn(
            region=self._region,
            account_id=self._account_id,
            app_name=self._app_name,
            env_name=environment,
        )

    def list_variables(self, environment):
        """Return the list of variable dicts for the environment.

        Wraps :meth:`AmplifyApiClient.list_environment_variables`,
        which reads every page of the environment's variables.
        Normalizes each entry to the uniform
        ``{Key, Value, Type, Comment, Scope}`` shape: missing ``Value``
        (omitted by the wire for ``SENSITIVE`` entries) becomes
        ``None``, and missing ``Comment`` (truly optional) becomes
        ``None``. Display layers are responsible for substituting
        the mask token for sensitive entries -- the backend does
        not mask.

        Returns an empty list when the env has no variables.
        :class:`AmplifyError` from the wire (e.g. env not found,
        auth failure) propagates unchanged.
        """
        entries = self._api.list_environment_variables(
            self._app_name,
            environment,
        )
        return [_normalize_output(entry) for entry in entries]

    def get_variable(self, environment, key):
        """Return the variable dict for ``key`` in ``environment``,
        or ``None`` when absent.

        Implementation: :meth:`list_variables` followed by a linear
        filter. The wire has no per-key GET -- the only read
        operation is the paginated ``ListEnvironmentVariables`` --
        so a key is found only by reading every page.
        """
        for variable in self.list_variables(environment):
            if variable['Key'] == key:
                return variable
        return None

    def set_variable(
        self,
        environment,
        key,
        value,
        *,
        sensitive=False,
        comment=None,
        scope=None,
    ):
        """Set or replace a single variable.

        The wire's ``PutEnvironmentVariables`` is merge/upsert
        keyed by Variable Key: the service applies the submitted entries
        on top of the env's existing collection (submitted entries
        win on Key conflict), and Keys present in the env but
        absent from the request body are left unchanged.

        This method therefore issues a single PUT carrying exactly
        one ``EnvVarInput``. There is no preceding LIST and no
        merge step on the CLI side -- siblings (including SENSITIVE
        entries whose Value the wire would redact on List) are
        untouched precisely because they are not part of the
        submitted body.

        ``sensitive`` selects between the ``EnvVarType`` enum values
        (``'SENSITIVE'`` when truthy, ``'PLAINTEXT'`` otherwise).
        ``comment`` is forwarded as ``EnvVarComment`` when not
        ``None``; ``None`` causes the field to be omitted from the
        wire payload.

        ``scope`` behaves the same way, but its omission carries
        meaning: the service keeps an existing key's stored scope when the
        request omits one, so ``None`` means "leave the scope alone"
        rather than "reset it to the default". Only a brand-new key
        takes the default (``ALL``). This is why the type semantics
        below do NOT apply to scope.

        Type semantics: when an existing entry under ``key`` is
        already SENSITIVE and the caller passes ``sensitive=False``,
        the entry is rewritten to PLAINTEXT (the submitted record
        fully replaces the existing one). Symmetrically,
        ``sensitive=True`` on an existing PLAINTEXT entry promotes
        it to SENSITIVE.

        Concurrency: a write that loses the race for the environment's
        variables to another writer's is answered with a conflict that
        says the variables "were modified concurrently". The write is a
        merge/upsert of one key, so repeating it is safe and this method
        does, up to three more times (:func:`_retry_concurrent_write`),
        then raises that conflict, marked retryable and with a hint that
        the CLI already retried. Any other error is raised at once.
        Writers of the *same* key can both succeed, the later replacing
        the earlier; the service does not report that, so nothing here
        can retry it.
        """
        new_type = 'SENSITIVE' if sensitive else 'PLAINTEXT'
        new_entry = {
            'Key': key,
            'Value': value,
            'Type': new_type,
            'Comment': comment,
            'Scope': scope,
        }
        payload = [_to_envvar_input(new_entry)]
        _retry_concurrent_write(
            lambda: self._api.put_environment_variables(
                self._app_name,
                environment,
                payload,
            )
        )

    def unset_variable(self, environment, key):
        """Remove a single variable from the environment.

        Wraps :meth:`AmplifyApiClient.delete_environment_variables`
        with a single-element ``Keys`` list. The
        :class:`AmplifyError` translated from a 404 by the API client
        propagates unchanged -- the caller (the ``unset`` leaf
        command) renders it through the standard error envelope
        without re-wrapping. The wire DELETE is ``@idempotent`` and
        is side-effect-free on the failure path, so an env is never
        left partially modified by a failed unset, and one that lost the
        race for the environment's variables is retried
        (:func:`_retry_concurrent_write`).
        """
        _retry_concurrent_write(
            lambda: self._api.delete_environment_variables(
                self._app_name,
                environment,
                [key],
            )
        )

    def bulk_upload_variables(self, environment, variables):
        """Upsert the env's variable collection in one wire call.

        Wraps :meth:`AmplifyApiClient.put_environment_variables`.
        Translates each in-memory dict to the wire's ``EnvVarInput``
        shape (``{Key, Value, Type, Comment?, Scope?}``) before the PUT.

        Wire semantics: merge/upsert keyed by Variable Key. Keys
        present in the env but absent from ``variables`` are left
        unchanged, not removed. The ``amplifygen3 var upload`` flow
        composes a preceding :meth:`delete_missing_variables` call
        to obtain full-collection replacement on top of this PUT.
        """
        payload = [_to_envvar_input(v) for v in variables]
        _retry_concurrent_write(
            lambda: self._api.put_environment_variables(
                self._app_name,
                environment,
                payload,
            )
        )

    def delete_missing_variables(self, environment, keep_keys):
        """Remove every variable whose Key is not in ``keep_keys``.

        Used by ``amplifygen3 var upload`` to obtain full-collection
        replacement on top of the wire's merge/upsert
        ``PutEnvironmentVariables``: the upload flow lists the
        diff between the env's current Keys and the parsed Keys,
        deletes the difference, and then PUTs the parsed entries.

        Implementation: ``list_variables(env)`` -> diff against
        ``keep_keys`` -> :meth:`AmplifyApiClient.delete_environment_variables`
        with the removed Keys when the diff is non-empty. Skips the
        wire DELETE entirely when every existing Key is already in
        ``keep_keys`` (the Smithy ``@length(min: 1)`` constraint
        on the ``Keys`` list means an empty DELETE cannot be sent;
        the helper handles that as a no-op).

        Returns the list of removed Keys (empty when nothing was
        deleted) so callers can render a useful summary message.
        """
        keep = set(keep_keys)
        existing = [v['Key'] for v in self.list_variables(environment)]
        removed = [key for key in existing if key not in keep]
        if removed:
            self._api.delete_environment_variables(
                self._app_name,
                environment,
                removed,
            )
        return removed

    def list_integration_variables(self, environment):
        """Return the integration variable map for the environment.

        Pass-through to
        :func:`~awscli.customizations.amplifygen3.var.integration_vars.\
compute_integration_variables`. The aggregator walks the env's
        ``IntegrationConnection``s and computes the effective Keys
        each connected integration contributes (``KeyOverride or
        Key`` per :mod:`var.integration_vars`).

        Returns ``dict[str, {'Key', 'Value', 'Type', 'IntegrationName',
        'IntegrationId'}]`` keyed by effective Key. Returns an
        empty dict when no integrations are connected.
        """
        environment_arn = self._build_environment_arn(environment)
        return compute_integration_variables(
            self._api,
            self._app_name,
            environment_arn,
        )
