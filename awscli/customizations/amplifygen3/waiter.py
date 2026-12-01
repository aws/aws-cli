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
"""Shared status poller for asynchronous access-control operations.

``EnableAccessControl`` / ``UpdateAccessControl`` and the asynchronous
(replace) path of ``PutIdentityProviderConfig`` return immediately with a
transient status. The optional ``--watch`` flag polls the resource's GET
endpoint until it settles into a terminal state. This is the single shared
implementation used by the access-control command family.
"""

import sys
import time

from awscli.customizations.amplifygen3._progress import (
    Ticker,
    progress_enabled,
)
from awscli.customizations.amplifygen3.error_category import (
    CUSTOMER_ERROR,
    SERVICE_ERROR,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    OperationFailedError,
)

# Customer-visible terminal states from the service model
# (AccessControlStatus / IdentityProviderStatus). Anything not listed here
# (ENABLING / UPDATING) is transient and keeps polling.
ACCESS_CONTROL_SUCCESS = frozenset({'ENABLED'})
ACCESS_CONTROL_FAILURE = frozenset({'ENABLE_FAILED', 'UPDATE_FAILED'})
ACCESS_CONTROL_DISABLE_SUCCESS = frozenset({'DISABLED'})
ACCESS_CONTROL_DISABLE_FAILURE = frozenset({'DISABLE_FAILED'})
IDENTITY_PROVIDER_SUCCESS = frozenset({'ACTIVE'})
IDENTITY_PROVIDER_FAILURE = frozenset({'ROLLED_BACK'})

# BackendStatus (service model) states that block a deployment: a PAUSED /
# DELETING backend can't accept one. Any other status is fine -- the service
# applies the deployment once the backend is ready.
BACKEND_FAILURE = frozenset({'PAUSED', 'DELETING'})

DEFAULT_POLL_INTERVAL_SECONDS = 5
# 10 minutes. Sane default until the access-control team confirms
# interval/timeout requirements.
DEFAULT_TIMEOUT_SECONDS = 600


class WaitTimeout(AmplifyError):
    """The poll deadline elapsed with the resource still transitioning.

    A subclass rather than a bare :class:`AmplifyError` so a caller that
    imposed the deadline itself can tell "we stopped watching" apart from
    "the resource failed", which is the whole point of the CI/agent cap in
    :mod:`awscli.customizations.amplifygen3.ci_wait`: the cap is not a failure
    and must not be reported as one, while a genuine ``ENABLE_FAILED``
    still is. Existing ``except AmplifyError`` handlers keep working
    unchanged.

    Deliberately declares no ``exit_code`` of its own, so a poll deadline
    stays on the base's unclassified code until the contract decides which
    block it belongs to.

    Attributed in telemetry by whose deadline it was. On the default
    deadline it is the service's: every poll succeeded, but the resource
    did not finish transitioning in a reasonable time. On a deadline the
    customer chose with ``--timeout`` (``caller_deadline``) it is the
    customer's: the CLI stopped waiting because they asked it to.

    ``last_status`` carries the last status observed before the deadline so
    the caller can name it when reporting. It is a dedicated attribute
    rather than the base's ``status`` kwarg: ``status`` there means the HTTP
    status the *service* answered with, and setting it flips ``exit_code``
    to ``service_exit_code``. Every poll here succeeded, so claiming a
    service error would be both wrong and a silent reclassification.
    """

    category = SERVICE_ERROR

    def __init__(
        self, message='', *, last_status=None, caller_deadline=False, **kwargs
    ):
        super().__init__(message, **kwargs)
        self.last_status = last_status
        self.caller_deadline = caller_deadline
        if caller_deadline:
            self.category = CUSTOMER_ERROR

    def _rebuild_kwargs(self):
        return {
            'last_status': self.last_status,
            'caller_deadline': self.caller_deadline,
        }

    def with_caller_deadline(self):
        """Return a copy of this timeout marked as the caller's deadline."""
        new = self.with_message(str(self))
        new.caller_deadline = True
        new.category = CUSTOMER_ERROR
        return new


