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
"""Turn a command's outcome into the telemetry ``exitReason`` and
``errorCategory``.

``exitReason`` names *what* ended the command, for drill-down: ``Success``,
``UserCancelled``, a state such as ``InProgress``, ``Amplify/<Class>`` for an
:class:`~awscli.customizations.amplifygen3.exceptions.AmplifyError` subclass,
``AmplifyError`` for the base class, the module-qualified class name of
any other exception, or the name a command gave a failure it reported
itself (``DomainVerificationFailed``; ``Local/<kind>`` for a ``local``
command's error kind).

``errorCategory`` says *who is at fault*: one of
:mod:`~awscli.customizations.amplifygen3.error_category`, or ``None`` when the
command did not fail (success, a state exit, a user cancel). The collector
alarms on ``CLIError`` only, so the rule this module follows is that a
failure is a CLI error only when nothing points anywhere else:

* An ``AmplifyError``'s class decides, when it pins a category. A bare
  ``AmplifyError`` is inferred here from the HTTP status, then the exception
  it was raised from. One with no signal at all is a customer error: the
  CLI anticipated the failure and explained it.
* Any other exception escaped the CLI's own handling. It is a CLI error
  unless it is one of the well-known shapes of a customer environment
  problem (no credentials, a closed stdin, a full disk, ...), a value the
  customer passed that the service model rejects, or a service failure (a
  botocore ``ClientError``, a read timeout). A file or subprocess error is
  the customer's only when the CLI wrapped it: escaping unwrapped means the
  CLI never anticipated it, which is the CLI's to fix.
* A non-zero exit with no exception and outside the state block is a CLI
  error too: a failing command must raise, so the failure can be attributed.
"""

import errno
import subprocess
from dataclasses import dataclass
from typing import Optional

import urllib3.exceptions as urllib3_exceptions
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConfigNotFound,
    ConfigParseError,
    CredentialRetrievalError,
    HTTPClientError,
    InvalidConfigError,
    InvalidRegionError,
    LoginError,
    NoAuthTokenError,
    NoCredentialsError,
    NoRegionError,
    PartialCredentialsError,
    ProfileNotFound,
    SSOError,
    TokenRetrievalError,
    UnknownCredentialError,
    UnknownRegionError,
)
from botocore.exceptions import ConnectionError as BotocoreConnectionError
from botocore.exceptions import (
    ParamValidationError as BotocoreParamValidationError,
)

from awscli.customizations.amplifygen3.error_category import (
    CLI_ERROR,
    CUSTOMER_ERROR,
    SERVICE_ERROR,
    most_severe,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ReportedFailure,
    SelectionCancelled,
    error_class_for_wire,
    translate_urllib3_error,
)
from awscli.customizations.amplifygen3.exit_codes import (
    DELETING_RC,
    IN_PROGRESS_RC,
)
from awscli.customizations.exceptions import (
    ConfigurationError as AwsCliConfigurationError,
)
from awscli.customizations.exceptions import (
    ParamValidationError as AwsCliParamValidationError,
)

SUCCESS_REASON = 'Success'
CANCELLED_REASON = 'UserCancelled'
UNKNOWN_REASON = 'UnknownError'
#: A non-zero exit with no exception behind it. See :func:`classify_outcome`.
UNREPORTED_EXIT_REASON = 'UnreportedExit'

#: Exit codes in the state block (see
#: :mod:`~awscli.customizations.amplifygen3.exit_codes`): the command
#: succeeded and is reporting where the resource is. Not failures.
_STATE_REASONS = {
    IN_PROGRESS_RC: 'InProgress',
    DELETING_RC: 'Deleting',
}

#: botocore failures to find, load or use the customer's credentials,
#: profile, region or configuration. Each subclass is covered too.
_CUSTOMER_BOTOCORE_ERRORS = (
    NoCredentialsError,
    PartialCredentialsError,
    CredentialRetrievalError,
    UnknownCredentialError,
    TokenRetrievalError,
    NoAuthTokenError,
    SSOError,
    LoginError,
    ProfileNotFound,
    ConfigNotFound,
    ConfigParseError,
    InvalidConfigError,
    NoRegionError,
    InvalidRegionError,
    UnknownRegionError,
)

