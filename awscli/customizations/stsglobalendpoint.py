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
import sys
import threading

STS_GLOBAL_ENDPOINT_FALLBACK_WARNING = (
    'warning: No AWS Region is configured, so AWS STS requests are being '
    'sent to the global endpoint ({hostname}). A future version of '
    'the AWS CLI will no longer fall back to the global endpoint and will '
    'instead fail with "You must specify a region." To avoid disruption, '
    'configure a Region (for example, with the --region option, the '
    'AWS_REGION environment variable, or the region setting in your '
    'config file). To opt in to the new behavior now, set the '
    'sts_disallow_global_endpoint configuration value or the '
    'AWS_STS_DISALLOW_GLOBAL_ENDPOINT environment variable to true.\n'
)


def register_sts_global_endpoint_warning(event_handlers):
    event_handlers.register(
        'global-endpoint-fallback.sts',
        STSGlobalEndpointFallbackWarning(),
    )


class STSGlobalEndpointFallbackWarning:
    """Warns once when STS falls back to the global endpoint.

    A single command can create several STS clients (for example, one for
    the command and one for assume role credentials), so the warning is
    only written the first time the fallback happens.
    """

    def __init__(self, stderr=None):
        self._stderr = stderr
        self._warned = False
        self._lock = threading.Lock()

    def __call__(self, hostname, **kwargs):
        with self._lock:
            if self._warned:
                return
            self._warned = True
        stderr = self._stderr if self._stderr is not None else sys.stderr
        stderr.write(
            STS_GLOBAL_ENDPOINT_FALLBACK_WARNING.format(hostname=hostname)
        )
