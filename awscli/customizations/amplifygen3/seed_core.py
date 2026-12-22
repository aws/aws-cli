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
"""Shared core for Amplify's *hybrid* (local OR cloud) ``/mgmt/*`` commands.

The runtime's ``/mgmt/*`` endpoints (``seed``, and later ``apply`` / schema
sync) are reachable against either a LOCAL dev stack or a CLOUD backend. What
differs between the two targets is only the *edges*: how the base URL is
resolved (amplify.local.json's ``local.endpoint`` vs. a service lookup) and
whether the request carries auth (the local dev engine does not authenticate
``/mgmt``; a cloud backend needs an ``apikey`` header). The *middle* -- locating
the SQL file and POSTing it to ``/mgmt/seed`` -- is identical.

This module holds that endpoint-agnostic middle so both the local leaf
(``local/seed.py``) and any eventual cloud leaf share one implementation rather
than forking it. It is deliberately output-agnostic (raises plain exceptions;
never touches an ``Output``) and target-agnostic (``post_seed`` takes the base
URL and optional headers), so each leaf keeps its own endpoint resolution, auth,
and error-to-output mapping.
"""

import json
import urllib.request
from pathlib import Path

from awscli.customizations.amplifygen3 import _localfs
from awscli.customizations.amplifygen3.mgmt_http import request_json


__all__ = [
    'DEFAULT_SEED_FILE',
    'resolve_seed_path',
    'read_seed_file',
    'post_seed',
]

# Default seed file, relative to the project root, when --file is not given.
DEFAULT_SEED_FILE = "seed.sql"


def resolve_seed_path(file_arg=None):
    """Return the seed file Path: ``--file`` if given, else DEFAULT_SEED_FILE.

    Resolved against the current working directory (the project root), matching
    how the migration files are located.
    """
    return Path.cwd() / (file_arg or DEFAULT_SEED_FILE)


def read_seed_file(path):
    """Read a seed SQL file as UTF-8 and return its text.

    Pins UTF-8 so the bytes sent to ``/mgmt/seed`` match the file's declared
    encoding regardless of the platform locale. Raises ``FileNotFoundError`` if
    the file is absent and ``OSError`` on any other read failure -- callers map
    those to their own structured output.
    """
    return _localfs.read_text(_localfs.localfs(), path, encoding="utf-8")


def post_seed(base_url, sql, headers=None):
    """POST ``sql`` to ``{base_url}/mgmt/seed`` and return the response dict.

    Unlike ``apply``, seeds carry no ``migration_id`` and are not tracked in
    the applied-migrations ledger -- they are re-runnable data inserts. ``headers`` lets
    a cloud caller attach its auth headers (there is no service key: cloud ``service_role``
    is a SigV4-signed request); the local caller passes nothing (the local dev engine does not authenticate ``/mgmt``).
    """
    payload = json.dumps({"sql": sql}).encode()
    req = urllib.request.Request(
        f"{base_url}/mgmt/seed", data=payload, method="POST"
    )
    req.add_header("Content-Type", "application/json")
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    return request_json(req, timeout=60)
