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
"""`aws amplifygen3 local run`'s startup wait (`run._wait_healthy`)."""

import io
import itertools
import json
import http.client
import unittest
from contextlib import redirect_stderr
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.local import run as run_mod
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)


class TestWaitHealthy(unittest.TestCase):
    """`run` reports the stack up only when the auth server is up too, and fails as soon as
    the container stops (an invalid auth config took the stack down after `run`
    had said ok)."""

    def setUp(self):
        self.out = Output(json_mode=True)

    def _gateway(self, status=200):
        resp = MagicMock()
        resp.status = status
        return resp

    def test_a_stopped_container_fails_with_its_first_error_line(self):
        logs = MagicMock(
            stdout="[Boot] reading the auth config\n",
            stderr="BootConfigError: the auth config is invalid: /appName must match pattern\nexiting\n",
        )
        with (
            patch.object(run_mod, "container_running", return_value=False),
            patch.object(run_mod.subprocess, "run", return_value=logs),
            patch.object(run_mod.time, "sleep"),
        ):
            with self.assertRaises(LocalCommandExit):
                run_mod._wait_healthy(
                    3000, 5432, self.out, container_name="amplify_demo"
                )
        with patch.object(run_mod.subprocess, "run", return_value=logs):
            self.assertEqual(
                run_mod._first_error_line("amplify_demo"),
                "BootConfigError: the auth config is invalid: /appName must match pattern",
            )

    def test_the_gateway_alone_is_not_healthy_until_the_auth_server_is(self):
        probes = iter([500, 200])  # auth still booting, then up
        with (
            patch.object(run_mod, "container_running", return_value=True),
            patch.object(run_mod, "_port_free", return_value=False),
            patch.object(
                run_mod.urllib.request, "urlopen", return_value=self._gateway()
            ),
            patch.object(
                run_mod._health_mod,
                "probe_http",
                side_effect=lambda *a, **k: next(probes),
            ) as probe,
            patch.object(run_mod.time, "sleep"),
            patch.object(
                run_mod.time, "time", side_effect=[0, 0, 0, 4, 4, 8, 8, 12]
            ),
        ):
            self.assertTrue(
                run_mod._wait_healthy(
                    3000, 5432, self.out, container_name="amplify_demo"
                )
            )
        self.assertEqual(probe.call_count, 2)

    def test_a_gateway_reply_that_is_not_http_is_not_healthy(self):
        # Another process on the port: BadStatusLine is an HTTPException, not an OSError.
        with (
            patch.object(
                run_mod.urllib.request,
                "urlopen",
                side_effect=http.client.BadStatusLine("garbage"),
            ),
            patch.object(run_mod.time, "sleep"),
            patch.object(
                run_mod.time,
                "time",
                side_effect=itertools.chain([0, 0, 0], itertools.repeat(5)),
            ),
        ):
            try:
                state = run_mod._poll_stack(3171, None, self.out, 1, None)
            except http.client.HTTPException as e:
                self.fail(f"{type(e).__name__} escaped the health poll")
        self.assertEqual(state, run_mod._TIMED_OUT)

    def test_a_disabled_auth_server_counts_as_healthy(self):
        with (
            patch.object(run_mod, "container_running", return_value=True),
            patch.object(run_mod, "_port_free", return_value=False),
            patch.object(
                run_mod.urllib.request, "urlopen", return_value=self._gateway()
            ),
            patch.object(run_mod._health_mod, "probe_http", return_value=404),
            patch.object(run_mod.time, "sleep"),
        ):
            self.assertTrue(
                run_mod._wait_healthy(
                    3000, 5432, self.out, container_name="amplify_demo"
                )
            )


# The auth server's boot failure as the local image logs it: one line on stderr, its
# newlines escaped.
FATAL = (
    "[Boot] FATAL: the auth server cannot start; exiting. BootConfigError: the auth config is "
    "invalid <- caused by ConfigValidationError: /app/amplify.jsonc is not a "
    "valid auth config:\\n  /emailAndPassword/minPasswordLength: must be >= 6"
)


class TestFirstErrorLine(unittest.TestCase):
    """The line `run` reports when the stack stops is the auth server's FATAL line when
    there is one: it names the config member and the rule."""

    def _first(self, stdout, stderr):
        logs = MagicMock(stdout=stdout, stderr=stderr)
        with patch.object(run_mod.subprocess, "run", return_value=logs):
            return run_mod._first_error_line("amplify_demo")

    def test_the_fatal_line_wins_over_an_earlier_error_looking_line(self):
        # `docker logs` output arrives as stdout then stderr, so the gateway's own
        # lines come first; the FATAL line is on stderr, before the gateway's panic.
        stdout = '{"level":"WARN","message":"pg-log tailer failed to open /tmp/pglog"}\n'
        stderr = (
            FATAL
            + "\nthread 'tokio-rt-worker' panicked at crates/gateway/src/launch/mod.rs:"
            "937:13:\nfailed to start runtime components\n"
        )
        self.assertEqual(self._first(stdout, stderr), FATAL)

    def test_a_long_fatal_line_keeps_the_rule_at_its_end(self):
        long_fatal = FATAL.replace("is not a", "x" * 600 + " is not a")
        self.assertEqual(self._first("", long_fatal + "\n"), long_fatal)

    def test_without_a_fatal_line_the_first_error_looking_line_is_reported(
        self,
    ):
        self.assertEqual(
            self._first(
                "starting\n",
                "initdb: error: could not create directory\nbye\n",
            ),
            "initdb: error: could not create directory",
        )


class TestTimeout(unittest.TestCase):
    def test_the_timeout_points_at_local_logs_without_internal_names(self):
        err = io.StringIO()
        with (
            patch.object(run_mod, "container_running", return_value=True),
            patch.object(run_mod, "_port_free", return_value=True),
            patch.object(run_mod.time, "sleep"),
            patch.object(
                run_mod.time, "time", side_effect=itertools.count(0, 50)
            ),
            redirect_stderr(err),
        ):
            with self.assertRaises(LocalCommandExit):
                run_mod._wait_healthy(
                    3000,
                    5432,
                    Output(json_mode=True),
                    container_name="amplify_demo",
                )
        error = json.loads(err.getvalue().strip().splitlines()[-1])["error"]
        self.assertEqual(error["kind"], "timeout")
        self.assertIn("aws amplifygen3 local logs", error["resolution"])
        self.assertNotIn("<project>", error["resolution"])


if __name__ == "__main__":
    unittest.main()
