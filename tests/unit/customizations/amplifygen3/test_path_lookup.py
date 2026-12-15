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
"""A program the CLI runs comes from a folder on PATH, never the current one.

Windows looks in the current folder first for a program started by bare name,
so these tests put a same-named program there and check it is never chosen.
Windows is faked with ``path_lookup._windows``, so they run anywhere.
"""

import errno
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from awscli.customizations.amplifygen3 import framework, git, path_lookup
from awscli.customizations.amplifygen3.backend import _db
from awscli.customizations.amplifygen3.exceptions import ConfigError
from awscli.customizations.amplifygen3.local import _runtime, _shared, init
from awscli.customizations.amplifygen3.path_lookup import find_on_path


def _program(folder, name):
    path = os.path.join(folder, name)
    with open(path, "w") as f:
        f.write("#!/bin/sh\n")
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
    return path


class _Folders(unittest.TestCase):
    """A current folder and two folders for PATH, all empty."""

    def setUp(self):
        # Every test leaves the environment as it found it, PATH included.
        environ = patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        self.root = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.here, self.first, self.second = (
            os.path.join(self.root, n) for n in ("here", "first", "second")
        )
        for d in (self.here, self.first, self.second):
            os.mkdir(d)
        cwd = os.getcwd()
        os.chdir(self.here)
        self.addCleanup(os.chdir, cwd)
        # Linux and macOS rules unless a test fakes Windows, on any host.
        posix = patch.object(path_lookup, "_windows", return_value=False)
        posix.start()
        self.addCleanup(posix.stop)

    def _path(self, *entries):
        return patch.dict(os.environ, {"PATH": os.pathsep.join(entries)})

    def _windows(self, pathext=".COM;.EXE;.BAT;.CMD"):
        stack = [
            patch.object(path_lookup, "_windows", return_value=True),
            patch.dict(
                os.environ, {"PATHEXT": pathext.replace(";", os.pathsep)}
            ),
        ]
        for p in stack:
            p.start()
            self.addCleanup(p.stop)


class TestFindOnPath(_Folders):
    def test_a_program_only_in_the_current_folder_is_not_found(self):
        _program(self.here, "tool")
        # An empty entry and "." both name the current folder.
        with self._path("", ".", self.first):
            self.assertIsNone(find_on_path("tool"))

    def test_a_program_only_in_the_current_folder_is_not_found_on_windows(
        self,
    ):
        self._windows()
        _program(self.here, "tool.EXE")
        with self._path("", ".", self.first):
            self.assertIsNone(find_on_path("tool"))

    def test_the_program_on_path_wins_over_one_in_the_current_folder(self):
        self._windows()
        _program(self.here, "docker.EXE")
        installed = _program(self.second, "docker.EXE")
        with self._path(".", self.first, self.second):
            self.assertEqual(find_on_path("docker"), installed)

    def test_a_relative_entry_is_skipped(self):
        os.mkdir(os.path.join(self.here, "bin"))
        _program(os.path.join(self.here, "bin"), "tool")
        with self._path("bin", os.path.join(".", "bin")):
            self.assertIsNone(find_on_path("tool"))

    def test_the_first_folder_on_path_wins(self):
        first = _program(self.first, "tool")
        _program(self.second, "tool")
        with self._path(self.first, self.second):
            self.assertEqual(find_on_path("tool"), first)

    def test_pathext_endings_are_tried_in_order(self):
        cmd = _program(self.first, "npm.CMD")
        exe = _program(self.first, "npm.EXE")
        self._windows(".EXE;.CMD")
        with self._path(self.first):
            self.assertEqual(find_on_path("npm"), exe)
        self._windows(".CMD;.EXE")
        with self._path(self.first):
            self.assertEqual(find_on_path("npm"), cmd)

    def test_an_earlier_folder_wins_over_an_earlier_ending(self):
        self._windows(".EXE;.CMD")
        cmd = _program(self.first, "npm.CMD")
        _program(self.second, "npm.EXE")
        with self._path(self.first, self.second):
            self.assertEqual(find_on_path("npm"), cmd)

    def test_a_name_with_a_pathext_ending_is_looked_up_as_is(self):
        self._windows()
        exe = _program(self.first, "git.EXE")
        _program(self.first, "git.EXE.COM")
        with self._path(self.first):
            self.assertEqual(find_on_path("git.EXE"), exe)

    @unittest.skipIf(os.name == "nt", "Windows files have no execute bit")
    def test_a_file_without_the_execute_bit_is_skipped_off_windows(self):
        path = _program(self.first, "tool")
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        installed = _program(self.second, "tool")
        with self._path(self.first, self.second):
            self.assertEqual(find_on_path("tool"), installed)

    def test_a_folder_named_like_the_program_is_skipped(self):
        os.mkdir(os.path.join(self.first, "tool"))
        with self._path(self.first):
            self.assertIsNone(find_on_path("tool"))

    def test_not_found_is_the_error_a_missing_program_raises(self):
        error = path_lookup.not_found("docker")
        self.assertIsInstance(error, FileNotFoundError)
        self.assertEqual(error.errno, errno.ENOENT)
        self.assertEqual(error.filename, "docker")


