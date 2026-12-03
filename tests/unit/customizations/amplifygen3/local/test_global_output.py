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
"""The local commands follow the global ``--output`` and ``--query``."""

import argparse
import ast
import contextlib
import io
import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import colorama
import jmespath
import pytest

from awscli.customizations.amplifygen3.local import _output
from awscli.customizations.amplifygen3.local import status as status_mod
from awscli.customizations.amplifygen3.local import stop as stop_mod
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)
from awscli.customizations.amplifygen3.local.migration import (
    list as migration_list_mod,
)

LOCAL_PACKAGE = pathlib.Path(_output.__file__).parent


class _Terminal(io.StringIO):
    """A captured stream that reports itself as a terminal."""

    def isatty(self):
        return True


def _globals(output=None, query=None, color="auto"):
    return argparse.Namespace(output=output, query=query, color=color)


def _session(config_output=None):
    session = MagicMock()
    session.get_config_variable.return_value = config_output
    return session


def _run(
    steps, *, output=None, query=None, color="auto", terminal=True, **kwargs
):
    """Run ``steps(out)`` on an Output built from the globals; return
    (stdout, stderr, exit code)."""
    stdout = _Terminal() if terminal else io.StringIO()
    stderr = io.StringIO()
    code = 0
    with patch("sys.stdout", stdout), patch("sys.stderr", stderr):
        out = Output(
            parsed_globals=_globals(output, query, color),
            session=_session(),
            **kwargs,
        )
        try:
            steps(out)
        except LocalCommandExit as e:
            code = e.code
    return stdout.getvalue(), stderr.getvalue(), code


def _progress_then_success(out):
    out.info("Starting", data={"step": 1})
    out.warn("careful")
    out.success(
        "Done",
        data={"endpoint": "http://localhost:8080"},
        next_steps=["aws amplifygen3 local status"],
    )


_RESULT = {
    "ok": True,
    "data": {"endpoint": "http://localhost:8080"},
    "next_steps": ["aws amplifygen3 local status"],
}


class TestJsonMode(unittest.TestCase):
    def test_without_output_a_terminal_gets_the_human_view(self):
        stdout, _, _ = _run(_progress_then_success)
        self.assertIn("Done\n", stdout)

    def test_without_output_a_pipe_gets_json(self):
        stdout, _, _ = _run(_progress_then_success, terminal=False)
        self.assertEqual(json.loads(stdout.splitlines()[-1]), _RESULT)

    def test_no_globals_keeps_the_tty_default(self):
        with patch("sys.stdout", _Terminal()):
            self.assertFalse(Output().json_mode)
        with patch("sys.stdout", io.StringIO()):
            self.assertTrue(Output().json_mode)

    def test_output_json_on_a_terminal_prints_what_a_pipe_gets(self):
        piped, piped_err, _ = _run(_progress_then_success, terminal=False)
        stdout, stderr, _ = _run(
            _progress_then_success, output="json", color="on", colorize=True
        )
        self.assertEqual(stdout, piped)
        self.assertEqual(stderr, piped_err)
        lines = [json.loads(line) for line in stdout.splitlines()]
        self.assertEqual(
            lines[0], {"ok": True, "info": "Starting", "data": {"step": 1}}
        )
        self.assertEqual(lines[1], {"ok": True, "warning": "careful"})
        self.assertEqual(lines[-1], _RESULT)

    def test_an_explicit_json_mode_wins(self):
        out = Output(json_mode=False, parsed_globals=_globals("json"))
        self.assertFalse(out.json_mode)


@pytest.mark.parametrize(
    ("color", "terminal", "colorize", "colorized"),
    [
        ("auto", True, True, True),
        ("auto", False, True, False),
        ("off", True, True, False),
        ("on", False, True, True),
        ("on", True, False, False),
    ],
)
def test_human_status_color(color, terminal, colorize, colorized):
    def steps(out):
        out.info("Starting the local backend...", style="group")
        out.info("Pulling the local backend image...")
        out.warn("Check your configuration")
        out.info("Local backend is running", style="done")
        out.success("Ready")

    # Capture ANSI bytes even where Colorama uses Windows console calls.
    with (
        patch("colorama.ansitowin32.winapi_test", return_value=False),
        patch(
            "awscli.customizations.amplifygen3.display.is_a_tty",
            return_value=terminal,
        ),
    ):
        stdout, _, _ = _run(
            steps,
            color=color,
            terminal=terminal,
            json_mode=False,
            colorize=colorize,
        )

    heading = "Starting the local backend..."
    warning = "Warning:"
    check = "✓"
    if colorized:
        reset = colorama.Style.RESET_ALL
        heading = (
            f"{colorama.Style.BRIGHT}{colorama.Fore.CYAN}{heading}{reset}"
        )
        warning = f"{colorama.Fore.YELLOW}{warning}{reset}"
        check = f"{colorama.Style.BRIGHT}{colorama.Fore.GREEN}{check}{reset}"
    assert stdout.splitlines() == [
        "",
        f"  {heading}",
        "    · Pulling the local backend image...",
        f"    {warning} Check your configuration",
        f"    {check} Local backend is running",
        f"{check} Ready",
    ]


