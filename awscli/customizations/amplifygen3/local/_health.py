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
"""Local subsystem health probes for ``aws amplifygen3 local status``.

Stdlib-only. The local dev stack runs as a single Docker container per
project that publishes
only the gateway (default 3001) and Postgres (default 5432) ports to the host.
The auth sidecar listens on a container-internal port, but the gateway
reverse-proxies its health endpoint, so from the host we reach it through the
single gateway port:

    gateway liveness   GET /health           -> 200 "ok"
    auth               GET /auth/health      -> 200 up | 404 disabled | 5xx down
    postgres           TCP connect to db port

Storage and Realtime are not probed: the local stack does not serve them, so
they would always read as down.
"""

import http.client
import socket
import urllib.error
import urllib.request

# Subsystem status labels.
HEALTHY = "healthy"
DISABLED = "disabled"
UNHEALTHY = "unhealthy"
UNREACHABLE = "unreachable"


def _tcp_open(host, port, timeout=2.0):
    """Return True if a TCP connection to host:port succeeds within `timeout`.

    Uses socket.create_connection so it tries every address family getaddrinfo
    returns -- both IPv4 and IPv6 -- consistent with the urllib HTTP probes.
    """
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _response(request, timeout):
    """(status, headers) of `request` (a URL or a Request), an error status
    included, or None if unreachable."""
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.status, resp.headers
    except urllib.error.HTTPError as e:
        return e.code, e.headers
    # A reply that is not HTTP (a BadStatusLine) is an HTTPException, not an OSError.
    except (OSError, http.client.HTTPException):
        return None


def probe_http(url, timeout=2.0):
    """GET `url` and return the HTTP status code, or None if unreachable."""
    response = _response(url, timeout)
    return response[0] if response else None


def cors_allows(url, origin, timeout=2.0):
    """Whether a browser on `origin` may call `url`: True when a CORS preflight
    gets `origin` back in Access-Control-Allow-Origin, False when it does not,
    None if unreachable."""
    response = _response(
        urllib.request.Request(
            url,
            method="OPTIONS",
            headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
        ),
        timeout,
    )
    if response is None:
        return None
    return response[1].get("Access-Control-Allow-Origin") == origin


def _classify_liveness(code):
    """Map a plain liveness endpoint's status code to a label.

    2xx = healthy, any other reachable status = unhealthy, None = unreachable.
    """
    if code is None:
        return UNREACHABLE
    if 200 <= code < 300:
        return HEALTHY
    return UNHEALTHY


def _classify_proxied(code):
    """Map a proxied-subsystem HTTP status code to a health label.

    200 = healthy, 404 = subsystem disabled (route not registered), any other
    reachable status = the sidecar is down behind a live gateway, None = gateway
    unreachable.
    """
    if code is None:
        return UNREACHABLE
    if 200 <= code < 300:
        return HEALTHY
    if code == 404:
        return DISABLED
    return UNHEALTHY


def check_local_health(gateway_port, db_port, timeout=2.0):
    """Probe each local subsystem and return an ordered {name: label} dict.

    All subsystem probes go through the host gateway port except Postgres, which
    is checked with a direct TCP connect to its published port.

    Both are addressed as 127.0.0.1 rather than localhost because ``run``
    publishes them on the IPv4 loopback only. An unqualified ``localhost``
    resolves to ::1 first on macOS, so it can reach an unrelated process that
    bound the IPv6 wildcard on the same port and report that process's health
    instead of the stack's.
    """
    base = f"http://127.0.0.1:{gateway_port}"

    return {
        "gateway": _classify_liveness(
            probe_http(f"{base}/health", timeout=timeout)
        ),
        "db": HEALTHY
        if _tcp_open("127.0.0.1", db_port, timeout=timeout)
        else UNREACHABLE,
        "auth": _classify_proxied(
            probe_http(f"{base}/auth/health", timeout=timeout)
        ),
    }