class TestTheCliRunsThePathProgram(_Folders):
    """Each command the CLI runs starts the absolute path on PATH, on a Windows
    host whose current folder holds a program of the same name."""

    def setUp(self):
        super().setUp()
        self._windows()
        for name in ("docker", "git", "npm"):
            _program(self.here, f"{name}.EXE")
        env = patch.dict(
            os.environ,
            {
                "PATH": os.pathsep.join([".", self.first]),
                _runtime.RUNTIME_ENV_VAR: "docker",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.docker = _program(self.first, "docker.EXE")
        self.git = _program(self.first, "git.EXE")
        self.npm = _program(self.first, "npm.CMD")

    def _run(self, stdout=""):
        run = patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout, ""),
        )
        mock = run.start()
        self.addCleanup(run.stop)
        return mock

    def test_the_runtime_resolves_to_its_path(self):
        self.assertEqual(_runtime.runtime_path(), self.docker)
        self.assertEqual(_runtime.runtime_cli(), self.docker)
        self.assertEqual(_runtime.runtime_command(), "docker")

    def test_probe_info_runs_the_path_runtime(self):
        run = self._run()
        self.assertTrue(_runtime.probe_info().answers)
        self.assertEqual(run.call_args.args[0], [self.docker, "info"])

    def test_a_container_command_runs_the_path_runtime(self):
        run = self._run(stdout="amplify_demo\n")
        self.assertTrue(_shared.container_exists("amplify_demo"))
        self.assertEqual(run.call_args.args[0][:2], [self.docker, "ps"])

    def test_git_runs_from_path(self):
        run = self._run(stdout="main\n")
        self.assertEqual(git._run_git("branch", "--show-current"), ("main", 0))
        self.assertEqual(
            run.call_args.args[0], [self.git, "branch", "--show-current"]
        )

    def test_a_package_manager_runs_from_path(self):
        self.assertEqual(
            framework.spawnable_argv(["npm", "run", "dev"]),
            [self.npm, "run", "dev"],
        )

    def test_a_psql_named_by_bare_name_runs_from_path(self):
        psql = _program(self.first, "psql.EXE")
        _program(self.here, "psql.EXE")
        with patch(
            "subprocess.check_output", return_value="psql (PostgreSQL) 16.4"
        ) as version:
            self.assertEqual(_db.named_psql("psql"), psql)
        self.assertEqual(version.call_args.args[0], [psql, "--version"])

    def test_a_psql_named_by_path_runs_as_given(self):
        psql = _program(self.second, "psql.EXE")
        with patch(
            "subprocess.check_output", return_value="psql (PostgreSQL) 16.4"
        ) as version:
            self.assertEqual(_db.named_psql(psql), psql)
        self.assertEqual(version.call_args.args[0], [psql, "--version"])

    def test_init_asks_the_path_npm_for_its_registry(self):
        run = self._run(stdout="registry=undefined\n")
        no_proxy = dict.fromkeys(
            ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"), ""
        )
        with patch.dict(os.environ, no_proxy):
            self.assertIsNone(init._unreachable_registry(self.here))
        self.assertEqual(run.call_args.args[0][0], self.npm)


class TestNotOnPath(_Folders):
    """With the program only in the current folder, it counts as not installed."""

    def setUp(self):
        super().setUp()
        self._windows()
        for name in ("docker", "git", "npm"):
            _program(self.here, f"{name}.EXE")
        env = patch.dict(
            os.environ,
            {"PATH": os.pathsep.join(["", ".", self.first])},
        )
        env.start()
        self.addCleanup(env.stop)

    def test_the_runtime_is_reported_not_installed(self):
        with patch.dict(os.environ, {_runtime.RUNTIME_ENV_VAR: "docker"}):
            self.assertIsNone(_runtime.runtime_path())
            self.assertFalse(_runtime.probe_info().installed)
            with self.assertRaises(FileNotFoundError):
                _runtime.runtime_cli()
            out = Mock()
            _runtime.require_runtime_installed(out, for_stack=True)
        code, message = out.error.call_args.args[:2]
        self.assertEqual(code, _runtime.RUNTIME_NOT_FOUND)
        self.assertEqual(message, "Docker is not installed or not on PATH.")

    def test_a_listing_says_it_cannot_tell(self):
        with (
            patch.dict(os.environ, {_runtime.RUNTIME_ENV_VAR: "finch"}),
            patch("subprocess.run") as run,
        ):
            self.assertIsNone(_shared.container_exists("amplify_demo"))
        run.assert_not_called()

    def test_git_is_reported_unable_to_run(self):
        with patch("subprocess.run") as run:
            with self.assertRaisesRegex(Exception, "Unable to run git"):
                git._run_git("status")
        run.assert_not_called()

    def test_a_package_manager_is_not_run_by_name(self):
        with self.assertRaises(FileNotFoundError):
            framework.spawnable_argv(["npm", "run", "dev"])

    def test_a_psql_named_by_bare_name_is_not_run_from_here(self):
        _program(self.here, "psql.EXE")
        with patch("subprocess.check_output") as version:
            with self.assertRaisesRegex(ConfigError, "not on PATH"):
                _db.named_psql("psql")
        version.assert_not_called()

    def test_init_skips_the_registry_check(self):
        no_proxy = dict.fromkeys(
            ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"), ""
        )
        with patch.dict(os.environ, no_proxy), patch("subprocess.run") as run:
            self.assertIsNone(init._unreachable_registry(self.here))
        run.assert_not_called()
