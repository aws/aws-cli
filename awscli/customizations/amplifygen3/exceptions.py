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


import re
import socket
from urllib.parse import urlparse

import urllib3.exceptions as urllib3_exceptions
from botocore.exceptions import (
    ConnectionError,
    EndpointConnectionError,
    HTTPClientError,
)

from awscli.customizations.amplifygen3.error_category import (
    CLI_ERROR,
    CUSTOMER_ERROR,
    SERVICE_ERROR,
    deployment_failure_category,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CLIENT_ERROR_RC,
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
    SERVICE_FAILURE_RC,
    SERVICE_NOT_AUTHORIZED_RC,
    SERVICE_NOT_FOUND_RC,
    SERVICE_QUOTA_RC,
    SERVICE_THROTTLED_RC,
    SERVICE_VALIDATION_RC,
    UNKNOWN_OUTCOME_RC,
    UNREACHABLE_RC,
)


class AmplifyError(Exception):
    """Base exception for all Amplify CLI errors. Results in RC 255.

    ``exit_code`` is a class attribute, so a subclass declares its own
    return code and ``AmplifyBaseCommand._run_main`` picks it up with no
    per-command plumbing. RC 255 here means "an Amplify failure we have
    not classified"; see :mod:`awscli.customizations.amplifygen3.exit_codes` for
    the contract and the reasoning behind the numbers.

    Carries an optional client-side error envelope beyond the message:

    * ``hint`` — a one-line next step the user can take
      (e.g. ``"Run 'aws amplifygen3 app list' to see your apps."``).
    * ``retryable`` — ``True`` when retrying the same command may
      succeed (throttling, transient service failure), ``False`` when
      it will not (validation, not-found), ``None`` when unknown.
    * ``code`` — a stable ``SCREAMING_SNAKE_CASE`` identifier for the
      error scenario. Optional today; slots for a future error-catalog
      codes as they are adopted.
    * ``request_id`` — the service request id, when the error
      originated from a service call. Emitted as ``RequestId`` in
      structured error output (``--cli-error-format json``) so a failure
      can be correlated service-side. Shown in human output only when
      ``show_ids`` is set, and not sent in telemetry.
    * ``deployment_id`` — the deployment the failure belongs to, when
      one was created.
    * ``notes`` — lines a command attaches to a failure it caught, to say
      what the failed command left behind (``app create`` reports the app and
      IAM roles it made). A plain attribute, not a constructor argument: the
      command that knows sets it on the error it is re-raising. Shown after
      the hint, and as ``Notes`` in structured error output.
    * ``show_ids`` — print ``deployment_id`` and ``request_id`` in the
      human rendering. ``deploy`` sets it, so a customer can quote them.
    * ``category`` — who is at fault, for telemetry: one of the values in
      :mod:`~awscli.customizations.amplifygen3.error_category`. A class
      attribute, so the class alone decides it: each subclass pins its
      own, and the base leaves it ``None`` so telemetry infers it from
      the HTTP status or the exception it was raised from (see
      :func:`~awscli.customizations.amplifygen3.telemetry.error_classifier.error_category`),
      resolving an error with no other signal to a customer error. A
      failure that is not the customer's raises the subclass that says
      whose it is -- :class:`InternalCLIError` for a broken internal
      contract, :class:`UnexpectedResponseError` or
      :class:`OperationFailedError` for a service that misbehaved
      without an HTTP error. It never affects ``exit_code``.

    Errors built by :func:`translate_client_error` additionally carry
    ``wire_code`` and ``status`` (the service's own error code and HTTP
    status), so call sites can branch on the wire contract without
    holding on to the original ``ClientError``.

    All fields are keyword-only and optional, so the long-standing
    ``raise AmplifyError('message')`` construction keeps working
    unchanged, as does ``str(e)`` (still just the message).
    """

    exit_code = GENERAL_ERROR_RC
    service_exit_code = CLIENT_ERROR_RC

    #: Class-level defaults so subclasses can pin envelope semantics
    #: (e.g. throttling errors are always retryable) without every
    #: raise site repeating them.
    retryable = None
    code = None
    notes = ()
    category = None

    def __init__(
        self,
        message='',
        *,
        hint=None,
        retryable=None,
        code=None,
        request_id=None,
        wire_code=None,
        status=None,
        deployment_id=None,
        show_ids=False,
    ):
        super().__init__(message)
        self.hint = hint
        if retryable is not None:
            self.retryable = retryable
        if code is not None:
            self.code = code
        self.request_id = request_id
        self.wire_code = wire_code
        self.status = status
        self.deployment_id = deployment_id
        self.show_ids = show_ids
        if wire_code is not None or status is not None:
            # A request reached the service and the service answered
            # with an error, so the service-side code applies. The
            # class attribute above is for the same class raised by
            # the CLI itself, before or without any call.
            self.exit_code = type(self).service_exit_code

    def with_message(self, message, *, hint=None, retryable=None, code=None):
        """Return a copy of this error with a different message.

        Lets a call site replace the service's wording with something
        specific to the resource it was operating on -- e.g. turning a
        bare 409 into ``"Integration 'foo' already exists."`` -- without
        dropping the envelope. ``request_id``, ``wire_code``, ``status``,
        ``deployment_id``, ``show_ids``, the class itself and whatever a
        subclass rebuilds itself from (:meth:`_rebuild_kwargs`) are
        preserved, so nothing that structured error output, telemetry's
        error classification, or a caller's ``isinstance`` check depends
        on is lost.

        The copy inherits this error's ``__cause__`` rather than being
        chained to this error, so a rewording adds no link to the
        exception chain: a traceback shows the wire failure as the cause
        of the error the user sees, not an identical error of the same
        class in between. That makes ``raise e.with_message(...)`` the
        correct call, with no ``from`` clause. ``__suppress_context__``
        is needed alongside ``__cause__`` because raising inside an
        ``except`` block sets ``__context__`` implicitly, which would
        otherwise still print the error being reworded.
        """
        new = type(self)(
            message,
            hint=hint if hint is not None else self.hint,
            retryable=retryable if retryable is not None else self.retryable,
            code=code if code is not None else self.code,
            request_id=self.request_id,
            wire_code=self.wire_code,
            status=self.status,
            deployment_id=self.deployment_id,
            show_ids=self.show_ids,
            **self._rebuild_kwargs(),
        )
        new.__cause__ = self.__cause__
        new.__suppress_context__ = True
        return new

    def _rebuild_kwargs(self):
        """Constructor arguments of a subclass's own, for :meth:`with_message`.

        A subclass whose ``__init__`` takes more than the base's keywords
        returns them here, so a reworded copy keeps that state.
        """
        return {}

    @classmethod
    def from_client_error(
        cls, error, message=None, *, hint=None, code=None, retryable=None
    ):
        """Build an envelope-carrying error from a botocore ``ClientError``.

        Extracts what the wire already gives us for free and is thrown
        away nearly everywhere today:

        * ``ResponseMetadata.RequestId`` → ``request_id``
        * ``Error.Code`` / HTTP status → ``wire_code`` / ``status``
        * ``Error.Type`` (``Sender``/``Receiver``) and the HTTP status →
          a ``retryable`` default when the caller does not pass one
          (Receiver/5xx/429 → retryable, Sender/4xx → not)

        ``message`` defaults to the service's own message so service detail
        is preserved rather than replaced. The original exception should
        still be chained by the caller (``raise ... from error``).

        Prefer :func:`translate_client_error`, which picks the right
        subclass first; call this directly only when the class is
        already known.
        """
        response = getattr(error, 'response', None) or {}
        error_body = response.get('Error') or {}
        metadata = response.get('ResponseMetadata') or {}
        wire_code = error_body.get('Code', '')
        status = metadata.get('HTTPStatusCode')
        if message is None:
            message = error_body.get('Message') or _no_message_fallback(status)
        if retryable is None:
            retryable = _infer_retryable(
                error_body.get('Type'), wire_code, status
            )
        return cls(
            message,
            hint=hint,
            retryable=retryable,
            code=code,
            request_id=metadata.get('RequestId'),
            wire_code=wire_code,
            status=status,
        )


