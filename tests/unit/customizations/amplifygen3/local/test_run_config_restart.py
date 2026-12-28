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
"""`aws amplifygen3 local run` restarting a running stack because its config changed.

The restart is implicit (the developer only edited a file), so it must never cost
them a working stack, for example over a backend.auth the auth server refuses. The
CLI's own schema check cannot catch every such file: the pinned image can enforce a
rule the CLI's copy of the schema does not.
"""

import io
import itertools
import json
import os
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.local import _runtime
from awscli.customizations.amplifygen3.local import _shared
from awscli.customizations.amplifygen3.local import run as run_mod
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)

_PINNED = (
    "111122223333.dkr.ecr.us-east-1.amazonaws.com/amplify-local@sha256:ab"
)
_PULLED = run_mod.Pulled(_PINNED, "latest-arm64")
STACK = "amplify_demo"
CHECK = "amplify-config-check_demo"
# The stack's network, which the (patched) `start_mailpit` creates.
STACK_NETWORK = "amplify_demo_net"
FATAL = (
    "[Boot] FATAL: the auth server cannot start; exiting. BootConfigError: the auth config is "
    "invalid <- caused by ConfigValidationError: /app/amplify.jsonc is not a "
    'valid auth config:\\n  /appName: must match pattern "^[a-zA-Z0-9-]+$"'
)


class _Args:
    endpoint_url = None
    region = None
    session = None
    rebuild = False
    skip_migrations = False


class _Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _FakeRuntime:
    """Containers and networks by name. A container started with a config the image
    refuses exits as soon as it starts and logs the auth server's FATAL line. As in
    Docker, a name already taken cannot be started again."""

    def __init__(
        self,
        stack_running=True,
        refuses_config=False,
        run_fails=None,
        exit_log=FATAL,
        leftover_check=False,
        create_fails=None,
    ):
        self.containers = (
            {STACK: {"id": "old", "running": True}} if stack_running else {}
        )
        self.networks = {STACK_NETWORK}
        if leftover_check:
            # Left by a `local run` killed mid-check.
            self.containers[CHECK] = {"id": "leftover", "running": True}
            self.networks.add(CHECK)
        self.refuses_config = refuses_config
        self.exit_log = exit_log
        self.run_fails = run_fails
        # The stderr of a `network create` that fails, as on a daemon out of address pools.
        self.create_fails = create_fails
        self.calls = []
        self._ids = itertools.count(1)

    def run(self, argv, **kwargs):
        self.calls.append(list(argv))
        verb = argv[1]
        if verb == "rm":
            self.containers.pop(argv[-1], None)
        elif verb == "network":
            if argv[2] == "inspect":
                return _Proc(0 if argv[-1] in self.networks else 1)
            if argv[2] == "create" and self.create_fails:
                return _Proc(1, stderr=self.create_fails)
            (
                self.networks.add
                if argv[2] == "create"
                else self.networks.discard
            )(argv[-1])
        elif verb == "run":
            if self.run_fails:
                return _Proc(125, stderr=self.run_fails)
            name = argv[argv.index("--name") + 1]
            if name in self.containers:
                return _Proc(
                    125,
                    stderr=f'Conflict. The container name "/{name}" is already in use',
                )
            if (
                "--network" in argv
                and argv[argv.index("--network") + 1] not in self.networks
            ):
                return _Proc(125, stderr="network not found")
            self.containers[name] = {
                "id": f"new{next(self._ids)}",
                "running": not self.refuses_config,
                "argv": list(argv),
            }
        elif verb == "logs":
            return _Proc(
                stderr=self.exit_log + "\n" if self.refuses_config else ""
            )
        return _Proc()

    def running(self, name):
        container = self.containers.get(name)
        return bool(container and container["running"])

    def runs(self):
        return [c for c in self.calls if c[1] == "run"]

    def _matching(self, verb, name):
        return [
            i
            for i, argv in enumerate(self.calls)
            if argv[1] == verb and (argv[-1] == name or name in argv)
        ]

    def index(self, verb, name):
        """The first `verb` call naming `name`, or None."""
        found = self._matching(verb, name)
        return found[0] if found else None

    def rindex(self, verb, name):
        """The last `verb` call naming `name`, or None."""
        found = self._matching(verb, name)
        return found[-1] if found else None


