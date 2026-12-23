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
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from awscli.customizations.amplifygen3.local import _runtime
from awscli.customizations.amplifygen3.local import _shared
from awscli.customizations.amplifygen3.local import status as status_mod
from awscli.customizations.amplifygen3.local._output import Output
from awscli.customizations.amplifygen3.output import format_next_steps


class TestStatusGuiUrl(unittest.TestCase):
    """status surfaces the local GUI URL `run` recorded."""

    def _status(self, local):
        cfg = {"project": {"name": "demo"}, "local": local}
        out = Output(json_mode=True)
        with (
            patch.object(status_mod, "load_config", return_value=cfg),
            patch.object(_runtime.shutil, "which", return_value=None),
            patch.object(out, "success") as success,
        ):
            status_mod.cmd_status(None, out)
        return success.call_args.kwargs["data"]

    def test_reports_recorded_gui_url(self):
        data = self._status(
            {
                "endpoint": "http://localhost:3000",
                "gui_url": "http://localhost:54323",
            }
        )
        self.assertEqual(data["gui_url"], "http://localhost:54323")

    def test_omits_gui_url_when_not_recorded(self):
        self.assertNotIn(
            "gui_url", self._status({"endpoint": "http://localhost:3000"})
        )


class TestStatusDataApiCalls(unittest.TestCase):
    """A healthy stack's status names the publishable key and how to call the Data API."""

    def _status(self, container="running", health="healthy"):
        cfg = {
            "project": {"name": "demo"},
            "local": {"endpoint": "http://localhost:3000"},
        }
        out = Output(json_mode=True)
        proc = type("P", (), {"returncode": 0, "stdout": container + "\n"})()
        with (
            patch.object(status_mod, "load_config", return_value=cfg),
            patch.object(
                _runtime.shutil, "which", return_value="/usr/bin/docker"
            ),
            patch.object(_shared.subprocess, "run", return_value=proc),
            patch.object(
                status_mod,
                "check_local_health",
                return_value={"gateway": health},
            ),
            patch.object(
                status_mod, "mail_status", return_value={"status": "running"}
            ),
            patch.object(out, "success") as success,
        ):
            status_mod.cmd_status(None, out)
        return success.call_args.kwargs

    def test_healthy_stack_shows_the_key_and_both_calls(self):
        kw = self._status()
        self.assertEqual(kw["data"]["publishable_key"], "hpk_v1.local")
        steps = kw["next_steps"]
        self.assertTrue(any('apikey: hpk_v1.local' in s for s in steps), steps)
        self.assertTrue(
            any("--aws-sigv4" in s and "service_role" in s for s in steps),
            steps,
        )

    def test_a_terminal_prints_no_next_section_for_a_healthy_stack(self):
        # Nothing follows from a healthy status; JSON keeps both calls.
        self.assertEqual(format_next_steps(self._status()["next_steps"]), [])

    def test_unhealthy_stack_points_at_logs_then_a_restart(self):
        # `local run` alone would keep it as it is.
        self.assertEqual(
            self._status(health="unhealthy")["next_steps"],
            ["aws amplifygen3 local logs"] + status_mod.STACK_RESTART_STEPS,
        )