def _no_message_fallback(status):
    """Message to use when the service sends an error with no message.

    Never fall back to ``str(error)``: botocore renders that as ``An
    error occurred (Code) when calling the Op operation: ...``, which is
    the operation-name-and-exception-class prose this layer exists to
    keep away from customers.
    """
    if status is not None and status >= 500:
        return 'The service encountered an error and did not return details.'
    return 'The service rejected the request and did not return details.'


#: Wire error codes that indicate a transient condition worth retrying,
#: used when neither ``Error.Type`` nor the HTTP status is conclusive.
#:
#: Provenance, so this list stays defensible:
#:
#: * ``ThrottlingException`` (429) and ``InternalServerException`` (500)
#:   are this service's own, from
#:   ``botocore/data/amplifygen3/2025-09-18/service-2.json``.
#:   ``ThrottlingException`` is also one of botocore's generic throttle
#:   codes below, so it covers both sources with one entry.
#: * ``TooManyRequestsException`` and ``InternalFailureException`` are
#:   earlier names that some stages still return — see
#:   :data:`_ERROR_CLASS_BY_WIRE_CODE` for why stale keys are retained.
#: * The rest are the throttle codes botocore itself retries
#:   (``ThrottledRetryableChecker._THROTTLED_ERROR_CODES``) that are
#:   reachable from the non-Amplify clients this CLI creates — ``logs``,
#:   ``route53``, ``iam``, ``sts``, ``secretsmanager``. Several are
#:   unmodeled classic wire codes (``Throttling``,
#:   ``RequestLimitExceeded``), which is why they are listed by name
#:   rather than discovered from a service model.
#:
#: 5xx codes are deliberately NOT enumerated — the HTTP status class
#: check in :func:`_infer_retryable` already covers every one of them.
_RETRYABLE_WIRE_CODES = frozenset(
    {
        # Amplify service
        'ThrottlingException',
        'InternalServerException',
        # Amplify service, earlier names some stages still return
        'TooManyRequestsException',
        'InternalFailureException',
        # Throttling across the AWS clients the CLI creates
        'Throttling',
        'ThrottledException',
        'RequestThrottled',
        'RequestThrottledException',
        'RequestLimitExceeded',
        'SlowDown',
        'ServiceUnavailableException',
        # Route 53 returns this while a prior change is still propagating
        'PriorRequestNotComplete',
        # wafv2 returns these while a web ACL change is still propagating:
        # a freshly created web ACL reports as unavailable for a short
        # window, so the firewall association succeeds on retry.
        'WAFUnavailableEntityException',
        'WAFInternalErrorException',
    }
)