class TestFormattedResult(unittest.TestCase):
    def test_query_filters_the_result_and_progress_goes_to_stderr(self):
        stdout, stderr, _ = _run(
            _progress_then_success, query=jmespath.compile("data.endpoint")
        )
        self.assertEqual(json.loads(stdout), "http://localhost:8080")
        events = [json.loads(line) for line in stderr.splitlines()]
        self.assertEqual(
            events,
            [
                {"ok": True, "info": "Starting", "data": {"step": 1}},
                {"ok": True, "warning": "careful"},
            ],
        )

    def test_query_alone_follows_the_configured_output(self):
        stdout = _Terminal()
        with patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()):
            out = Output(
                parsed_globals=_globals(query=jmespath.compile("data")),
                session=_session(config_output="text"),
            )
            out.success("Done", data={"endpoint": "x"})
        self.assertEqual(stdout.getvalue(), "x\n")

    def test_query_with_no_session_defaults_to_json(self):
        stdout = _Terminal()
        with patch("sys.stdout", stdout):
            out = Output(parsed_globals=_globals(query=jmespath.compile("ok")))
            out.success("Done")
        self.assertIs(json.loads(stdout.getvalue()), True)

    def test_output_yaml_renders_the_result(self):
        stdout, _, _ = _run(
            lambda out: out.success("Done", data={"port": 8080}), output="yaml"
        )
        self.assertEqual(stdout, "data:\n  port: 8080\nok: true\n")

    def test_output_off_prints_nothing_on_stdout(self):
        stdout, _, code = _run(_progress_then_success, output="off")
        self.assertEqual((stdout, code), ("", 0))

    def test_a_value_json_cannot_encode_is_printed_as_text(self):
        stdout, _, _ = _run(
            lambda out: out.success(
                "Done", data={"dir": pathlib.Path("/tmp/x")}
            ),
            output="yaml",
        )
        self.assertIn(f"dir: {pathlib.Path('/tmp/x')}", stdout)

    def test_deferred_warnings_ride_in_the_formatted_result(self):
        def steps(out):
            out.warn("careful")
            out.success("Done")

        stdout, stderr, _ = _run(
            steps, query=jmespath.compile("warnings"), defer_warnings=True
        )
        self.assertEqual(json.loads(stdout), ["careful"])
        self.assertEqual(stderr, "")

    def test_an_error_stays_json_on_stderr(self):
        stdout, stderr, code = _run(
            lambda out: out.error(
                "not_running", "Local stack is not running."
            ),
            output="yaml",
        )
        self.assertEqual((stdout, code), ("", 253))
        self.assertEqual(json.loads(stderr)["error"]["kind"], "not_running")

    def test_a_refused_confirmation_is_an_error_the_query_leaves_alone(self):
        # Off a terminal there is nobody to ask, so no --yes is an error, as
        # for the cloud delete commands: on stderr, exit 252, never filtered.
        stdout, stderr, code = _run(
            lambda out: out.confirm_destructive(
                yes=False,
                command="aws amplifygen3 local destroy",
                description="Delete it",
                declined="Not deleted.",
            ),
            query=jmespath.compile("data"),
            terminal=False,
        )
        self.assertEqual((stdout, code), ("", 252))
        error = json.loads(stderr)["error"]
        self.assertEqual(error["kind"], "confirmation_required")
        self.assertEqual(
            error["resolution"],
            "Run 'aws amplifygen3 local destroy --yes' to confirm",
        )


class TestPromptUnderOutput(unittest.TestCase):
    def test_a_terminal_prompt_goes_to_stderr_with_what_it_asks(self):
        def steps(out):
            out.confirm_destructive(
                yes=False,
                command="aws amplifygen3 local destroy",
                description="Delete the local stack",
                declined="The local stack was not destroyed.",
                changes=["the volume"],
            )

        with patch("builtins.input", return_value="n"):
            stdout, stderr, code = _run(steps, output="json")
        # A "no" deletes nothing and is not an error: exit 0, and the result
        # says so, as the cloud delete commands' does.
        self.assertEqual(code, 0)
        self.assertIn("Delete the local stack", stderr)
        self.assertIn("the volume", stderr)
        self.assertIn("Continue? [y/N]", stderr)
        self.assertEqual(
            json.loads(stdout),
            {
                "ok": True,
                "data": {
                    "deleted": False,
                    "message": "The local stack was not destroyed.",
                },
            },
        )

    def test_a_yes_at_the_prompt_proceeds(self):
        with patch("builtins.input", return_value="y"):
            stdout, _, code = _run(
                lambda out: out.confirm_destructive(
                    yes=False, command="c", description="d", declined="e"
                ),
                output="json",
            )
        self.assertEqual((stdout, code), ("", 0))