#: Lines of a botocore ``ParamValidationError`` report that describe a value
#: the customer passed (too short, below the minimum). Every other line --
#: a missing or unknown parameter, a wrong type, a tagged union with no or
#: two members -- means the CLI built the request wrong, which is a CLI
#: error. The prefixes are botocore's ``ParamValidationReport`` wording;
#: ``invalid range`` renders as "Invalid value for parameter".
_CUSTOMER_PARAM_REPORT_PREFIXES = (
    'Invalid length for parameter',
    'Invalid value for parameter',
)

#: Non-AWS exceptions that are the customer's environment however they
#: arrive, wrapped or not.
_CUSTOMER_ENVIRONMENT_ERRORS = (
    # stdin closed while the CLI was waiting for an answer.
    EOFError,
    # Output piped into a reader that stopped early (``| head``).
    BrokenPipeError,
    # awscli's own customer-error types.
    AwsCliParamValidationError,
    AwsCliConfigurationError,
)

#: File and subprocess failures: the customer's when the CLI wrapped one in
#: an ``AmplifyError`` (a path they named, a file in their project, a tool
#: their project runs), and a CLI error when one escapes unwrapped, because
#: then the CLI never anticipated it -- a wrong path or wrong arguments, or
#: a missing ``except`` around a call that can fail.
_CUSTOMER_WHEN_WRAPPED_ERRORS = (
    PermissionError,
    FileNotFoundError,
    FileExistsError,
    NotADirectoryError,
    IsADirectoryError,
    subprocess.CalledProcessError,
    subprocess.TimeoutExpired,
)

#: ``OSError`` errnos that describe the customer's machine running out of
#: room rather than anything the CLI did.
_CUSTOMER_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, 'ENOSPC', None),
        getattr(errno, 'EDQUOT', None),
    )
    if code is not None
)


@dataclass(frozen=True)
class Outcome:
    """The two telemetry fields that describe how a command ended."""

    exit_reason: str
    error_category: Optional[str]


def classify_outcome(exit_code, exception=None):
    """Classify a command that ended with ``exit_code`` and ``exception``.

    Never raises: telemetry must not be able to change a command's result.
    """
    try:
        return _classify_outcome(exit_code, exception)
    except Exception:
        # The classifier failed, not the command: a command that exited 0
        # is not counted as a failure because of it.
        if exit_code == 0 and exception is None:
            return Outcome(UNKNOWN_REASON, None)
        return Outcome(UNKNOWN_REASON, CLI_ERROR)


def _classify_outcome(exit_code, exception):
    if exception is not None:
        return _classify_exception(exception)
    if exit_code == 0:
        return Outcome(SUCCESS_REASON, None)
    state = _STATE_REASONS.get(exit_code)
    if state is not None:
        return Outcome(state, None)
    # A failing command must raise -- an AmplifyError, or ReportedFailure
    # when it rendered the failure itself -- so the failure carries a cause.
    # One that just returned a failure code broke that contract.
    return Outcome(UNREPORTED_EXIT_REASON, CLI_ERROR)


def _classify_exception(exception):
    if isinstance(exception, (KeyboardInterrupt, SelectionCancelled)):
        return Outcome(CANCELLED_REASON, None)
    if isinstance(exception, ReportedFailure):
        return _classify_reported_failure(exception)
    return Outcome(exit_reason(exception), error_category(exception))


def _classify_reported_failure(failure):
    if not failure.errors:
        return Outcome(failure.reason, failure.category)
    return _classify_exception(primary_error(failure))


def primary_error(failure):
    """The error a ``ReportedFailure`` with ``errors`` is reported as.

    The first of the most severe errors, so telemetry names the worst fault
    behind a failure that collected several (one per environment, say). The
    error location (:mod:`.error_location`) is taken from the same error.
    """
    errors = list(failure.errors)
    outcomes = [_classify_exception(e) for e in errors]
    category = most_severe(o.error_category for o in outcomes)
    for error, outcome in zip(errors, outcomes):
        if outcome.error_category == category:
            return error
    # Every error behind the failure was a cancel; none is a fault.
    return errors[0]


def exit_reason(exception):
    """The ``exitReason`` that names ``exception``."""
    ex_type = type(exception)
    if ex_type is AmplifyError:
        return 'AmplifyError'
    if isinstance(exception, AmplifyError):
        return f'Amplify/{ex_type.__name__}'
    module = ex_type.__module__
    if module and module != 'builtins':
        return f'{module}.{ex_type.__name__}'
    return ex_type.__name__


