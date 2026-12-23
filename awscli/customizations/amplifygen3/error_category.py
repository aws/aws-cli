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
"""Who is at fault for a failed command, as reported in telemetry.

The values are a wire contract with the telemetry collector, which turns
each one into its own metric (``CLIErrors``, ``CustomerErrors``,
``ServiceErrors``) and alarms only on ``CLIErrors``. Treat the strings as
frozen: the collector does not recognise any other value.

* :data:`CLI_ERROR` -- a defect in the CLI itself: an unexpected
  exception, or an internal contract the CLI broke. These page someone.
* :data:`CUSTOMER_ERROR` -- a failure the customer can act on: bad
  input, missing credentials or configuration, a resource that does not
  exist, a failing build of their own code, an unreachable network.
* :data:`SERVICE_ERROR` -- the backend (Amplify or another AWS service)
  failed or did not finish: a 5xx, throttling, a timeout after the
  request was sent, an asynchronous operation that failed server-side.

Lives in its own module, with no imports from the rest of the package,
so :mod:`~awscli.customizations.amplifygen3.exceptions` can declare a
category per error class without importing the telemetry package (which
itself imports the exceptions).
"""

CLI_ERROR = 'CLIError'
CUSTOMER_ERROR = 'CustomerError'
SERVICE_ERROR = 'ServiceError'

ALL_CATEGORIES = frozenset({CLI_ERROR, CUSTOMER_ERROR, SERVICE_ERROR})

#: When several failures describe one command (``--env a,b`` failing
#: differently per environment), the one reported is the one most worth
#: acting on: a CLI defect over a service failure over a customer error.
_PRIORITY = {CLI_ERROR: 0, SERVICE_ERROR: 1, CUSTOMER_ERROR: 2}


def most_severe(categories):
    """Return the highest-priority category in ``categories``.

    ``None`` entries are ignored; returns ``None`` when nothing is left.
    """
    known = [c for c in categories if c in _PRIORITY]
    if not known:
        return None
    return min(known, key=_PRIORITY.__getitem__)


#: ``DeploymentStatusReasonCode`` values the customer can act on: their
#: build, their repository, their configuration, their IAM role, their
#: account limits, or their own concurrent or superseding deployments.
#: The rest -- ``INTERNAL_SERVICE_ERROR``, ``SOURCE_DOWNLOAD_FAILED`` (the
#: service failing to fetch the bundle the CLI already uploaded to it),
#: and any code added later -- are the service's.
_CUSTOMER_DEPLOYMENT_REASON_CODES = frozenset(
    {
        'BUILD_FAILED',
        'BUILD_TIMEOUT',
        'OUTPUT_DIRECTORY_NOT_FOUND',
        'GIT_CLONE_FAILED',
        'CONFIG_RETRIEVAL_FAILED',
        'BINDING_RESOLUTION_FAILED',
        'RESOURCE_DELETED',
        'COLLAPSED',
        'AT_ACCOUNT_CONCURRENCY_LIMIT',
        'OTHER_DEPLOYMENT_IN_PROGRESS',
        'MIGRATION_FAILED',
        'BRANCH_LIMIT_EXCEEDED',
        'PUBLISHABLE_KEY_LIMIT_EXCEEDED',
        'ROLE_NOT_ASSUMABLE',
    }
)


def deployment_failure_category(reason_code):
    """Category of a deployment that ended ``FAILED``/``CANCELLED``/...

    An unknown or missing ``StatusReasonCode`` is attributed to the
    service: the deployment failed server-side without saying why, and
    nothing the CLI did can have caused that.
    """
    if reason_code in _CUSTOMER_DEPLOYMENT_REASON_CODES:
        return CUSTOMER_ERROR
    return SERVICE_ERROR