#: Quota exhaustion, which botocore's throttle list conflates with
#: throttling. This service models ``ServiceQuotaExceededException`` as
#: a 402: the request will not succeed on retry, it needs a limit
#: increase or a resource deleted. Checked before
#: :data:`_RETRYABLE_WIRE_CODES` so we never tell a user to retry into
#: a wall.
#:
#: ``LimitExceededException`` is not modeled by this service; several of
#: the other AWS clients this CLI creates return it.
_QUOTA_WIRE_CODES = frozenset(
    {
        'LimitExceededException',
        'ServiceQuotaExceededException',
    }
)


def _infer_retryable(error_type, error_code, http_status):
    """Best-effort retryability from the signals already on the wire.

    Returns ``True``/``False`` when a signal is conclusive, ``None``
    when nothing on the wire says either way. Precedence: quota codes,
    then transient wire codes, then the HTTP status class, then the
    SOAP-style ``Error.Type``.
    """
    if error_code in _QUOTA_WIRE_CODES:
        return False
    if error_code in _RETRYABLE_WIRE_CODES:
        return True
    if http_status is not None:
        if http_status == 429 or http_status >= 500:
            return True
        if 400 <= http_status < 500:
            return False
    if error_type == 'Receiver':
        return True
    if error_type == 'Sender':
        return False
    return None


class AuthError(AmplifyError):
    """Raised when AWS credentials are missing or invalid."""

    exit_code = CONFIGURATION_ERROR_RC
    category = CUSTOMER_ERROR
    service_exit_code = SERVICE_NOT_AUTHORIZED_RC

    retryable = False


class ConfigError(AmplifyError):
    """Raised when the configuration file is missing or invalid."""

    exit_code = CONFIGURATION_ERROR_RC
    category = CUSTOMER_ERROR

    retryable = False


