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
"""The exit code contract for ``aws amplifygen3``.

This module is the single place the numbers are defined. Every code here
is explained to customers in ``awscli/topics/return-codes.rst``, which is
what ``aws help return-codes`` renders: the four this customization reuses
unchanged -- 252, 253, 254 and 255 -- in the CLI's own list, and the
Amplify-specific codes below in the ``amplifygen3`` list after it. A code
added or renumbered here must be updated there too.

Codes fall in two disjoint blocks, because a non-terminal state is not
a failure and should not read like one:

* **10 to 19 -- states.** The command ran successfully and is
  reporting a condition that is neither finished nor broken, e.g.
  ``amplifygen3 domain verify`` finding a domain still working toward
  ``active``. Kept low, and far from the failure block, so the
  category is visible in the number itself rather than only in the
  documentation.
* **243 to 255 -- failures.** Something went wrong. Subdivided below
  by whether the request reached the service.

A state code is still non-zero, so ``verify --watch && deploy`` will
not deploy against a domain that is not serving yet and ``set -e``
still stops a script. That cuts the other way too: any non-zero code
trips ``set -e``, so a caller that wants the status *without*
exit-code semantics should read the word from ``--output json`` rather
than branching on the code.

Codes split on **whether the request reached the service**, because
that is how the AWS CLI\'s own documented codes are defined. A client
side failure never called the service; a service side failure did and
the service answered with an error.

Client side reuses the CLI\'s documented codes unchanged, so this
customization is not special where it has no reason to be:

* ``252`` invalid command line or parameter value.
* ``253`` invalid configuration or credentials.
* ``255`` unclassified CLI failure.
* ``244`` could not reach the service, so the request was not
  delivered. Retrying is safe.
* ``243`` no response was received, so the outcome is unknown and the
  request may already have taken effect. Retrying is not automatically
  safe. Kept apart from 244 because that difference is the whole
  question a caller asks after a timeout.

Service side subdivides the CLI\'s ``254``, which means "a request was
made to the specified service but the service returned an error". The
conditions below are the ones a caller plausibly branches on;
``254`` remains the code for a service error we have not named, so a
script matching it keeps working for everything else.

* ``251`` request rejected by the service.
* ``250`` not authorized by the service.
* ``249`` resource not found.
* ``248`` resource conflict.
* ``247`` quota exceeded, retrying will not help.
* ``246`` throttled, retrying may succeed.
* ``245`` service failed internally.

Validation and authorization appear on both sides on purpose. ``252``
means the CLI rejected your input and never called the service; ``251``
means the service rejected it. ``253`` means we could not authenticate
you at all; ``250`` means the service authenticated you and denied you.
Those need different fixes, so they get different codes.

Two ranges are avoided. 126 to 165 belong to the shell, where 128+N
means "killed by signal N" and 130 already means interrupted. And ``1``
is left alone because the CLI documents it as specific to ``s3``
commands.

The ``local`` commands use the same client side codes: each of their
error kinds exits 252, 253 or 255
(:func:`~awscli.customizations.amplifygen3.backend_core.error_kinds.exit_code_for_kind`),
and a destructive one run without ``--yes`` where it cannot ask exits 252,
as every other command that needs a confirmation does. A command that runs
a child process and exits with its code (``local run``'s dev server,
``db connect``'s psql) passes that code through as a shell does.
"""

from awscli.constants import (
    CLIENT_ERROR_RC,
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)

# ---------------------------------------------------------------------
# States: the command succeeded and is reporting a non-terminal
# condition. NOT failures -- see the two-block note above. Deliberately
# nowhere near 243-255 so a reader can tell the categories apart
# without consulting this file.
# ---------------------------------------------------------------------

#: The resource is still working toward its terminal state: reported by
#: ``amplifygen3 domain verify`` for a domain that is neither ``active`` nor
#: failed. Nothing is wrong and there is nothing to fix -- the only
#: action is to wait, or to pass ``--watch`` and let the command wait.
#:
#: Not 2, which the contract above defines as "invalid command line":
#: a healthy in-progress verification is not a usage error.
IN_PROGRESS_RC = 10

#: The resource is being deleted. A state rather than a failure: the
#: deletion was asked for and is proceeding.
#:
#: Kept distinct from :data:`IN_PROGRESS_RC` because "on its way up"
#: and "on its way out" are opposite outcomes for a caller polling a
#: domain, and both are things it may want to branch on.
DELETING_RC = 11

# ---------------------------------------------------------------------
# Client side: the CLI failed before or without calling the service.
# ---------------------------------------------------------------------

#: No response was received, so the outcome is UNKNOWN: the request may
#: have been delivered and acted on. Botocore raises this shape as
#: ``ReadTimeoutError`` or ``ConnectionClosedError``. Retrying is not
#: automatically safe, because a non-idempotent mutation may already
#: have taken effect.
#:
#: Reached through ``translate_connection_error``, which routes
#: botocore's ``HTTPClientError`` branch -- the connection came up and
#: the exchange then broke -- to :class:`~awscli.customizations.amplifygen3.
#: exceptions.UnknownOutcomeError`.
UNKNOWN_OUTCOME_RC = 243

#: Could not reach the service, so the request was NOT delivered:
#: connection refused, DNS or endpoint failure, connect timeout, TLS
#: handshake failure. Retrying is safe. Distinct from 243, where the
#: request may have landed. Retrying is not always useful: when
#: Amplify's hostname does not exist in the Region, Amplify is not
#: offered there, the error says so, and it carries no retry advice.
#:
#: Reached through ``translate_connection_error``, which routes
#: botocore's ``ConnectionError`` branch -- the connection never came
#: up -- to :class:`~awscli.customizations.amplifygen3.exceptions.
#: NetworkError`, and by the CloudWatch log retriever exhausting its
#: retries.
UNREACHABLE_RC = 244

# ---------------------------------------------------------------------
# Service side: the request reached the service and it returned an
# error. Each of these narrows the CLI's documented 254.
# ---------------------------------------------------------------------

#: The service failed internally. Not the caller's fault; may succeed
#: on retry.
SERVICE_FAILURE_RC = 245

#: Throttled. Retrying after a delay may succeed.
SERVICE_THROTTLED_RC = 246

#: A service limit is reached. Retrying does not help; the caller needs
#: a limit increase.
SERVICE_QUOTA_RC = 247

#: The resource already exists, or is in a state that refuses the request.
SERVICE_CONFLICT_RC = 248

#: The named app, environment, domain, alias or deployment is absent.
SERVICE_NOT_FOUND_RC = 249

#: The caller is authenticated but not authorized for the operation.
#: Distinct from 253, which means we could not authenticate at all.
SERVICE_NOT_AUTHORIZED_RC = 250

#: The service refused the request, usually a field failing validation.
#: Distinct from 252, which means the CLI refused it without calling.
SERVICE_VALIDATION_RC = 251

__all__ = [
    'CLIENT_ERROR_RC',
    'CONFIGURATION_ERROR_RC',
    'DELETING_RC',
    'GENERAL_ERROR_RC',
    'IN_PROGRESS_RC',
    'PARAM_VALIDATION_ERROR_RC',
    'SERVICE_CONFLICT_RC',
    'SERVICE_FAILURE_RC',
    'SERVICE_NOT_AUTHORIZED_RC',
    'SERVICE_NOT_FOUND_RC',
    'SERVICE_QUOTA_RC',
    'SERVICE_THROTTLED_RC',
    'SERVICE_VALIDATION_RC',
    'UNKNOWN_OUTCOME_RC',
    'UNREACHABLE_RC',
]
