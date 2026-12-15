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
import contextlib
import errno
import io
import json
import os
import subprocess
import unittest
from unittest.mock import Mock, patch

from awscli.customizations.amplifygen3.local import _runtime
from awscli.customizations.amplifygen3.local import destroy as destroy_mod
from awscli.customizations.amplifygen3.local import logs as logs_mod
from awscli.customizations.amplifygen3.local import run as run_mod
from awscli.customizations.amplifygen3.local import stop as stop_mod
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)
from awscli.customizations.amplifygen3.local.db import _leaf
from tests.unit.customizations.amplifygen3.local import runtime_stderr


class TestContainerRuntime(unittest.TestCase):
    def _resolve(self, env=None, config=None):
        environ = {} if env is None else {_runtime.RUNTIME_ENV_VAR: env}
        with (
            patch.dict(os.environ, environ, clear=True),
            patch.object(_runtime, "load_config", return_value=config or {}),
        ):
            return _runtime.container_runtime()

    def test_defaults_to_docker(self):
        self.assertEqual(self._resolve().binary, "docker")

    def test_env_var_selects_runtime(self):
        self.assertEqual(self._resolve(env=" Docker ").name, "docker")

    def test_config_key_selects_runtime(self):
        rt = self._resolve(config={_runtime.RUNTIME_CONFIG_KEY: "docker"})
        self.assertEqual(rt.name, "docker")

    def test_env_var_wins_over_config(self):
        with self.assertRaises(_runtime.UnsupportedRuntimeError):
            self._resolve(
                env="nope", config={_runtime.RUNTIME_CONFIG_KEY: "docker"}
            )

    def test_non_string_config_falls_back_to_default(self):
        rt = self._resolve(config={_runtime.RUNTIME_CONFIG_KEY: 42})
        self.assertEqual(rt.name, _runtime.DEFAULT_RUNTIME)

    def test_non_object_config_falls_back_to_default(self):
        self.assertEqual(
            self._resolve(config=["docker"]).name, _runtime.DEFAULT_RUNTIME
        )

    def test_require_runtime_emits_structured_error(self):
        from awscli.customizations.amplifygen3.local._output import (
            LocalCommandExit,
            Output,
        )

        stderr = io.StringIO()
        with (
            patch.dict(
                os.environ, {_runtime.RUNTIME_ENV_VAR: "nope"}, clear=True
            ),
            patch.object(_runtime, "load_config", return_value={}),
            contextlib.redirect_stderr(stderr),
            self.assertRaises(LocalCommandExit),
        ):
            _runtime.require_runtime(Output(json_mode=True))
        err = json.loads(stderr.getvalue())["error"]
        self.assertEqual(err["kind"], _runtime.RUNTIME_UNSUPPORTED)
        self.assertIn("nope", err["message"])

    def test_db_resolve_maps_unsupported_runtime_to_local_db_error(self):
        from awscli.customizations.amplifygen3.local import _db

        with (
            patch.dict(
                os.environ, {_runtime.RUNTIME_ENV_VAR: "nope"}, clear=True
            ),
            patch.object(_runtime, "load_config", return_value={}),
            self.assertRaises(_db.LocalDbError),
        ):
            _db._resolve_runtime()

    def test_unsupported_runtime_names_supported_set(self):
        with self.assertRaises(_runtime.UnsupportedRuntimeError) as ctx:
            self._resolve(env="podman")
        self.assertIn("podman", str(ctx.exception))
        self.assertIn("docker, finch", str(ctx.exception))

    def _accepted(self, **kwargs):
        try:
            return self._resolve(**kwargs)
        except _runtime.UnsupportedRuntimeError as e:
            self.fail(f"refused: {e}")

    def test_finch_is_a_supported_runtime(self):
        for kwargs in (
            {"env": "finch"},
            {"config": {_runtime.RUNTIME_CONFIG_KEY: " Finch "}},
        ):
            with self.subTest(**kwargs):
                rt = self._accepted(**kwargs)
                self.assertEqual(
                    (rt.name, rt.binary, rt.display_name),
                    ("finch", "finch", "Finch"),
                )
                self.assertIn("runfinch.com", rt.install_hint)

    def test_every_runtime_has_its_wording_captured(self):
        # The destroy, stop, run and logs tests replay each runtime's wording, so
        # a runtime the CLI accepts must have it in runtime_stderr.
        self.assertEqual(
            sorted(runtime_stderr.STDERR), sorted(_runtime.RUNTIMES)
        )

    def test_messages_use_display_name(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(_runtime, "load_config", return_value={}),
        ):
            self.assertEqual(
                _runtime.runtime_missing_message(),
                "Docker is not installed or not on PATH.",
            )