class ValidationError(AmplifyError):
    """Raised when user input fails validation (e.g., invalid flags, time ranges)."""

    exit_code = PARAM_VALIDATION_ERROR_RC
    category = CUSTOMER_ERROR
    service_exit_code = SERVICE_VALIDATION_RC

    retryable = False


class NetworkError(AmplifyError):
    """Raised when the service could not be reached at all.

    The request was NOT delivered: DNS or endpoint resolution failed,
    the connection was refused, the connect attempt timed out, or TLS
    would not come up. Retrying is safe because nothing was acted on.

    Distinct from :class:`UnknownOutcomeError`, where the connection did
    come up and the outcome is not knowable.
    """

    exit_code = UNREACHABLE_RC
    category = CUSTOMER_ERROR

    retryable = True


class UnknownOutcomeError(AmplifyError):
    """Raised when a request was sent but no response came back.

    The connection was established and then broke, or the read timed
    out, so the request may already have been delivered and acted on.
    Retrying is NOT automatically safe: a repeated non-idempotent
    mutation could apply twice.

    ``retryable`` is deliberately left ``None`` rather than ``False``.
    ``False`` means "retrying cannot help", which is not true here, and
    ``True`` would print an invitation to retry into a possible double
    write. ``None`` renders no retry line at all, which is the honest
    answer; the hint tells the caller what to do instead.
    """

    exit_code = UNKNOWN_OUTCOME_RC
    category = SERVICE_ERROR

    def __init__(self, message='', *, hint=None, **kwargs):
        if hint is None:
            hint = 'Check whether the change took effect before retrying.'
        super().__init__(message, hint=hint, **kwargs)


class GitConnectionError(AmplifyError):
    """Raised when the GitHub App is not installed or git connection fails."""

    exit_code = CONFIGURATION_ERROR_RC
    category = CUSTOMER_ERROR

    retryable = False


class GitLabConnectionError(AmplifyError):
    """Raised when no GitLab account is connected to Amplify."""

    exit_code = CONFIGURATION_ERROR_RC
    category = CUSTOMER_ERROR

    retryable = False


class AmplifyResourceConflictError(AmplifyError):
    """Raised when an Amplify resource is in a state that refuses the request.

    Maps to ``ConflictException`` / HTTP 409 responses from the Amplify
    service. Inherits from :class:`AmplifyError` so existing
    ``except AmplifyError`` callers continue to catch it, while callers that
    need to react to a conflict specifically -- e.g. ``network delete``,
    which enriches the "still attached" conflict with the list of
    environments still using the connector -- can catch this subclass
    directly.
    """

    exit_code = SERVICE_CONFLICT_RC
    category = CUSTOMER_ERROR
    service_exit_code = SERVICE_CONFLICT_RC

    retryable = False


class AmplifyResourceNotFoundError(AmplifyError):
    """Raised when an Amplify service resource (e.g., an alias) is not found.

    Maps to ``ResourceNotFoundException`` / HTTP 404 responses from the
    Amplify service. Inherits from :class:`AmplifyError` so existing
    ``except AmplifyError`` callers continue to catch it, while callers that
    need to distinguish "not found" from other failures can catch this
    subclass directly.
    """

    exit_code = SERVICE_NOT_FOUND_RC
    category = CUSTOMER_ERROR
    service_exit_code = SERVICE_NOT_FOUND_RC

    retryable = False


class AmplifyThrottledError(AmplifyError):
    """Raised when the service throttles the request (HTTP 429).

    Always retryable; the default hint tells the user to back off and
    retry rather than leave the service's bare throttling message as a
    dead end.
    """

    exit_code = SERVICE_THROTTLED_RC
    category = SERVICE_ERROR
    service_exit_code = SERVICE_THROTTLED_RC

    retryable = True

    def __init__(self, message='', *, hint=None, **kwargs):
        if hint is None:
            hint = 'Wait a moment and retry the command.'
        super().__init__(message, hint=hint, **kwargs)


