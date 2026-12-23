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
"""A stand-in for the HTTP session ``auth_admin_core.AuthAdminClient`` sends on.

Shared by the ``backend user`` and ``local backend user`` tests, so both
targets are tested against one transport: it answers queued responses in
order and records every request, so a test sees the exact method, URL, body
and SigV4 ``Authorization`` header.
"""

import json
from urllib.parse import parse_qs, urlsplit


class FakeResponse:
    def __init__(self, status, payload, headers=None):
        self.status_code = status
        self.content = json.dumps(payload).encode('utf-8')
        self.headers = headers or {}


class RecordingHttp:
    """Answers queued responses in order and records every request sent."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def send(self, request):
        self.requests.append(request)
        answer = self.responses.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def query_of(request):
    """A recorded request's query string, one value per name."""
    return {k: v[0] for k, v in parse_qs(urlsplit(request.url).query).items()}