class TestStatusMail(unittest.TestCase):
    """status reports the Mailpit mail catcher `run` starts beside the stack."""

    RESTART = ["aws amplifygen3 local stop", "aws amplifygen3 local run"]

    def setUp(self):
        # `required_by` is read from the auth config in the current directory.
        prev = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        os.chdir(tmp.name)
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, prev)

    def _status(
        self,
        backend="running",
        mailpit=True,
        mailpit_port="127.0.0.1:8026\n",
        json_mode=True,
    ):
        """cmd_status against a runtime where the stack is `backend` and the Mailpit
        container runs (`mailpit` True), exists stopped (False) or is absent (None)."""
        cfg = {
            "project": {"name": "demo"},
            "local": {"endpoint": "http://localhost:3000"},
        }
        out = Output(json_mode=json_mode)

        def fake_run(argv, **_):
            def proc(returncode=0, stdout=""):
                return type(
                    "P",
                    (),
                    {"returncode": returncode, "stdout": stdout, "stderr": ""},
                )()

            if argv[1:] == [
                "inspect",
                "-f",
                "{{.State.Status}}",
                "amplify_demo",
            ]:
                return proc(stdout=backend + "\n")
            if argv[1:] == [
                "inspect",
                "-f",
                "{{.State.Running}}",
                "amplify_demo_mailpit",
            ]:
                return (
                    proc(1)
                    if mailpit is None
                    else proc(stdout=f"{str(mailpit).lower()}\n")
                )
            if argv[1:] == ["port", "amplify_demo_mailpit", "8025/tcp"]:
                return proc(stdout=mailpit_port)
            raise AssertionError(f"unexpected command {argv}")

        with (
            patch.object(status_mod, "load_config", return_value=cfg),
            patch.object(
                _runtime.shutil, "which", return_value="/usr/bin/docker"
            ),
            patch.object(_shared.subprocess, "run", side_effect=fake_run),
            patch.object(
                status_mod,
                "check_local_health",
                return_value={"gateway": "healthy"},
            ),
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            status_mod.cmd_status(None, out)
        if not json_mode:
            return stdout.getvalue()
        return json.loads(stdout.getvalue().splitlines()[-1])

    def test_a_terminal_prints_mail_and_services_as_readable_lines(self):
        # JSON keeps the objects.
        text = self._status(json_mode=False)
        self.assertRegex(text, r"Services: +gateway healthy\n")
        self.assertRegex(text, r"Mail: +running \(http://localhost:8026\)\n")
        self.assertNotIn("{", text)
        stopped = self._status(mailpit=None, json_mode=False)
        self.assertRegex(stopped, r"Mail: +not running")
        self.assertNotIn("{", stopped)

    def test_readable_status_names_why_mail_is_off_and_what_needs_it(self):
        view = status_mod.readable_status(
            {
                "services": {"gateway": "healthy", "db": "unhealthy"},
                "mail": {
                    "status": "not running",
                    "reason": "pull failed",
                    "required_by": ["emailVerification", "plugins.magicLink"],
                },
            }
        )
        self.assertEqual(view["services"], "gateway healthy, db unhealthy")
        self.assertEqual(
            view["mail"],
            "not running (pull failed); needed by emailVerification, plugins.magicLink",
        )

    def test_reports_the_mail_catcher_ui_when_running(self):
        result = self._status()
        self.assertEqual(
            result["data"].get("mail"),
            {"status": "running", "ui": "http://localhost:8026"},
        )
        for step in self.RESTART:
            self.assertNotIn(step, result["next_steps"])

    def test_reports_a_stopped_or_missing_mail_catcher_and_how_to_start_it(
        self,
    ):
        for mailpit in (False, None):
            with self.subTest(mailpit=mailpit):
                result = self._status(mailpit=mailpit)
                self.assertEqual(
                    result["data"].get("mail"),
                    {"status": "not running", "required_by": []},
                )
                commands = [
                    s.split("#")[0].strip() for s in result["next_steps"]
                ]
                self.assertEqual(commands[-2:], self.RESTART)
                self.assertIn("mail catcher", result["next_steps"][-2])

    def test_a_mail_catcher_whose_ui_port_cannot_be_read_is_not_running(self):
        # `run` treats it the same way: it replaces such a sidecar.
        result = self._status(mailpit_port="")
        self.assertEqual(
            result["data"].get("mail"),
            {"status": "not running", "required_by": []},
        )
        self.assertEqual(
            [s.split("#")[0].strip() for s in result["next_steps"]][-2:],
            self.RESTART,
        )

    def test_names_the_settings_that_need_the_missing_mail_catcher(self):
        with open("amplify.jsonc", "w") as f:
            json.dump(
                {
                    "backend": {
                        "auth": {
                            "emailAndPassword": {
                                "enabled": True,
                                "requireEmailVerification": True,
                            },
                            "plugins": {"magicLink": {"enabled": True}},
                        }
                    }
                },
                f,
            )
        result = self._status(mailpit=None)
        self.assertEqual(
            result["data"].get("mail", {}).get("required_by"),
            [
                "emailAndPassword.requireEmailVerification",
                "plugins.magicLink.enabled",
            ],
        )

    def test_a_stopped_stack_keeps_its_one_next_step(self):
        result = self._status(backend="exited", mailpit=False)
        self.assertEqual(
            result["data"].get("mail"),
            {"status": "not running", "required_by": []},
        )
        self.assertEqual(result["next_steps"], ["aws amplifygen3 local run"])

    def test_text_output_has_a_mail_line(self):
        text = self._status(json_mode=False)
        lines = [
            line
            for line in text.splitlines()
            if line.strip().startswith("Mail:")
        ]
        self.assertEqual(len(lines), 1, f"no single mail line in:\n{text}")
        self.assertIn("running", lines[0])
        self.assertIn("http://localhost:8026", lines[0])

    def test_text_output_names_the_backend_container_state(self):
        # "local" is the local backend container's state; JSON keeps the key.
        text = self._status(json_mode=False)
        self.assertEqual(text.splitlines()[0], "Status: Running")
        self.assertRegex(text, r"(?m)^  Local backend: +running$")
        # Every value in the block starts in one column, after the longest label.
        # The block: the lines under the heading, up to a blank line (Next).
        lines = text.splitlines()[1:]
        block = lines[: lines.index("")] if "" in lines else lines
        starts = {
            len(line) - len(line.split(":", 1)[1].lstrip()) for line in block
        }
        self.assertEqual(len(starts), 1, text)
        self.assertEqual(self._status()["data"]["local"], "running")


class TestStatusStateWords(unittest.TestCase):
    """`local` is a word for every state the runtime reports, including Finch's ""
    for a container without a task (after a failed start or a Finch VM restart)."""

    def _success(self, reported):
        cfg = {"project": {"name": "demo"}, "local": {}}
        out = Output(json_mode=True)
        proc = type("P", (), {"returncode": 0, "stdout": reported + "\n"})()
        with (
            patch.object(status_mod, "load_config", return_value=cfg),
            patch.object(
                _runtime.shutil, "which", return_value="/usr/bin/docker"
            ),
            patch.object(_shared.subprocess, "run", return_value=proc),
            patch.object(
                status_mod,
                "mail_status",
                return_value={"status": "not running"},
            ),
            patch.object(out, "success") as success,
        ):
            status_mod.cmd_status(None, out)
        return success.call_args

    def _local(self, reported):
        return self._success(reported).kwargs

    def test_each_reported_state_is_a_word(self):
        for reported, word in (
            ("running", "running"),
            ("exited", "exited"),
            ("created", "created"),
            ("paused", "paused"),
            ("restarting", "restarting"),
            ("removing", "removing"),
            ("dead", "dead"),
            # Finch: no task, its own words, and its `ps` capitalisation.
            ("", "created"),
            ("Created", "created"),
            ("stopped", "exited"),
            ("pausing", "paused"),
            ("something-new", "unknown"),
        ):
            with self.subTest(reported=reported):
                kw = self._local(reported)
                self.assertEqual(kw["data"]["local"], word)
                if word not in ("running", "paused"):
                    self.assertEqual(
                        kw["next_steps"], ["aws amplifygen3 local run"]
                    )
                    self.assertEqual(kw["data"]["services"], "not running")

    def test_the_heading_says_each_state_in_a_word(self):
        # A word in the heading, not an icon, and no check mark beside it.
        # JSON keeps the state as `local` above.
        for reported, heading in (
            ("running", "Status: Running"),
            ("exited", "Status: Stopped"),
            ("stopped", "Status: Stopped"),
            ("created", "Status: Created"),
            ("", "Status: Created"),
            ("paused", "Status: Paused"),
            ("restarting", "Status: Restarting"),
            ("removing", "Status: Removing"),
            ("dead", "Status: Dead"),
            ("something-new", "Status: Unknown"),
        ):
            with self.subTest(reported=reported):
                call = self._success(reported)
                self.assertEqual(call.args[0], heading)
                self.assertIs(call.kwargs["mark"], False)

    def test_no_container_reads_not_running(self):
        self.assertEqual(
            status_mod.state_word(status_mod.NOT_RUNNING), "Not running"
        )

    def test_a_paused_stack_says_to_restart_it(self):
        # `local run` keeps a running container as it is, and a paused one counts as
        # running, so "Next: local run" sent the user round in a loop.
        for reported in ("paused", "pausing"):
            with (
                self.subTest(reported=reported),
                patch.object(Output, "warn") as warn,
            ):
                kw = self._local(reported)
            self.assertEqual(
                [step.split()[:3] for step in kw["next_steps"]],
                [["aws", "amplifygen3", "local"]] * 2,
            )
            self.assertEqual(
                [step.split()[3] for step in kw["next_steps"]], ["stop", "run"]
            )
            [message] = [c.args[0] for c in warn.call_args_list]
            self.assertIn("paused", message)


class TestAccessNextSteps(unittest.TestCase):
    """The local Data API calls `run` and `status` print."""

    def test_signs_with_placeholder_credentials_and_scope(self):
        from awscli.customizations.amplifygen3.local._config import (
            access_next_steps,
        )

        anon, signed = access_next_steps("http://localhost:3000")
        self.assertTrue(
            anon.startswith(
                'curl -H "apikey: hpk_v1.local" "http://localhost:3000/rest/<table>"'
            )
        )
        # Placeholders only: the local gateway checks no part of the signing scope, and the
        # deployed signing service must not be written into customer output.
        self.assertTrue(
            signed.startswith(
                'curl --aws-sigv4 "aws:amz:us-east-1:local" --user local:local "http://localhost:3000/rest/<table>"'
            )
        )


if __name__ == '__main__':
    unittest.main()