class AmplifyServiceError(AmplifyError):
    """Raised when the service fails internally (HTTP 5xx).

    Always retryable. Raise it via :meth:`from_client_error` so the
    request id is captured for structured error output — an internal
    failure with no way to correlate it service-side is unsupportable.
    """

    exit_code = SERVICE_FAILURE_RC
    category = SERVICE_ERROR
    service_exit_code = SERVICE_FAILURE_RC

    retryable = True


class AmplifyQuotaExceededError(AmplifyError):
    """Raised when an account or resource quota is exhausted.

    Distinct from :class:`AmplifyThrottledError`: retrying does not help,
    the customer needs a limit increase or has to delete something.
    This service models it as ``ServiceQuotaExceededException`` (402).
    """

    exit_code = SERVICE_QUOTA_RC
    category = CUSTOMER_ERROR
    service_exit_code = SERVICE_QUOTA_RC

    retryable = False


class InternalCLIError(AmplifyError):
    """Raised when the CLI breaks one of its own internal contracts.

    For checks that no input can reach: an API client method called
    without the arguments it requires, a plugin registered twice, a
    helper that returned without the result it promised. The commands
    validate what the customer passes before calling into these, so
    reaching one is a defect in the CLI, and telemetry alarms on it.

    A check that customer input can reach is a :class:`ValidationError`
    instead.
    """

    category = CLI_ERROR


class UnexpectedResponseError(AmplifyError):
    """Raised when a service answers, but the answer cannot be used.

    The call did not fail with an error response: it succeeded, or got a
    status no caller expects, and the response is missing a field the
    CLI needs, or contradicts what the API promises (two connections
    where only one can exist, say). Nothing the customer did produces
    that, so it is attributed to the service.
    """

    category = SERVICE_ERROR


class OperationFailedError(AmplifyError):
    """Raised when an accepted asynchronous operation ends in a failed state.

    The request that started it succeeded; the resource then reported a
    failure status (``ENABLE_FAILED``, ``ROLLED_BACK``, ...). The resources
    this applies to carry no reason code that would attribute the failure
    more precisely, so it is attributed to the service.
    """

    category = SERVICE_ERROR


class DeploymentFailedError(AmplifyError):
    """Raised when a deployment ends ``FAILED``, ``CANCELLED`` or ``EXPIRED``.

    Attributed by the deployment's ``StatusReasonCode``: the customer's own
    build, source, configuration or limits make it a customer error; a
    failure inside the service, or a code this CLI does not know, a
    service error (see
    :func:`~awscli.customizations.amplifygen3.error_category.deployment_failure_category`).
    """

    def __init__(self, message='', *, reason_code=None, **kwargs):
        super().__init__(message, **kwargs)
        self.reason_code = reason_code
        self.category = deployment_failure_category(reason_code)

    def _rebuild_kwargs(self):
        return {'reason_code': self.reason_code}


class SelectionCancelled(AmplifyError):
    """Raised when the user cancels an interactive selection (q/esc/ctrl+c).

    A caller where selecting nothing is a valid outcome catches this class
    by name. Uncaught, it renders and exits like any other ``AmplifyError``;
    telemetry reports it as a cancel rather than a failure, the same as a
    ``KeyboardInterrupt``.
    """


class ReportedFailure(Exception):
    """A failure the command has already reported, ending in ``exit_code``.

    For a command that renders its own failure output: a run over several
    environments where some failed, or a watch that ended on a resource in
    a failed state. ``AmplifyBaseCommand._run_main`` exits with
    ``exit_code`` and prints nothing more.

    It is raised rather than the code being returned so telemetry learns
    *why* the command failed. A bare non-zero return carries no cause, so
    the failure could not be attributed to the CLI, the customer or the
    service.

    Carries either:

    * ``errors`` -- the exceptions behind the failure, classified exactly
      as if one of them had been raised (the most severe one wins), or
    * ``reason`` and ``category`` -- when the failure is a state read from
      the service rather than an exception, e.g. a domain in ``error``.
      ``reason`` is the telemetry ``exitReason``; ``category`` is one of
      :mod:`~awscli.customizations.amplifygen3.error_category`.

    Deliberately not an :class:`AmplifyError`: the output has already been
    written, so no ``except AmplifyError`` on the way up may render it
    again.
    """

    def __init__(self, exit_code, *, errors=(), reason=None, category=None):
        errors = tuple(errors)
        if not errors and (reason is None or category is None):
            raise TypeError(
                'ReportedFailure needs the errors behind the failure, or '
                'both a reason and a category.'
            )
        super().__init__(f'Command failed with exit code {exit_code}.')
        self.exit_code = exit_code
        self.errors = errors
        self.reason = reason
        self.category = category


