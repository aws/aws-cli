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
"""Every local command that calls the stack's ``/mgmt/*`` answers a gateway that
stops responding with its JSON error, never a raw exception.

``urlopen`` wraps a failed connect in ``URLError``, which these commands map to
``connection_error``. A failure after the connection opened (no answer within
the timeout, the connection reset or closed mid-answer) comes from
``http.client`` and ``socket`` as itself. A hung gateway then ended ``local
run`` with exit 255 and a bare ``aws: [ERROR]: timed out``.
"""

import contextlib
import http.client
import io
import json
import os
import tempfile
import unittest
import urllib.error
from email.message import Message
from unittest.mock import patch

from awscli.customizations.amplifygen3.local import reset as reset_mod
from awscli.customizations.amplifygen3.local import run as run_mod
from awscli.customizations.amplifygen3.local import seed as seed_mod
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)
from awscli.customizations.amplifygen3.local.migration import (
    apply as apply_mod,
)
from awscli.customizations.amplifygen3.local.migration import list as list_mod


ENDPOINT = "http://localhost:3171"

# What `http.client` and `socket` raise once the connection is open.
TRANSPORT_FAILURES = {
    "timeout": TimeoutError("timed out"),
    "reset": ConnectionResetError(104, "Connection reset by peer"),
    "closed before answering": http.client.RemoteDisconnected(
        "Remote end closed connection without response"
    ),
    "short body": http.client.IncompleteRead(b"[", 10),
}


class _Args:
    sql = None
    file = None
    skip_migrations = False


class _BodyFails(io.BytesIO):
    """A response whose body read fails with ``error``."""

    def __init__(self, error):
        super().__init__()
        self._error = error

    def read(self, *a):
        raise self._error


# Each command's call into the stack's /mgmt/*.
COMMANDS = {
    "local migration apply": lambda out: apply_mod.cmd_apply(_Args(), out),
    "local migration list": lambda out: list_mod.cmd_migration_list(
        _Args(), out
    ),
    "local seed": lambda out: seed_mod.cmd_seed(_Args(), out),
    "local reset": lambda out: reset_mod._apply_or_error(
        out, ENDPOINT, "select 1;", "__reset__", on_failure="x"
    ),
    "local run": lambda out: run_mod._sync_migrations(
        _Args(), out, ENDPOINT, {"endpoint": ENDPOINT}
    ),
}


def _error_status(failure):
    """An HTTP 500 whose body read fails with ``failure``."""
    headers = Message()
    headers["Content-Type"] = "application/json"
    return urllib.error.HTTPError(
        ENDPOINT, 500, "Internal Server Error", headers, _BodyFails(failure)
    )


# Where the failure comes: while waiting for the answer (inside urlopen, as for
# a hung gateway), while reading the body, or while the caller
# reads an error status's body.
WHERE = {
    "waiting for the answer": lambda failure: failure,
    "reading the body": lambda failure: lambda *a, **k: _BodyFails(failure),
    "reading an error body": _error_status,
}


class TestGatewayTransportErrors(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        with open("amplify.local.json", "w") as f:
            json.dump(
                {"project": {"name": "demo"}, "local": {"endpoint": ENDPOINT}},
                f,
            )
        os.mkdir("migrations")
        with open("migrations/20261109000000_init.sql", "w") as f:
            f.write("create table t (id int);\n")
        with open("seed.sql", "w") as f:
            f.write("insert into t values (1);\n")

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _run_command(self, command, urlopen):
        """Run ``command`` with ``urllib.request.urlopen`` patched by ``urlopen``
        (a side effect); return (exit code, the stderr JSON error)."""
        stderr = io.StringIO()
        with (
            patch("urllib.request.urlopen", side_effect=urlopen),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(stderr),
        ):
            try:
                command(Output(json_mode=True))
            except LocalCommandExit as e:
                return e.code, json.loads(stderr.getvalue())
            except Exception as e:  # the defect: it escapes the JSON envelope
                self.fail(
                    f"{type(e).__name__}: {e} escaped the JSON error envelope"
                )
        self.fail("the command reported success with no gateway answer")

    def test_a_dropped_or_silent_gateway_is_a_connection_error(self):
        for command_name, command in COMMANDS.items():
            for where, inject in WHERE.items():
                for failure_name, failure in TRANSPORT_FAILURES.items():
                    with self.subTest(
                        command=command_name, where=where, failure=failure_name
                    ):
                        code, payload = self._run_command(
                            command, inject(failure)
                        )
                        self.assertEqual(code, 255)
                        self.assertIs(payload["ok"], False)
                        self.assertEqual(
                            payload["error"]["kind"],
                            "connection_error",
                            payload,
                        )
                        # It names the stack, and sends the user to `local status`,
                        # which reads its state: a slow request is no reason to restart.
                        self.assertIn(ENDPOINT, payload["error"]["message"])
                        self.assertIn(
                            "'aws amplifygen3 local status', which says how to get it answering",
                            payload["error"]["resolution"],
                        )

    def test_a_timeout_says_how_long_the_stack_sent_nothing(self):
        for command_name, command in COMMANDS.items():
            with self.subTest(command=command_name):
                _, payload = self._run_command(
                    command, TimeoutError("timed out")
                )
                self.assertRegex(
                    payload["error"]["message"], r"sent nothing for \d+ s"
                )

    def _post_gets_no_answer(self, command):
        """Run ``command`` with /mgmt/migrations answering that nothing is applied
        and the POST that follows getting no answer; return the stderr JSON error."""

        def urlopen(req, timeout):
            if req.full_url.endswith("/mgmt/migrations"):
                return io.BytesIO(b"[]")
            raise TimeoutError("timed out")

        _, payload = self._run_command(command, urlopen)
        return payload["error"]

    def test_a_migration_posted_without_an_answer_may_have_applied(self):
        for command_name in ("local migration apply", "local run"):
            with self.subTest(command=command_name):
                error = self._post_gets_no_answer(COMMANDS[command_name])
                self.assertEqual(error["kind"], "connection_error")
                self.assertIn(
                    "'20261109000000_init.sql' may have applied, which the count leaves out; "
                    "check with 'aws amplifygen3 local migration list' before applying again.",
                    error["resolution"],
                )

    def test_a_seed_posted_without_an_answer_may_have_run(self):
        error = self._post_gets_no_answer(COMMANDS["local seed"])
        self.assertEqual(error["kind"], "connection_error")
        self.assertIn(
            "The seed may have run: check the data before running it again.",
            error["resolution"],
        )

    def test_a_refused_connect_says_nothing_ran(self):
        # urlopen's own URLError comes before the request is sent.
        refused = urllib.error.URLError(
            ConnectionRefusedError(111, "Connection refused")
        )
        for command_name, command in COMMANDS.items():
            with self.subTest(command=command_name):
                _, payload = self._run_command(command, refused)
                self.assertEqual(payload["error"]["kind"], "connection_error")
                resolution = payload["error"]["resolution"]
                self.assertNotIn("may have", resolution)
                # A stack that is down is started by `local run`; status says whether it is.
                self.assertIn("aws amplifygen3 local status", resolution)


if __name__ == "__main__":
    unittest.main()