class TestPortsOutliveContainers(unittest.TestCase):
    def _late(self, runtime, system):
        with (
            patch.object(_runtime.platform, "system", return_value=system),
            patch.object(_runtime, "load_config", return_value={}),
            patch.dict(
                os.environ, {_runtime.RUNTIME_ENV_VAR: runtime}, clear=True
            ),
        ):
            return _runtime.ports_outlive_containers()

    def test_only_finch_in_its_vm(self):
        self.assertTrue(self._late("finch", "Darwin"))
        self.assertTrue(self._late("finch", "Windows"))
        self.assertFalse(self._late("finch", "Linux"))
        for system in ("Darwin", "Linux", "Windows"):
            self.assertFalse(self._late("docker", system))


class TestStalePortHint(unittest.TestCase):
    """How a port_in_use resolution says to free a port the runtime may still
    reserve for a removed container."""

    def _hint(self, runtime, system):
        with (
            patch.object(_runtime.platform, "system", return_value=system),
            patch.object(_runtime, "load_config", return_value={}),
            patch.dict(
                os.environ, {_runtime.RUNTIME_ENV_VAR: runtime}, clear=True
            ),
        ):
            return _runtime.stale_port_hint(3000)

    def test_docker_has_none(self):
        for system in ("Linux", "Darwin", "Windows"):
            self.assertEqual(self._hint("docker", system), "")

    def test_finch_in_a_vm_names_the_vm_restart(self):
        for system in ("Darwin", "Windows"):
            with self.subTest(system=system):
                hint = self._hint("finch", system)
                self.assertIn("port 3000", hint)
                self.assertIn("'finch vm stop', then 'finch vm start'", hint)

    def test_finch_on_linux_names_the_holder_not_a_vm(self):
        hint = self._hint("finch", "Linux")
        self.assertIn("sport = :3000", hint)
        self.assertNotIn("finch vm", hint)