#: Modeled Amplify exception name → CLI error class.
#:
#: Keyed on the exception NAME rather than the HTTP status class,
#: because the status alone is misleading for several shapes:
#:
#: * ``PendingForkPullRequestNotFoundException`` is 422, the only one in
#:   the API, so a 404-based rule misses it and a generic 4xx rule would
#:   call a not-found a validation error.
#: * ``ServiceQuotaExceededException`` is 402.
#: * ``RoleNotAssumableException`` is 409 but is a customer IAM
#:   misconfiguration, not a resource conflict. ``CreateDeployment`` is
#:   the only operation that throws it.
#:
#: ``ConflictException`` is thrown by 34 operations. It MUST be mapped:
#: a lookup miss falls through to the status-class branch in
#: :func:`error_class_for_wire`, which does reach
#: :class:`AmplifyResourceConflictError` for a 409, but only when the
#: response carries a status — so a miss here degrades silently rather
#: than failing loudly.
#:
#: Keys for earlier error names are deliberately kept. The
#: service model this CLI ships is ahead of some stages, and the CLI
#: defaults to Prod: operation and member names cannot be dual-supported
#: because botocore derives them from the model, but this map is a plain
#: lookup, so an extra key costs nothing while a missing one silently
#: downgrades error handling. Drop them once every stage is migrated.
#:
#: Verified against ``botocore/data/amplifygen3/2025-09-18/service-2.json``,
#: this service's service model.
_ERROR_CLASS_BY_WIRE_CODE = {
    # 400
    'ValidationException': ValidationError,
    # 402
    'ServiceQuotaExceededException': AmplifyQuotaExceededError,
    # 403
    'AccessDeniedException': AuthError,
    'UnauthorizedException': AuthError,
    # 404
    'ResourceNotFoundException': AmplifyResourceNotFoundError,
    'NotFoundException': AmplifyResourceNotFoundError,
    # 422
    'PendingForkPullRequestNotFoundException': AmplifyResourceNotFoundError,
    # 409
    'ConflictException': AmplifyResourceConflictError,
    'RoleNotAssumableException': ValidationError,
    # 429
    'ThrottlingException': AmplifyThrottledError,
    # 500
    'InternalServerException': AmplifyServiceError,
    # --- Earlier names some stages still return (see note above) ---
    # 400
    'BadRequestException': ValidationError,
    'LimitExceededException': AmplifyQuotaExceededError,
    # 422
    'PendingForkPRNotFoundException': AmplifyResourceNotFoundError,
    # 409
    'ResourceConflictException': AmplifyResourceConflictError,
    'DomainAlreadyExistsException': AmplifyResourceConflictError,
    'DomainConflictException': AmplifyResourceConflictError,
    # 429
    'TooManyRequestsException': AmplifyThrottledError,
    # 500
    'InternalFailureException': AmplifyServiceError,
    # --- AWS WAF (wafv2) ---
    # The firewall association calls go straight to wafv2, whose error
    # names share no prefix with the service's. Without these the
    # status fallback in error_class_for_wire decides, and wafv2 returns
    # HTTP 400 for every one of them -- so a nonexistent web ACL and an
    # exhausted association limit would both surface as ValidationError.
    'WAFInvalidParameterException': ValidationError,
    'WAFInvalidOperationException': ValidationError,
    'WAFNonexistentItemException': AmplifyResourceNotFoundError,
    'WAFUnavailableEntityException': AmplifyResourceConflictError,
    'WAFLimitsExceededException': AmplifyQuotaExceededError,
    'WAFInternalErrorException': AmplifyServiceError,
}


