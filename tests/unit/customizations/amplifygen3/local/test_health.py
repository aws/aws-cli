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
import unittest
from unittest.mock import patch

from awscli.customizations.amplifygen3.local import _health
from tests.unit.customizations.amplifygen3.loopback_http import (
    LoopbackServer,
    QuietHandler,
)


class TestCheckLocalHealth(unittest.TestCase):
    def test_probes_only_live_subsystems(self):
        # The runtime has no Storage or Realtime; probing those routes
        # would always report them down.
        with (
            patch.object(_health, "probe_http", return_value=200) as probe,
            patch.object(_health, "_tcp_open", return_value=True),
        ):
            result = _health.check_local_health(3000, 5432)
        self.assertEqual(
            result, {"gateway": "healthy", "db": "healthy", "auth": "healthy"}
        )
        urls = [c.args[0] for c in probe.call_args_list]
        self.assertEqual(
            urls,
            [
                "http://127.0.0.1:3000/health",
                "http://127.0.0.1:3000/auth/health",
            ],
        )

    def test_probes_the_ipv4_loopback_not_localhost(self):
        # run publishes the gateway and db on 127.0.0.1 only. localhost
        # resolves to ::1 first on macOS, where an unrelated process holding
        # the IPv6 wildcard on the same port would be probed instead.
        with (
            patch.object(_health, "probe_http", return_value=200) as probe,
            patch.object(_health, "_tcp_open", return_value=True) as tcp,
        ):
            _health.check_local_health(3000, 5432)
        for c in probe.call_args_list:
            self.assertIn("//127.0.0.1:", c.args[0])
            self.assertNotIn("localhost", c.args[0])
        self.assertEqual(tcp.call_args.args[0], "127.0.0.1")


class _PreflightServer(LoopbackServer):
    """A loopback HTTP server answering CORS preflights: it echoes the Origin in
    Access-Control-Allow-Origin only for `trusted`, as the local gateway does."""

    def __init__(self, trusted=(), status=200):
        requests = self.requests = []

        class Handler(QuietHandler):
            def do_OPTIONS(self):
                requests.append((self.path, dict(self.headers)))
                self.send_response(status)
                origin = self.headers.get("Origin")
                if origin in trusted:
                    self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Content-Length", "0")
                self.end_headers()

        super().__init__(Handler)


class TestCorsAllows(unittest.TestCase):
    ORIGIN = "http://localhost:3001"

    def test_an_echoed_origin_is_allowed(self):
        with _PreflightServer(trusted={self.ORIGIN}) as server:
            url = f"http://127.0.0.1:{server.port}/rest/"
            self.assertIs(_health.cors_allows(url, self.ORIGIN), True)
        path, headers = server.requests[0]
        self.assertEqual(path, "/rest/")
        self.assertEqual(headers["Origin"], self.ORIGIN)
        self.assertEqual(headers["Access-Control-Request-Method"], "GET")

    def test_no_allow_origin_header_is_not_allowed(self):
        # The finding: an untrusted origin's preflight is a 200 with no ACAO.
        with _PreflightServer() as server:
            url = f"http://127.0.0.1:{server.port}/auth/get-session"
            self.assertIs(_health.cors_allows(url, self.ORIGIN), False)

    def test_another_origin_echoed_is_not_allowed(self):
        with _PreflightServer(trusted={"http://localhost:3000"}) as server:
            url = f"http://127.0.0.1:{server.port}/rest/"
            self.assertIs(
                _health.cors_allows(url, "http://localhost:3000"), True
            )
            self.assertIs(_health.cors_allows(url, self.ORIGIN), False)

    def test_an_error_status_still_reads_the_header(self):
        with _PreflightServer(trusted={self.ORIGIN}, status=403) as server:
            url = f"http://127.0.0.1:{server.port}/rest/"
            self.assertIs(_health.cors_allows(url, self.ORIGIN), True)

    def test_unreachable_is_none(self):
        # Port 1 on loopback refuses the connection.
        self.assertIsNone(
            _health.cors_allows("http://127.0.0.1:1/rest/", self.ORIGIN)
        )


class _NotHttpServer(LoopbackServer):
    """Answers every request with a line that is not an HTTP status line."""

    def __init__(self):
        class Handler(QuietHandler):
            def _garbage(self):
                self.wfile.write(b"garbage\r\n")
                self.close_connection = True

            do_GET = do_OPTIONS = _garbage

        super().__init__(Handler)


class TestProbesOfAServerThatIsNotHttp(unittest.TestCase):
    """http.client raises BadStatusLine, an HTTPException and not an OSError, for a
    reply that is not HTTP: another process on the gateway port."""

    def test_probe_http_reports_it_unreachable(self):
        with _NotHttpServer() as server:
            self.assertIsNone(_health.probe_http(f"{server.base}/health"))

    def test_cors_allows_reports_it_unreachable(self):
        with _NotHttpServer() as server:
            self.assertIsNone(
                _health.cors_allows(
                    f"{server.base}/rest/", "http://localhost:3000"
                )
            )


if __name__ == "__main__":
    unittest.main()