class TestRuntimeUnavailableNamesAnotherRuntime(unittest.TestCase):
    """When the configured runtime is missing or does not answer `info`, the
    resolution names another registered runtime this machine has and the switch
    to it, so a machine without Docker Desktop learns that its Finch works."""

    SWITCH_ENV = f"{_runtime.RUNTIME_ENV_VAR}=finch"
    SWITCH_CONFIG = f'"{_runtime.RUNTIME_CONFIG_KEY}": "finch"'

    @contextlib.contextmanager
    def _machine(
        self,
        on_path,
        answering,
        env=None,
        config=None,
        raises=None,
        extra_env=None,
    ):
        """A host where each binary in `on_path` is installed and each in
        `answering` answers `<binary> info`; `raises` maps a binary to the
        exception its `info` raises. Records every `info` probe."""
        self.probes = []

        def run(argv, **kwargs):
            self.probes.append((argv, kwargs))
            # The runtime runs by its full path on PATH.
            binary = os.path.basename(argv[0])
            if binary in (raises or {}):
                raise raises[binary]
            rc = 0 if binary in answering else 1
            return subprocess.CompletedProcess(argv, rc, b"", b"")

        environ = dict(extra_env or {})
        if env is not None:
            environ[_runtime.RUNTIME_ENV_VAR] = env
        with (
            patch.dict(os.environ, environ, clear=True),
            patch.object(_runtime, "load_config", return_value=config or {}),
            patch.object(
                _runtime,
                "find_on_path",
                side_effect=lambda b: (
                    f"/usr/local/bin/{b}" if b in on_path else None
                ),
            ),
            patch("subprocess.run", side_effect=run),
        ):
            yield

    def _local_run_error(self):
        from awscli.customizations.amplifygen3.local import run as run_mod
        from awscli.customizations.amplifygen3.local._output import (
            LocalCommandExit,
            Output,
        )

        stderr = io.StringIO()
        with (
            patch.object(
                run_mod,
                "_read_config",
                return_value={"project": {"name": "demo"}},
            ),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "warn_undeployable_app_name"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            contextlib.redirect_stderr(stderr),
            self.assertRaises(LocalCommandExit),
        ):
            run_mod._boot_backend(Mock(rebuild=False), Output(json_mode=True))
        return json.loads(stderr.getvalue())["error"]

    def test_local_run_without_docker_names_the_running_finch(self):
        # No docker on PATH, Finch installed and its VM running.
        with self._machine(on_path={"finch"}, answering={"finch"}):
            err = self._local_run_error()
        self.assertEqual(err["kind"], _runtime.RUNTIME_NOT_FOUND)
        resolution = err.get("resolution", "")
        self.assertIn(
            "Finch is running",
            resolution,
            "local run without Docker must say that the installed Finch runs",
        )
        self.assertIn(self.SWITCH_ENV, resolution)
        self.assertIn(self.SWITCH_CONFIG, resolution)

    def test_a_stopped_docker_is_still_told_to_start(self):
        # The configured runtime's own hint stays first: Finch is the alternative.
        with self._machine(on_path={"docker", "finch"}, answering={"finch"}):
            err = self._local_run_error()
        resolution = err.get("resolution", "")
        start = f"To use Docker, {_runtime.RUNTIMES['docker'].start_hint}"
        self.assertTrue(resolution.startswith(start), resolution)
        self.assertIn("Finch is running: to use it instead", resolution)

    def test_stack_commands_offer_finch_only_for_a_stack_on_finch(self):
        # stop, logs, destroy and local db act on a stack the runtime that started it holds.
        with self._machine(on_path={"finch"}, answering={"finch"}):
            resolution = _runtime.runtime_missing_resolution()
        self.assertTrue(
            resolution.startswith("Install Docker or ensure it's on PATH"),
            resolution,
        )
        self.assertIn(
            "if this project's stack runs on Finch, re-run with", resolution
        )
        with self._machine(on_path=set(), answering=set()):
            self.assertEqual(
                _runtime.runtime_missing_resolution(),
                "Install Docker or ensure it's on PATH",
            )

    def test_a_stopped_finch_vm_is_started_first(self):
        with self._machine(on_path={"finch"}, answering=set()):
            err = self._local_run_error()
        self.assertIn("`finch vm start`", err.get("resolution", ""))
        self.assertIn(self.SWITCH_ENV, err.get("resolution", ""))

    def test_no_runtime_at_all_offers_finch_beside_docker_desktop(self):
        with self._machine(on_path=set(), answering=set()):
            err = self._local_run_error()
        resolution = err.get("resolution", "")
        self.assertIn("docs.docker.com", resolution)
        self.assertIn("runfinch.com", resolution)
        self.assertIn(self.SWITCH_ENV, resolution)

    def test_the_env_var_alone_is_named_when_it_is_set(self):
        # The env var wins over amplify.local.json, so setting the key would not switch.
        with self._machine(
            on_path={"finch"}, answering={"finch"}, env="docker"
        ):
            resolution = _runtime.runtime_missing_resolution()
        self.assertIn(self.SWITCH_ENV, resolution)
        self.assertNotIn(_runtime.RUNTIME_CONFIG_KEY, resolution)

    def test_a_missing_finch_names_the_running_docker(self):
        with self._machine(
            on_path={"docker"},
            answering={"docker"},
            config={_runtime.RUNTIME_CONFIG_KEY: "finch"},
        ):
            resolution = _runtime.runtime_missing_resolution()
        self.assertIn("Docker is running", resolution)
        self.assertIn(f"{_runtime.RUNTIME_ENV_VAR}=docker", resolution)
        self.assertIn(f'"{_runtime.RUNTIME_CONFIG_KEY}": "docker"', resolution)

    def test_stop_logs_destroy_and_db_name_the_running_finch(self):
        # Those commands' resolution, and the deployed `db` commands' hint.
        from awscli.customizations.amplifygen3 import pg_container

        with self._machine(on_path={"finch"}, answering={"finch"}):
            hints = {
                "local stop/logs/destroy/db": _runtime.runtime_missing_resolution(),
                "db (deployed)": pg_container._runtime_missing_hint(
                    "psql", "--psql", 16
                ),
            }
        for where, hint in hints.items():
            with self.subTest(where=where):
                self.assertIn("Finch is running", hint)
                self.assertIn(self.SWITCH_ENV, hint)
        self.assertIn("--psql", hints["db (deployed)"])

    def test_the_probe_of_another_runtime_never_prompts(self):
        # A `finch` that wraps sudo must not ask for a password for a runtime the
        # user did not pick: no terminal, no stdin.
        # Nor through an askpass helper, which sudo runs with no terminal on a display.
        askpass = {
            "DISPLAY": ":0",
            "SUDO_ASKPASS": "/usr/bin/ssh-askpass",
            "HOME": "/home/u",
        }
        with self._machine(
            on_path={"finch"}, answering={"finch"}, extra_env=askpass
        ):
            _runtime.runtime_missing_resolution()
        info = [
            kw
            for argv, kw in self.probes
            if argv == ["/usr/local/bin/finch", "info"]
        ]
        self.assertTrue(
            info, "the installed Finch must be asked whether it runs"
        )
        for kwargs in info:
            self.assertIs(kwargs.get("start_new_session"), True)
            self.assertIs(kwargs.get("stdin"), subprocess.DEVNULL)
            self.assertTrue(kwargs.get("timeout"))
            self.assertNotIn("DISPLAY", kwargs.get("env", os.environ))
            self.assertNotIn("SUDO_ASKPASS", kwargs.get("env", os.environ))
            self.assertEqual(kwargs["env"].get("HOME"), "/home/u")

    def test_a_finch_that_cannot_run_reads_as_not_answering(self):
        # A wrapper that cannot exec, or a hung VM, must not turn the error into a traceback.
        for error in (
            OSError(errno.ENOEXEC, "Exec format error"),
            subprocess.TimeoutExpired(
                ["finch", "info"], _runtime.INFO_TIMEOUT_SECONDS
            ),
        ):
            with self.subTest(error=type(error).__name__):
                with self._machine(
                    on_path={"finch"}, answering=set(), raises={"finch": error}
                ):
                    err = self._local_run_error()
                    self.assertFalse(
                        _runtime.runtime_answers_info(
                            _runtime.RUNTIMES["finch"]
                        )
                    )
                self.assertEqual(err["kind"], _runtime.RUNTIME_NOT_FOUND)
                self.assertIn(
                    "Finch is installed but `finch info` failed",
                    err.get("resolution", ""),
                )

    def test_the_configured_runtime_may_still_prompt(self):
        # A `finch` that wraps sudo asks for its password when it is the one the user picked.
        for args in ((), (_runtime.RUNTIMES["finch"],)):
            with (
                self.subTest(explicit=bool(args)),
                self._machine(
                    on_path={"finch"}, answering={"finch"}, env="finch"
                ),
            ):
                self.assertTrue(_runtime.runtime_answers_info(*args))
                ((argv, kwargs),) = self.probes
                self.assertEqual(argv, ["/usr/local/bin/finch", "info"])
                self.assertNotIn("start_new_session", kwargs)
                self.assertNotIn("stdin", kwargs)