class TestRows(unittest.TestCase):
    _ROWS = [{"a": "1"}, {"a": "2"}]

    def test_json_rows_follow_query(self):
        stdout, _, _ = _run(
            lambda out: out.render_rows(self._ROWS, "json"),
            query=jmespath.compile("[].a"),
        )
        self.assertEqual(json.loads(stdout), ["1", "2"])

    def test_output_json_rows_print_as_a_pipe_gets_them(self):
        stdout, _, _ = _run(
            lambda out: out.render_rows(self._ROWS, "json"), output="json"
        )
        self.assertEqual(stdout, json.dumps(self._ROWS) + "\n")

    def test_output_text_rows_are_tab_separated(self):
        stdout, _, _ = _run(
            lambda out: out.render_rows(
                [{"a": "1", "b": "x"}, {"a": "2", "b": "y"}], "json"
            ),
            output="text",
        )
        self.assertEqual(stdout, "1\tx\n2\ty\n")


def _output_calls(tree):
    """Every call in ``tree`` that builds the local ``Output``: by its name,
    by a name it was imported as (``import Output as LocalOutput``), or as an
    attribute (``_output.Output(...)``)."""
    names = {"Output"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(
                alias.asname
                for alias in node.names
                if alias.name == "Output" and alias.asname
            )
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (isinstance(func, ast.Name) and func.id in names) or (
            isinstance(func, ast.Attribute) and func.attr == "Output"
        ):
            yield node


def _missing_globals(call):
    """True when ``call`` does not pass both parsed_globals and session by
    name. A ``**kwargs`` pass is not trusted: its keys are unknown here."""
    keywords = {k.arg for k in call.keywords}
    return not {"parsed_globals", "session"} <= keywords


class TestEveryLeafPassesTheGlobals(unittest.TestCase):
    def test_every_output_gets_parsed_globals_and_the_session(self):
        # A leaf that builds a bare Output() ignores --output and --query.
        found, missing = [], []
        for path in sorted(LOCAL_PACKAGE.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for call in _output_calls(tree):
                where = f"{path.relative_to(LOCAL_PACKAGE)}:{call.lineno}"
                found.append(where)
                if _missing_globals(call):
                    missing.append(where)
        # The scan must see the leaves, or it passes with nothing checked.
        self.assertGreater(len(found), 0)
        self.assertEqual(missing, [])

    def test_the_guard_sees_every_way_to_build_an_output(self):
        source = (
            "from awscli.customizations.amplifygen3.local import _output\n"
            "from awscli.customizations.amplifygen3.local._output import (\n"
            "    Output, Output as LocalOutput)\n"
            "Output()\n"
            "LocalOutput(json_mode=True)\n"
            "_output.Output(parsed_globals=g)\n"
            "Output(**kwargs)\n"
            "Output(parsed_globals=g, session=s)\n"
            "AmplifyOutput(g, display)\n"
        )
        calls = list(_output_calls(ast.parse(source)))
        self.assertEqual([c.lineno for c in calls], [4, 5, 6, 7, 8])
        self.assertEqual(
            [c.lineno for c in calls if _missing_globals(c)], [4, 5, 6, 7]
        )


class TestCommands(unittest.TestCase):
    """A local command run on a terminal with --output json reports in JSON."""

    def setUp(self):
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, cwd)
        os.chdir(tmp.name)

    def _run(self, command_cls, args, output="json"):
        stdout, stderr = _Terminal(), io.StringIO()
        with patch("sys.stdout", stdout), patch("sys.stderr", stderr):
            rc = command_cls(_session())._run_main(args, _globals(output))
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_errors_are_json_for_each_command(self):
        for command_cls in (
            status_mod.LocalStatusCommand,
            stop_mod.LocalStopCommand,
            migration_list_mod.MigrationListCommand,
        ):
            with self.subTest(command=command_cls.__name__):
                rc, stdout, stderr = self._run(command_cls, MagicMock())
                self.assertEqual(rc, 253)
                self.assertEqual(stdout, "")
                self.assertFalse(json.loads(stderr)["ok"])

    def test_without_output_the_error_is_for_a_person(self):
        rc, _, stderr = self._run(
            status_mod.LocalStatusCommand, MagicMock(), output=None
        )
        self.assertEqual(rc, 253)
        self.assertTrue(stderr.startswith("✗ "))


if __name__ == "__main__":
    unittest.main()