def wait_for_status(
    poll,
    success_statuses,
    failure_statuses,
    *,
    status_key='Status',
    reason_key='StatusReason',
    operation_label=None,
    interval=DEFAULT_POLL_INTERVAL_SECONDS,
    timeout=DEFAULT_TIMEOUT_SECONDS,
    success_predicate=None,
    prior=None,
    _sleep=time.sleep,
    _now=time.monotonic,
):
    """Poll ``poll()`` until its status reaches a terminal state.

    ``poll`` is a zero-arg callable returning the resource dict (typically a
    bound ``api.get_*`` call). Returns the final response when the status is
    in ``success_statuses``; raises ``AmplifyError`` when it is in
    ``failure_statuses`` (surfacing ``StatusReason``) or :class:`WaitTimeout`
    (an ``AmplifyError``) when ``timeout`` elapses. Comparison is
    case-insensitive. ``_sleep`` / ``_now`` are injectable for testing.

    Two optional gates serve a caller that cannot trust a status on its own,
    because its resource already carries a terminal status before the
    operation starts -- an update whose environment is already ``ENABLED``,
    and whose record may still carry a *previous* update's failure verdict.

    ``success_predicate`` is a ``response -> bool`` check that the record
    carries the values the caller submitted. When it does not hold, a success
    status counts as still transitioning, so a read of the pre-operation
    record cannot pass as this operation's result. When it *does* hold, the
    submitted change is demonstrably in place and a failure status is treated
    as a leftover label rather than this operation's verdict (the service
    overlays a stale ``UPDATE_FAILED`` onto the live row, and a synchronous
    scope change lands on that row before the overlay is cleared).

    ``prior`` is the record as it stood *before* the operation was submitted.
    When it already carried a failure verdict, an identical verdict seen while
    polling describes that earlier attempt, so it is not evidence about this
    request and polling continues; absent a fresh verdict the wait ends in
    :class:`WaitTimeout` rather than attributing someone else's failure. This
    is attribution, not retry classification: a failure status stays terminal
    and non-retryable. Matching the reason as well as the status keeps a
    *different* failure of the same kind attributable to this operation.

    On a terminal the wait draws the CLI's one spinner with the elapsed time
    (``Waiting for access control... 12s``), on stderr so a result on stdout
    stays the result. Off a terminal, or in CI, it is silent.
    """
    success = {s.upper() for s in success_statuses}
    failure = {s.upper() for s in failure_statuses}
    # The verdict (if any) that was already on the record before this operation
    # started, in the same (status, reason) shape the loop below compares.
    prior_status = ((prior or {}).get(status_key) or '').upper()
    prior_verdict = (
        (prior_status, (prior or {}).get(reason_key))
        if prior_status in failure
        else None
    )
    # A caller (a test) that injects its own sleep keeps it: the spinner sleeps for real.
    ticker = Ticker(
        stream=sys.stderr,
        enabled=_sleep is time.sleep and progress_enabled(sys.stderr),
    )
    spinner_label = (
        f'Waiting for {operation_label}' if operation_label else 'Waiting'
    )
    deadline = _now() + timeout
    try:
        while True:
            response = poll()
            status = (response.get(status_key) or '').upper()
            converged = success_predicate is None or success_predicate(
                response
            )
            if status in success and converged:
                return response
            if status in failure:
                # The record already carries the values this call submitted, so the
                # change it asked for is in place and the failure label belongs to
                # some other attempt. Only a caller that supplied a
                # ``success_predicate`` can make that claim: without one there is
                # nothing to compare, and ``converged`` is vacuously True.
                if success_predicate is not None and converged:
                    return response
                # ``prior_verdict`` is None when nothing was wrong beforehand, and
                # a tuple never equals None, so the common case still raises here.
                if (status, response.get(reason_key)) != prior_verdict:
                    reason = response.get(reason_key) or 'no reason provided'
                    # The request was accepted and the asynchronous operation
                    # then failed server-side; the resources polled here carry
                    # no reason code to attribute it more precisely.
                    raise OperationFailedError(
                        f'{operation_label or "Operation"} failed '
                        f'(status {status}): {reason}',
                    )
            if _now() >= deadline:
                raise WaitTimeout(
                    f'Timed out after {timeout}s waiting for '
                    f'{operation_label or "completion"} '
                    f'(last status: {status or "unknown"}). Re-check later '
                    f'with the get command.',
                    last_status=status or None,
                )
            if ticker.enabled:
                ticker.sleep_for(spinner_label, interval)
            else:
                _sleep(interval)
    finally:
        ticker.clear()


def wait_for_access_control(api, app_name, environment_name, **kwargs):
    """Poll ``GetAccessControl`` until ``ENABLED`` (or failure/timeout)."""
    kwargs.setdefault('operation_label', 'access control')
    return wait_for_status(
        lambda: api.get_access_control(app_name, environment_name),
        ACCESS_CONTROL_SUCCESS,
        ACCESS_CONTROL_FAILURE,
        **kwargs,
    )


def wait_for_access_control_disabled(
    api, app_name, environment_name, **kwargs
):
    """Poll ``GetAccessControl`` until ``DISABLED`` (or failure/timeout).

    The service keeps the record and returns ``DISABLING`` while the
    disable is in flight, ``DISABLED`` once it settles, and ``DISABLE_FAILED``
    if removal fails, so a 2xx accept from ``DisableAccessControl`` is not
    proof the gate is gone. Mirrors :func:`wait_for_access_control` with the
    disable terminal statuses.
    """
    kwargs.setdefault('operation_label', 'access control')
    return wait_for_status(
        lambda: api.get_access_control(app_name, environment_name),
        ACCESS_CONTROL_DISABLE_SUCCESS,
        ACCESS_CONTROL_DISABLE_FAILURE,
        **kwargs,
    )


def wait_for_identity_provider(api, app_name, **kwargs):
    """Poll ``GetIdentityProviderConfig`` until ``ACTIVE`` (or
    ``ROLLED_BACK``/timeout)."""
    kwargs.setdefault('operation_label', 'identity provider config')
    return wait_for_status(
        lambda: api.get_identity_provider_config(app_name),
        IDENTITY_PROVIDER_SUCCESS,
        IDENTITY_PROVIDER_FAILURE,
        **kwargs,
    )