def error_class_for_wire(wire_code, status):
    """Pick the CLI error class for a wire code / HTTP status pair.

    The modeled name wins. Falling back to the status class matters for
    unmodeled failures: when a response carries no ``x-amzn-errortype``
    header and no ``code`` in the body, botocore sets ``Error.Code`` to
    the stringified status (``'500'``), so the name lookup finds
    nothing and only the status is left to go on.
    """
    mapped = _ERROR_CLASS_BY_WIRE_CODE.get(wire_code)
    if mapped is not None:
        return mapped
    if wire_code in _QUOTA_WIRE_CODES:
        return AmplifyQuotaExceededError
    if wire_code in _RETRYABLE_WIRE_CODES:
        # Throttling from the non-Amplify clients (logs, route53, iam, ...).
        return AmplifyThrottledError
    if status is not None:
        if status >= 500:
            return AmplifyServiceError
        if status == 429:
            return AmplifyThrottledError
        if status == 404:
            return AmplifyResourceNotFoundError
        if status == 409:
            return AmplifyResourceConflictError
        if status == 403:
            return AuthError
        if status == 400:
            return ValidationError
    return AmplifyError


def translate_client_error(
    error, message=None, *, hint=None, code=None, retryable=None
):
    """Convert a botocore ``ClientError`` into the right ``AmplifyError``.

    The single entry point for wire-error translation: picks the class
    from the modeled exception name (falling back to the HTTP status),
    then builds it through :meth:`AmplifyError.from_client_error` so the
    message, retryability, request id, wire code and status all come
    along.
    """
    response = getattr(error, 'response', None) or {}
    error_body = response.get('Error') or {}
    metadata = response.get('ResponseMetadata') or {}
    error_cls = error_class_for_wire(
        error_body.get('Code', ''), metadata.get('HTTPStatusCode')
    )
    return error_cls.from_client_error(
        error, message, hint=hint, code=code, retryable=retryable
    )


def _unwrap_retry_error(error):
    """Return the cause behind a ``MaxRetryError``, or ``error`` itself.

    urllib3 retries by default and reports exhaustion as a
    ``MaxRetryError`` carrying the real failure on ``.reason``, which can
    itself be another wrapper. Without unwrapping, every retried failure
    looks like the same generic error.
    """
    seen = set()
    while isinstance(error, urllib3_exceptions.MaxRetryError):
        reason = error.reason
        if reason is None or id(reason) in seen:
            break
        seen.add(id(reason))
        error = reason
    return error


def translate_urllib3_error(error):
    """Convert a urllib3 transport failure into the right ``AmplifyError``.

    The presigned upload path talks to S3 through a raw urllib3 pool
    rather than a botocore client, so :func:`translate_connection_error`
    never sees it. urllib3's hierarchy does not split on delivery the way
    botocore's does -- ``SSLError`` and ``ProtocolError`` both hang
    directly off ``HTTPError``, and ``ReadTimeoutError`` and
    ``ConnectTimeoutError`` share a ``TimeoutError`` base while meaning
    opposite things about delivery -- so the not-delivered side is
    enumerated explicitly and everything else falls through.

    That fallthrough is deliberate. An unrecognised failure is treated as
    an unknown outcome rather than a safe retry: for a large
    non-idempotent PUT, wrongly reporting "retrying is safe" is the more
    expensive mistake. It also means a shape added by a future urllib3
    lands on the cautious side.

    Messages are written here rather than taken from ``str(error)``.
    urllib3 renders the request URL into its own text, and for a
    presigned upload that URL carries the credentials in its query
    string.
    """
    cause = _unwrap_retry_error(error)

    # Never delivered: the connection did not come up.
    if isinstance(
        cause,
        (
            urllib3_exceptions.ConnectTimeoutError,
            urllib3_exceptions.SSLError,
            urllib3_exceptions.ProxyError,
        ),
    ):
        return NetworkError(
            'Could not reach the upload endpoint.',
            hint='Check your network connection and retry.',
        )

    # Delivered, then the exchange broke, so the upload may have landed.
    return UnknownOutcomeError('The upload did not complete.')


# The hostname Amplify's endpoint rules build for a Region. A custom
# ``--endpoint-url`` or a customer's own backend does not match, so a
# failure to resolve those is never blamed on the Region.
_AMPLIFY_ENDPOINT_HOST = re.compile(
    r'^amplifygen3\.(?P<region>[a-z0-9-]+)\.api\.aws$'
)