def error_category(exception):
    """Who is at fault for ``exception``, as a telemetry ``errorCategory``."""
    if isinstance(exception, AmplifyError):
        return _amplify_error_category(exception)
    return _foreign_error_category(exception)


def _amplify_error_category(error):
    if error.category is not None:
        return error.category
    from_status = _status_category(error.status)
    if from_status is not None:
        return from_status
    cause = error.__cause__
    if cause is not None:
        from_cause = _cause_category(cause)
        if from_cause is not None:
            return from_cause
    # The CLI anticipated this failure and explained it. A failure that is
    # not the customer's raises the subclass that says whose it is.
    return CUSTOMER_ERROR


def _status_category(status):
    """Category implied by an HTTP status the service answered with."""
    if status is None:
        return None
    if status == 429 or status >= 500:
        return SERVICE_ERROR
    if 400 <= status < 500:
        return CUSTOMER_ERROR
    # 1xx / 3xx: the endpoint answered with something no caller expects.
    return SERVICE_ERROR


def _cause_category(cause):
    """Category implied by the exception an ``AmplifyError`` was raised from.

    Only causes that say something about the fault count. Any other cause
    -- a ``ValueError`` from parsing the customer's input, say -- returns
    ``None`` and leaves the decision to the raise site, which chose to
    explain the failure rather than let it escape.
    """
    if isinstance(cause, AmplifyError):
        return _amplify_error_category(cause)
    if isinstance(cause, _CUSTOMER_WHEN_WRAPPED_ERRORS):
        return CUSTOMER_ERROR
    if isinstance(
        cause,
        (ClientError, BotoCoreError, urllib3_exceptions.HTTPError)
        + _CUSTOMER_ENVIRONMENT_ERRORS,
    ):
        return _foreign_error_category(cause)
    if isinstance(cause, OSError) and cause.errno in _CUSTOMER_ERRNOS:
        return CUSTOMER_ERROR
    return None


def _foreign_error_category(exception):
    """Category of an exception that is not an ``AmplifyError``."""
    if isinstance(exception, ClientError):
        return _client_error_category(exception)
    if isinstance(exception, _CUSTOMER_BOTOCORE_ERRORS):
        return CUSTOMER_ERROR
    if isinstance(exception, BotocoreParamValidationError):
        return _param_validation_category(exception)
    if isinstance(exception, BotocoreConnectionError):
        # Never delivered, as NetworkError: the customer's network.
        return CUSTOMER_ERROR
    if isinstance(exception, HTTPClientError):
        # Delivered and then no answer, as UnknownOutcomeError.
        return SERVICE_ERROR
    if isinstance(exception, urllib3_exceptions.HTTPError):
        return translate_urllib3_error(exception).category
    if isinstance(exception, _CUSTOMER_ENVIRONMENT_ERRORS):
        return CUSTOMER_ERROR
    if isinstance(exception, OSError) and exception.errno in _CUSTOMER_ERRNOS:
        return CUSTOMER_ERROR
    return CLI_ERROR


def _param_validation_category(error):
    """Category of a request botocore rejected against the service model.

    The customer's only when every problem reported is a value they passed
    (see :data:`_CUSTOMER_PARAM_REPORT_PREFIXES`); one line saying the CLI
    built the request wrong makes it a CLI error, so the ``CLIErrors`` alarm
    catches a model change the CLI did not follow.
    """
    report = (getattr(error, 'kwargs', None) or {}).get('report') or ''
    lines = [line.strip() for line in report.splitlines() if line.strip()]
    if lines and all(
        line.startswith(_CUSTOMER_PARAM_REPORT_PREFIXES) for line in lines
    ):
        return CUSTOMER_ERROR
    return CLI_ERROR


def _client_error_category(error):
    """Category of a service's error response, via the CLI's wire mapping.

    Reuses the same table that picks the ``AmplifyError`` subclass for a
    translated error, so a raw ``ClientError`` from any AWS client lands
    where its translation would.
    """
    response = getattr(error, 'response', None) or {}
    wire_code = (response.get('Error') or {}).get('Code', '')
    status = (response.get('ResponseMetadata') or {}).get('HTTPStatusCode')
    error_cls = error_class_for_wire(wire_code, status)
    if error_cls.category is not None:
        return error_cls.category
    return _status_category(status) or CUSTOMER_ERROR
