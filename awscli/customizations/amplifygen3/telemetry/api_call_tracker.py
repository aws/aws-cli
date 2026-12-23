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
import time
from collections import defaultdict


MAX_LAST_REQUESTS_PER_OPERATION = 3


class ApiCallTracker:
    """Tracks AWS API calls made during a command execution.

    Register the :meth:`handler` method on the session's ``after-call``
    event to capture the service, operation, HTTP status code, and
    relative timestamp for every AWS API call made during the command
    lifecycle. AWS request ids are deliberately not captured, so they
    never reach the telemetry payload.

    Only the last :data:`MAX_LAST_REQUESTS_PER_OPERATION` requests are
    retained per operation to bound payload size.
    """

    def __init__(self):
        self._start_time = time.monotonic()
        self._counts = defaultdict(int)
        self._last_requests = defaultdict(list)

    def handler(self, event_name, http_response, **kwargs):
        """``after-call`` event handler.

        Extracts the service and operation from the event name
        (``after-call.{service-id}.{OperationName}``), the HTTP status
        code from the response, and the relative timestamp (ms since
        tracker creation). The parsed response arrives in ``kwargs`` and
        is ignored.
        """
        parts = event_name.split('.')
        if len(parts) >= 3:
            key = f'{parts[1]}:{parts[2]}'
            self._counts[key] += 1

            status_code = (
                getattr(http_response, 'status_code', None)
                if http_response
                else None
            )
            ts = round((time.monotonic() - self._start_time) * 1000)

            entry = {'ts': ts}
            if status_code is not None:
                entry['sc'] = status_code

            requests = self._last_requests[key]
            if len(requests) >= MAX_LAST_REQUESTS_PER_OPERATION:
                requests.pop(0)
            requests.append(entry)

    @property
    def api_calls(self):
        """Return API call summary.

        Returns a dict mapping ``service:Operation`` to a dict with
        ``count`` (total invocations) and ``last`` (last N entries,
        each with ``ts`` and ``sc``).

        Example::

            {
                "amplifygen3:GetApp": {
                    "count": 1,
                    "last": [{"ts": 52, "sc": 200}],
                },
                "logs:GetLogEvents": {
                    "count": 50,
                    "last": [
                        {"ts": 28500, "sc": 200},
                        {"ts": 30500, "sc": 200},
                        {"ts": 32500, "sc": 429},
                    ],
                },
            }
        """
        return {
            key: {
                'count': self._counts[key],
                'last': [dict(r) for r in self._last_requests[key]],
            }
            for key in self._counts
        }