class TestConfigChangeRestart(unittest.TestCase):
    def setUp(self):
        self._prev = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        with open("amplify.jsonc", "w") as f:
            f.write(
                '{"backend": {"auth": {"appName": "Ms. Rivera\'s Conferences"}}}\n'
            )

    def tearDown(self):
        os.chdir(self._prev)
        self._tmp.cleanup()

    def _boot(
        self,
        fake,
        auth_status=200,
        changed=("amplify.jsonc",),
        rebuild=False,
        free_port=lambda p, avoid=(): p + 7,
        fingerprints=None,
    ):
        """Run _boot_backend against `fake`; return (data or None, the error payload or None)."""
        args = _Args()
        args.rebuild = rebuild
        cfg = {
            "project": {"name": "demo"},
            "local": {"port": 3000, "db_port": 5432, "gui_port": 54323},
        }
        err = io.StringIO()
        patches = {
            "_read_config": dict(return_value=cfg),
            "check_auth_config": {},
            "check_client_secrets": dict(return_value=False),
            "require_runtime_answers": {},
            "container_running": dict(side_effect=fake.running),
            "changed_config_files": dict(return_value=list(changed)),
            "ensure_db_password": dict(return_value="pw"),
            "_resolve_image_uri": dict(
                return_value="reg/amplify-local:latest-arm64"
            ),
            "_verified_pull": dict(return_value=_PULLED),
            "start_mailpit": dict(return_value=(STACK_NETWORK, None)),
            "remove_mailpit": {},
            "config_labels": dict(
                return_value=["--label", "amplify.config_sha.x=1"]
            ),
            "config_fingerprint": (
                dict(side_effect=fingerprints)
                if fingerprints
                else dict(return_value={})
            ),
            "_find_free_port": dict(side_effect=free_port),
            # The stack's recorded ports are held while it runs, and free once it is
            # removed for the restart.
            "_port_free": dict(
                side_effect=lambda port: not fake.running(STACK)
            ),
            "_sync_migrations": dict(return_value=({}, [])),
        }
        with ExitStack() as stack:
            for name, kwargs in patches.items():
                stack.enter_context(patch.object(run_mod, name, **kwargs))
            stack.enter_context(
                patch.object(
                    run_mod.urllib.request,
                    "urlopen",
                    return_value=MagicMock(status=200),
                )
            )
            stack.enter_context(
                patch.object(
                    run_mod._health_mod, "probe_http", return_value=auth_status
                )
            )
            stack.enter_context(
                patch.object(run_mod.subprocess, "run", side_effect=fake.run)
            )
            stack.enter_context(
                patch.object(
                    _runtime.shutil, "which", return_value="/usr/bin/docker"
                )
            )
            stack.enter_context(patch.object(run_mod.time, "sleep"))
            stack.enter_context(
                patch.object(
                    run_mod.time, "time", side_effect=itertools.count(0, 5)
                )
            )
            stack.enter_context(redirect_stderr(err))
            stack.enter_context(redirect_stdout(io.StringIO()))
            try:
                return run_mod._boot_backend(
                    args, Output(json_mode=True)
                ), None
            except LocalCommandExit:
                return None, json.loads(
                    err.getvalue().strip().splitlines()[-1]
                )["error"]

    def _checks(self, fake):
        """The `run` argv of every container started under a name other than the stack's."""
        return [c for c in fake.runs() if c[c.index("--name") + 1] != STACK]

    def _assert_stack_untouched(self, fake):
        self.assertEqual(
            fake.containers.get(STACK, {}).get("id"), "old", fake.calls
        )
        self.assertTrue(fake.running(STACK))
        self.assertIsNone(fake.index("rm", STACK), fake.calls)
        self.assertEqual(
            set(fake.containers),
            {STACK},
            "the check container was left behind",
        )
        self.assertEqual(
            fake.networks, {STACK_NETWORK}, "the check network was left behind"
        )

    def test_a_check_network_the_runtime_cannot_create_says_why_and_how_to_fix_it(
        self,
    ):
        fake = _FakeRuntime(
            create_fails=(
                "Error response from daemon: could not find an available, non-overlapping "
                "IPv4 address pool among the defaults to assign to the network"
            )
        )
        data, error = self._boot(fake)
        self.assertIsNone(data)
        self._assert_stack_untouched(fake)
        self.assertEqual(error["kind"], "network_create_failed")
        self.assertIn("non-overlapping IPv4 address pool", error["message"])
        self.assertIn("previous config", error["message"])
        self.assertNotIn("prune", error["resolution"])
        self.assertIn("default-address-pools", error["resolution"])
        self.assertEqual(
            self._checks(fake), [], "a check container ran with no network"
        )

    def test_a_config_the_image_refuses_leaves_the_running_stack_alone(self):
        fake = _FakeRuntime(refuses_config=True)
        data, error = self._boot(fake)
        self.assertIsNone(data)
        self._assert_stack_untouched(fake)
        self.assertEqual(error["kind"], "config_not_applied")
        self.assertIn(FATAL, error["message"])
        self.assertIn("amplify.jsonc", error["message"])
        self.assertIn("previous config", error["message"])
        self.assertIn("Fix amplify.jsonc", error["resolution"])

    def test_a_changed_frontend_origin_is_named_not_by_its_label_key(self):
        fake = _FakeRuntime(refuses_config=True)
        data, error = self._boot(fake, changed=(run_mod.FRONTEND_ORIGINS_KEY,))
        self.assertIsNone(data)
        self._assert_stack_untouched(fake)
        self.assertIn("refused the changed frontend origin,", error["message"])
        self.assertNotIn(
            run_mod.FRONTEND_ORIGINS_KEY,
            error["message"] + error["resolution"],
        )

    def test_a_check_that_stops_for_another_reason_does_not_blame_the_file(
        self,
    ):
        fake = _FakeRuntime(
            refuses_config=True,
            exit_log="initdb: error: could not create directory",
        )
        data, error = self._boot(fake)
        self.assertIsNone(data)
        self._assert_stack_untouched(fake)
        self.assertIn("initdb: error", error["message"])
        self.assertNotIn("Fix", error["resolution"])
        self.assertIn("aws amplifygen3 local stop", error["resolution"])

    def test_a_check_that_never_gets_healthy_leaves_the_stack_alone(self):
        fake = _FakeRuntime()
        data, error = self._boot(fake, auth_status=503)
        self.assertIsNone(data)
        self._assert_stack_untouched(fake)
        self.assertEqual(error["kind"], "config_not_applied")
        # Not the file's fault as far as anyone knows: name the way past the check.
        self.assertNotIn("Fix", error["resolution"])
        self.assertIn("aws amplifygen3 local stop", error["resolution"])

    def test_a_check_that_cannot_start_leaves_the_stack_alone(self):
        fake = _FakeRuntime(
            run_fails="Bind for 127.0.0.1:3007 failed: port is already allocated"
        )
        data, error = self._boot(fake)
        self.assertIsNone(data)
        self._assert_stack_untouched(fake)
        self.assertEqual(error["kind"], "config_not_applied")
        self.assertIn("port is already allocated", error["message"])
        self.assertIn("aws amplifygen3 local stop", error["resolution"])

    def test_no_free_port_for_the_check_is_an_error_not_a_traceback(self):
        def no_port(preferred):
            raise RuntimeError(f"No free port found near {preferred}")

        fake = _FakeRuntime()
        data, error = self._boot(fake, free_port=no_port)
        self.assertIsNone(data)
        self._assert_stack_untouched(fake)
        self.assertEqual(error["kind"], "config_not_applied")
        self.assertIn("No free port found", error["message"])

    def test_the_check_container_cannot_be_another_projects_container(self):
        # Every project's stack is amplify_<project> and a project name may hold "_",
        # so an "amplify_<project>_<suffix>" name could be another project's stack.
        fake = _FakeRuntime()
        self._boot(fake)
        check = self._checks(fake)[0]
        self.assertFalse(
            check[check.index("--name") + 1].startswith(
                _shared.STACK_NAME_PREFIX
            ),
            check,
        )

    def test_a_config_the_image_accepts_replaces_the_stack(self):
        fake = _FakeRuntime()
        data, error = self._boot(fake)
        self.assertIsNone(error)
        self.assertEqual(data["config_changed"], ["amplify.jsonc"])
        self.assertNotEqual(fake.containers[STACK]["id"], "old")
        self.assertEqual(set(fake.containers), {STACK})
        # The changed config was proven before the running stack was given up.
        check = self._checks(fake)
        self.assertEqual(len(check), 1, fake.calls)
        check_name = check[0][check[0].index("--name") + 1]
        self.assertLess(fake.calls.index(check[0]), fake.index("rm", STACK))
        # Its teardown, after it ran, also comes before the stack is removed.
        self.assertLess(
            fake.calls.index(check[0]), fake.rindex("rm", check_name)
        )
        self.assertLess(fake.rindex("rm", check_name), fake.index("rm", STACK))
        self.assertEqual(fake.networks, {STACK_NETWORK})

    def test_the_check_container_is_throwaway_and_boots_the_same_config(self):
        fake = _FakeRuntime()
        self._boot(fake)
        check = self._checks(fake)[0]
        stack = [c for c in fake.runs() if c[c.index("--name") + 1] == STACK][
            0
        ]
        published = [check[i + 1] for i, a in enumerate(check) if a == "-p"]
        self.assertEqual(len(published), 1, check)
        self.assertTrue(published[0].startswith("127.0.0.1:"), published)
        # A network of its own, not the default bridge that every container started
        # without --network shares: it holds the real secrets and database password.
        self.assertEqual(check[check.index("--network") + 1], CHECK)
        self.assertIn(
            ["network", "create", CHECK], [c[1:] for c in fake.calls]
        )
        # The local GUI serves the env and SQL to anyone who reaches it; the check
        # has no use for it.
        self.assertIn("LOCAL_GUI_ENABLED=false", check)
        self.assertNotIn("--label", check)
        self.assertFalse(
            any(a.startswith(f"{STACK}_data:") for a in check), check
        )
        self.assertEqual(check[-1], _PINNED)
        # The same config mount and environment as the stack it stands in for.
        mount = f"{Path.cwd() / 'amplify.jsonc'}:/app/amplify.jsonc:ro"
        for arg in (
            mount,
            "AMPLIFY_CONFIG_PATH=/app/amplify.jsonc",
            "AUTH_CONFIG_POINTER=/backend/auth",
            "POSTGRES_PASSWORD",
        ):
            self.assertIn(arg, check)
            self.assertIn(arg, stack)
        # The base URL is the stack's gateway, once each: the port env is not part of
        # the shared config arguments.
        for argv in (check, stack):
            base_urls = [a for a in argv if a.startswith("AUTH_BASE_URL=")]
            self.assertEqual(
                base_urls, ["AUTH_BASE_URL=http://localhost:3000"], argv
            )
        # Removed with its anonymous volumes, after it ran.
        teardown = fake.rindex("rm", CHECK)
        self.assertGreater(teardown, fake.calls.index(check))
        self.assertIn("-v", fake.calls[teardown])

    def test_a_leftover_check_container_does_not_block_the_restart(self):
        fake = _FakeRuntime(leftover_check=True)
        data, error = self._boot(fake)
        self.assertIsNone(error)
        self.assertEqual(data["config_changed"], ["amplify.jsonc"])
        self.assertNotEqual(fake.containers[STACK]["id"], "old")
        self.assertEqual(set(fake.containers), {STACK})
        self.assertEqual(fake.networks, {STACK_NETWORK})

    def test_a_file_edited_during_the_check_keeps_the_stack(self):
        # The check proved the first content; the stack would boot the second.
        fake = _FakeRuntime()
        data, error = self._boot(
            fake,
            fingerprints=[
                {"amplify.jsonc": "checked"},
                {"amplify.jsonc": "edited"},
            ],
        )
        self.assertIsNone(data)
        self._assert_stack_untouched(fake)
        self.assertEqual(error["kind"], "config_not_applied")
        self.assertIn("amplify.jsonc changed again", error["message"])
        self.assertIn("aws amplifygen3 local run", error["resolution"])

    def test_a_cold_start_runs_no_check(self):
        fake = _FakeRuntime(stack_running=False)
        data, error = self._boot(fake, changed=())
        self.assertIsNone(error)
        self.assertEqual(self._checks(fake), [])

    def test_a_rebuild_runs_no_check(self):
        fake = _FakeRuntime()
        data, error = self._boot(fake, rebuild=True)
        self.assertIsNone(error)
        self.assertEqual(self._checks(fake), [])