# ``getaddrinfo`` codes that say the name does not exist. A temporary
# resolver failure (``EAI_AGAIN``) is deliberately absent: it says the
# network is unwell, not that the name is missing.
_NAME_NOT_FOUND = {
    code
    for code in (
        socket.EAI_NONAME,
        getattr(socket, 'EAI_NODATA', None),
    )
    if code is not None
}


def _region_without_endpoint(error):
    """Return the Region whose Amplify endpoint does not exist, or ``None``.

    Amplify's hostname is built from the Region, and it exists only in
    the Regions where Amplify is offered. In any other Region the name
    does not resolve, so no request is ever sent and the service has no
    chance to say anything. The failure is still recognisable: botocore
    raises ``EndpointConnectionError`` with the resolver's own
    ``gaierror`` underneath.

    Both halves must hold. The host has to be the one the endpoint rules
    build (not a custom endpoint), and the resolver has to have said the
    name does not exist (not that it could not be asked). Anything else
    returns ``None`` and keeps the generic connection message.
    """
    if not isinstance(error, EndpointConnectionError):
        return None
    url = error.kwargs.get('endpoint_url')
    host = urlparse(url).hostname if url else None
    match = _AMPLIFY_ENDPOINT_HOST.match(host or '')
    if match is None:
        return None
    cause = error.kwargs.get('error')
    seen = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if (
            isinstance(cause, socket.gaierror)
            and cause.errno in _NAME_NOT_FOUND
        ):
            return match.group('region')
        cause = cause.__cause__ or cause.__context__
    return None


def translate_connection_error(error):
    """Convert a botocore transport failure into the right ``AmplifyError``.

    The companion to :func:`translate_client_error` for the failures
    that never produced a response. ``ClientError`` does not cover them:
    it derives from ``Exception`` directly while every transport failure
    derives from ``BotoCoreError``, so the two are disjoint and a
    ``ClientError`` handler can never catch a timeout.

    The split is taken straight from botocore's own two base classes,
    which happen to encode exactly the distinction the exit-code
    contract needs, and which are themselves disjoint:

    * ``ConnectionError`` -- the connection never came up
      (``EndpointConnectionError``, ``ConnectTimeoutError``,
      ``ProxyConnectionError``, ``SSLError``). The request was not
      delivered, so :class:`NetworkError` and a safe retry.
    * ``HTTPClientError`` -- the connection came up and the exchange
      broke (``ReadTimeoutError``, ``ConnectionClosedError``). The
      request may have been acted on, so
      :class:`UnknownOutcomeError`.

    Deriving from the bases rather than listing the leaf classes means a
    transport error added upstream lands on the correct side by
    construction instead of falling through to "unclassified". It also
    means ``SSLError`` reports 244 as retryable, which is right about
    delivery and optimistic about the retry: a failed handshake is
    usually a local trust store or proxy problem. Splitting it out needs
    a way to say "retryability unknown" that overrides a class default,
    which the envelope does not have today.

    Messages are written here rather than taken from ``str(error)``:
    botocore renders the endpoint URL into its text, which is internal
    detail a customer should not have to read.

    One not-delivered case gets its own message: Amplify's hostname does
    not exist in the Region (see :func:`_region_without_endpoint`), which
    means Amplify is not offered there. It is still a
    :class:`NetworkError` with the same exit code, but it names the
    Region and carries no retry advice, because retrying cannot help.

    Returns ``None`` for a ``BotoCoreError`` that is neither, so a
    caller can re-raise it unchanged rather than mislabel it.
    """
    region = _region_without_endpoint(error)
    if region is not None:
        return NetworkError(
            f'Amplify is not available in the {region} Region.',
            hint=(
                'Pass --region with a Region where Amplify is available, '
                'or change the Region in your AWS profile.'
            ),
            retryable=False,
        )
    if isinstance(error, ConnectionError):
        return NetworkError(
            'Could not reach Amplify.',
            hint='Check your network connection and retry.',
        )
    if isinstance(error, HTTPClientError):
        return UnknownOutcomeError('Timed out waiting for Amplify to respond.')
    return None
