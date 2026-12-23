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
import io
import threading
import unittest
import urllib.error
import urllib.request
from email.message import Message
from unittest.mock import patch

from awscli.customizations.amplifygen3.backend_core.mgmt_http import (
    NoAnswer,
    request_json,
)
from tests.unit.customizations.amplifygen3.loopback_http import (
    LoopbackServer,
    QuietHandler,
)


URL = "http://localhost:3171/mgmt/migrations"


class TestRequestJson(unittest.TestCase):
    def _call(self, urlopen):
        with patch("urllib.request.urlopen", side_effect=urlopen):
            return request_json(urllib.request.Request(URL), timeout=10)

    def test_returns_the_json_body(self):
        self.assertEqual(
            self._call(lambda *a, **k: io.BytesIO(b'[{"name": "a"}]')),
            [{"name": "a"}],
        )

    def test_passes_the_timeout_to_urlopen(self):
        with patch(
            "urllib.request.urlopen", return_value=io.BytesIO(b"[]")
        ) as urlopen:
            request_json(urllib.request.Request(URL), timeout=30)
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 30)

    def test_an_error_status_stays_an_http_error_with_its_body(self):
        # Callers read its code (a 404 from /mgmt/migrations is "nothing applied
        # yet"), its headers and its body.
        headers = Message()
        headers["Content-Type"] = "application/json"
        err = urllib.error.HTTPError(
            URL, 400, "Bad Request", headers, io.BytesIO(b'{"error": "x"}')
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._call(err)
        self.assertEqual(ctx.exception.code, 400)
        self.assertEqual(
            ctx.exception.headers["Content-Type"], "application/json"
        )
        self.assertEqual(ctx.exception.read(), b'{"error": "x"}')

    def test_an_error_body_that_stalls_is_no_answer(self):
        class Stalls(io.BytesIO):
            def read(self, *a):
                raise TimeoutError("timed out")

        err = urllib.error.HTTPError(
            URL, 500, "Internal Server Error", Message(), Stalls()
        )
        with self.assertRaises(NoAnswer) as ctx:
            self._call(err)
        self.assertEqual(ctx.exception.reason, f"{URL} sent nothing for 10 s")

    def test_a_failed_connect_stays_the_same_url_error(self):
        # Nothing was sent, so it is not NoAnswer.
        err = urllib.error.URLError(
            ConnectionRefusedError(111, "Connection refused")
        )
        with self.assertRaises(urllib.error.URLError) as ctx:
            self._call(err)
        self.assertIs(ctx.exception, err)
        self.assertNotIsInstance(ctx.exception, NoAnswer)

    def test_a_url_it_cannot_connect_to_is_not_no_answer(self):
        # http.client refuses a bad port while building the connection: nothing is sent.
        with self.assertRaises(urllib.error.URLError) as ctx:
            request_json(
                urllib.request.Request("http://localhost:30o1/mgmt/seed"),
                timeout=10,
            )
        self.assertNotIsInstance(ctx.exception, NoAnswer)
        self.assertIn("http://localhost:30o1/mgmt/seed", ctx.exception.reason)

    def test_a_timeout_is_no_answer_naming_the_url_and_the_wait(self):
        with self.assertRaises(NoAnswer) as ctx:
            self._call(TimeoutError("timed out"))
        self.assertEqual(ctx.exception.reason, f"{URL} sent nothing for 10 s")
        self.assertIsInstance(ctx.exception.__cause__, TimeoutError)

    def test_a_dropped_connection_is_no_answer_naming_the_url(self):
        with self.assertRaises(NoAnswer) as ctx:
            self._call(ConnectionResetError(104, "Connection reset by peer"))
        self.assertEqual(
            ctx.exception.reason,
            f"{URL} dropped the connection before it answered: [Errno 104] Connection reset by peer",
        )

    def test_a_body_that_is_not_json_is_a_value_error(self):
        with self.assertRaises(ValueError):
            self._call(lambda *a, **k: io.BytesIO(b"not json{"))


class _Gateway(LoopbackServer):
    """A gateway that accepts the connection, then hangs until the test ends
    (``hang``) or closes it without an answer."""

    def __init__(self, hang):
        self.release = threading.Event()
        release = self.release

        class Handler(QuietHandler):
            def do_GET(self):
                if hang:
                    release.wait()
                self.close_connection = True

        super().__init__(Handler)

    def __exit__(self, *exc):
        self.release.set()
        super().__exit__(*exc)


class TestRequestJsonOnARealSocket(unittest.TestCase):
    """What http.client really raises, not a stand-in for it."""

    def _call(self, gateway, timeout):
        with gateway:
            url = f"{gateway.base}/mgmt/migrations"
            with self.assertRaises(NoAnswer) as ctx:
                request_json(urllib.request.Request(url), timeout=timeout)
        return url, ctx.exception.reason

    def test_a_gateway_that_never_answers_sent_nothing_in_time(self):
        url, reason = self._call(_Gateway(hang=True), timeout=0.2)
        self.assertEqual(reason, f"{url} sent nothing for 0.2 s")

    def test_a_gateway_that_closes_without_answering_dropped_the_connection(
        self,
    ):
        url, reason = self._call(_Gateway(hang=False), timeout=5)
        self.assertTrue(
            reason.startswith(
                f"{url} dropped the connection before it answered: "
            ),
            reason,
        )


if __name__ == "__main__":
    unittest.main()