class TestChangedConfigFromOtherStamps(unittest.TestCase):
    """A stack is stamped with the config files it booted from. A source it was
    not stamped with is config it does not serve, so `local run` restarts it."""

    AMPLIFY = _shared.AMPLIFY_CONFIG_FILENAME
    SECRETS = _shared.CLIENT_SECRETS_ENV_FILENAME
    ABSENT = _shared.CONFIG_ABSENT

    def _changed(self, stamped, current, origins=None):
        with (
            patch.object(
                _shared, "container_config_fingerprint", return_value=stamped
            ),
            patch.object(_shared, "config_fingerprint", return_value=current),
        ):
            return _shared.changed_config_files("amplify_app", origins=origins)

    def test_a_source_it_was_not_stamped_with_restarts_it(self):
        self.assertEqual(
            self._changed(
                {
                    "other.config": self.ABSENT,
                    self.SECRETS: self.ABSENT,
                },
                {self.AMPLIFY: "new-digest", self.SECRETS: self.ABSENT},
            ),
            [self.AMPLIFY],
        )

    def test_a_source_absent_on_both_sides_is_no_change(self):
        self.assertEqual(
            self._changed(
                {
                    "other.config": self.ABSENT,
                    self.SECRETS: self.ABSENT,
                },
                {self.AMPLIFY: self.ABSENT, self.SECRETS: self.ABSENT},
            ),
            [],
        )

    def test_a_stack_this_cli_started_restarts_only_on_a_real_change(self):
        same = {self.AMPLIFY: "d1", self.SECRETS: self.ABSENT}
        self.assertEqual(self._changed(dict(same), dict(same)), [])
        self.assertEqual(
            self._changed(dict(same), {**same, self.AMPLIFY: "d2"}),
            [self.AMPLIFY],
        )

    def test_its_trusted_origins_are_kept_when_no_dev_server_runs(self):
        stamped = {
            self.AMPLIFY: "d1",
            self.SECRETS: self.ABSENT,
            _shared.FRONTEND_ORIGINS_KEY: "http://localhost:3000",
        }
        self.assertEqual(
            self._changed(
                stamped, {self.AMPLIFY: "d1", self.SECRETS: self.ABSENT}
            ),
            [],
        )

    def test_a_container_with_no_labels_is_left_alone(self):
        self.assertEqual(
            self._changed({}, {self.AMPLIFY: "d1", self.SECRETS: self.ABSENT}),
            [],
        )

    def test_a_changed_file_is_named_as_is(self):
        self.assertEqual(
            _shared.describe_changed_config(self.AMPLIFY), self.AMPLIFY
        )
        self.assertEqual(
            _shared.describe_changed_config(_shared.FRONTEND_ORIGINS_KEY),
            "the frontend origin",
        )