class TestRuntimeMissingOrNotRunning(unittest.TestCase):
    """Every local command that needs the container
    runtime says whether it is not installed or installed but not answering
    `info`, in the same words, quoting the line `info` printed that says why. Each keeps the
    kind and exit code it reported before: kinds are a contract for scripts."""

    INFO_STDERR = (
        "ERROR: Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
        "Is the docker daemon running?\nerrors pretty printing info\n"
    )
    MISSING = "Docker is not installed or not on PATH."
    NOT_RUNNING = (
        "Docker is installed but not running: `docker info` failed: ERROR: Cannot "
        "connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker "
        "daemon running?"
    )
    # The kind each command reports when the runtime is installed but does not answer.
    NOT_RUNNING_KINDS = {
        "run": _runtime.RUNTIME_NOT_FOUND,
        "stop": "stop_failed",
        "logs": "logs_failed",
        "destroy": "destroy_failed",
        "db": "not_running",
    }

    @contextlib.contextmanager
    def _host(self, docker, finch=False):
        """A host where `docker` is installed (or not) and its daemon does not
        answer: every docker command fails as `docker info` does. With `finch`,
        Finch is installed and running."""
        on_path = {"docker"} if docker else set()
        if finch:
            on_path.add("finch")

        def run(argv, **kwargs):
            if os.path.basename(argv[0]) == "finch":
                return subprocess.CompletedProcess(argv, 0, "", "")
            return subprocess.CompletedProcess(argv, 1, "", self.INFO_STDERR)

        project = {"project": {"name": "demo"}}
        with contextlib.ExitStack() as stack:
            for target, name, value in (
                (_runtime, "load_config", {}),
                (stop_mod, "load_config", project),
                (logs_mod, "load_config", project),
                (destroy_mod, "load_config", project),
                (_leaf, "load_config", project),
                (run_mod, "_read_config", project),
                (run_mod, "check_client_secrets", False),
                (logs_mod, "removed_on_stop", None),
            ):
                stack.enter_context(
                    patch.object(target, name, return_value=value)
                )
            for target, name in (
                (run_mod, "check_auth_config"),
                (run_mod, "warn_undeployable_app_name"),
                (destroy_mod, "forget_stopped_logs"),
            ):
                stack.enter_context(patch.object(target, name))
            stack.enter_context(patch.dict(os.environ, {}, clear=True))
            stack.enter_context(
                patch.object(
                    _runtime,
                    "find_on_path",
                    side_effect=lambda b: (
                        f"/usr/bin/{b}" if b in on_path else None
                    ),
                )
            )
            stack.enter_context(patch("subprocess.run", side_effect=run))
            yield {
                "run": lambda out: run_mod._boot_backend(
                    Mock(rebuild=False), out
                ),
                "stop": lambda out: stop_mod.cmd_stop(object(), out),
                "logs": lambda out: logs_mod.cmd_logs(
                    Mock(
                        request_id=None,
                        log_type="container",
                        tail=100,
                        follow=False,
                    ),
                    out,
                ),
                "destroy": lambda out: destroy_mod.cmd_destroy(
                    Mock(yes=True), out
                ),
                "db": lambda out: _leaf.resolve_running_db(out),
            }

    def _errors(self, docker, finch=False):
        """{command: (error, exit code)} for each command on that host."""
        errors = {}
        with self._host(docker, finch) as commands:
            for name, command in commands.items():
                stderr = io.StringIO()
                code = 0
                with (
                    contextlib.redirect_stderr(stderr),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    try:
                        command(Output(json_mode=True))
                    except LocalCommandExit as e:
                        code = e.code
                lines = stderr.getvalue().strip().splitlines()
                errors[name] = (
                    json.loads(lines[-1])["error"] if lines else None,
                    code,
                )
        return errors

    def test_not_installed_reads_the_same_everywhere(self):
        for name, (err, code) in self._errors(docker=False).items():
            with self.subTest(command=name):
                self.assertEqual(code, 253)
                self.assertEqual(err["kind"], _runtime.RUNTIME_NOT_FOUND)
                self.assertEqual(err["message"], self.MISSING)

    def test_installed_but_not_running_says_so_with_what_info_printed(self):
        for name, (err, code) in self._errors(docker=True).items():
            with self.subTest(command=name):
                self.assertEqual(code, 253)
                self.assertEqual(err["kind"], self.NOT_RUNNING_KINDS[name])
                self.assertEqual(err["message"], self.NOT_RUNNING)
                # Start it, never install it: it is installed.
                resolution = err.get("resolution", "")
                self.assertTrue(
                    resolution.startswith(
                        "To use Docker, start Docker Desktop, or the Docker daemon on Linux"
                    ),
                    resolution,
                )
                self.assertNotIn("Install Docker", resolution)

    def test_a_running_finch_is_still_offered_when_docker_does_not_answer(
        self,
    ):
        errors = self._errors(docker=True, finch=True)
        self.assertIn(
            "Finch is running: to use it instead, re-run with",
            errors["run"][0].get("resolution", ""),
        )
        for name in ("stop", "logs", "destroy", "db"):
            with self.subTest(command=name):
                self.assertIn(
                    "Finch is running: if this project's stack runs on Finch",
                    errors[name][0].get("resolution", ""),
                )

    def test_an_unconfirmed_destroy_still_asks_first(self):
        # Without --yes, destroy asks before it touches the runtime: exit 252
        # and confirmation_required, whether or not the runtime answers.
        with (
            self._host(docker=True),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            with self.assertRaises(LocalCommandExit) as ctx:
                destroy_mod.cmd_destroy(
                    Mock(yes=False), Output(json_mode=True)
                )
        self.assertEqual(ctx.exception.code, 252)
        self.assertIn("confirmation_required", stderr.getvalue())

    def test_a_hung_runtime_is_named_as_not_answering(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(_runtime, "load_config", return_value={}),
            patch.object(
                _runtime, "find_on_path", return_value="/usr/bin/docker"
            ),
            patch(
                "subprocess.run",
                side_effect=subprocess.TimeoutExpired(
                    ["docker", "info"], _runtime.INFO_TIMEOUT_SECONDS
                ),
            ),
        ):
            probe = _runtime.probe_info()
        self.assertEqual((probe.installed, probe.answers), (True, False))
        self.assertIn(
            f"did not answer within {_runtime.INFO_TIMEOUT_SECONDS} seconds",
            probe.reason,
        )

    def _probe_with_stderr(self, stderr):
        with (
            patch.dict(
                os.environ, {_runtime.RUNTIME_ENV_VAR: "finch"}, clear=True
            ),
            patch.object(_runtime, "load_config", return_value={}),
            patch.object(
                _runtime, "find_on_path", return_value="/usr/bin/finch"
            ),
            patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess(
                    ["finch", "info"], 1, stdout="", stderr=stderr
                ),
            ),
        ):
            return _runtime.probe_info()

    # Finch run without root on Linux warns about its config file first; the line
    # that says why `info` failed comes after it.
    def test_the_reason_is_the_fatal_line_not_a_warning_before_it(self):
        probe = self._probe_with_stderr(
            'time="2026-11-18T04:47:43Z" level=warning msg="Failed to load config, using default values."\n'
            'time="2026-11-18T04:47:43Z" level=fatal msg="rootless containerd not running?"\n'
        )
        self.assertEqual(
            probe.reason,
            'time="2026-11-18T04:47:43Z" level=fatal msg="rootless containerd not running?"',
        )

    def test_the_reason_is_an_error_line_in_any_runtime_style(self):
        for stderr, expected in (
            (
                "WARN[0000] config\nFATA[0000] cannot access containerd socket\n",
                "FATA[0000] cannot access containerd socket",
            ),
            (
                "WARNING: config\nERROR: Cannot connect to the Docker daemon\n",
                "ERROR: Cannot connect to the Docker daemon",
            ),
            (
                "Cannot connect to the Docker daemon at unix:///var/run/docker.sock\n",
                "Cannot connect to the Docker daemon at unix:///var/run/docker.sock",
            ),
        ):
            with self.subTest(stderr=stderr):
                self.assertEqual(
                    self._probe_with_stderr(stderr).reason, expected
                )


class TestRuntimeHelp(unittest.TestCase):
    def _env(self, value=None):
        environ = {} if value is None else {_runtime.RUNTIME_ENV_VAR: value}
        return patch.dict(os.environ, environ, clear=True)

    def test_fills_placeholders_and_keeps_other_braces(self):
        with (
            self._env(),
            patch.object(_runtime, "load_config", return_value={}),
        ):
            text = _runtime.runtime_help(
                '{runtime} via "{runtime_cli} logs" {json}'
            )
        self.assertEqual(text, 'Docker via "docker logs" {json}')

    def test_unsupported_runtime_still_renders_default(self):
        with (
            self._env("nope"),
            patch.object(_runtime, "load_config", return_value={}),
        ):
            self.assertEqual(_runtime.runtime_help("{runtime}"), "Docker")

    def test_local_commands_render_without_placeholders(self):
        from awscli.customizations.amplifygen3.local import (
            command,
            logs,
            stop,
            gen_types,
        )
        from awscli.customizations.amplifygen3.local.db import (
            command as db_command,
            connect,
            dump,
            inspect,
            lint,
            query,
            report,
            token,
        )

        classes = [
            command.LocalCommand,
            logs.LocalLogsCommand,
            stop.LocalStopCommand,
            gen_types.LocalGenTypesCommand,
            db_command.LocalDbCommand,
            connect.LocalDbConnectCommand,
            dump.LocalDbDumpCommand,
            inspect.LocalDbInspectCommand,
            lint.LocalDbLintCommand,
            query.LocalDbQueryCommand,
            report.LocalDbReportCommand,
            token.LocalDbTokenCommand,
        ]
        with (
            self._env(),
            patch.object(_runtime, "load_config", return_value={}),
        ):
            for cls in classes:
                cmd = cls(None)
                texts = [cmd.DESCRIPTION] + [
                    a.get("help_text", "") for a in cmd.ARG_TABLE
                ]
                for text in texts:
                    self.assertNotIn("{runtime", text, cls.__name__)


if __name__ == "__main__":
    unittest.main()