class TestChangedConfigOnDisk(unittest.TestCase):
    """changed_config_files against real project files, so the current
    fingerprint's keys are the ones the labels carry."""

    def _project(self, backend_auth=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cfg = {"name": "app"}
        if backend_auth is not None:
            cfg["backend"] = {"auth": backend_auth}
        (root / "amplify.jsonc").write_text(json.dumps(cfg))
        return root

    def _changed(self, root, stamped):
        with patch.object(
            _shared, "container_config_fingerprint", return_value=stamped
        ):
            return _shared.changed_config_files("amplify_app", root)

    def test_a_stamp_without_amplify_jsonc_restarts_on_it(self):
        root = self._project({"trustedOrigins": ["http://localhost:5173"]})
        stamped = {
            _shared.CLIENT_SECRETS_ENV_FILENAME: _shared.CONFIG_ABSENT,
        }
        self.assertEqual(
            self._changed(root, stamped),
            [_shared.AMPLIFY_CONFIG_FILENAME],
        )

    def test_this_clis_own_stamp_of_the_same_files_is_no_change(self):
        root = self._project({"trustedOrigins": ["http://localhost:5173"]})
        with patch.object(
            _shared, "container_config_fingerprint", return_value={}
        ):
            stamped = _shared.config_fingerprint(root)
        self.assertEqual(self._changed(root, stamped), [])

    def test_secrets_that_appear_after_this_cli_stamped_them_absent_restart(
        self,
    ):
        root = self._project()
        stamped = _shared.config_fingerprint(root)
        (root / ".secrets").mkdir(exist_ok=True)
        (root / _shared.CLIENT_SECRETS_ENV_FILENAME).write_text(
            "GOOGLE_SECRET=x\n"
        )
        self.assertEqual(
            self._changed(root, stamped), [_shared.CLIENT_SECRETS_ENV_FILENAME]
        )


if __name__ == "__main__":
    unittest.main()
