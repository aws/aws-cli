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
import argparse
import base64
import contextlib
import io
import json
import logging
import os
import subprocess
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch
from urllib.parse import urlparse

from awscli.argparser import ArgTableArgParser
from awscli.customizations.amplifygen3 import _progress
from awscli.customizations.amplifygen3 import framework as framework_mod
from awscli.customizations.amplifygen3.error_category import (
    CLI_ERROR,
    CUSTOMER_ERROR,
    SERVICE_ERROR,
)
from awscli.customizations.amplifygen3.local import _db
from awscli.customizations.amplifygen3.local import _shared
from awscli.customizations.amplifygen3.local import destroy as destroy_mod
from awscli.customizations.amplifygen3.local import run as run_mod
from awscli.customizations.amplifygen3.local import status as status_mod
from awscli.customizations.amplifygen3.local import stop as stop_mod
from awscli.customizations.amplifygen3.local._auth_config import (
    default_auth_config,
    load_auth_config,
    parse_auth_config_text,
    validate_auth_config,
)
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)
from awscli.customizations.amplifygen3.local._shared import (
    MailpitStartError,
    discover_secret_refs,
    warn_undeployable_app_name,
)
from awscli.customizations.amplifygen3.output import (
    format_next_steps,
    json_next_steps,
)
from tests.unit.customizations.amplifygen3.local import runtime_stderr
from tests.unit.customizations.amplifygen3.local.signature_fixtures import (
    RELEASE_PROFILE,
)
from tests.unit.customizations.amplifygen3.local.test_output import _Terminal
from tests.unit.customizations.amplifygen3.local.fake_finch import FakeFinch


def _write_backend_auth(text):
    """Write amplify.jsonc with `text` (JSONC) as its backend.auth."""
    Path("amplify.jsonc").write_text('{"backend": {"auth": ' + text + "\n}}\n")


def _attempt(pulled):
    """A `_pull_image` result: a ``PullAttempt`` as given, or one from a bool."""
    return (
        pulled
        if isinstance(pulled, run_mod.PullAttempt)
        else run_mod.PullAttempt(pulled, False)
    )


class _Args:
    def __init__(self, endpoint_url=None, region=None, session=None):
        self.endpoint_url = endpoint_url
        self.region = region
        self.session = session


class _CollectOut:
    """Minimal Output stand-in that records info lines, the last data payload, and
    warnings."""

    def __init__(self, json_mode=True):
        self.infos = []
        self.data = None
        self.warnings = []
        # Defaults to JSON mode so a caller that branches on it (the image
        # pull, which hands the terminal to the container runtime only in
        # human mode) behaves the same whether or not the test runner has a
        # TTY. A test about the human branch passes json_mode=False.
        self.json_mode = json_mode

    def info(self, message, *a, **k):
        self.infos.append(message)
        if k.get("data") is not None:
            self.data = k["data"]

    def warn(self, message):
        self.warnings.append(message)


class _ErrOut(Output):
    """A JSON Output that records warnings into a _CollectOut."""

    def __init__(self, collect):
        super().__init__(json_mode=True)
        self._collect = collect

    def warn(self, message):
        self._collect.warn(message)


class _FakeEcrStsClient:
    def __init__(self, account=None, token=None, raise_exc=None):
        self._account = account
        self._token = token
        self._raise = raise_exc

    def get_caller_identity(self):
        if self._raise:
            raise self._raise
        return {"Account": self._account}

    def get_authorization_token(self):
        if self._raise:
            raise self._raise
        return {"authorizationData": [{"authorizationToken": self._token}]}


class _FakeSession:
    def __init__(self, client):
        self._client = client

    def create_client(self, service, region_name=None):
        return self._client


# Before any test patches it: a test that drives a real registry read puts it back.
_REAL_REGISTRY_CLIENT = run_mod._registry_client

_PINNED = (
    "111122223333.dkr.ecr.us-east-1.amazonaws.com/amplify-local@sha256:ab"
)
_PULLED = run_mod.Pulled(_PINNED, "latest-arm64")


class _Proc:
    # A finished process, whether the code under test got it from `subprocess.run`
    # or waited on it as a `Popen` (the dev server). `pid` is None: nothing here may
    # have a PID that could be signalled.
    pid = None

    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    def wait(self, timeout=None):
        return self.returncode


# What Docker prints when the registry refuses a pull: the pulling identity has no
# grant on the repository.
_REFUSED_PULL = (
    "Error response from daemon: pull access denied for reg/amplify-local-mailpit, "
    "repository does not exist or may require 'docker login': denied: User: "
    "arn:aws:sts::111122223333:assumed-role/Puller/s is not authorized to perform: "
    "ecr:BatchGetImage on resource: arn:aws:ecr:us-east-2:444455556666:repository/"
    "amplify-local-mailpit because no identity-based policy allows the ecr:BatchGetImage action"
)


class TestResolveImageUri(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(run_mod._image.IMAGE_VERSION_ENV, None)
        os.environ.pop(run_mod._image.RELEASE_REPOSITORY_ENV, None)

    def test_the_default_is_the_current_release_on_ecr_public(self):
        # The release, its current tag, on ECR Public, whatever the caller's
        # account or region.
        args = _Args(
            region="us-west-2",
            session=_FakeSession(_FakeEcrStsClient(account="111122223333")),
        )
        self.assertEqual(
            run_mod._resolve_image_uri(args, _CollectOut()),
            "public.ecr.aws/k2e6k2x7/local:current",
        )
        self.assertEqual(
            run_mod._image.PUBLIC_IMAGE_REPOSITORY,
            "public.ecr.aws/k2e6k2x7/local",
        )
        self.assertTrue(
            run_mod._image.is_released(
                *run_mod._image.PUBLIC_IMAGE_REPOSITORY.split("/", 1)
            )
        )

    def test_a_version_is_pinned_by_flag_or_environment(self):
        os.environ[run_mod._image.IMAGE_VERSION_ENV] = "0.3.0"
        self.assertEqual(
            run_mod._resolve_image_uri(_Args(), _CollectOut()),
            f"{run_mod._image.PUBLIC_IMAGE_REPOSITORY}:0.3.0",
        )
        args = _Args()
        args.image_version = "0.2.0"
        self.assertEqual(
            run_mod._resolve_image_uri(args, _CollectOut()),
            f"{run_mod._image.PUBLIC_IMAGE_REPOSITORY}:0.2.0",
        )
        os.environ[run_mod._image.IMAGE_VERSION_ENV] = "  "
        self.assertTrue(
            run_mod._resolve_image_uri(_Args(), _CollectOut()).endswith(
                ":current"
            )
        )

    def test_a_pin_that_is_not_a_release_version_is_an_error(self):
        for value in (
            "current",
            "mailpit-0.5.0",
            "latest-arm64",
            "0.4.0@sha256:ab",
        ):
            args = _Args()
            args.image_version = value
            with self.subTest(value), self.assertRaises(LocalCommandExit):
                run_mod._resolve_image_uri(args, Output(json_mode=True))

    def test_a_pin_applies_to_the_release_alone(self):
        os.environ[run_mod._image.IMAGE_VERSION_ENV] = "0.3.0"
        cases = {
            "override": (
                dict(),
                {},
                "444455556666.dkr.ecr.us-east-1.amazonaws.com/amplify-local:x",
            ),
        }
        for name, (kwargs, env, override) in cases.items():
            with (
                self.subTest(name),
                patch.dict(os.environ, env),
                patch.object(run_mod, "LOCAL_IMAGE_OVERRIDE", override),
                self.assertRaises(LocalCommandExit),
            ):
                run_mod._resolve_image_uri(
                    _Args(**kwargs), Output(json_mode=True)
                )

    def test_a_pin_on_an_override_names_the_override_in_force(self):
        cases = {
            "AWS_AMPLIFY_LOCAL_IMAGE": (
                dict(),
                {},
                "444455556666.dkr.ecr.us-east-1.amazonaws.com/x:y",
            ),
        }
        for override, (kwargs, env, image) in cases.items():
            out = MagicMock()
            with (
                self.subTest(override),
                patch.dict(os.environ, env),
                patch.object(run_mod, "LOCAL_IMAGE_OVERRIDE", image),
                patch.object(run_mod, "_pinned_version", return_value="0.2.0"),
            ):
                run_mod._release_pin(_Args(**kwargs), out)
                self.assertEqual(
                    out.error.call_args.args[1],
                    "A pinned image version applies only to the released local backend image, "
                    f"not to the image {override} names.",
                )
                self.assertTrue(
                    out.error.call_args.kwargs["resolution"].endswith(
                        f", or {override}."
                    )
                )

    def test_shared_image_needs_no_account_lookup(self):
        args = _Args(
            session=_FakeSession(
                _FakeEcrStsClient(raise_exc=RuntimeError("no creds"))
            )
        )
        out = _CollectOut()
        uri = run_mod._resolve_image_uri(args, out)
        self.assertTrue(uri.startswith("public.ecr.aws/k2e6k2x7/local:"))
        self.assertFalse(out.warnings)

    def test_local_image_override_wins_over_derivation(self):
        override = "444455556666.dkr.ecr.us-east-1.amazonaws.com/amplify-local:latest-amd64"
        out = _CollectOut()
        with patch.object(run_mod, "LOCAL_IMAGE_OVERRIDE", override):
            self.assertEqual(
                run_mod._resolve_image_uri(_Args(), out), override
            )
        self.assertFalse(out.warnings)

    def test_shared_pull_failure_hint_names_the_registry(self):
        image = "111122223333.dkr.ecr.us-east-2.amazonaws.com/amplify-local@sha256:abc"
        hint = run_mod._pull_failure_resolution(image)
        self.assertIn(
            "pulled from 111122223333.dkr.ecr.us-east-2.amazonaws.com", hint
        )
        self.assertIn("Refresh your AWS credentials", hint)
        self.assertNotIn("ada ", hint)

    def test_the_public_release_pull_failure_hint_names_only_the_public_copy(
        self,
    ):
        hint = run_mod._pull_failure_resolution(
            "public.ecr.aws/k2e6k2x7/local:current"
        )
        self.assertEqual(
            hint,
            "The image is pulled from public.ecr.aws/k2e6k2x7/local, with no login. "
            "Check network connectivity, then retry.",
        )


class TestEcrRegistryAuth(unittest.TestCase):
    REGISTRY = "111122223333.dkr.ecr.us-east-1.amazonaws.com"

    def test_decodes_ecr_token(self):
        token = base64.b64encode(b"AWS:s3cret").decode("utf-8")
        session = _FakeSession(_FakeEcrStsClient(token=token))
        auth = run_mod._ecr_registry_auth(self.REGISTRY, session)
        self.assertEqual(
            (auth.registry, auth.username, auth.password),
            (self.REGISTRY, "AWS", "s3cret"),
        )

    def test_none_when_ecr_raises(self):
        session = _FakeSession(
            _FakeEcrStsClient(raise_exc=RuntimeError("boom"))
        )
        self.assertIsNone(run_mod._ecr_registry_auth(self.REGISTRY, session))

    def test_an_ecr_failure_warns_with_its_cause(self):
        session = _FakeSession(
            _FakeEcrStsClient(raise_exc=RuntimeError("ExpiredToken"))
        )
        out = MagicMock()
        self.assertIsNone(
            run_mod._ecr_registry_auth(self.REGISTRY, session, out)
        )
        self.assertIn("ExpiredToken", out.warn.call_args[0][0])


class TestPullImage(unittest.TestCase):
    def test_logs_in_with_the_password_on_stdin_then_pulls(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs.get("input")))
            return _Proc()

        auth = run_mod.RegistryAuth("r.example", "AWS", "s3cret")
        with patch.object(run_mod.subprocess, "run", side_effect=fake_run):
            ok = run_mod._pull_image(
                _CollectOut(), "r.example/h@sha256:ab", auth
            )
        self.assertTrue(ok)
        self.assertEqual(calls[0][0][:2], ["docker", "login"])
        self.assertEqual(calls[0][1], "s3cret")
        self.assertEqual(
            calls[1][0], ["docker", "pull", "r.example/h@sha256:ab"]
        )

    def _pull(self, *pulls, out=None):
        """`_pull_image` with a login that works and each pull ending as the next of
        `pulls`; returns (result, out, pull count, sleeps)."""
        outcomes, count, sleeps = iter(pulls), [0], []
        out = out or _CollectOut()

        def fake_run(argv, **kwargs):
            if argv[1] == "pull":
                count[0] += 1
                return next(outcomes)
            return _Proc()

        auth = run_mod.RegistryAuth("r.example", "AWS", "s3cret")
        with (
            patch.object(run_mod.subprocess, "run", side_effect=fake_run),
            patch.object(run_mod.time, "sleep", side_effect=sleeps.append),
        ):
            ok = run_mod._pull_image(out, "r.example/h@sha256:ab", auth)
        return ok, out, count[0], sleeps

    def test_a_transient_failure_is_retried_after_a_growing_delay_and_says_so(
        self,
    ):
        # ECR Public's per-IP rate limit, a reset connection: the next try may work.
        ok, out, pulls, sleeps = self._pull(
            _Proc(1, stderr="toomanyrequests: Rate exceeded"),
            _Proc(1, stderr="unexpected EOF"),
            _Proc(),
        )
        self.assertTrue(ok)
        self.assertEqual(pulls, 3)
        self.assertEqual(
            sleeps,
            [
                run_mod.PULL_RETRY_DELAY_SECONDS,
                run_mod.PULL_RETRY_DELAY_SECONDS * 2,
            ],
        )
        # It came up, so nothing is warned about; each retry is said, human-only.
        self.assertEqual(out.warnings, [])
        retries = [i for i in out.infos if "trying again" in i]
        self.assertEqual(len(retries), 2)
        self.assertIn("toomanyrequests", retries[0])
        self.assertIn(f"attempt 2 of {run_mod.PULL_ATTEMPTS}", retries[0])

    def test_every_attempt_failing_warns_once_with_the_last_output(self):
        ok, out, pulls, sleeps = self._pull(
            *[_Proc(1, stderr="unexpected EOF")] * (run_mod.PULL_ATTEMPTS - 1),
            _Proc(1, stderr="net/http: TLS handshake timeout"),
        )
        self.assertFalse(ok)
        self.assertEqual(pulls, run_mod.PULL_ATTEMPTS)
        self.assertEqual(len(sleeps), run_mod.PULL_ATTEMPTS - 1)
        self.assertEqual(len(out.warnings), 1)
        self.assertIn("TLS handshake timeout", out.warnings[0])

    def test_a_refused_pull_is_not_retried_and_says_the_registry_refused_it(
        self,
    ):
        # The registry's answer to these credentials; another try gets the same one.
        ok, out, pulls, sleeps = self._pull(_Proc(1, stderr=_REFUSED_PULL))
        self.assertEqual(ok, run_mod.PullAttempt(False, True))
        self.assertEqual((pulls, sleeps), (1, []))
        self.assertIn("The registry refused the image pull", out.warnings[0])

    def test_an_expired_login_answers_denied_but_is_not_a_refusal(self):
        # The runtime logged in just now, so this is the registry losing the
        # token, not refusing the image: retried, like any transient failure.
        ok, _, pulls, _ = self._pull(
            _Proc(
                1,
                stderr="denied: Your authorization token has expired. Reauthenticate and try again.",
            ),
            _Proc(),
        )
        self.assertTrue(ok)
        self.assertEqual(pulls, 2)

    def test_a_pull_cut_short_by_the_network_is_pulled_again(self):
        # Only the runtime is faked, at `subprocess.run`. A reset connection cuts
        # a cold pull short; the next try works.
        ok, out, pulls, _ = self._pull(
            _Proc(1, stderr="unexpected EOF"), _Proc()
        )
        self.assertTrue(
            ok, f"one dropped connection failed the image pull: {out.warnings}"
        )
        self.assertEqual(pulls, 2)

    def test_a_login_with_no_answer_fails_the_pull_instead_of_hanging(self):
        out = _CollectOut()
        timeout = run_mod.subprocess.TimeoutExpired(
            ["docker", "login"], run_mod.LOGIN_TIMEOUT_SECONDS
        )
        with patch.object(
            run_mod.subprocess, "run", side_effect=timeout
        ) as login:
            ok = run_mod._pull_image(
                out,
                "r.example/h@sha256:ab",
                run_mod.RegistryAuth("r.example", "AWS", "s3cret"),
            )
        self.assertFalse(ok)
        self.assertEqual(login.call_count, 1)  # the login; no pull after it
        self.assertEqual(
            login.call_args.kwargs["timeout"], run_mod.LOGIN_TIMEOUT_SECONDS
        )
        self.assertIn("credential helper", out.warnings[0])

    def test_the_runtime_login_cannot_wait_forever(self):
        # A credential helper (the OS keychain) can wait on a prompt nobody sees.
        logins = []

        def fake_run(argv, **kwargs):
            if argv[1] == "login":
                logins.append(kwargs)
            return _Proc()

        with patch.object(run_mod.subprocess, "run", side_effect=fake_run):
            run_mod._runtime_login(
                run_mod.RegistryAuth("r.example", "AWS", "s3cret")
            )
        self.assertIsNotNone(
            logins[0].get("timeout"),
            "the runtime login has no time limit, so a hidden credential prompt hangs local run",
        )

    def _pull_with_logins(self, *logins, runtime="docker", pull=None):
        """`_pull_image` on `runtime` where each login ends as the next of `logins`
        and the pull as `pull` (a success by default); returns (result, out, login
        count, pull count, sleeps)."""
        outcomes, counts, sleeps = iter(logins), {"login": 0, "pull": 0}, []

        def fake_run(argv, **kwargs):
            self.assertEqual(argv[0], runtime)
            counts[argv[1]] += 1
            if argv[1] == "pull":
                return pull or _Proc()
            return next(outcomes, _Proc(1, stderr="a login nobody expected"))

        out = _CollectOut()
        auth = run_mod.RegistryAuth("r.example", "AWS", "s3cret")
        with (
            patch.object(run_mod, "runtime_cli", return_value=runtime),
            patch.object(run_mod.subprocess, "run", side_effect=fake_run),
            patch.object(run_mod.time, "sleep", side_effect=sleeps.append),
        ):
            ok = run_mod._pull_image(out, "r.example/h@sha256:ab", auth)
        return ok, out, counts["login"], counts["pull"], sleeps

    def test_a_login_that_lost_a_keychain_race_is_tried_again_then_pulls(self):
        for runtime in runtime_stderr.STDERR:
            with self.subTest(runtime=runtime):
                stderr = runtime_stderr.stderr(runtime, "login_store_race", "")
                ok, out, logins, pulls, sleeps = self._pull_with_logins(
                    _Proc(1, stderr=stderr), _Proc(0), runtime=runtime
                )
                self.assertTrue(
                    ok,
                    f"a lost keychain race failed the pull without trying it: {out.warnings}",
                )
                self.assertEqual((logins, pulls), (2, 1))
                self.assertEqual(out.warnings, [])
                self.assertEqual(len(sleeps), 1)
                self.assertLessEqual(
                    sleeps[0], run_mod.LOGIN_RETRY_DELAY_SECONDS
                )

    def test_a_keychain_race_lost_twice_still_pulls(self):
        # Three runs at once: the retry finds yet another run's item, a login to
        # the same registry stored moments ago.
        stderr = runtime_stderr.stderr("docker", "login_store_race", "")
        ok, out, logins, pulls, _ = self._pull_with_logins(
            _Proc(1, stderr=stderr), _Proc(1, stderr=stderr)
        )
        self.assertTrue(ok)
        self.assertEqual((logins, pulls), (2, 1))
        self.assertEqual(out.warnings, [])

    def test_a_pull_after_a_race_lost_twice_that_fails_names_the_keychain_error(
        self,
    ):
        # An item stuck in the keychain refuses every login with -25299, and the
        # pull then fails: the keychain is what the user must fix.
        stderr = runtime_stderr.stderr("docker", "login_store_race", "")
        ok, out, logins, pulls, _ = self._pull_with_logins(
            _Proc(1, stderr=stderr),
            _Proc(1, stderr=stderr),
            pull=_Proc(1, stderr="no basic auth credentials"),
        )
        self.assertFalse(ok)
        self.assertEqual((logins, pulls), (2, 1))
        self.assertIn("ECR login failed", out.warnings[0])
        self.assertIn("(-25299)", out.warnings[0])
        self.assertIn("no basic auth credentials", out.warnings[1])

    def test_the_login_returns_a_race_lost_twice_to_its_caller(self):
        stderr = runtime_stderr.stderr("docker", "login_store_race", "")
        auth = run_mod.RegistryAuth("r.example", "AWS", "s3cret")
        with (
            patch.object(
                run_mod.subprocess, "run", return_value=_Proc(1, stderr=stderr)
            ),
            patch.object(run_mod.time, "sleep"),
        ):
            self.assertEqual(run_mod._runtime_login(auth), stderr)

    def test_a_retry_that_fails_otherwise_returns_that_error(self):
        ok, out, logins, pulls, _ = self._pull_with_logins(
            _Proc(
                1,
                stderr=runtime_stderr.stderr("docker", "login_store_race", ""),
            ),
            _Proc(1, stderr="unauthorized: authentication required"),
        )
        self.assertFalse(ok)
        self.assertEqual((logins, pulls), (2, 0))
        self.assertIn("unauthorized", out.warnings[0])

    def test_any_other_login_failure_is_not_tried_again(self):
        for stderr in (
            'Error response from daemon: Get "https://r.example/v2/": '
            "unauthorized: authentication required",
            # A store that fails every time: the credential helper is not installed.
            "Error saving credentials: error storing credentials - err: exec: "
            '"docker-credential-desktop": executable file not found in $PATH, out: ``',
        ):
            with self.subTest(stderr=stderr):
                ok, out, logins, pulls, sleeps = self._pull_with_logins(
                    _Proc(1, stderr=stderr)
                )
                self.assertFalse(ok)
                self.assertEqual((logins, pulls, sleeps), (1, 0, []))
                self.assertIn(stderr, out.warnings[0])


class TestSplitImage(unittest.TestCase):
    def test_tag_and_digest_references(self):
        self.assertEqual(
            run_mod._split_image(
                "1.dkr.ecr.r.amazonaws.com/amplify-local:latest-arm64"
            ),
            ("1.dkr.ecr.r.amazonaws.com", "amplify-local", "latest-arm64"),
        )
        self.assertEqual(
            run_mod._split_image(
                "1.dkr.ecr.r.amazonaws.com/amplify-local@sha256:ab"
            ),
            ("1.dkr.ecr.r.amazonaws.com", "amplify-local", "sha256:ab"),
        )


class TestVerifiedPull(unittest.TestCase):
    IMAGE = "111122223333.dkr.ecr.us-east-1.amazonaws.com/amplify-local:latest-arm64"
    DIGEST = "sha256:" + "ab" * 32
    PINNED = (
        f"111122223333.dkr.ecr.us-east-1.amazonaws.com/amplify-local@{DIGEST}"
    )
    RELEASE = run_mod._image.PUBLIC_IMAGE_REPOSITORY
    PUBLIC = "public.ecr.aws/k2e6k2x7/local"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, name, value in (
            (
                run_mod._image,
                "VERIFIED_TAGS_FILE",
                Path(tmp.name) / "tags.json",
            ),
            (
                run_mod,
                "_registry_auth",
                MagicMock(return_value=run_mod.RegistryAuth("r", "AWS", "pw")),
            ),
            (run_mod, "_registry_client", MagicMock()),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _checked(self, version=None, revocation_checked=True):
        return run_mod._image.Checked(
            self.DIGEST,
            version,
            revocation_checked,
            None if revocation_checked else "AccessDenied",
        )

    def _pull(
        self,
        image,
        out=None,
        checked=None,
        side_effect=None,
        pulled=True,
        exists=False,
    ):
        out = out or _CollectOut()
        with (
            patch.object(
                run_mod._image,
                "check",
                return_value=checked or self._checked(),
                side_effect=side_effect,
            ) as check,
            patch.object(
                run_mod, "_pull_image", return_value=_attempt(pulled)
            ) as pull,
            patch.object(run_mod, "_image_exists", return_value=exists),
        ):
            result = run_mod._verified_pull(out, image, None)
        return result, check, pull, out

    def _refused(self, kind, image, **kwargs):
        out = Output(json_mode=True)
        err = io.StringIO()
        with (
            redirect_stderr(err),
            redirect_stdout(io.StringIO()),
            self.assertRaises(LocalCommandExit) as raised,
        ):
            self._pull(image, out=out, **kwargs)
        self.assertEqual(json.loads(err.getvalue())["error"]["kind"], kind)
        self.refusal = raised.exception
        return json.loads(err.getvalue())["error"]

    def test_a_missing_or_revoked_image_is_the_service_s_only_for_the_current_release(
        self,
    ):
        # The release the CLI runs by default is the service's to publish; a
        # version or an image the customer named is theirs.
        other_account = "111122223333.dkr.ecr.us-east-1.amazonaws.com/amplify-local:current"
        for kind, image, side_effect, category in (
            (
                "image_not_found",
                f"{self.RELEASE}:current",
                run_mod.NotFound("current"),
                SERVICE_ERROR,
            ),
            (
                "image_not_found",
                f"{self.RELEASE}:0.9.9",
                run_mod.NotFound("0.9.9"),
                CUSTOMER_ERROR,
            ),
            (
                "image_not_found",
                self.IMAGE,
                run_mod.NotFound("missing"),
                CUSTOMER_ERROR,
            ),
            (
                "image_not_found",
                other_account,
                run_mod.NotFound("missing"),
                CUSTOMER_ERROR,
            ),
            (
                "image_revoked",
                f"{self.RELEASE}:current",
                run_mod.Revoked("revoked"),
                SERVICE_ERROR,
            ),
            (
                "image_revoked",
                f"{self.RELEASE}:0.5.0",
                run_mod.Revoked("revoked"),
                CUSTOMER_ERROR,
            ),
            (
                "image_revoked",
                f"{self.RELEASE}@{self.DIGEST}",
                run_mod.Revoked("revoked"),
                CUSTOMER_ERROR,
            ),
            (
                "image_revoked",
                self.IMAGE,
                run_mod.Revoked("revoked"),
                CUSTOMER_ERROR,
            ),
        ):
            with self.subTest(kind=kind, image=image):
                self._refused(kind, image, side_effect=side_effect)
                self.assertEqual(self.refusal.category, category)

    def test_current_runs_the_digest_its_signature_verifies_for(self):
        pulled, check, pull, out = self._pull(
            f"{self.RELEASE}:current", checked=self._checked("0.5.0")
        )
        self.assertEqual(
            pulled, run_mod.Pulled(f"{self.RELEASE}@{self.DIGEST}", "0.5.0")
        )
        self.assertEqual(
            check.call_args.args[1:3], ("k2e6k2x7/local", "current")
        )
        # Trusted from the release's publishing profile alone.
        self.assertTrue(check.call_args.args[3](RELEASE_PROFILE))
        self.assertEqual(
            pull.call_args.args[1], f"{self.RELEASE}@{self.DIGEST}"
        )
        # The digest it runs is logged, with the version it is signed as.
        self.assertIn(
            f"Verified the local backend image 0.5.0 ({self.DIGEST})",
            out.infos,
        )
        self.assertEqual(
            out.data["image"],
            {
                "reference": f"{self.RELEASE}:current",
                "digest": self.DIGEST,
                "version": "0.5.0",
                "revocation_checked": True,
                "source": self.RELEASE,
            },
        )
        self.assertEqual(out.warnings, [])
        # Recorded under its tag, with its version, for an offline run.
        with patch.object(run_mod, "_image_exists", return_value=True):
            self.assertEqual(
                run_mod._cached_verified_image("current", self.RELEASE)[0],
                f"{self.RELEASE}@{self.DIGEST}",
            )
        self.assertEqual(
            run_mod._image.recorded_version(f"{self.RELEASE}@{self.DIGEST}"),
            "0.5.0",
        )

    def test_a_pinned_version_runs_with_a_warning_every_time(self):
        pulled, _, _, out = self._pull(
            f"{self.RELEASE}:0.5.0", checked=self._checked("0.5.0")
        )
        self.assertEqual(pulled.label, "0.5.0")
        self.assertTrue(
            any("pinned" in w and "0.5.0" in w for w in out.warnings)
        )

    def test_a_pinned_version_signed_as_another_is_refused(self):
        self._refused(
            "signature_invalid",
            f"{self.RELEASE}:0.5.0",
            checked=self._checked("0.6.0"),
        )

    def test_current_runs_and_says_why_only_at_debug_when_revocation_cannot_be_checked(
        self,
    ):
        # Every anonymous pull: AWS Signer's GetRevocationStatus needs credentials. The
        # reason goes to the `awscli` logger tree, which only --debug prints.
        with self.assertLogs("awscli", level="DEBUG") as logs:
            pulled, _, _, out = self._pull(
                f"{self.RELEASE}:current",
                checked=self._checked("0.5.0", revocation_checked=False),
            )
        self.assertIsNotNone(pulled)
        self.assertEqual(out.warnings, [])
        self.assertTrue(
            any(
                r.levelno == logging.DEBUG
                and "AccessDenied" in r.getMessage()
                and "revoked" in r.getMessage()
                for r in logs.records
            )
        )
        self.assertFalse(out.data["image"]["revocation_checked"])

    def test_an_unchecked_revocation_prints_no_warning_and_json_still_says_unchecked(
        self,
    ):
        checked = self._checked("0.5.0", revocation_checked=False)
        for json_mode in (False, True):
            with self.subTest(json_mode=json_mode):
                printed = io.StringIO()
                with redirect_stdout(printed), redirect_stderr(printed):
                    self._pull(
                        f"{self.RELEASE}:current",
                        out=Output(json_mode=json_mode),
                        checked=checked,
                    )
                self.assertNotIn("Signer", printed.getvalue())
                self.assertNotIn("Warning", printed.getvalue())
                if json_mode:
                    events = [
                        json.loads(line)
                        for line in printed.getvalue().splitlines()
                    ]
                    self.assertEqual([e for e in events if "warning" in e], [])
                    verified = [
                        e
                        for e in events
                        if e.get("info", "").startswith("Verified")
                    ]
                    self.assertEqual(len(verified), 1)
                    self.assertIs(
                        verified[0]["data"]["image"]["revocation_checked"],
                        False,
                    )

    def test_a_pinned_version_does_not_run_when_revocation_cannot_be_checked(
        self,
    ):
        error = self._refused(
            "revocation_unchecked",
            f"{self.RELEASE}:0.5.0",
            checked=self._checked("0.5.0", revocation_checked=False),
        )
        self.assertEqual(
            error["message"],
            "Could not ask AWS Signer whether local backend image 0.5.0 is revoked "
            "(AccessDenied), so the pinned version does not run.",
        )

    def test_a_revoked_image_never_runs(self):
        revoked = run_mod.Revoked("sha256:ab: signature by job is revoked")
        error = self._refused(
            "image_revoked", f"{self.RELEASE}:current", side_effect=revoked
        )
        self.assertIn("rolled back", error["resolution"])
        error = self._refused(
            "image_revoked", f"{self.RELEASE}:0.5.0", side_effect=revoked
        )
        self.assertIn("current release", error["resolution"])

    def test_a_bad_signature_is_an_error_not_a_fallback(self):
        self._refused(
            "signature_invalid",
            self.IMAGE,
            side_effect=run_mod.SignatureError("no signature found"),
        )

    def test_a_missing_version_is_an_error_not_a_fallback(self):
        error = self._refused(
            "image_not_found",
            f"{self.RELEASE}:0.9.9",
            side_effect=run_mod.NotFound("0.9.9"),
        )
        self.assertIn("no release 0.9.9", error["message"])

    def test_a_missing_image_is_one_check_and_no_fallback(self):
        # The release's `current`, a pinned version, the release by digest, and every override
        # image: one check, no other release tried.
        for image in (
            f"{self.RELEASE}:current",
            f"{self.RELEASE}:0.9.9",
            f"{self.RELEASE}@{self.DIGEST}",
            self.IMAGE,
            "111122223333.dkr.ecr.us-east-1.amazonaws.com/amplify-local:current",
        ):
            with self.subTest(image=image):
                with (
                    patch.object(
                        run_mod._image,
                        "check",
                        side_effect=run_mod.NotFound("missing"),
                    ) as check,
                    patch.object(run_mod, "_pull_image") as pull,
                    redirect_stderr(io.StringIO()),
                    redirect_stdout(io.StringIO()),
                    self.assertRaises(LocalCommandExit),
                ):
                    run_mod._verified_pull(Output(json_mode=True), image, None)
                self.assertEqual(check.call_count, 1)
                pull.assert_not_called()

    def test_an_unreadable_registry_for_current_is_not_a_fallback(self):
        result, check, pull, _ = self._pull(
            f"{self.RELEASE}:current",
            side_effect=run_mod.RegistryError("offline"),
        )
        self.assertIsNone(result)
        self.assertEqual(check.call_count, 1)
        pull.assert_not_called()

    def test_an_unreadable_registry_returns_none(self):
        result, _, pull, out = self._pull(
            self.IMAGE, side_effect=run_mod.RegistryError("offline")
        )
        self.assertIsNone(result)
        pull.assert_not_called()
        self.assertTrue(any("offline" in w for w in out.warnings))

    def test_signatures_unreadable_once_the_registry_named_a_digest_is_an_error(
        self,
    ):
        # Rolled back: `current` now names A, and B, revoked, was verified here earlier.
        run_mod._image.record(self.RELEASE, "current", "sha256:" + "bb" * 32)
        unreadable = run_mod._image.SignaturesUnreadable(
            self.DIGEST, run_mod.RegistryError("HTTP 503")
        )
        with patch.object(run_mod._image, "cached") as cached:
            error = self._refused(
                "registry_unavailable",
                f"{self.RELEASE}:current",
                side_effect=unreadable,
            )
        self.assertIn(self.DIGEST, error["message"])
        cached.assert_not_called()

    def test_the_release_by_digest_is_pinned_without_a_name_check(self):
        image = f"{self.RELEASE}@{self.DIGEST}"
        pulled, _, _, out = self._pull(image, checked=self._checked("0.5.0"))
        self.assertEqual(pulled, run_mod.Pulled(image, "0.5.0"))
        self.assertTrue(
            any("pinned by digest" in w for w in out.warnings), out.warnings
        )
        self.assertFalse(
            any("--image-version" in w for w in out.warnings), out.warnings
        )
        # Not `current`, so with no revocation answer it does not run.
        self._refused(
            "revocation_unchecked",
            image,
            checked=self._checked("0.5.0", revocation_checked=False),
        )
        revoked = self._refused(
            "image_revoked", image, side_effect=run_mod.Revoked("revoked")
        )
        self.assertIn("AWS_AMPLIFY_LOCAL_IMAGE", revoked["resolution"])

    def test_no_registry_credentials_returns_none(self):
        with patch.object(run_mod, "_registry_auth", return_value=None):
            result, check, _, _ = self._pull(self.IMAGE)
        self.assertIsNone(result)
        check.assert_not_called()

    def test_a_pull_the_registry_refused_says_a_retry_will_not_fix_it(self):
        err = self._refused(
            "pull_failed", self.IMAGE, pulled=run_mod.PullAttempt(False, True)
        )
        self.assertEqual(err["resolution"], run_mod.PULL_REFUSED_RESOLUTION)

    def test_a_public_refusal_says_a_retry_will_not_fix_it(self):
        def auth(image, session, out=None):
            return run_mod.RegistryAuth(run_mod.PUBLIC_REGISTRY, None, None)

        with patch.object(run_mod, "_registry_auth", side_effect=auth):
            err = self._refused(
                "pull_failed",
                f"{self.PUBLIC}:current",
                checked=self._checked("0.5.0"),
                pulled=run_mod.PullAttempt(False, True),
            )
        self.assertEqual(err["resolution"], run_mod.PULL_REFUSED_RESOLUTION)

    def test_a_pull_that_failed_otherwise_still_says_to_retry(self):
        err = self._refused(
            "pull_failed", self.IMAGE, pulled=run_mod.PullAttempt(False, False)
        )
        self.assertIn("retry", err["resolution"])
        self.assertNotEqual(err["resolution"], run_mod.PULL_REFUSED_RESOLUTION)

    def test_a_verified_digest_that_cannot_be_pulled_is_an_error_not_a_fallback(
        self,
    ):
        # Once the registry has answered, no other digest may run.
        self._refused("pull_failed", self.IMAGE, pulled=False)
        result, _, _, _ = self._pull(self.IMAGE, pulled=False, exists=True)
        self.assertEqual(result.ref, self.PINNED)

    def test_a_record_that_cannot_be_written_only_warns(self):
        blocker = Path(tempfile.mkdtemp()) / "file"
        blocker.write_text("")
        with patch.object(
            run_mod._image, "VERIFIED_TAGS_FILE", blocker / "tags.json"
        ):
            result, _, _, out = self._pull(self.IMAGE)
        self.assertEqual(result.ref, self.PINNED)
        self.assertTrue(
            any(
                "Could not record the verified image" in w
                for w in out.warnings
            )
        )

    def test_a_registry_outside_amazon_ecr_cannot_be_verified(self):
        self._refused(
            "signature_unverifiable", "registry.example.com/amplify-local:dev"
        )

    def test_a_stack_image_trusts_its_own_account_and_region(self):
        _, check, _, _ = self._pull(self.IMAGE)
        trusts = check.call_args.args[3]
        self.assertTrue(
            trusts(
                "arn:aws:signer:us-east-1:111122223333:/signing-profiles/P_1"
            )
        )
        self.assertFalse(trusts(RELEASE_PROFILE))

    def test_without_verification_the_pull_is_pinned_to_the_digest_it_resolved(
        self,
    ):
        digests = json.dumps([self.PINNED])
        with (
            patch.object(run_mod._image, "check") as check,
            patch.object(run_mod, "_pull_image", return_value=True) as pull,
            patch.object(
                run_mod.subprocess,
                "run",
                return_value=MagicMock(returncode=0, stdout=digests),
            ),
        ):
            pulled = run_mod._verified_pull(
                _CollectOut(), self.IMAGE, None, verify=False
            )
        self.assertEqual(pulled, run_mod.Pulled(self.PINNED, "latest-arm64"))
        self.assertEqual(pull.call_args.args[1], self.IMAGE)
        check.assert_not_called()
        # An unverified digest is never offered to a later offline run.
        with patch.object(run_mod, "_image_exists", return_value=True):
            self.assertIsNone(
                run_mod._cached_verified_image(
                    "latest-arm64", self.IMAGE.rsplit(":", 1)[0]
                )
            )

    def test_without_verification_an_unresolved_digest_is_a_failed_pull(self):
        out = _CollectOut()
        with (
            patch.object(run_mod, "_pull_image", return_value=True),
            patch.object(
                run_mod.subprocess,
                "run",
                return_value=MagicMock(returncode=1, stdout=""),
            ),
        ):
            self.assertIsNone(
                run_mod._verified_pull(out, self.IMAGE, None, verify=False)
            )
        self.assertTrue(
            any("Could not read the digest" in w for w in out.warnings)
        )


class _SeqOut(Output):
    """A JSON Output that records every info, warning and error in order."""

    def __init__(self):
        super().__init__(json_mode=True)
        self.events = []
        self.data = None

    def info(self, message, data=None, **_human_only):
        self.events.append(("info", message))
        if data is not None:
            self.data = data

    def warn(self, message):
        self.events.append(("warn", message))

    def error(
        self, kind, message, resolution=None, data=None, *, category=None
    ):
        self.events.append(("error", kind, message, resolution))
        raise LocalCommandExit(1, kind=kind, category=category)

    def lines(self, kind):
        return [e[1] for e in self.events if e[0] == kind]


class TestPublicOnlyPull(unittest.TestCase):
    """The release is read from ECR Public alone: whatever it cannot serve fails there,
    and no other registry is asked for credentials or read."""

    PUBLIC = "public.ecr.aws/k2e6k2x7/local"
    PUBLIC_REPO = "k2e6k2x7/local"
    DIGEST = "sha256:" + "ab" * 32

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.auths = []
        self.pulls = []
        self.pull_ok = {}

        def auth(image, session, out=None):
            registry = image.split("/")[0]
            self.auths.append(registry)
            if registry == "public.ecr.aws":
                return run_mod.RegistryAuth(registry, None, None)
            return run_mod.RegistryAuth(registry, "AWS", "pw")

        def pull(out, ref, auth):
            self.pulls.append((ref, auth.username))
            return _attempt(self.pull_ok.get(ref, True))

        for target, name, value in (
            (
                run_mod._image,
                "VERIFIED_TAGS_FILE",
                Path(tmp.name) / "tags.json",
            ),
            (run_mod, "_registry_auth", auth),
            (run_mod, "_registry_client", MagicMock()),
            (run_mod, "_pull_image", pull),
            (run_mod, "_image_exists", MagicMock(return_value=False)),
            (run_mod.time, "sleep", MagicMock()),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _checked(self, version="0.6.0", revocation_checked=True):
        return run_mod._image.Checked(
            self.DIGEST,
            version,
            revocation_checked,
            None if revocation_checked else "AccessDenied",
        )

    def _pull(self, reference="current", public=None, out=None):
        """`_verified_pull` of the release `reference`; `public` is what `_image.check`
        gives (a Checked, an exception, or a list)."""
        results = {
            self.PUBLIC_REPO: list(public)
            if isinstance(public, list)
            else [public or self._checked()],
        }

        def check(client, repository, ref, trusts, session):
            self.checks.append((repository, ref))
            self.assertTrue(trusts(RELEASE_PROFILE))
            result = (
                results[repository].pop(0)
                if len(results[repository]) > 1
                else results[repository][0]
            )
            if isinstance(result, Exception):
                raise result
            return result

        self.checks = []
        out = out or _SeqOut()
        with patch.object(run_mod._image, "check", side_effect=check):
            return run_mod._verified_pull(
                out, f"{self.PUBLIC}:{reference}", None
            ), out

    def _refused(self, kind, **kwargs):
        out = _SeqOut()
        with self.assertRaises(LocalCommandExit):
            self._pull(out=out, **kwargs)
        self.assertEqual(out.events[-1][:2], ("error", kind))
        return out

    def _asked_only_public(self):
        self.assertEqual(set(self.auths), {"public.ecr.aws"})

    def test_a_verified_public_release_is_pulled_anonymously(self):
        pulled, out = self._pull()
        self.assertEqual(
            pulled, run_mod.Pulled(f"{self.PUBLIC}@{self.DIGEST}", "0.6.0")
        )
        self.assertEqual(self.checks, [(self.PUBLIC_REPO, "current")])
        self.assertEqual(self.pulls, [(f"{self.PUBLIC}@{self.DIGEST}", None)])
        self.assertEqual(self.auths, ["public.ecr.aws"])
        self.assertEqual(out.lines("warn"), [])
        self.assertEqual(
            out.data["image"]["reference"], f"{self.PUBLIC}:current"
        )
        self.assertEqual(out.data["image"]["source"], self.PUBLIC)
        with patch.object(run_mod, "_image_exists", return_value=True):
            self.assertEqual(
                run_mod._cached_verified_image("current", self.PUBLIC)[0],
                f"{self.PUBLIC}@{self.DIGEST}",
            )

    def test_a_release_the_public_copy_does_not_have_is_not_found_there(self):
        missing_repository = run_mod.NotFound(
            "https://public.ecr.aws/v2/k2e6k2x7/local/manifests/current: not found"
        )
        for name, reference, public, message in (
            (
                "no repository",
                "current",
                missing_repository,
                f"The current release of the local backend image is not on {self.PUBLIC}.",
            ),
            (
                "no tag",
                "0.6.0",
                run_mod.NotFound("0.6.0: not found"),
                "The local backend image has no release 0.6.0.",
            ),
            (
                "no digest",
                self.DIGEST,
                run_mod.NotFound("gone"),
                f"{self.PUBLIC}@{self.DIGEST} does not exist.",
            ),
        ):
            with self.subTest(name):
                self.auths.clear()
                image = (
                    f"{self.PUBLIC}@{reference}"
                    if reference.startswith("sha256:")
                    else f"{self.PUBLIC}:{reference}"
                )
                out = _SeqOut()
                with (
                    patch.object(
                        run_mod._image, "check", side_effect=public
                    ) as check,
                    self.assertRaises(LocalCommandExit),
                ):
                    run_mod._verified_pull(out, image, None)
                self.assertEqual(
                    out.events[-1][:3], ("error", "image_not_found", message)
                )
                self.assertEqual(check.call_count, 1)
                self._asked_only_public()
                self.assertEqual(self.pulls, [])

    def test_an_unreadable_public_registry_leaves_the_offline_record_to_decide(
        self,
    ):
        pulled, out = self._pull(
            public=run_mod.RegistryError("public.ecr.aws: HTTP 429")
        )
        self.assertIsNone(pulled)
        self.assertEqual(
            out.lines("warn"),
            [
                "Could not read the local backend image's registry: "
                "public.ecr.aws: HTTP 429"
            ],
        )
        self.assertEqual(self.checks, [(self.PUBLIC_REPO, "current")])
        self._asked_only_public()
        self.assertEqual(self.pulls, [])

    def test_unreadable_public_signatures_are_an_error_once_a_digest_is_named(
        self,
    ):
        # Public named a digest: no offline record runs in its place.
        out = self._refused(
            "registry_unavailable",
            public=run_mod._image.SignaturesUnreadable(
                self.DIGEST, run_mod.RegistryError("referrers: HTTP 429")
            ),
        )
        self.assertIn(self.DIGEST, out.events[-1][2])
        self._asked_only_public()
        self.assertEqual(self.pulls, [])

    def test_a_public_token_that_cannot_be_had_is_an_unreadable_registry(self):
        # The anonymous token is the first public read. Its failure warns, and the
        # offline record decides, instead of escaping.
        def client(auth, repository, session=None):
            raise run_mod.RegistryError("public.ecr.aws: timed out")

        with patch.object(run_mod, "_registry_client", side_effect=client):
            pulled, out = self._pull()
        self.assertIsNone(pulled)
        self.assertEqual(self.checks, [])
        self.assertIn("timed out", out.lines("warn")[0])
        self._asked_only_public()

    def test_offline_the_last_verified_release_runs_when_not_even_the_token_can_be_read(
        self,
    ):
        # A run online, then one offline with no AWS credentials: the token read fails,
        # and the record of the last verified run starts.
        run_mod._image.record(
            self.PUBLIC, "current", self.DIGEST, version="0.15.0"
        )

        class TimesOut(io.BytesIO):
            status, headers = 200, {}

            def read(self, *_):
                raise TimeoutError("timed out")

        refused, stalls = MagicMock(), MagicMock()
        refused.open.side_effect = urllib.error.URLError(
            ConnectionRefusedError(111, "Connection refused")
        )
        stalls.open.side_effect = lambda req, timeout: TimesOut()
        for name, opener in (
            ("refused", refused),
            ("stalls after the headers", stalls),
        ):
            with (
                self.subTest(name),
                patch.object(
                    run_mod, "_registry_client", _REAL_REGISTRY_CLIENT
                ),
                patch.object(run_mod, "https_opener", return_value=opener),
                patch.object(
                    run_mod,
                    "_registry_auth",
                    side_effect=lambda image, session, out=None: (
                        run_mod.RegistryAuth("public.ecr.aws", None, None)
                    ),
                ),
                patch.object(
                    run_mod,
                    "_resolve_image_uri",
                    return_value=f"{self.PUBLIC}:current",
                ),
                patch.object(run_mod, "_image_exists", return_value=True),
            ):
                out = _SeqOut()
                image, label, pulled = run_mod.pull_backend_image(_Args(), out)
                self.assertEqual(
                    (image, label, pulled),
                    (f"{self.PUBLIC}@{self.DIGEST}", "0.15.0", None),
                )
                self.assertIn(
                    "Could not read the local backend image's registry",
                    out.lines("warn")[0],
                )
                self.assertIn("could not be read", out.lines("warn")[-1])
                self.assertEqual(self.pulls, [])

    def test_a_verified_public_release_that_will_not_pull_is_a_failed_pull(
        self,
    ):
        public_ref = f"{self.PUBLIC}@{self.DIGEST}"
        for attempt, resolution in (
            (False, "Check network connectivity, then retry."),
            (
                run_mod.PullAttempt(False, True),
                run_mod.PULL_REFUSED_RESOLUTION,
            ),
        ):
            with self.subTest(resolution):
                self.pulls.clear()
                self.auths.clear()
                self.pull_ok[public_ref] = attempt
                out = self._refused("pull_failed")
                self.assertEqual(
                    out.events[-1][2:4],
                    (
                        f"Verified {public_ref}, but could not pull it.",
                        resolution,
                    ),
                )
                # One `_pull_image`: it retries a transient failure itself.
                self.assertEqual(self.pulls, [(public_ref, None)])
                self._asked_only_public()

    def test_a_bad_or_revoked_public_signature_is_refused(self):
        for name, error in (
            ("bad", run_mod.SignatureError("no signature found")),
            ("revoked", run_mod.Revoked("signature by job is revoked")),
        ):
            with self.subTest(name):
                self.auths.clear()
                self._refused(
                    "signature_invalid" if name == "bad" else "image_revoked",
                    public=error,
                )
                self.assertEqual(self.checks, [(self.PUBLIC_REPO, "current")])
                self.assertEqual(self.auths, ["public.ecr.aws"])
                self.assertEqual(self.pulls, [])

    def test_a_public_pin_with_no_signed_version_is_refused(self):
        # Only the signed name pins a version on ECR Public, whose tags can move.
        out = self._refused(
            "signature_invalid", reference="0.3.0", public=self._checked(None)
        )
        self.assertIn("signed as no version", out.events[-1][2])
        self.assertEqual(self.checks, [(self.PUBLIC_REPO, "0.3.0")])
        self._asked_only_public()
        self.assertEqual(self.pulls, [])

    def test_a_public_pin_signed_as_another_version_is_refused(self):
        self._refused(
            "signature_invalid",
            reference="0.6.0",
            public=self._checked("0.7.0"),
        )
        self.assertEqual(self.checks, [(self.PUBLIC_REPO, "0.6.0")])

    def test_a_pinned_version_runs_only_with_a_revocation_answer(self):
        pulled, out = self._pull("0.6.0")
        self.assertEqual(
            pulled, run_mod.Pulled(f"{self.PUBLIC}@{self.DIGEST}", "0.6.0")
        )
        self.assertTrue(any("pinned" in w for w in out.lines("warn")))
        self._refused(
            "revocation_unchecked",
            reference="0.6.0",
            public=self._checked(revocation_checked=False),
        )

    def test_customer_lines_never_name_another_registry(self):
        for public in (None, run_mod.RegistryError("HTTP 429")):
            _, out = self._pull(public=public)
            for line in out.lines("info") + out.lines("warn"):
                self.assertNotIn("dkr.ecr", line)


class TestReleaseRepositoryOverride(unittest.TestCase):
    """AWS_AMPLIFY_LOCAL_IMAGE_REPOSITORY names another copy of the release, which
    `local run` reads in place of ECR Public: its `current`, its versions and its
    `mailpit-current`, trusted by its own registry's rule."""

    COPY = "111122223333.dkr.ecr.us-east-2.amazonaws.com/my-image"
    COPY_REPO = "my-image"
    PROFILE = "arn:aws:signer:us-east-2:111122223333:/signing-profiles/P_1"
    PUBLIC = TestPublicOnlyPull.PUBLIC
    DIGEST = TestPublicOnlyPull.DIGEST
    _checked = TestPublicOnlyPull._checked

    def setUp(self):
        # The same registry, pull and record fakes as the public-only tests.
        TestPublicOnlyPull.setUp(self)
        env = patch.dict(
            os.environ, {run_mod._image.RELEASE_REPOSITORY_ENV: self.COPY}
        )
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(run_mod._image.IMAGE_VERSION_ENV, None)

    def _copy_pull(self, reference="current", checked=None):
        def check(client, repository, ref, trusts, session):
            self.checks.append((repository, ref))
            self.trusts = trusts
            if isinstance(checked, Exception):
                raise checked
            return checked or self._checked()

        self.checks = []
        out = _SeqOut()
        with patch.object(run_mod._image, "check", side_effect=check):
            return run_mod._verified_pull(
                out, f"{self.COPY}:{reference}", None
            ), out

    def test_the_release_resolves_in_the_named_repository(self):
        self.assertEqual(
            run_mod._resolve_image_uri(_Args(), _CollectOut()),
            f"{self.COPY}:current",
        )
        args = _Args()
        args.image_version = "0.6.0"
        self.assertEqual(
            run_mod._resolve_image_uri(args, _CollectOut()),
            f"{self.COPY}:0.6.0",
        )
        self.assertTrue(run_mod._image.is_released(*self.COPY.split("/", 1)))
        self.assertFalse(
            run_mod._image.is_released(*self.PUBLIC.split("/", 1))
        )

    def test_a_named_image_still_wins(self):
        image = f"{self.COPY}@sha256:" + "cd" * 32
        with patch.object(run_mod, "LOCAL_IMAGE_OVERRIDE", image):
            self.assertEqual(
                run_mod._resolve_image_uri(_Args(), _CollectOut()), image
            )

    def test_a_value_that_is_not_a_repository_is_refused(self):
        for value in (
            f"{self.COPY}:current",
            f"{self.COPY}@sha256:ab",
            "my-image",
            # Outside Amazon ECR, nothing verifies it.
            "ghcr.io/someone/local",
            "localhost:5000/local",
            "https://111122223333.dkr.ecr.us-east-2.amazonaws.com/my-image",
            # Not a repository name Docker accepts.
            "public.ecr.aws/Foo Bar",
            "public.ecr.aws/ns//local",
            "public.ecr.aws/ns/local.",
        ):
            out = MagicMock()
            out.error.side_effect = LocalCommandExit(1)
            with (
                self.subTest(value),
                patch.dict(
                    os.environ, {run_mod._image.RELEASE_REPOSITORY_ENV: value}
                ),
                self.assertRaises(LocalCommandExit),
            ):
                run_mod._resolve_image_uri(_Args(), out)
            self.assertEqual(out.error.call_args.args[0], "invalid_arguments")

    def test_any_other_image_in_the_copys_account_keeps_the_account_rule(self):
        trusts = run_mod._image.trusts_for(
            self.COPY.split("/")[0], "another-image"
        )
        self.assertTrue(trusts(self.PROFILE))
        self.assertTrue(run_mod._image.is_release_repository(self.COPY))
        self.assertTrue(run_mod._image.is_release_repository(self.PUBLIC))

    def test_the_copy_is_pulled_with_its_registrys_login_and_trust(self):
        pulled, out = self._copy_pull()
        self.assertEqual(
            pulled, run_mod.Pulled(f"{self.COPY}@{self.DIGEST}", "0.6.0")
        )
        self.assertEqual(self.checks, [(self.COPY_REPO, "current")])
        self.assertEqual(self.auths, [self.COPY.split("/")[0]])
        self.assertEqual(self.pulls, [(f"{self.COPY}@{self.DIGEST}", "AWS")])
        # A copy of the release is trusted as the release, not as its account.
        self.assertTrue(self.trusts(RELEASE_PROFILE))
        self.assertFalse(self.trusts(self.PROFILE))

    def test_a_pin_on_the_copy_is_held_to_its_signed_version(self):
        with self.assertRaises(LocalCommandExit):
            self._copy_pull("0.6.0", self._checked(version="0.5.0"))
        self.assertEqual(self.pulls, [])

    def test_mailpit_is_the_copys_mailpit_current(self):
        checked = run_mod._image.Checked(self.DIGEST, None, True, None)
        with (
            patch.object(_shared, "MAILPIT_IMAGE_OVERRIDE", None),
            patch.object(
                run_mod._image, "check", return_value=checked
            ) as check,
        ):
            mailpit = run_mod._mailpit_for(
                f"{self.COPY}@{self.DIGEST}", None, "arm64"
            )
        self.assertEqual(mailpit, f"{self.COPY}@{self.DIGEST}")
        self.assertEqual(
            check.call_args.args[1:3], (self.COPY_REPO, "mailpit-current")
        )

    def test_with_no_credentials_for_the_copy_mailpit_is_the_recorded_one(
        self,
    ):
        # No login for the copy's registry is an unreadable registry, not a crash.
        with (
            patch.object(_shared, "MAILPIT_IMAGE_OVERRIDE", None),
            patch.object(run_mod, "_registry_auth", return_value=None),
            patch.object(run_mod._image, "check") as check,
        ):
            with self.assertRaises(MailpitStartError) as raised:
                run_mod._mailpit_for(
                    f"{self.COPY}@{self.DIGEST}", None, "arm64"
                )
            self.assertIn(
                "no Mailpit was verified here", str(raised.exception)
            )
            run_mod._image.record(self.COPY, "mailpit-current", self.DIGEST)
            with patch.object(run_mod, "_image_exists", return_value=True):
                mailpit = run_mod._mailpit_for(
                    f"{self.COPY}@{self.DIGEST}", None, "arm64"
                )
        self.assertEqual(mailpit, f"{self.COPY}@{self.DIGEST}")
        check.assert_not_called()

    def test_a_failed_pull_of_the_copy_names_the_credentials_it_used(self):
        hint = run_mod._pull_failure_resolution(f"{self.COPY}:current")
        self.assertIn("your own AWS credentials", hint)
        self.assertNotIn("no login", hint)


class TestMailpitFor(unittest.TestCase):
    RELEASE = run_mod._image.PUBLIC_IMAGE_REPOSITORY
    BACKEND = f"{RELEASE}@sha256:" + "ab" * 32
    DIGEST = "sha256:" + "cd" * 32

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.auths = []

        def auth(image, session, out=None):
            registry = image.split("/")[0]
            self.auths.append(registry)
            return run_mod.RegistryAuth(registry, None, None)

        for target, name, value in (
            (
                run_mod._image,
                "VERIFIED_TAGS_FILE",
                Path(tmp.name) / "tags.json",
            ),
            (_shared, "MAILPIT_IMAGE_OVERRIDE", None),
            (run_mod, "_registry_auth", auth),
            (run_mod, "_registry_client", MagicMock()),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _for(self, image=None, side_effect=None, exists=True, offline=False):
        checked = run_mod._image.Checked(self.DIGEST, None, True, None)
        with (
            patch.object(
                run_mod._image,
                "check",
                return_value=checked,
                side_effect=side_effect,
            ) as check,
            patch.object(run_mod, "_image_exists", return_value=exists),
        ):
            return run_mod._mailpit_for(
                image or self.BACKEND, None, "arm64", offline=offline
            ), check

    def test_the_release_runs_the_verified_mailpit_current(self):
        mailpit, check = self._for()
        # Mailpit keeps the release's alias, not public.ecr.aws/amplify-local-mailpit, which 404s.
        self.assertEqual(mailpit, f"{self.RELEASE}@{self.DIGEST}")
        self.assertEqual(
            check.call_args.args[1:3], ("k2e6k2x7/local", "mailpit-current")
        )
        self.assertTrue(check.call_args.args[3](RELEASE_PROFILE))
        self.assertEqual(self.auths, ["public.ecr.aws"])

    def test_with_no_mailpit_current_mailpit_does_not_start(self):
        with self.assertRaises(MailpitStartError) as raised:
            self._for(side_effect=run_mod.NotFound("mailpit-current"))
        self.assertEqual(
            str(raised.exception), f"{self.RELEASE} has no mailpit-current"
        )
        # No other registry is asked.
        self.assertEqual(self.auths, ["public.ecr.aws"])

    def test_a_mailpit_that_does_not_verify_is_not_started(self):
        for error in (
            run_mod.SignatureError("bad"),
            run_mod.Revoked("revoked"),
        ):
            with (
                self.subTest(type(error).__name__),
                self.assertRaises(MailpitStartError),
            ):
                self._for(side_effect=error)

    def test_mailpit_signatures_unreadable_is_not_started_and_nothing_cached_runs(
        self,
    ):
        self._for()
        unreadable = run_mod._image.SignaturesUnreadable(
            self.DIGEST, run_mod.RegistryError("HTTP 503")
        )
        with self.assertRaises(MailpitStartError):
            self._for(side_effect=unreadable)

    def test_offline_the_mailpit_current_last_verified_runs(self):
        self._for()
        mailpit, _ = self._for(side_effect=run_mod.RegistryError("offline"))
        self.assertEqual(mailpit, f"{self.RELEASE}@{self.DIGEST}")
        # Never verified here: Mailpit does not start.
        run_mod._image.VERIFIED_TAGS_FILE.unlink()
        with self.assertRaises(MailpitStartError) as raised:
            self._for(side_effect=run_mod.RegistryError("offline"))
        self.assertIn("no Mailpit was verified here", str(raised.exception))
        with (
            patch.object(run_mod, "_registry_auth", return_value=None),
            self.assertRaises(MailpitStartError),
        ):
            self._for()

    def test_a_mailpit_recorded_in_another_repository_does_not_serve_the_release(
        self,
    ):
        run_mod._image.record(
            "111122223333.dkr.ecr.us-east-2.amazonaws.com/amplify-local",
            "mailpit-current",
            self.DIGEST,
        )
        with self.assertRaises(MailpitStartError):
            self._for(offline=True)

    def test_offline_the_registry_is_not_asked_again(self):
        self._for()
        with (
            patch.object(run_mod, "_registry_auth") as auth,
            patch.object(run_mod._image, "check") as check,
            patch.object(run_mod, "_image_exists", return_value=True),
        ):
            mailpit = run_mod._mailpit_for(
                self.BACKEND, None, "arm64", offline=True
            )
        self.assertEqual(mailpit, f"{self.RELEASE}@{self.DIGEST}")
        auth.assert_not_called()
        check.assert_not_called()

    def test_another_image_and_the_override_keep_their_mailpit(self):
        other = "111122223333.dkr.ecr.us-east-1.amazonaws.com/amplify-local@sha256:ab"
        mailpit, check = self._for(other)
        self.assertEqual(
            mailpit,
            "111122223333.dkr.ecr.us-east-1.amazonaws.com/amplify-local-mailpit:latest-arm64",
        )
        check.assert_not_called()
        with patch.object(_shared, "MAILPIT_IMAGE_OVERRIDE", "mine/mailpit:1"):
            self.assertEqual(self._for()[0], "mine/mailpit:1")


class TestPublicRegistry(unittest.TestCase):
    def test_ecr_public_is_read_and_pulled_anonymously(self):
        session = _FakeSession(
            _FakeEcrStsClient(raise_exc=AssertionError("no AWS call"))
        )
        auth = run_mod._registry_auth(
            "public.ecr.aws/k2e6k2x7/local:current", session
        )
        self.assertEqual(
            auth, run_mod.RegistryAuth("public.ecr.aws", None, None)
        )
        with patch.object(
            run_mod.Registry, "public", return_value="anonymous"
        ) as public:
            self.assertEqual(
                run_mod._registry_client(auth, "k2e6k2x7/local"), "anonymous"
            )
        public.assert_called_once_with("k2e6k2x7/local", opener=ANY)
        calls = []
        with patch.object(
            run_mod.subprocess,
            "run",
            side_effect=lambda argv, **k: calls.append(argv) or _Proc(),
        ):
            self.assertTrue(
                run_mod._pull_image(
                    _CollectOut(),
                    "public.ecr.aws/k2e6k2x7/local@sha256:ab",
                    auth,
                )
            )
        self.assertEqual(
            calls,
            [["docker", "pull", "public.ecr.aws/k2e6k2x7/local@sha256:ab"]],
        )

    def test_a_private_registry_is_read_with_its_login(self):
        auth = run_mod.RegistryAuth("r.example", "AWS", "pw")
        with patch.object(
            run_mod.Registry, "with_login", return_value="login"
        ) as login:
            self.assertEqual(
                run_mod._registry_client(auth, "amplify-local"), "login"
            )
        login.assert_called_once_with("r.example", "AWS", "pw", opener=ANY)

    def test_registry_reads_trust_the_sessions_ca_bundle(self):
        # The CLI's ca_bundle setting (AWS_CA_BUNDLE, or the config file) is what every
        # other request of the command trusts, so the registry reads trust it too.
        session = MagicMock()
        session.get_config_variable.side_effect = (
            lambda name: "/corp/ca.pem" if name == "ca_bundle" else None
        )
        for auth in (
            run_mod.RegistryAuth("public.ecr.aws", None, None),
            run_mod.RegistryAuth("r.example", "AWS", "pw"),
        ):
            with (
                patch.object(
                    run_mod, "https_opener", return_value="opener"
                ) as opener,
                patch.object(
                    run_mod.Registry, "public", return_value="anonymous"
                ),
                patch.object(
                    run_mod.Registry, "with_login", return_value="login"
                ),
            ):
                run_mod._registry_client(auth, "repo", session)
            opener.assert_called_once_with("/corp/ca.pem")

    def test_registry_reads_without_a_session_or_a_setting_trust_the_shipped_ca_file(
        self,
    ):
        broken = MagicMock()
        broken.get_config_variable.side_effect = RuntimeError("bad profile")
        for session in (None, broken):
            with (
                patch.object(
                    run_mod, "https_opener", return_value="opener"
                ) as opener,
                patch.object(
                    run_mod.Registry, "public", return_value="anonymous"
                ),
            ):
                run_mod._registry_client(
                    run_mod.RegistryAuth("public.ecr.aws", None, None),
                    "repo",
                    session,
                )
            opener.assert_called_once_with(None)


class TestCaBundleFlag(unittest.TestCase):
    """--ca-bundle reaches what `local run` builds itself (the registry reads, the
    preview login, its STS, ECR and Signer clients) through the session's
    ``ca_bundle`` setting; the option that turns certificate checks off does not."""

    def _session_ca_bundle(self, verify_ssl):
        from awscli.botocore.session import Session

        with patch.dict(
            os.environ,
            {
                "AWS_CONFIG_FILE": os.devnull,
                "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
            },
        ):
            os.environ.pop("AWS_CA_BUNDLE", None)
            cmd = run_mod.LocalRunCommand.__new__(run_mod.LocalRunCommand)
            cmd._session = Session()
            seen = []
            globals_ = argparse.Namespace(
                verify_ssl=verify_ssl, region=None, endpoint_url=None
            )
            # `_run` is where the globals are bridged; LocalBaseCommand builds the Output
            # and checks the runtime before it.
            with patch.object(
                run_mod,
                "cmd_run",
                side_effect=lambda args, out: seen.append(
                    run_mod._ca_bundle(args.session)
                )
                or 0,
            ):
                self.assertEqual(
                    cmd._run(MagicMock(), globals_, MagicMock()), 0
                )
            return seen[0]

    def test_the_flag_becomes_the_sessions_ca_bundle(self):
        self.assertEqual(
            self._session_ca_bundle("/corp/ca.pem"), "/corp/ca.pem"
        )

    def test_no_flag_and_no_verify_ssl_leave_it_unset(self):
        # Certificate checks turned off arrive as False: an image is trusted for its signature, and
        # the registry read keeps checking its certificate.
        for verify_ssl in (None, False, True):
            with self.subTest(verify_ssl=verify_ssl):
                self.assertIsNone(self._session_ca_bundle(verify_ssl))


class TestVerifySignatures(unittest.TestCase):
    # The release, pinned by digest (as AWS_AMPLIFY_LOCAL_IMAGE names it).
    RELEASE = f"{run_mod._image.PUBLIC_IMAGE_REPOSITORY}@sha256:" + "ab" * 32
    STACK = "111122223333.dkr.ecr.us-east-1.amazonaws.com/amplify-local-me:latest-arm64"

    def _args(self, on=False, off=False):
        return MagicMock(
            verify_image_signature=on, no_verify_image_signature=off
        )

    def test_always_on_with_no_notation(self):
        out = _CollectOut()
        for image in (self.RELEASE, self.STACK, None):
            self.assertTrue(
                run_mod.verify_signatures(self._args(), out, image)
            )
            self.assertTrue(
                run_mod.verify_signatures(self._args(on=True), out, image)
            )
        self.assertEqual(out.warnings, [])

    def test_the_release_cannot_be_run_unverified(self):
        for image in (self.RELEASE, "public.ecr.aws/k2e6k2x7/local:current"):
            with (
                self.subTest(image),
                self.assertRaises(LocalCommandExit),
                redirect_stderr(io.StringIO()),
                redirect_stdout(io.StringIO()),
            ):
                run_mod.verify_signatures(
                    self._args(off=True), Output(), image
                )

    def test_an_override_can_be_run_unverified_with_a_warning(self):
        for image in (self.STACK, None):
            out = _CollectOut()
            self.assertFalse(
                run_mod.verify_signatures(self._args(off=True), out, image)
            )
            self.assertTrue(
                any("--no-verify-image-signature" in w for w in out.warnings)
            )

    def test_both_flags_conflict(self):
        with self.assertRaises(LocalCommandExit):
            run_mod.verify_signatures(
                self._args(on=True, off=True), Output(), self.STACK
            )

    def test_verify_image_signature_is_accepted_and_left_out_of_help(self):
        table = run_mod.LocalRunCommand(MagicMock())._build_arg_table()
        parser = ArgTableArgParser(table)
        for flag in (
            "--verify-image-signature",
            "--no-verify-image-signature",
        ):
            self.assertIn(flag, parser._option_string_actions)
        self.assertTrue(table["verify-image-signature"]._UNDOCUMENTED)
        self.assertFalse(
            getattr(table["no-verify-image-signature"], "_UNDOCUMENTED", False)
        )

    def test_the_release_refusal_says_what_the_help_says(self):
        out = MagicMock()
        run_mod.verify_signatures(self._args(off=True), out, self.RELEASE)
        self.assertEqual(
            out.error.call_args.kwargs["resolution"],
            "Drop the flag. It applies only to an image named by AWS_AMPLIFY_LOCAL_IMAGE.",
        )

    def test_an_unverified_cached_image_is_never_used(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with (
            patch.object(
                run_mod._image,
                "VERIFIED_TAGS_FILE",
                Path(tmp.name) / "tags.json",
            ),
            patch.object(run_mod, "_image_exists", return_value=True),
        ):
            self.assertIsNone(
                run_mod._cached_verified_image(
                    "current", run_mod._image.PUBLIC_IMAGE_REPOSITORY
                )
            )


class TestRunHelpText(unittest.TestCase):
    def _help(self):
        return " ".join(
            [run_mod.LocalRunCommand.DESCRIPTION]
            + [
                a.get("help_text", "")
                for a in run_mod.LocalRunCommand.ARG_TABLE
            ]
        )

    def test_help_says_where_the_image_comes_from(self):
        text = self._help()
        self.assertNotIn("your ECR", text)
        self.assertIn(
            f"The image comes from {run_mod._image.PUBLIC_IMAGE_REPOSITORY}, with no login.",
            text,
        )
        self.assertIn("by digest", text)

    # A customer pulls the public image, so the help names no ECR registry and no token.
    def test_help_names_no_private_source(self):
        text = self._help()
        for internal in (".dkr.ecr.", "private registry", "npmrc"):
            with self.subTest(internal):
                self.assertNotIn(internal, text)

    def test_no_verify_image_signature_names_only_the_image_override(self):
        help_text = next(
            a["help_text"]
            for a in run_mod.LocalRunCommand.ARG_TABLE
            if a["name"] == "no-verify-image-signature"
        )
        self.assertIn(
            "applies only to an image named by AWS_AMPLIFY_LOCAL_IMAGE",
            help_text,
        )

    # The help names every file run reads or writes,
    # each where run.py keeps its path, and that amplify.local.json is gitignored.
    def test_help_names_the_files_run_uses(self):
        text = run_mod.LocalRunCommand.DESCRIPTION
        for path in (run_mod._image.VERIFIED_TAGS_FILE,):
            # The path was resolved against the home directory at import
            # time, which need not be the home directory the test runs with.
            home_relative = Path(*path.parts[path.parts.index(".aws") :])
            # The help always shows forward slashes; as_posix() keeps this true on Windows.
            self.assertIn("~/" + home_relative.as_posix(), text)
        for name in (
            "amplify.jsonc",
            "amplify.local.json",
            ".secrets/db_password",
            ".secrets/client_secrets.env",
            "migrations/*.sql",
        ):
            self.assertIn(name, text)
        self.assertIn("gitignored", text)
        self.assertNotIn("frontend-ports", text)

    def test_help_is_split_into_short_paragraphs(self):
        paragraphs = run_mod.LocalRunCommand.DESCRIPTION.split("\n")
        self.assertLess(max(len(p) for p in paragraphs), 500)


class _ChdirTmp(unittest.TestCase):
    """Base class that runs each test inside a fresh temp cwd."""

    def setUp(self):
        self._prev = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        # The dev command's program is not on PATH, so the argv run hands
        # Popen is the bare dev command, whatever this machine has installed.
        which_patch = patch.object(framework_mod, "shutil")
        which_patch.start().which.return_value = None
        self.addCleanup(which_patch.stop)

    def tearDown(self):
        os.chdir(self._prev)
        self._tmp.cleanup()

    def _write(self, name, text):
        with open(os.path.join(self._tmp.name, name), "w") as f:
            f.write(text)


class TestResolveRunTargets(_ChdirTmp):
    """_resolve_run_targets reads amplify.jsonc to decide backend/frontend."""

    def test_no_config_is_an_error(self):
        # amplify.jsonc is the app's only config: without it there is nothing to run.
        buf = io.StringIO()
        with (
            contextlib.redirect_stderr(buf),
            self.assertRaises(LocalCommandExit),
        ):
            run_mod._resolve_run_targets(Output(json_mode=True))
        error = json.loads(buf.getvalue())["error"]
        self.assertEqual(error["kind"], "not_initialized")
        self.assertIn("No amplify.jsonc found", error["message"])
        self.assertIn("aws amplifygen3 local init", error["resolution"])

    def test_backend_block_only(self):
        self._write("amplify.jsonc", '{"backend": {"Database": {}}}')
        self.assertEqual(
            run_mod._resolve_run_targets(Output(json_mode=True)), (True, False)
        )

    def test_deploy_block_only_is_frontend(self):
        self._write("amplify.jsonc", '{"deploy": {"build": "npm run build"}}')
        self.assertEqual(
            run_mod._resolve_run_targets(Output(json_mode=True)), (False, True)
        )

    def test_both_blocks(self):
        self._write("amplify.jsonc", '{"deploy": {}, "backend": {}}')
        self.assertEqual(
            run_mod._resolve_run_targets(Output(json_mode=True)), (True, True)
        )

    def test_commented_block_does_not_count(self):
        # A commented-out deploy block is
        # stripped by the reader and must not register as an active frontend.
        self._write(
            "amplify.jsonc", '{\n  "backend": {}\n  // "deploy": {}\n}'
        )
        self.assertEqual(
            run_mod._resolve_run_targets(Output(json_mode=True)), (True, False)
        )

    def test_invalid_config_errors(self):
        self._write("amplify.jsonc", "{ not valid json")
        with self.assertRaises(LocalCommandExit):
            run_mod._resolve_run_targets(Output(json_mode=True))

    def test_a_static_site_has_no_dev_server_to_start(self):
        # index.html and no package.json: the no-op build of public/ that init
        # writes for a fullstack static site is not a dev server.
        self._write("index.html", "x")
        self._write(
            "amplify.jsonc", '{"deploy": {"install": "true"}, "backend": {}}'
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(
                run_mod._resolve_run_targets(Output(json_mode=True)),
                (True, False),
            )
        self.assertIn("no dev server", json.loads(buf.getvalue())["info"])


class TestCmdRunOrchestration(_ChdirTmp):
    """cmd_run dispatches to the backend/frontend based on resolved targets."""

    def test_run_has_no_option_to_skip_the_frontend(self):
        names = [a["name"] for a in run_mod.LocalRunCommand.ARG_TABLE]
        self.assertNotIn("backend-only", names)
        help_text = " ".join(
            [
                run_mod.LocalRunCommand.DESCRIPTION,
                run_mod.LocalRunCommand.EXAMPLES,
            ]
            + [
                a.get("help_text", "")
                for a in run_mod.LocalRunCommand.ARG_TABLE
            ]
        )
        self.assertNotIn("backend-only", help_text)

    def test_backend_alone_calls_boot_not_frontend(self):
        with (
            patch.object(
                run_mod, "_resolve_run_targets", return_value=(True, False)
            ),
            patch.object(
                run_mod, "_boot_backend", return_value={"endpoint": "x"}
            ) as boot,
            patch.object(run_mod, "_run_frontend") as fe,
        ):
            code = run_mod.cmd_run(_Args(), Output(json_mode=True))
        self.assertEqual(code, 0)
        boot.assert_called_once()
        # defer_success must be False when no frontend follows.
        self.assertFalse(boot.call_args.kwargs.get("defer_success"))
        fe.assert_not_called()

    def test_frontend_only_skips_backend(self):
        with (
            patch.object(
                run_mod, "_resolve_run_targets", return_value=(False, True)
            ),
            patch.object(run_mod, "_boot_backend") as boot,
            patch.object(run_mod, "_run_frontend", return_value=0) as fe,
        ):
            code = run_mod.cmd_run(_Args(), Output(json_mode=True))
        self.assertEqual(code, 0)
        boot.assert_not_called()
        fe.assert_called_once()

    def test_both_boots_backend_deferred_then_frontend(self):
        with (
            patch.object(
                run_mod, "_resolve_run_targets", return_value=(True, True)
            ),
            patch.object(
                run_mod,
                "_boot_backend",
                return_value={"endpoint": "http://localhost:3000"},
            ) as boot,
            patch.object(run_mod, "_run_frontend", return_value=7) as fe,
        ):
            code = run_mod.cmd_run(_Args(), Output(json_mode=True))
        # cmd_run returns the frontend dev server's exit code.
        self.assertEqual(code, 7)
        self.assertTrue(boot.call_args.kwargs.get("defer_success"))
        # backend data is threaded into the frontend runner.
        self.assertEqual(
            fe.call_args[0][2], {"endpoint": "http://localhost:3000"}
        )

    def test_a_static_site_with_a_deploy_block_and_no_backend_gives_one_message(
        self,
    ):
        self._write("index.html", "x")
        self._write(
            "amplify.jsonc",
            '{"deploy": {"install": "true", "build": "true", "output_directory": "site"}}',
        )
        out, err = io.StringIO(), io.StringIO()
        with (
            redirect_stdout(out),
            redirect_stderr(err),
            self.assertRaises(LocalCommandExit),
        ):
            run_mod.cmd_run(_Args(), Output(json_mode=True))
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(
            json.loads(err.getvalue())["error"]["kind"], "nothing_to_run"
        )

    def test_a_static_site_with_nothing_to_run_says_why(self):
        self._write("index.html", "x")
        self._write("amplify.jsonc", '{"name": "site"}')
        err = io.StringIO()
        with (
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
            self.assertRaises(LocalCommandExit),
        ):
            run_mod.cmd_run(_Args(), Output(json_mode=True))
        error = json.loads(err.getvalue())["error"]
        self.assertEqual(error["kind"], "nothing_to_run")
        self.assertIn("static site", error["message"])
        self.assertNotIn("frontend-only", error["resolution"])

    def test_nothing_to_run_errors(self):
        with patch.object(
            run_mod, "_resolve_run_targets", return_value=(False, False)
        ):
            with self.assertRaises(LocalCommandExit):
                run_mod.cmd_run(_Args(), Output(json_mode=True))


class TestRunFrontend(_ChdirTmp):
    """_run_frontend execs the framework dev command in the foreground."""

    def test_errors_without_package_json(self):
        with self.assertRaises(LocalCommandExit):
            run_mod._run_frontend(_Args(), Output(json_mode=True))

    # With no web app, run says to add one, and names no option that starts the
    # backend alone.
    def test_no_package_json_says_to_add_the_web_app(self):
        err = io.StringIO()
        with (
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
            self.assertRaises(LocalCommandExit),
        ):
            run_mod._run_frontend(_Args(), Output(json_mode=True))
        error = json.loads(err.getvalue())["error"]
        self.assertEqual(error["kind"], "no_frontend")
        self.assertIn("package.json", error["resolution"])
        self.assertNotIn("--", error["resolution"])

    def test_runs_dev_command_and_returns_code(self):
        self._write("package.json", "{}")
        with patch.object(run_mod, "subprocess") as sp:
            sp.Popen.return_value = _Proc(returncode=3)
            code = run_mod._run_frontend(_Args(), Output(json_mode=True))
        self.assertEqual(code, 3)
        argv = sp.Popen.call_args[0][0]
        # No lock file present -> npm fallback dev command.
        self.assertEqual(argv, ["npm", "run", "dev"])

    def test_keyboard_interrupt_exits_clean(self):
        self._write("package.json", "{}")
        with patch.object(run_mod, "subprocess") as sp:
            sp.Popen.side_effect = KeyboardInterrupt()
            code = run_mod._run_frontend(_Args(), Output(json_mode=True))
        self.assertEqual(code, 0)

    def test_missing_package_manager_errors(self):
        self._write("package.json", "{}")
        with patch.object(run_mod, "subprocess") as sp:
            sp.Popen.side_effect = FileNotFoundError()
            with self.assertRaises(LocalCommandExit):
                run_mod._run_frontend(_Args(), Output(json_mode=True))

    # Windows: Popen without a shell does not find npm.cmd from a bare "npm",
    # so the package manager is run by the path PATH resolves it to.
    def test_runs_package_manager_found_on_path(self):
        self._write("package.json", "{}")
        npm = os.path.join("nodejs", "npm.cmd")
        framework_mod.shutil.which.side_effect = {"npm": npm}.get
        out = io.StringIO()
        with (
            patch.object(run_mod, "subprocess") as sp,
            redirect_stdout(out),
        ):
            sp.Popen.return_value = _Proc(returncode=0)
            run_mod._run_frontend(_Args(), Output(json_mode=True))
        self.assertEqual(sp.Popen.call_args[0][0], [npm, "run", "dev"])
        # What run reports is the dev command, not the resolved path.
        self.assertIn("npm run dev", out.getvalue())
        self.assertNotIn("npm.cmd", out.getvalue())


class _DevProc(_Proc):
    """A dev server `run` started, as `Popen` hands it back.

    Its PID is one no process can have, so nothing that signals by PID can reach
    a real process. `during` runs while `run` waits, as the dev server would.
    """

    NO_SUCH_PID = 2**22 + 5

    def __init__(self, returncode=0, during=None, interrupt=False):
        super().__init__(returncode=returncode)
        self.pid = self.NO_SUCH_PID
        self._during = during
        self._interrupt = interrupt

    def wait(self, timeout=None):
        if self._during is not None:
            self._during()
        if self._interrupt:
            raise KeyboardInterrupt
        return self.returncode


class TestRunFrontendRecordsTheDevServer(_ChdirTmp):
    """`run` records the dev server it starts, so `local stop` can end it."""

    def _run(self, proc, out=None):
        self._write("package.json", "{}")
        out = out or _CollectOut()
        with patch.object(run_mod, "subprocess") as sp:
            sp.Popen.return_value = proc
            code = run_mod._run_frontend(_Args(), out)
        return code, out, sp

    def _recorded(self):
        path = Path("amplify.local.json")
        local = (
            json.loads(path.read_text()).get("local", {})
            if path.exists()
            else {}
        )
        return local.get("frontend_server")

    @unittest.skipUnless(os.name == "posix", "process groups are POSIX")
    def test_the_dev_server_starts_in_a_session_of_its_own(self):
        _, _, sp = self._run(_DevProc())
        self.assertIs(sp.Popen.call_args.kwargs["start_new_session"], True)

    def test_its_pid_and_port_are_recorded_while_it_runs(self):
        seen = []
        _, _, _ = self._run(
            _DevProc(during=lambda: seen.append(self._recorded()))
        )
        self.assertEqual(seen[0]["pid"], _DevProc.NO_SUCH_PID)
        self.assertIsInstance(seen[0]["port"], int)

    def test_the_record_is_gone_when_the_dev_server_exits(self):
        self._run(_DevProc())
        self.assertIsNone(self._recorded())

    def test_a_dev_server_that_fails_keeps_its_exit_code(self):
        code, out, _ = self._run(_DevProc(returncode=3))
        self.assertEqual(code, 3)
        self.assertFalse(any("stopped by" in line for line in out.infos))

    def test_a_dev_server_ended_by_local_stop_is_a_stop_not_a_failure(self):
        # `stop` removes the record, then signals the group; the dev server exits
        # by that signal, as a negative code.
        def stopped_by_local_stop():
            run_mod._dev_server.forget(Path.cwd(), _DevProc.NO_SUCH_PID)

        code, out, _ = self._run(
            _DevProc(returncode=-15, during=stopped_by_local_stop)
        )
        self.assertEqual(code, 0)
        self.assertTrue(
            any(
                "stopped by 'aws amplifygen3 local stop'" in line
                for line in out.infos
            )
        )

    def test_a_crash_is_not_taken_for_a_stop_when_nothing_could_be_recorded(
        self,
    ):
        # With no record to find missing, "the record is gone" proves nothing.
        with patch.object(run_mod._dev_server, "record", return_value=False):
            code, out, _ = self._run(_DevProc(returncode=-11))
        self.assertEqual(code, -11)

    def test_ctrl_c_ends_the_dev_server_and_exits_cleanly(self):
        proc = _DevProc(interrupt=True)
        with patch.object(run_mod._dev_server, "end_started") as end:
            code, _, _ = self._run(proc)
        self.assertEqual(code, 0)
        end.assert_called_once_with(proc)
        self.assertIsNone(self._recorded())

    def test_a_signal_that_arrives_before_the_dev_server_started_ends_nothing(
        self,
    ):
        self._write("package.json", "{}")
        with (
            patch.object(run_mod, "subprocess") as sp,
            patch.object(run_mod._dev_server, "end_started") as end,
        ):
            sp.Popen.side_effect = KeyboardInterrupt
            code = run_mod._run_frontend(_Args(), _CollectOut())
        self.assertEqual(code, 0)
        end.assert_called_once_with(None)

    def test_termination_is_forwarded_for_the_whole_time_the_dev_server_is_ended(
        self,
    ):
        events = []

        @contextlib.contextmanager
        def forwarding():
            events.append("handlers on")
            try:
                yield
            finally:
                events.append("handlers off")

        proc = _DevProc(
            interrupt=True, during=lambda: events.append("running")
        )
        with (
            patch.object(
                run_mod._dev_server, "forwards_termination", forwarding
            ),
            patch.object(
                run_mod._dev_server,
                "end_started",
                side_effect=lambda p: events.append("ended"),
            ),
        ):
            self._run(proc)
        self.assertEqual(
            events, ["handlers on", "running", "ended", "handlers off"]
        )

    def test_a_record_that_cannot_be_written_is_said_and_the_dev_server_still_runs(
        self,
    ):
        with patch.object(run_mod._dev_server, "record", return_value=False):
            code, out, _ = self._run(_DevProc(returncode=0))
        self.assertEqual(code, 0)
        self.assertTrue(
            any("cannot stop it" in w for w in out.warnings), out.warnings
        )

    def test_a_process_with_no_pid_is_neither_recorded_nor_warned_about(self):
        code, out, _ = self._run(_Proc(returncode=0))
        self.assertEqual(code, 0)
        self.assertEqual(out.warnings, [])
        self.assertIsNone(self._recorded())

    def test_a_missing_package_manager_still_errors(self):
        self._write("package.json", "{}")
        with patch.object(run_mod, "subprocess") as sp:
            sp.Popen.side_effect = FileNotFoundError()
            with self.assertRaises(LocalCommandExit):
                run_mod._run_frontend(_Args(), Output(json_mode=True))


class TestRunFrontendFlushesFirst(_ChdirTmp):
    """Off a terminal stdout is block-buffered, and the dev server writes to the same
    file. What `run` printed must reach that file before the dev server starts: a
    dev server stopped with a signal (`local run > out.log`, then SIGTERM) takes the
    unflushed buffer with it, and the endpoint and port events are lost."""

    BACKEND = {"endpoint": "http://localhost:3001"}

    def test_the_events_reach_the_file_before_the_dev_server_starts(self):
        self._write("package.json", "{}")
        file = _Terminal()
        at_start = {}

        def dev_server(argv, **kwargs):
            at_start["received"] = "".join(file.received)
            return _Proc(returncode=0)

        out = Output(json_mode=True)
        with (
            redirect_stdout(file.stdout),
            patch.object(run_mod, "subprocess") as sp,
        ):
            sp.Popen.side_effect = dev_server
            out.info("Local backend is running", data=self.BACKEND)
            run_mod._run_frontend(_Args(), out, self.BACKEND)
        received = at_start["received"]
        self.assertIn(
            '"endpoint": "http://localhost:3001"',
            received,
            "the backend's event had not reached the file when the dev server started",
        )
        self.assertIn("Starting frontend dev server on port", received)

    def test_a_reader_that_went_away_does_not_stop_the_dev_server(self):
        self._write("package.json", "{}")

        class _GoneStdout(io.StringIO):
            def flush(self):
                raise BrokenPipeError(32, "Broken pipe")

        with (
            redirect_stdout(_GoneStdout()),
            patch.object(run_mod, "subprocess") as sp,
        ):
            sp.Popen.return_value = _Proc(returncode=0)
            code = run_mod._run_frontend(_Args(), Output(json_mode=True))
        self.assertEqual(code, 0)
        sp.Popen.assert_called_once()


class TestPortFree(unittest.TestCase):
    """port_free must see a listener on either loopback address family.

    A dev server binding the IPv6 wildcard is invisible to an AF_INET-only
    probe, which is how the gateway and the frontend both ended up on 3000.
    """

    def _probe(self, busy_families):
        """Run port_free with connect_ex succeeding for busy_families."""

        class _Sock:
            def __init__(self, family, *a):
                self._family = family

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def connect_ex(self, _addr):
                return 0 if self._family in busy_families else 1

        with patch.object(_shared.socket, "socket", _Sock):
            return _shared.port_free(3000)

    def test_free_when_no_family_answers(self):
        self.assertTrue(self._probe(set()))

    def test_busy_when_only_ipv4_answers(self):
        self.assertFalse(self._probe({_shared.socket.AF_INET}))

    def test_busy_when_only_ipv6_answers(self):
        # A Next.js dev server listening only on IPv6 *:3000 makes 3000 busy.
        self.assertFalse(self._probe({_shared.socket.AF_INET6}))

    def test_unsupported_family_does_not_mark_port_busy(self):
        # IPv6 disabled on the host: socket() raises, which must not be read
        # as "something is listening".
        def _raise_on_v6(family, *a):
            if family == _shared.socket.AF_INET6:
                raise OSError("no IPv6")
            sock = MagicMock()
            sock.__enter__.return_value = sock
            sock.connect_ex.return_value = 1
            return sock

        with patch.object(_shared.socket, "socket", _raise_on_v6):
            self.assertTrue(_shared.port_free(3000))


class TestFrontendPortReservation(_ChdirTmp):
    """run reserves the dev server's port so it cannot take the gateway's."""

    def setUp(self):
        super().setUp()
        self._write("package.json", "{}")
        env_patch = patch.dict(os.environ, {}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop(run_mod.FRONTEND_PORT_ENV, None)

    def _env(self, backend_data=None):
        """The env _run_frontend starts the dev server with."""
        with patch.object(run_mod, "subprocess") as sp:
            sp.Popen.return_value = _Proc(returncode=0)
            run_mod._run_frontend(
                _Args(), Output(json_mode=True), backend_data
            )
        return sp.Popen.call_args.kwargs["env"]

    def test_port_is_passed_to_the_dev_server(self):
        with patch.object(run_mod, "_find_free_port", return_value=3001):
            env = self._env()
        self.assertEqual(env[run_mod.FRONTEND_PORT_ENV], "3001")

    def test_reservation_starts_from_the_dev_server_default(self):
        with patch.object(
            run_mod, "_find_free_port", return_value=3000
        ) as ffp:
            self._env()
        ffp.assert_called_once_with(run_mod.DEFAULT_FRONTEND_PORT, set())

    def test_skips_the_port_the_gateway_already_holds(self):
        # The real _find_free_port, with 3000 held (as the booted gateway
        # holds it by the time the frontend starts) must scan past it.
        with patch.object(
            run_mod, "_port_free", side_effect=lambda p: p != 3000
        ):
            env = self._env()
        self.assertEqual(env[run_mod.FRONTEND_PORT_ENV], "3001")

    def test_customer_port_is_preserved(self):
        os.environ[run_mod.FRONTEND_PORT_ENV] = "4321"
        with patch.object(run_mod, "_find_free_port") as ffp:
            env = self._env()
        self.assertEqual(env[run_mod.FRONTEND_PORT_ENV], "4321")
        ffp.assert_not_called()

    def test_backend_url_does_not_point_at_the_frontend(self):
        # The bug: both on 3000, so AMPLIFY_BACKEND_URL aimed the app at itself.
        backend = {"endpoint": "http://localhost:3000"}
        with patch.object(
            run_mod, "_port_free", side_effect=lambda p: p != 3000
        ):
            env = self._env(backend)
        self.assertNotEqual(
            env[run_mod.FRONTEND_PORT_ENV],
            str(urlparse(env[run_mod.BACKEND_URL_ENV]).port),
        )

    def test_reported_port_matches_the_env(self):
        with (
            patch.object(run_mod, "_find_free_port", return_value=3001),
            patch.object(run_mod, "subprocess") as sp,
        ):
            sp.Popen.return_value = _Proc(returncode=0)
            run_mod._run_frontend(_Args(), Output(json_mode=True))
        self.assertEqual(
            sp.Popen.call_args.kwargs["env"][run_mod.FRONTEND_PORT_ENV], "3001"
        )

    def test_whitespace_around_a_customer_port_is_normalized(self):
        # _run_frontend reports the port as an int, so the env must hold a clean integer.
        os.environ[run_mod.FRONTEND_PORT_ENV] = " 4321 "
        self.assertEqual(self._env()[run_mod.FRONTEND_PORT_ENV], "4321")


class TestPortFlagDevServers(_ChdirTmp):
    """A dev server that ignores PORT gets the reserved port as a flag.

    Vite and Astro serve on their own defaults (5173, 4321) whatever PORT says,
    so `run` reported one port while the page was on another, and the origin in
    trustedOrigins did not match.
    """

    def setUp(self):
        super().setUp()
        env_patch = patch.dict(os.environ, {}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop(run_mod.FRONTEND_PORT_ENV, None)

    def _argv(self, dev_script, lock_file=None, free_port=5173):
        self._write(
            "package.json", json.dumps({"scripts": {"dev": dev_script}})
        )
        if lock_file:
            self._write(lock_file, "")
        with (
            patch.object(
                run_mod, "_find_free_port", return_value=free_port
            ) as ffp,
            patch.object(run_mod, "subprocess") as sp,
        ):
            sp.Popen.return_value = _Proc(returncode=0)
            run_mod._run_frontend(_Args(), Output(json_mode=True))
        self.ffp = ffp
        return sp.Popen.call_args[0][0], sp.Popen.call_args.kwargs["env"]

    def test_vite_gets_the_port_and_strict_port(self):
        argv, env = self._argv("vite")
        self.assertEqual(
            argv, ["npm", "run", "dev", "--", "--port", "5173", "--strictPort"]
        )
        self.assertEqual(env[run_mod.FRONTEND_PORT_ENV], "5173")

    def test_vite_reservation_starts_at_its_default(self):
        self._argv("vite dev")
        self.ffp.assert_called_once_with(5173, set())

    def test_astro_gets_the_port(self):
        argv, _ = self._argv("astro dev", free_port=4321)
        self.assertEqual(argv, ["npm", "run", "dev", "--", "--port", "4321"])
        self.ffp.assert_called_once_with(4321, set())

    def test_other_package_managers_pass_the_flags_without_a_separator(self):
        for lock_file, prefix in (
            ("pnpm-lock.yaml", ["pnpm", "dev"]),
            ("yarn.lock", ["yarn", "dev"]),
            ("bun.lockb", ["bun", "run", "dev"]),
        ):
            with self.subTest(lock_file=lock_file):
                for name in ("pnpm-lock.yaml", "yarn.lock", "bun.lockb"):
                    if os.path.exists(name):
                        os.remove(name)
                argv, _ = self._argv("vite", lock_file=lock_file)
                self.assertEqual(
                    argv, prefix + ["--port", "5173", "--strictPort"]
                )

    def test_customer_port_is_passed_as_the_flag(self):
        os.environ[run_mod.FRONTEND_PORT_ENV] = "4000"
        argv, _ = self._argv("vite")
        self.assertEqual(argv[-3:], ["--port", "4000", "--strictPort"])
        self.ffp.assert_not_called()

    def test_port_zero_leaves_the_choice_to_the_dev_server(self):
        os.environ[run_mod.FRONTEND_PORT_ENV] = "0"
        argv, _ = self._argv("vite")
        self.assertEqual(argv, ["npm", "run", "dev"])

    def test_a_port_env_dev_server_gets_no_port_flag(self):
        argv, _ = self._argv("next dev", free_port=3001)
        self.assertEqual(
            argv, ["npm", "run", "dev", "--", "--hostname", "localhost"]
        )
        self.ffp.assert_called_once_with(run_mod.DEFAULT_FRONTEND_PORT, set())

    def test_reported_command_is_the_one_run(self):
        self._write("package.json", json.dumps({"scripts": {"dev": "vite"}}))
        out = _CollectOut()
        with (
            patch.object(run_mod, "_find_free_port", return_value=5173),
            patch.object(run_mod, "subprocess") as sp,
        ):
            sp.Popen.return_value = _Proc(returncode=0)
            run_mod._run_frontend(_Args(), out)
        self.assertEqual(
            out.infos[-1],
            "Starting frontend dev server on port 5173: npm run dev -- --port 5173 --strictPort",
        )


class TestDevServerHost(_ChdirTmp):
    """`next dev` and Create React App listen on every network interface unless given
    a host, so `run` gives them localhost: other devices on the network must not reach
    the dev server (and through its server routes the 127.0.0.1-only backend). A host
    the customer sets is kept, with a warning when it is not loopback."""

    def setUp(self):
        super().setUp()
        env_patch = patch.dict(os.environ, {}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        for name in (run_mod.FRONTEND_PORT_ENV, "HOST"):
            os.environ.pop(name, None)

    def _run(self, dev_script, lock_file=None, **package):
        """argv, env and output of the dev server _run_frontend starts for *dev_script*
        (and the other *package* keys)."""
        self._write(
            "package.json",
            json.dumps({"scripts": {"dev": dev_script}, **package}),
        )
        if lock_file:
            self._write(lock_file, "")
        out = _CollectOut()
        with (
            patch.object(run_mod, "_find_free_port", return_value=3001),
            patch.object(run_mod, "subprocess") as sp,
        ):
            sp.Popen.return_value = _Proc(returncode=0)
            run_mod._run_frontend(_Args(), out)
        return (
            sp.Popen.call_args.args[0],
            sp.Popen.call_args.kwargs["env"],
            out,
        )

    def test_next_dev_is_given_localhost(self):
        # More spellings of the script: test_framework.py TestDevServerHost.
        for script in ("next dev", "npx -y next dev", "next start"):
            with self.subTest(script=script):
                argv, env, out = self._run(script)
                self.assertEqual(
                    argv,
                    ["npm", "run", "dev", "--", "--hostname", "localhost"],
                )
                self.assertNotIn("HOST", env)
                self.assertEqual(out.warnings, [])

    def test_other_package_managers_pass_the_host_without_a_separator(self):
        argv, _, _ = self._run("next dev", lock_file="pnpm-lock.yaml")
        self.assertEqual(argv, ["pnpm", "dev", "--hostname", "localhost"])

    def test_run_says_where_the_dev_server_listens(self):
        _, _, out = self._run("next dev")
        self.assertEqual(out.data.get("host"), "localhost")
        self.assertIn(
            "run gives the dev server the host localhost (--hostname localhost), so only "
            "this machine can reach it. To reach it from another device, set a host in "
            "your dev script.",
            out.infos,
        )
        self.assertTrue(
            out.infos[-1].startswith("Starting frontend dev server"), out.infos
        )

    def test_create_react_app_is_given_HOST_localhost(self):
        argv, env, out = self._run("react-scripts start")
        self.assertEqual(env.get("HOST"), "localhost")
        self.assertEqual(argv, ["npm", "run", "dev"])
        self.assertEqual(out.data.get("host"), "localhost")
        # react-scripts prints that it binds to the HOST variable; run says it set it.
        self.assertTrue(
            any("(HOST=localhost)" in i for i in out.infos), out.infos
        )

    def test_a_proxied_create_react_app_is_given_no_host_and_warned_about(
        self,
    ):
        # react-scripts 5 builds allowedHosts from the LAN address, which it has only
        # for HOST 0.0.0.0 or ::, so with a proxy any other HOST stops it from starting.
        _, env, out = self._run(
            "react-scripts start", proxy="http://localhost:4000"
        )
        self.assertNotIn("HOST", env)
        self.assertIsNone(out.data.get("host"))
        self.assertEqual(len(out.warnings), 1)
        self.assertIn("every network interface", out.warnings[0])
        self.assertIn("src/setupProxy.js", out.warnings[0])

    def test_an_empty_HOST_in_the_environment_is_no_host(self):
        # Create React App reads `process.env.HOST || '0.0.0.0'`.
        os.environ["HOST"] = ""
        _, env, _ = self._run("react-scripts start")
        self.assertEqual(env.get("HOST"), "localhost")
        # Its dotenv then reads no HOST from a .env file either.
        self._write(".env.local", "HOST=127.0.0.1\n")
        _, env, out = self._run("react-scripts start")
        self.assertEqual(env.get("HOST"), "localhost")
        self.assertEqual(out.data.get("host"), "localhost")

    def test_HOSTNAME_is_not_a_host_for_next_dev(self):
        # Only Next's standalone server.js reads HOSTNAME, and many shells export it.
        os.environ["HOSTNAME"] = "devbox"
        os.environ["HOST"] = "0.0.0.0"
        argv, _, _ = self._run("next dev")
        self.assertEqual(argv[-2:], ["--hostname", "localhost"])

    def test_port_zero_still_gets_the_host(self):
        os.environ[run_mod.FRONTEND_PORT_ENV] = "0"
        argv, _, out = self._run("next dev")
        self.assertEqual(
            argv, ["npm", "run", "dev", "--", "--hostname", "localhost"]
        )
        self.assertEqual(out.data.get("host"), "localhost")

    def test_a_host_the_dev_script_sets_is_kept_and_an_exposed_one_warns(self):
        for script, host in (
            ("next dev -H 0.0.0.0", "0.0.0.0"),
            ("next dev --hostname=0.0.0.0", "0.0.0.0"),
            ("next dev -H0.0.0.0", "0.0.0.0"),
            ("next dev --hostname 192.168.1.20 -p 4000", "192.168.1.20"),
            ("next dev -H ::", "::"),
            ("HOST=0.0.0.0 react-scripts start", "0.0.0.0"),
            # CRA reads `HOST || '0.0.0.0'`, and the script's beats run's.
            ("HOST= react-scripts start", "0.0.0.0"),
        ):
            with self.subTest(script=script):
                argv, env, out = self._run(script)
                self.assertEqual(argv, ["npm", "run", "dev"])
                self.assertNotIn("HOST", env)
                self.assertEqual(out.data.get("host"), host)
                self.assertEqual(
                    out.warnings,
                    [
                        f"The dev server's host is {host}, from your dev script, so other devices "
                        "on your network can reach it. To keep it on this machine, remove that "
                        "host and run gives it localhost.",
                    ],
                )

    def test_a_loopback_host_the_dev_script_sets_is_kept_quietly(self):
        for script, host in (
            ("next dev -H 127.0.0.1", "127.0.0.1"),
            ("next dev --hostname localhost", "localhost"),
            ("next dev -H ::1", "::1"),
            ("cross-env HOST=127.0.0.1 react-scripts start", "127.0.0.1"),
        ):
            with self.subTest(script=script):
                argv, _, out = self._run(script)
                self.assertEqual(argv, ["npm", "run", "dev"])
                self.assertEqual(out.warnings, [])
                self.assertIn(
                    f"The dev server's host is {host}, from your dev script, so only this "
                    "machine can reach it.",
                    out.infos,
                )

    def test_a_host_run_cannot_read_is_neither_loopback_nor_exposed(self):
        # The shell expands $HOST; a name other than localhost may resolve anywhere.
        for script, host in (
            ("next dev -H $HOST", "$HOST"),
            ("next dev -H devbox.example.com", "devbox.example.com"),
            ("next dev -H 127.evil.example", "127.evil.example"),
        ):
            with self.subTest(script=script):
                argv, _, out = self._run(script)
                self.assertEqual(argv, ["npm", "run", "dev"])
                self.assertEqual(out.warnings, [])
                self.assertIn(
                    f"The dev server's host is {host}, from your dev script; run cannot "
                    "tell whether other devices can reach it.",
                    out.infos,
                )

    def test_HOST_in_the_environment_is_kept_for_create_react_app(self):
        os.environ["HOST"] = "0.0.0.0"
        _, env, out = self._run("react-scripts start")
        self.assertEqual(env["HOST"], "0.0.0.0")
        self.assertEqual(len(out.warnings), 1)
        self.assertIn(
            "from HOST in your environment, so other devices", out.warnings[0]
        )

    def test_HOST_in_a_create_react_app_env_file_is_kept(self):
        # react-scripts' dotenv never overrides the environment, so a HOST run set
        # there would silently beat the customer's .env.
        self._write(".env.development", "HOST=0.0.0.0\n")
        _, env, out = self._run("react-scripts start")
        self.assertNotIn("HOST", env)
        self.assertEqual(len(out.warnings), 1)
        self.assertIn(
            "from .env.development, so other devices", out.warnings[0]
        )

    def test_other_dev_servers_are_given_no_host(self):
        # Vite and the CLIs built on it, Astro, Angular and Nuxt listen on localhost by
        # default, and a host flag would override the one their config sets.
        for script in (
            "vite",
            "vite --host",
            "astro dev",
            "ng serve",
            "nuxt dev",
            "react-router dev",
            "remix vite:dev",
            "node server.js",
        ):
            with self.subTest(script=script):
                argv, env, out = self._run(script)
                self.assertFalse({"--host", "--hostname"} & set(argv), argv)
                self.assertNotIn("HOST", env)
                self.assertIsNone(out.data.get("host"))
                self.assertEqual(out.warnings, [])
                self.assertIn(
                    "run gives the dev server no host, so it listens where its own config "
                    "or default puts it.",
                    out.infos,
                )


class TestInvalidCustomerPort(_ChdirTmp):
    """A bad PORT must produce an out.error, not a raw ValueError.

    _run_frontend reports int(PORT) in its data payload, so an unvalidated
    non-numeric value from the environment crashed with a traceback instead of
    the structured errors used everywhere else in the module.
    """

    def setUp(self):
        super().setUp()
        self._write("package.json", "{}")
        env_patch = patch.dict(os.environ, {}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _run_with_port(self, value):
        os.environ[run_mod.FRONTEND_PORT_ENV] = value
        with patch.object(run_mod, "subprocess") as sp:
            sp.Popen.return_value = _Proc(returncode=0)
            run_mod._run_frontend(_Args(), Output(json_mode=True))
        return sp

    def test_non_numeric_port_errors_cleanly(self):
        with self.assertRaises(LocalCommandExit):
            self._run_with_port("foo")

    def test_non_numeric_port_does_not_start_the_dev_server(self):
        # Failing before the hand-off is the point: no half-started frontend.
        with (
            patch.object(run_mod, "subprocess") as sp,
            self.assertRaises(LocalCommandExit),
        ):
            os.environ[run_mod.FRONTEND_PORT_ENV] = "foo"
            run_mod._run_frontend(_Args(), Output(json_mode=True))
        sp.Popen.assert_not_called()

    def test_out_of_range_ports_error(self):
        for value in ("65536", "-1", "999999"):
            with self.subTest(port=value), self.assertRaises(LocalCommandExit):
                self._run_with_port(value)

    def test_empty_and_float_ports_error(self):
        for value in ("", "   ", "3000.5", "3000a"):
            with self.subTest(port=value), self.assertRaises(LocalCommandExit):
                self._run_with_port(value)

    def test_boundary_ports_are_accepted(self):
        # 0 is the conventional "pick an ephemeral port"; 65535 is the top.
        for value in ("0", "65535"):
            with self.subTest(port=value):
                sp = self._run_with_port(value)
                self.assertEqual(
                    sp.Popen.call_args.kwargs["env"][
                        run_mod.FRONTEND_PORT_ENV
                    ],
                    value,
                )


class _MigArgs(_Args):
    def __init__(self, skip_migrations=False):
        super().__init__()
        self.skip_migrations = skip_migrations


class TestSyncMigrations(unittest.TestCase):
    """_sync_migrations applies (or, with --skip-migrations, reports) pending migrations."""

    def setUp(self):
        self.out = _CollectOut()

    def test_applies_pending_and_reports_count(self):
        with (
            patch.object(
                run_mod._apply,
                "apply_pending",
                return_value={"applied": 2, "skipped": 1, "total": 3},
            ) as ap,
            patch.object(run_mod._apply, "warn_security_findings") as lint,
        ):
            data, steps = run_mod._sync_migrations(
                _MigArgs(), self.out, "http://localhost:3000"
            )
        ap.assert_called_once_with("http://localhost:3000")
        # Migrations it applied get the security lint `db lint` runs.
        lint.assert_called_once_with(self.out)
        self.assertEqual(data, {"migrations_applied": 2})
        self.assertEqual(steps, [])
        self.assertEqual(self.out.warnings, [])

    def test_no_migrations_dir_adds_nothing(self):
        with patch.object(
            run_mod._apply,
            "apply_pending",
            return_value={"applied": 0, "skipped": 0, "total": 0},
        ):
            data, steps = run_mod._sync_migrations(_MigArgs(), self.out, "x")
        self.assertEqual((data, steps), ({}, []))

    def test_all_up_to_date_adds_nothing(self):
        # A re-run with nothing pending must not report "migrations_applied: 0".
        with patch.object(
            run_mod._apply,
            "apply_pending",
            return_value={"applied": 0, "skipped": 3, "total": 3},
        ):
            data, steps = run_mod._sync_migrations(_MigArgs(), self.out, "x")
        self.assertEqual((data, steps), ({}, []))
        self.assertEqual(self.out.infos, [])

    def _fail_apply(self, err, data=None):
        """Run _sync_migrations with apply_pending raising ``err``; return (exit, stderr JSON)."""
        out = Output(json_mode=True)
        with (
            patch.object(run_mod._apply, "apply_pending", side_effect=err),
            patch("sys.stderr", new_callable=io.StringIO) as stderr,
            self.assertRaises(LocalCommandExit) as cm,
        ):
            run_mod._sync_migrations(
                _MigArgs(), out, "http://localhost:3001", data
            )
        return cm.exception.code, json.loads(stderr.getvalue())

    def test_failure_fails_run_with_the_file_and_the_database_error(self):
        # A failed migration was a warning plus data.migrations_error under
        # "ok": true and exit 0, so an agent checking either carried on with half a schema.
        err = run_mod._apply.MigrationError(
            "http_400",
            'DDL failed: relation "public.b" does not exist',
            resolution="Failed on migration '20261102000000_order.sql'. "
            "Applied so far: 0 of 1 migration files (0 by this run).",
            migration="20261102000000_order.sql",
        )
        code, payload = self._fail_apply(
            err, {"endpoint": "http://localhost:3001"}
        )
        self.assertEqual(code, 255)
        self.assertIs(payload["ok"], False)
        self.assertEqual(payload["error"]["kind"], "migration_failed")
        self.assertEqual(
            payload["error"]["message"],
            'Migration migrations/20261102000000_order.sql failed: '
            'DDL failed: relation "public.b" does not exist',
        )
        self.assertEqual(
            payload["error"]["resolution"],
            "Failed on migration '20261102000000_order.sql'. "
            "Applied so far: 0 of 1 migration files (0 by this run). "
            "The local backend is still running at http://localhost:3001. "
            "Fix migrations/20261102000000_order.sql, then run "
            "'aws amplifygen3 local migration apply'.",
        )
        # The stack stays up: the run's data still names it, plus the failing file.
        self.assertEqual(
            payload["data"],
            {
                "endpoint": "http://localhost:3001",
                "migration": "migrations/20261102000000_order.sql",
                "migrations_error": "http_400",
            },
        )

    def test_failure_names_the_line_and_statement_when_the_stack_reports_them(
        self,
    ):
        err = run_mod._apply.MigrationError(
            "http_400",
            'DDL failed: relation "public.b" does not exist',
            resolution="Failed on migration '20261102000000_order.sql' at line 4: "
            "using (exists (select 1 from public.b));. "
            "Applied so far: 0 of 1 migration files (0 by this run).",
            migration="20261102000000_order.sql",
            line=4,
            statement="using (exists (select 1 from public.b));",
        )
        code, payload = self._fail_apply(
            err, {"endpoint": "http://localhost:3001"}
        )
        self.assertEqual(code, 255)
        self.assertEqual(
            payload["error"]["message"],
            'Migration migrations/20261102000000_order.sql failed at line 4: '
            'DDL failed: relation "public.b" does not exist',
        )
        self.assertIn(
            "at line 4: using (exists", payload["error"]["resolution"]
        )
        self.assertEqual(
            payload["data"],
            {
                "endpoint": "http://localhost:3001",
                "migration": "migrations/20261102000000_order.sql",
                "line": 4,
                "statement": "using (exists (select 1 from public.b));",
                "migrations_error": "http_400",
            },
        )

    def test_failure_outside_a_file_still_fails_run(self):
        # A failure before any file was posted (e.g. reading the stack's history) has
        # no file to name, but is still an error, not a warning.
        err = run_mod._apply.MigrationError(
            "fetch_error", "Failed to get remote migrations: HTTP 500"
        )
        code, payload = self._fail_apply(err)
        self.assertEqual(code, 255)
        self.assertEqual(payload["error"]["kind"], "migration_failed")
        self.assertEqual(
            payload["error"]["message"],
            "Applying migrations failed: Failed to get remote migrations: HTTP 500",
        )
        self.assertEqual(payload["data"], {"migrations_error": "fetch_error"})
        self.assertNotIn("Failed on", payload["error"]["resolution"])

    def test_failure_is_not_a_warning(self):
        err = run_mod._apply.MigrationError(
            "http_400", "DDL failed: boom", migration="b.sql"
        )
        with (
            patch.object(run_mod._apply, "apply_pending", side_effect=err),
            patch("sys.stderr", new_callable=io.StringIO),
            self.assertRaises(LocalCommandExit),
        ):
            run_mod._sync_migrations(_MigArgs(), _ErrOut(self.out), "x")
        self.assertEqual(self.out.warnings, [])

    def test_skip_reports_pending_without_applying(self):
        with (
            patch.object(
                run_mod._apply,
                "pending_migrations",
                return_value=([("a.sql", ""), ("b.sql", "")], [("b.sql", "")]),
            ),
            patch.object(run_mod._apply, "apply_pending") as ap,
        ):
            data, steps = run_mod._sync_migrations(
                _MigArgs(skip_migrations=True), self.out, "x"
            )
        ap.assert_not_called()
        self.assertEqual(data, {"migrations_pending": 1})
        self.assertEqual(
            self.out.warnings,
            [
                "1 pending migration -- run 'aws amplifygen3 local migration apply'"
            ],
        )
        self.assertIn("aws amplifygen3 local migration apply", steps[0])

    def test_skip_failure_does_not_say_applying_stopped(self):
        # With --skip-migrations nothing is applied, so the warning must not say
        # an apply ran and stopped.
        err = run_mod._apply.MigrationError(
            "checksum_mismatch",
            "Migration 'a.sql' was modified after being applied",
        )
        with (
            patch.object(
                run_mod._apply, "pending_migrations", side_effect=err
            ),
            patch.object(run_mod._apply, "apply_pending") as ap,
        ):
            data, steps = run_mod._sync_migrations(
                _MigArgs(skip_migrations=True), self.out, "x"
            )
        ap.assert_not_called()
        self.assertEqual(data, {"migrations_error": "checksum_mismatch"})
        self.assertEqual(
            self.out.warnings,
            [
                "Could not check pending migrations: Migration 'a.sql' was modified after being applied"
            ],
        )

    def test_skip_with_nothing_pending_is_silent(self):
        with patch.object(
            run_mod._apply,
            "pending_migrations",
            return_value=([("a.sql", "")], []),
        ):
            data, steps = run_mod._sync_migrations(
                _MigArgs(skip_migrations=True), self.out, "x"
            )
        self.assertEqual((data, steps), ({}, []))
        self.assertEqual(self.out.warnings, [])


class TestRefusesAnInvalidBackendAuthBeforeTheRuntime(_ChdirTmp):
    """`local run` checks backend.auth before it touches the container runtime: a
    document the auth server would reject mid-boot is refused first, with the
    member named, and an unnamed one boots with a warning. The check itself runs
    here, not a stand-in for it."""

    CONFIG = {"project": {"name": "demo"}, "local": {}}

    def _boot(self, backend_auth):
        self._write(
            "amplify.jsonc",
            json.dumps({"name": "demo", "backend": {"auth": backend_auth}}),
        )
        runtime = MagicMock(
            side_effect=AssertionError("the runtime was reached")
        )
        collect = _CollectOut()
        with (
            patch.object(run_mod, "_read_config", return_value=self.CONFIG),
            patch.object(run_mod, "require_runtime_answers", runtime),
            patch.object(run_mod, "_container_running", runtime),
        ):
            try:
                run_mod._boot_backend(_MigArgs(), _ErrOut(collect))
            except AssertionError as e:
                if "the runtime was reached" not in str(e):
                    raise
                return "reached the runtime", collect.warnings
        return "returned", collect.warnings

    def test_an_invalid_document_is_refused_and_names_the_member(self):
        with (
            redirect_stderr(io.StringIO()) as stderr,
            self.assertRaises(LocalCommandExit),
        ):
            self._boot(
                {
                    "appName": "My App: Beta",
                    "emailAndPassword": {"enabled": True},
                }
            )
        error = json.loads(stderr.getvalue().strip().splitlines()[-1])["error"]
        self.assertEqual(error["kind"], "invalid_auth_config")
        self.assertIn("appName: ", error["message"])

    def test_an_unnamed_document_reaches_the_runtime_with_a_warning(self):
        outcome, warnings = self._boot({"emailAndPassword": {"enabled": True}})
        self.assertEqual(outcome, "reached the runtime")
        self.assertTrue(any("appName" in w for w in warnings), warnings)


class TestAlreadyRunningSyncsMigrations(_ChdirTmp):
    """An already-running stack (e.g. after a git pull) still gets pending migrations."""

    def test_already_running_applies_pending(self):
        cfg = {
            "project": {"name": "demo"},
            "local": {"endpoint": "http://localhost:3001"},
        }
        with (
            patch.object(run_mod, "_read_config", return_value=cfg),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=True),
            patch.object(run_mod, "changed_config_files", return_value=[]),
            patch.object(run_mod, "container_status", return_value="running"),
            patch.object(
                run_mod, "_poll_stack", return_value=run_mod._HEALTHY
            ),
            patch.object(
                run_mod._apply,
                "apply_pending",
                return_value={"applied": 1, "skipped": 0, "total": 1},
            ) as ap,
        ):
            data = run_mod._boot_backend(_MigArgs(), Output(json_mode=True))
        ap.assert_called_once_with("http://localhost:3001")
        self.assertEqual(data["migrations_applied"], 1)

    def test_a_pin_on_a_running_stack_is_checked_and_said_not_to_apply_yet(
        self,
    ):
        cfg = {
            "project": {"name": "demo"},
            "local": {"endpoint": "http://localhost:3001", "image": _PINNED},
        }
        args = _MigArgs()
        args.image_version = "0.4.0"
        out = MagicMock()
        with (
            patch.object(run_mod, "_read_config", return_value=cfg),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=True),
            patch.object(
                run_mod, "container_trusted_origins", return_value=None
            ),
            patch.object(run_mod, "changed_config_files", return_value=[]),
            patch.object(run_mod, "container_status", return_value="running"),
            patch.object(
                run_mod, "_poll_stack", return_value=run_mod._HEALTHY
            ),
            patch.object(
                run_mod, "mail_status", return_value={"status": "running"}
            ),
            patch.object(run_mod, "_sync_migrations", return_value=({}, [])),
        ):
            data = run_mod._boot_backend(args, out)
            self.assertEqual(data["image"], _PINNED)
            self.assertTrue(
                any("local stop" in c.args[0] for c in out.warn.call_args_list)
            )
            args.image_version = "current"
            with self.assertRaises(LocalCommandExit):
                run_mod._boot_backend(args, Output(json_mode=True))

    def _boot_running_with_pin(self, out, version, env=None, override=None):
        cfg = {
            "project": {"name": "demo"},
            "local": {"endpoint": "http://localhost:3001", "image": _PINNED},
        }
        args = _MigArgs()
        args.image_version = version
        with (
            patch.dict(os.environ, env or {}),
            patch.object(run_mod, "LOCAL_IMAGE_OVERRIDE", override),
            patch.object(run_mod, "_read_config", return_value=cfg),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=True),
            patch.object(
                run_mod, "container_trusted_origins", return_value=None
            ),
            patch.object(run_mod, "changed_config_files", return_value=[]),
            patch.object(run_mod, "container_status", return_value="running"),
            patch.object(
                run_mod, "_poll_stack", return_value=run_mod._HEALTHY
            ),
            patch.object(
                run_mod, "mail_status", return_value={"status": "running"}
            ),
            patch.object(run_mod, "_sync_migrations", return_value=({}, [])),
        ):
            return run_mod._boot_backend(args, out)

    def test_a_pin_on_a_running_stack_of_another_image_is_refused_as_on_a_cold_run(
        self,
    ):
        # A pin never applies to an override, so
        # "after local stop" would be false: the running stack gets the cold run's error.
        cases = {
            "override": dict(
                override="444455556666.dkr.ecr.us-east-1.amazonaws.com/amplify-local:x"
            ),
        }
        for name, kwargs in cases.items():
            out = _ErrOut(_CollectOut())
            with (
                self.subTest(name),
                patch("sys.stderr", new_callable=io.StringIO),
                self.assertRaises(LocalCommandExit),
            ):
                self._boot_running_with_pin(out, "0.4.0", **kwargs)
            self.assertEqual(out._collect.warnings, [])

    def test_a_pin_on_a_running_stack_says_this_run_leaves_its_image_and_names_it(
        self,
    ):
        # The running stack may already be on the pinned version, so the warning
        # claims only that this run changes nothing, and names what runs.
        collect = _CollectOut()
        data = self._boot_running_with_pin(_ErrOut(collect), "0.4.0")
        self.assertEqual(data["image"], _PINNED)
        [warning] = collect.warnings
        self.assertIn("leaves its image as it is", warning)
        self.assertIn(_PINNED, warning)
        self.assertIn("To start version 0.4.0", warning)
        self.assertNotIn("applies after", warning)

    def test_already_running_fails_when_a_migration_fails(self):
        cfg = {
            "project": {"name": "demo"},
            "local": {"endpoint": "http://localhost:3001"},
        }
        err = run_mod._apply.MigrationError(
            "http_400",
            'DDL failed: relation "public.b" does not exist',
            migration="20261102000000_order.sql",
        )
        with (
            patch.object(run_mod, "_read_config", return_value=cfg),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=True),
            patch.object(
                run_mod, "container_trusted_origins", return_value=None
            ),
            patch.object(run_mod, "changed_config_files", return_value=[]),
            patch.object(run_mod, "container_status", return_value="running"),
            patch.object(
                run_mod, "_poll_stack", return_value=run_mod._HEALTHY
            ),
            patch.object(
                run_mod, "mail_status", return_value={"status": "running"}
            ),
            patch.object(run_mod._apply, "apply_pending", side_effect=err),
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
            patch("sys.stderr", new_callable=io.StringIO) as stderr,
            self.assertRaises(LocalCommandExit) as cm,
        ):
            run_mod._boot_backend(_MigArgs(), Output(json_mode=True))
        self.assertEqual(cm.exception.code, 255)
        # No success line: the last word is the error.
        self.assertNotIn(
            '"ok": true',
            stdout.getvalue().splitlines()[-1] if stdout.getvalue() else "",
        )
        payload = json.loads(stderr.getvalue())
        self.assertEqual(payload["error"]["kind"], "migration_failed")
        self.assertIn(
            'relation "public.b" does not exist', payload["error"]["message"]
        )
        self.assertEqual(payload["data"]["endpoint"], "http://localhost:3001")
        self.assertEqual(
            payload["data"]["migration"], "migrations/20261102000000_order.sql"
        )

    def test_already_running_reports_the_mail_catcher_and_how_to_restart_it(
        self,
    ):
        cfg = {
            "project": {"name": "demo"},
            "local": {"endpoint": "http://localhost:3001"},
        }
        cases = [
            ({"status": "running", "ui": "http://localhost:8025"}, False),
            ({"status": "not running", "required_by": []}, True),
        ]
        for mail, restart in cases:
            with (
                self.subTest(mail=mail["status"]),
                patch.object(run_mod, "_read_config", return_value=cfg),
                patch.object(run_mod, "check_auth_config"),
                patch.object(
                    run_mod, "check_client_secrets", return_value=False
                ),
                patch.object(run_mod, "require_runtime_answers"),
                patch.object(run_mod, "_container_running", return_value=True),
                patch.object(
                    run_mod, "container_trusted_origins", return_value=None
                ),
                patch.object(run_mod, "changed_config_files", return_value=[]),
                patch.object(
                    run_mod, "container_status", return_value="running"
                ),
                patch.object(
                    run_mod, "_poll_stack", return_value=run_mod._HEALTHY
                ),
                patch.object(
                    run_mod, "_sync_migrations", return_value=({}, [])
                ),
                patch.object(
                    run_mod, "mail_status", return_value=mail
                ) as probe,
                patch("sys.stdout", new_callable=io.StringIO) as stdout,
            ):
                run_mod._boot_backend(_MigArgs(), Output(json_mode=True))
                probe.assert_called_once_with("demo")
                result = json.loads(stdout.getvalue().splitlines()[-1])
                self.assertEqual(result["data"]["mail"], mail)
                # Not recorded: amplify_admin on the stack's database.
                self.assertEqual(
                    result["data"]["db_url"],
                    "postgresql://amplify_admin@localhost:5432/"
                    f"{run_mod.STACK_DB_NAME}",
                )
                self.assertEqual(
                    any("local stop" in s for s in result["next_steps"]),
                    restart,
                    result,
                )


class TestConfigLabels(unittest.TestCase):
    """A container carries its config fingerprint under CONFIG_LABEL_PREFIX."""

    def _fingerprint(self, labels):
        def run(argv, **kwargs):
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps(labels), stderr=""
            )

        with (
            patch.object(
                _shared, "runtime_path", return_value="/usr/bin/docker"
            ),
            patch.object(_shared.subprocess, "run", side_effect=run),
        ):
            return _shared.container_config_fingerprint("amplify_demo")

    def test_only_this_clis_label_is_read(self):
        self.assertEqual(
            self._fingerprint(
                {
                    "amplify.config_sha.amplify.jsonc": "bbb",
                    "other.config_sha.amplify.jsonc": "aaa",
                    "other": "x",
                }
            ),
            {"amplify.jsonc": "bbb"},
        )


class TestAStackAnotherCheckoutStarted(_ChdirTmp):
    """A copied amplify.local.json names the stack another checkout started: its
    database password and ports are that checkout's, so `run` says so."""

    def _run_on_running_stack(self, env):
        """`_boot_backend` on a running `amplify_demo` whose environment is `env`;
        returns the warnings it printed."""

        def docker(argv, *a, **k):
            if (
                argv[1:3] == ["inspect", "-f"]
                and argv[3] == "{{json .Config.Env}}"
            ):
                return _Proc(0, json.dumps(env) + "\n")
            if (
                argv[1:3] == ["inspect", "-f"]
                and argv[3] == "{{.State.Status}}"
            ):
                return _Proc(0, "running\n")
            return _Proc()

        cfg = {
            "project": {"name": "demo"},
            "local": {"endpoint": "http://localhost:3001", "port": 3001},
        }
        with (
            patch.dict(os.environ),
            patch.object(run_mod, "_read_config", return_value=cfg),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=True),
            patch.object(
                run_mod, "container_trusted_origins", return_value=None
            ),
            patch.object(run_mod, "changed_config_files", return_value=[]),
            patch.object(
                run_mod, "mail_status", return_value={"status": "running"}
            ),
            patch.object(run_mod, "_sync_migrations", return_value=({}, [])),
            patch.object(
                _shared, "runtime_path", return_value="/usr/bin/docker"
            ),
            patch.object(run_mod.subprocess, "run", side_effect=docker),
            patch.object(
                run_mod, "_poll_stack", return_value=run_mod._HEALTHY
            ),
            patch.object(Output, "warn") as warn,
            patch("sys.stdout", new_callable=io.StringIO),
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            # A pinned release adds a warning of its own on a running stack: the
            # warnings asserted here are those of a run that pins none.
            os.environ.pop(run_mod._image.IMAGE_VERSION_ENV, None)
            run_mod._boot_backend(_MigArgs(), Output(json_mode=True))
        return [c.args[0] for c in warn.call_args_list]

    def _start_on_a_container_still_here(self, running, changed):
        """`_boot_backend` on an `amplify_demo` container /elsewhere/shop started, stopped
        (`running` False) or running with `changed` config files, up to the image pull
        (which it stops at); returns the warnings it printed."""

        def docker(argv, *a, **k):
            if (
                argv[1:3] == ["inspect", "-f"]
                and argv[3] == "{{json .Config.Env}}"
            ):
                return _Proc(
                    0,
                    json.dumps(["AWS_AMPLIFY_HOST_APP_DIR=/elsewhere/shop"])
                    + "\n",
                )
            if (
                argv[1:3] == ["inspect", "-f"]
                and argv[3] == "{{.State.Status}}"
            ):
                return _Proc(0, ("running" if running else "exited") + "\n")
            return _Proc()

        cfg = {
            "project": {"name": "demo"},
            "local": {"endpoint": "http://localhost:3001", "port": 3001},
        }
        with (
            patch.object(run_mod, "_read_config", return_value=cfg),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=running),
            patch.object(
                run_mod, "container_trusted_origins", return_value=None
            ),
            patch.object(
                run_mod, "changed_config_files", return_value=changed
            ),
            patch.object(run_mod, "_pinned_ports", return_value={}),
            patch.object(run_mod, "ensure_db_password", return_value="pw"),
            patch.object(
                run_mod, "pull_backend_image", return_value=(None, None, False)
            ) as pull,
            patch.object(
                _shared, "runtime_path", return_value="/usr/bin/docker"
            ),
            patch.object(run_mod.subprocess, "run", side_effect=docker),
            patch.object(Output, "warn") as warn,
            patch("sys.stdout", new_callable=io.StringIO),
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            run_mod._boot_backend(_MigArgs(), Output(json_mode=True))
        pull.assert_called_once()
        return [c.args[0] for c in warn.call_args_list]

    def test_a_start_on_another_checkouts_stopped_container_names_it(self):
        # The start sets the database logins to this checkout's password.
        warnings = self._start_on_a_container_still_here(
            running=False, changed=[]
        )
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("was started from /elsewhere/shop", warnings[0])

    def test_a_restart_for_a_changed_config_names_the_other_checkout(self):
        warnings = self._start_on_a_container_still_here(
            running=True, changed=["amplify.jsonc"]
        )
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("was started from /elsewhere/shop", warnings[0])

    def test_a_stack_another_checkout_started_is_named_with_the_way_out(self):
        warnings = self._run_on_running_stack(
            ["AWS_AMPLIFY_HOST_APP_DIR=/elsewhere/shop"]
        )
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("was started from /elsewhere/shop", warnings[0])
        self.assertIn(
            "remove its amplify.local.json and .secrets/db_password",
            warnings[0],
        )

    def test_a_rebuild_names_the_other_checkout_before_it_removes_the_stack(
        self,
    ):
        # --rebuild removes the running container up front; the warning must come first.
        removed = []

        def docker(argv, *a, **k):
            if argv[1:3] == ["rm", "-f"]:
                removed.append(argv[3])
                return _Proc()
            if (
                argv[1:3] == ["inspect", "-f"]
                and argv[3] == "{{json .Config.Env}}"
            ):
                if removed:
                    return _Proc(1, "", "no such container")
                return _Proc(
                    0,
                    json.dumps(["AWS_AMPLIFY_HOST_APP_DIR=/elsewhere/shop"])
                    + "\n",
                )
            if (
                argv[1:3] == ["inspect", "-f"]
                and argv[3] == "{{.State.Status}}"
            ):
                return _Proc(0, "running\n")
            return _Proc()

        args = _MigArgs()
        args.rebuild = True
        cfg = {
            "project": {"name": "demo"},
            "local": {"endpoint": "http://localhost:3001", "port": 3001},
        }
        with (
            patch.object(run_mod, "_read_config", return_value=cfg),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=True),
            patch.object(
                run_mod, "container_trusted_origins", return_value=None
            ),
            patch.object(run_mod, "_pinned_ports", return_value=None),
            patch.object(
                _shared, "runtime_path", return_value="/usr/bin/docker"
            ),
            patch.object(run_mod.subprocess, "run", side_effect=docker),
            patch.object(Output, "warn") as warn,
            patch("sys.stdout", new_callable=io.StringIO),
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            run_mod._boot_backend(args, Output(json_mode=True))
        warnings = [c.args[0] for c in warn.call_args_list]
        self.assertEqual(removed, ["amplify_demo"])
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("was started from /elsewhere/shop", warnings[0])

    def test_a_rebuild_whose_removal_leaves_the_container_warns_once(self):
        # Finch's `rm -f` can exit 0 and leave the container: the start must not warn again.
        def docker(argv, *a, **k):
            if (
                argv[1:3] == ["inspect", "-f"]
                and argv[3] == "{{json .Config.Env}}"
            ):
                return _Proc(
                    0,
                    json.dumps(["AWS_AMPLIFY_HOST_APP_DIR=/elsewhere/shop"])
                    + "\n",
                )
            if (
                argv[1:3] == ["inspect", "-f"]
                and argv[3] == "{{.State.Status}}"
            ):
                return _Proc(0, "running\n")
            return _Proc()

        args = _MigArgs()
        args.rebuild = True
        cfg = {
            "project": {"name": "demo"},
            "local": {"endpoint": "http://localhost:3001", "port": 3001},
        }
        with (
            patch.object(run_mod, "_read_config", return_value=cfg),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=True),
            patch.object(
                run_mod, "container_trusted_origins", return_value=None
            ),
            patch.object(run_mod, "_pinned_ports", return_value={}),
            patch.object(run_mod, "ensure_db_password", return_value="pw"),
            patch.object(
                run_mod, "pull_backend_image", return_value=(None, None, False)
            ),
            patch.object(
                _shared, "runtime_path", return_value="/usr/bin/docker"
            ),
            patch.object(run_mod.subprocess, "run", side_effect=docker),
            patch.object(Output, "warn") as warn,
            patch("sys.stdout", new_callable=io.StringIO),
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            run_mod._boot_backend(args, Output(json_mode=True))
        warnings = [c.args[0] for c in warn.call_args_list]
        self.assertEqual(len(warnings), 1, warnings)

    def test_the_checkout_fact_names_the_other_checkout(self):
        warnings = self._run_on_running_stack(
            ["AWS_AMPLIFY_HOST_APP_DIR=/elsewhere/shop"]
        )
        self.assertTrue(
            any("/elsewhere/shop" in w for w in warnings), warnings
        )

    def test_this_checkouts_own_stack_says_nothing(self):
        for env in (
            [f"AWS_AMPLIFY_HOST_APP_DIR={os.getcwd()}"],
            [],
            ["OTHER=1"],
        ):
            with self.subTest(env=env):
                self.assertEqual(self._run_on_running_stack(env), [])


class TestAppliedMigrationsNoFileHolds(unittest.TestCase):
    """After a branch switch in one checkout, the stack keeps the other branch's
    migrations: `run` names them rather than leave the schema silently mixed."""

    def _sync(self, result):
        with (
            patch.object(run_mod._apply, "apply_pending", return_value=result),
            patch.object(run_mod._apply, "warn_security_findings"),
            patch.object(Output, "warn") as warn,
        ):
            run_mod._sync_migrations(
                _MigArgs(), Output(json_mode=True), "http://localhost:3001"
            )
        return [c.args[0] for c in warn.call_args_list]

    def test_applied_migrations_no_file_holds_are_named(self):
        names = [f"2026010{i}000000_m{i}" for i in range(1, 6)]
        warnings = self._sync(
            {"applied": 0, "skipped": 1, "total": 1, "not_in_folder": names}
        )
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("5 applied migrations not in migrations/", warnings[0])
        self.assertIn(
            "20260101000000_m1, 20260102000000_m2, 20260103000000_m3, ...",
            warnings[0],
        )
        self.assertIn("aws amplifygen3 local reset", warnings[0])

    def test_nothing_is_said_when_every_applied_migration_has_its_file(self):
        self.assertEqual(
            self._sync(
                {"applied": 0, "skipped": 1, "total": 1, "not_in_folder": []}
            ),
            [],
        )
        self.assertEqual(
            self._sync({"applied": 0, "skipped": 1, "total": 1}), []
        )


class TestARunAfterLocalReset(_ChdirTmp):
    """`local reset` records its own SQL in the ledger as ``__reset_<UTC stamp>__``, which
    no file holds: the next `run` must not call it another branch's migration, nor send
    the user to `local reset` again."""

    def _warnings_with_ledger(self, files, ledger):
        os.mkdir("migrations")
        for name, sql in files.items():
            Path("migrations", name).write_text(sql, encoding="utf-8")
        with (
            patch.object(
                run_mod._apply, "_get_remote_migrations", return_value=ledger
            ),
            patch.object(run_mod._apply, "_post_apply", return_value={}),
            patch.object(run_mod._apply, "warn_security_findings"),
            patch.object(Output, "warn") as warn,
            patch.object(Output, "info"),
        ):
            run_mod._sync_migrations(
                _MigArgs(), Output(json_mode=True), "http://localhost:3001"
            )
        return [c.args[0] for c in warn.call_args_list]

    def test_the_reset_row_is_not_named(self):
        sql = "create table orders (id int);"
        ledger = [
            {"name": "__reset_20261119120000__", "checksum": "r"},
            {
                "name": "20261101000000_orders",
                "checksum": run_mod._apply._compute_checksum(sql),
            },
        ]
        self.assertEqual(
            self._warnings_with_ledger(
                {"20261101000000_orders.sql": sql}, ledger
            ),
            [],
        )

    def test_with_no_file_the_other_branchs_migration_is_still_named(self):
        ledger = [
            {"name": "__reset_20261119120000__", "checksum": "r"},
            {"name": "20261101000000_orders", "checksum": "o"},
        ]
        warnings = self._warnings_with_ledger({}, ledger)
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn(
            "1 applied migration not in migrations/ (20261101000000_orders)",
            warnings[0],
        )


class TestRunningStackPortFlags(_ChdirTmp):
    """A port flag `run` cannot apply to a running stack it keeps fails the run:
    it exited 0 on the old port and said nothing."""

    _LOCAL = {
        "endpoint": "http://localhost:3171",
        "port": 3171,
        "db_port": 5571,
        "gui_port": 3271,
        "db_url": "postgresql://amplify_admin@localhost:5571/amplify",
    }
    # What `docker port amplify_demo <container port>/tcp` answers: the recorded ports.
    _PUBLISHED = {
        run_mod.GATEWAY_PORT: 3171,
        5432: 5571,
        run_mod.LOCAL_GUI_PORT: 3271,
    }

    def _boot(self, ports, local=None, published=None, mail_published=8025):
        """`_boot_backend` on a running stack whose config is unchanged, with the port
        flags in `ports`, the container publishing `published` (container port -> host
        port) and its mail catcher's web UI on `mail_published`; returns (exit code,
        stderr JSON, stdout, the _sync_migrations mock)."""
        cfg = {
            "project": {"name": "demo"},
            "local": dict(self._LOCAL if local is None else local),
        }
        published = self._PUBLISHED if published is None else published
        args = _MigArgs()
        for key in ("port", "db_port", "gui_port", "mail_port"):
            setattr(args, key, ports.get(key))
        other_calls = []

        def docker(argv, *a, **k):
            if argv[1:3] == ["port", "amplify_demo"]:
                host = published.get(int(argv[3].split("/")[0]))
                return (
                    _Proc(0, f"127.0.0.1:{host}\n")
                    if host
                    else _Proc(1, "", "no public port")
                )
            if argv[1:3] == ["port", "amplify_demo_mailpit"]:
                host = (
                    mail_published
                    if argv[3] == f"{_shared.MAILPIT_UI_PORT}/tcp"
                    else None
                )
                return (
                    _Proc(0, f"127.0.0.1:{host}\n")
                    if host
                    else _Proc(1, "", "no public port")
                )
            if (
                argv[1:3] == ["inspect", "-f"]
                and argv[3] == "{{.State.Status}}"
            ):
                return _Proc(0, "running\n")
            if (
                argv[1:3] == ["inspect", "-f"]
                and argv[3] == "{{json .Config.Env}}"
            ):
                return _Proc(0, "[]\n")
            other_calls.append(argv)
            return _Proc()

        code = 0
        with (
            patch.object(run_mod, "_read_config", return_value=cfg),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=True),
            patch.object(
                run_mod, "container_trusted_origins", return_value=None
            ),
            patch.object(run_mod, "changed_config_files", return_value=[]),
            patch.object(
                run_mod, "mail_status", return_value={"status": "running"}
            ),
            patch.object(
                run_mod, "_sync_migrations", return_value=({}, [])
            ) as sync,
            patch.object(
                _shared, "runtime_path", return_value="/usr/bin/docker"
            ),
            patch.object(run_mod.subprocess, "run", side_effect=docker),
            patch.object(
                run_mod, "_poll_stack", return_value=run_mod._HEALTHY
            ),
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
            patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            try:
                run_mod._boot_backend(args, Output(json_mode=True))
            except LocalCommandExit as e:
                code = e.code
        # Refused or not, the running stack is left alone.
        self.assertEqual(other_calls, [])
        payload = json.loads(stderr.getvalue()) if stderr.getvalue() else None
        return code, payload, stdout.getvalue(), sync

    def test_a_mail_port_flag_that_differs_from_the_running_sidecar_fails_the_run(
        self,
    ):
        code, payload, stdout, sync = self._boot({"mail_port": 8031})
        self.assertEqual(
            code,
            255,
            f"--mail-port 8031 on a sidecar running on 8025 was ignored: {stdout}",
        )
        self.assertEqual(payload["error"]["kind"], "ports_differ")
        self.assertIn("--mail-port 8031", payload["error"]["message"])
        self.assertIn("mail catcher port 8025", payload["error"]["message"])
        sync.assert_not_called()

    def test_a_mail_port_flag_with_the_sidecar_down_fails_the_run(self):
        # Not the recorded port: the sidecar is down, and this run would leave it so.
        code, payload, stdout, sync = self._boot(
            {"mail_port": 8025}, mail_published=None
        )
        self.assertEqual(code, 255, stdout)
        self.assertEqual(payload["error"]["kind"], "ports_differ")
        self.assertIn(
            "the mail catcher not running", payload["error"]["message"]
        )

    def test_the_mail_port_flag_the_running_sidecar_has_is_kept(self):
        code, payload, stdout, sync = self._boot({"mail_port": 8025})
        self.assertEqual(code, 0, payload)

    def test_a_port_flag_that_differs_from_the_running_stack_fails_the_run(
        self,
    ):
        for key, flag, role, _ in run_mod._BACKEND_PORTS:
            running = self._LOCAL[key]
            asked = running + 1
            with self.subTest(flag):
                code, payload, stdout, sync = self._boot({key: asked})
                self.assertEqual(
                    code,
                    255,
                    f"{flag} {asked} on a stack running on {running} was ignored: {stdout}",
                )
                self.assertEqual(payload["error"]["kind"], "ports_differ")
                message = payload["error"]["message"]
                self.assertIn(f"{flag} {asked}", message)
                self.assertIn(f"{role} port {running}", message)
                resolution = payload["error"]["resolution"]
                self.assertIn(
                    "'aws amplifygen3 local stop', then this command again",
                    resolution,
                )
                self.assertIn(f"leave out {flag}.", resolution)
                # Nothing ran against the stack it refused to change.
                sync.assert_not_called()
                self.assertEqual(stdout, "")

    def test_every_differing_flag_is_named_and_a_matching_one_is_not(self):
        code, payload, _, _ = self._boot(
            {"port": 3172, "db_port": 5571, "gui_port": 3272}
        )
        self.assertEqual(code, 255)
        message = payload["error"]["message"]
        self.assertIn("gateway port 3171 and local console port 3271", message)
        self.assertIn(
            "--port 3172 and --gui-port 3272 are not applied", message
        )
        self.assertNotIn("--db-port", message)
        self.assertIn(
            "leave out --port and --gui-port.", payload["error"]["resolution"]
        )

    def test_a_port_flag_that_names_the_running_port_is_not_a_change(self):
        code, payload, stdout, sync = self._boot(
            {"port": 3171, "db_port": 5571, "gui_port": 3271}
        )
        self.assertEqual(code, 0, payload)
        sync.assert_called_once()
        result = json.loads(stdout.splitlines()[-1])
        self.assertEqual(result["data"]["endpoint"], "http://localhost:3171")

    def test_the_running_port_is_read_from_the_container(self):
        # amplify.local.json may not record it (a stack from before the GUI was
        # published) or may record another (a second checkout of the project).
        unrecorded = {k: v for k, v in self._LOCAL.items() if k != "gui_port"}
        code, payload, _, _ = self._boot({"gui_port": 3272}, local=unrecorded)
        self.assertEqual(code, 255, payload)
        self.assertIn("local console port 3271", payload["error"]["message"])
        moved = {**self._PUBLISHED, run_mod.GATEWAY_PORT: 3175}
        code, payload, _, _ = self._boot({"port": 3171}, published=moved)
        self.assertEqual(code, 255, payload)
        self.assertIn("gateway port 3175", payload["error"]["message"])

    def test_the_record_stands_in_when_the_container_port_cannot_be_read(self):
        code, payload, _, _ = self._boot({"port": 3172}, published={})
        self.assertEqual(code, 255)
        self.assertIn("gateway port 3171", payload["error"]["message"])
        # Neither says which port it has: nothing to compare.
        unrecorded = {k: v for k, v in self._LOCAL.items() if k != "port"}
        code, payload, _, sync = self._boot(
            {"port": 3172}, local=unrecorded, published={}
        )
        self.assertEqual(code, 0, payload)
        sync.assert_called_once()

    def test_a_flag_that_is_not_a_port_is_refused_as_on_a_cold_run(self):
        code, payload, _, sync = self._boot({"port": 70000})
        self.assertEqual(code, 252)
        self.assertEqual(payload["error"]["kind"], "invalid_port")
        sync.assert_not_called()


class TestRunningStackAnswersBeforeUse(_ChdirTmp):
    """`run` uses a running stack it keeps only once the stack answers: a
    paused or hung one was reported running when there were no migrations to apply."""

    _CFG = {
        "project": {"name": "demo"},
        "local": {"endpoint": "http://localhost:3171", "port": 3171},
    }

    def _boot(self, state="running", poll="healthy", changed=()):
        """`_boot_backend` on a running stack the runtime reports in `state`, whose health
        poll (`_poll_stack`) ends in `poll` and whose config files `changed`; returns
        (exit code, stderr JSON, the _sync_migrations mock, the _poll_stack mock)."""

        def docker(argv, *a, **k):
            if (
                argv[1:3] == ["inspect", "-f"]
                and argv[3] == "{{.State.Status}}"
            ):
                return _Proc(0, state + "\n")
            return _Proc(1, "", "no such object")

        code = 0
        with (
            patch.object(run_mod, "_read_config", return_value=self._CFG),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=True),
            patch.object(
                run_mod, "container_trusted_origins", return_value=None
            ),
            patch.object(
                run_mod, "changed_config_files", return_value=list(changed)
            ) as changed_files,
            patch.object(
                run_mod, "_check_changed_config_boots"
            ) as config_check,
            patch.object(
                run_mod, "mail_status", return_value={"status": "running"}
            ),
            patch.object(
                run_mod, "_sync_migrations", return_value=({}, [])
            ) as sync,
            patch.object(
                _shared, "runtime_path", return_value="/usr/bin/docker"
            ),
            patch.object(run_mod.subprocess, "run", side_effect=docker),
            patch.object(
                run_mod, "_poll_stack", return_value=poll
            ) as poll_stack,
            patch("sys.stdout", new_callable=io.StringIO),
            patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            try:
                run_mod._boot_backend(_MigArgs(), Output(json_mode=True))
            except LocalCommandExit as e:
                code = e.code
        payload = json.loads(stderr.getvalue()) if stderr.getvalue() else None
        self.config_check, self.changed_files = config_check, changed_files
        return code, payload, sync, poll_stack

    def _assert_restart_steps(self, resolution):
        self.assertIn(
            "Restart it with 'aws amplifygen3 local stop', then 'aws amplifygen3 local run'",
            resolution,
        )

    def test_a_paused_stack_fails_with_how_to_restart_it(self):
        code, payload, sync, poll_stack = self._boot(state="paused")
        self.assertEqual(code, 255, "a paused stack was reported running")
        self.assertEqual(payload["error"]["kind"], "connection_error")
        self.assertIn("paused", payload["error"]["message"])
        self._assert_restart_steps(payload["error"]["resolution"])
        # It is known not to answer: no wait for it.
        poll_stack.assert_not_called()
        sync.assert_not_called()

    def test_a_paused_stack_whose_config_changed_fails_before_any_check(self):
        # A recreate would boot a check container, then fail and keep the paused one.
        code, payload, _, _ = self._boot(
            state="paused", changed=["amplify.jsonc"]
        )
        self.assertEqual(code, 255)
        self.assertIn("paused", payload["error"]["message"])
        self.changed_files.assert_not_called()
        self.config_check.assert_not_called()

    def test_a_stack_that_never_answers_fails_with_how_to_restart_it(self):
        code, payload, sync, _ = self._boot(poll="timed_out")
        self.assertEqual(
            code, 255, "a stack that does not answer was reported running"
        )
        self.assertEqual(payload["error"]["kind"], "connection_error")
        self.assertIn("http://localhost:3171", payload["error"]["message"])
        self._assert_restart_steps(payload["error"]["resolution"])
        sync.assert_not_called()

    def test_a_stack_that_stops_while_checked_fails_as_a_cold_start_does(self):
        code, payload, sync, _ = self._boot(poll="exited")
        self.assertEqual(code, 255)
        self.assertEqual(payload["error"]["kind"], "stack_exited")
        sync.assert_not_called()

    def test_an_answering_stack_is_used_as_it_is(self):
        code, payload, sync, poll_stack = self._boot()
        self.assertEqual(code, 0, payload)
        sync.assert_called_once()
        # Polled on the port the stack runs on, waiting as long as a cold start does.
        poll_stack.assert_called_once()
        self.assertEqual(poll_stack.call_args.args[0], 3171)
        self.assertEqual(
            poll_stack.call_args.args[3], run_mod.STARTUP_TIMEOUT_SECONDS
        )


class TestLocalGui(_ChdirTmp):
    """run publishes the image's local GUI on host loopback and records its URL."""

    def _cold_boot(self, cfg, free_port=54324):
        """Drive a cold _boot_backend with Docker mocked; return (data, docker-run argv, out)."""
        out = Output(json_mode=True)
        captured = {}

        def fake_run(argv, **kwargs):
            if argv[:2] == ["docker", "run"]:
                captured["argv"] = argv
            return _Proc(returncode=0)

        with (
            patch.object(run_mod, "_read_config", return_value=cfg),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=False),
            patch.object(
                run_mod,
                "_find_free_port",
                side_effect=lambda p, avoid=(): free_port
                if p == run_mod.LOCAL_GUI_PORT
                else p,
            ) as ffp,
            patch.object(run_mod, "ensure_db_password", return_value="pw"),
            patch.object(
                run_mod,
                "_resolve_image_uri",
                return_value="reg/amplify-local:latest-arm64",
            ),
            patch.object(run_mod, "_verified_pull", return_value=_PULLED),
            patch.object(run_mod, "start_mailpit", return_value=("net", None)),
            patch.object(run_mod, "config_labels", return_value=[]),
            patch.object(run_mod, "config_fingerprint", return_value="fp"),
            patch.object(run_mod, "_wait_healthy", return_value=True),
            patch.object(run_mod, "_sync_migrations", return_value=({}, [])),
            patch.object(run_mod.subprocess, "run", side_effect=fake_run),
            patch.object(out, "success") as success,
        ):
            data = run_mod._boot_backend(_MigArgs(), out)
        self.ffp = ffp
        return data, captured["argv"], success

    def _published(self, argv):
        return [argv[i + 1] for i, a in enumerate(argv) if a == "-p"]

    def test_publishes_gui_on_loopback_only(self):
        _, argv, _ = self._cold_boot({"project": {"name": "demo"}})
        published = self._published(argv)
        self.assertIn("127.0.0.1:54324:54323", published)
        # Every published port is loopback-bound: the GUI serves unauthenticated SQL.
        self.assertTrue(
            all(p.startswith("127.0.0.1:") for p in published), published
        )
        # The image binds the GUI on every container interface, so the publish reaches it.
        envs = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
        self.assertIn("LOCAL_GUI_BIND=0.0.0.0", envs)

    def test_reports_the_image_it_runs_by_digest(self):
        data, _, _ = self._cold_boot({"project": {"name": "demo"}})
        self.assertEqual(data["image"], _PINNED)
        with open(os.path.join(self._tmp.name, "amplify.local.json")) as f:
            self.assertEqual(json.load(f)["local"]["image"], _PINNED)

    def test_scans_from_the_gui_default_port(self):
        self._cold_boot({"project": {"name": "demo"}})
        self.assertIn(
            run_mod.LOCAL_GUI_PORT,
            [c.args[0] for c in self.ffp.call_args_list],
        )

    def test_reports_and_records_gui_url(self):
        data, _, success = self._cold_boot({"project": {"name": "demo"}})
        self.assertEqual(data["gui_url"], "http://localhost:54324")
        steps = success.call_args.kwargs["next_steps"]
        self.assertTrue(
            any(
                "http://localhost:54324" in s and "local console" in s
                for s in steps
            ),
            steps,
        )
        with open(os.path.join(self._tmp.name, "amplify.local.json")) as f:
            local = json.load(f)["local"]
        self.assertEqual(local["gui_url"], "http://localhost:54324")
        self.assertEqual(local["gui_port"], 54324)

    def test_next_steps_reach_the_database_through_db_connect_without_internal_names(
        self,
    ):
        _, _, success = self._cold_boot({"project": {"name": "demo"}})
        steps = success.call_args.kwargs["next_steps"]
        self.assertTrue(
            any(
                s.startswith("aws amplifygen3 local db connect") for s in steps
            ),
            steps,
        )

    def test_reports_the_publishable_key_and_how_to_call_the_data_api(self):
        data, _, success = self._cold_boot({"project": {"name": "demo"}})
        self.assertEqual(data["publishable_key"], "hpk_v1.local")
        steps = success.call_args.kwargs["next_steps"]
        rest = f'{data["endpoint"]}/rest/<table>'
        self.assertIn(
            f'curl -H "apikey: hpk_v1.local" "{rest}"  # anon (RLS applies)',
            steps,
        )
        signed = [s for s in steps if "--aws-sigv4" in s]
        self.assertEqual(len(signed), 1, steps)
        self.assertIn(rest, signed[0])
        self.assertIn("service_role", signed[0])

    def test_a_terminal_prints_only_local_status_as_the_next_step(self):
        # The links block has the GUI, endpoint and database.
        _, _, success = self._cold_boot({"project": {"name": "demo"}})
        self.assertEqual(
            format_next_steps(success.call_args.kwargs["next_steps"]),
            [
                "Next:",
                "  Check the local stack:",
                "    aws amplifygen3 local status",
            ],
        )

    def test_recorded_gui_port_is_reused(self):
        cfg = {"project": {"name": "demo"}, "local": {"gui_port": 54400}}
        _, argv, _ = self._cold_boot(cfg)
        self.assertIn("127.0.0.1:54400:54323", self._published(argv))
        self.assertNotIn(
            run_mod.LOCAL_GUI_PORT,
            [c.args[0] for c in self.ffp.call_args_list],
        )

    def test_write_local_config_merges_gui_fields(self):
        self._write(
            "amplify.local.json", json.dumps({"project": {"name": "demo"}})
        )
        run_mod._write_local_config(
            3001,
            5433,
            54323,
            _PINNED,
            "postgresql://amplify_admin@localhost:5433/amplify",
        )
        with open(os.path.join(self._tmp.name, "amplify.local.json")) as f:
            doc = json.load(f)
        self.assertEqual(doc["project"], {"name": "demo"})
        self.assertEqual(doc["local"]["gui_url"], "http://localhost:54323")
        self.assertEqual(doc["local"]["gui_port"], 54323)
        self.assertEqual(doc["local"]["image"], _PINNED)

    def _already_running(self, local):
        cfg = {"project": {"name": "demo"}, "local": local}
        with (
            patch.object(run_mod, "_read_config", return_value=cfg),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=True),
            patch.object(run_mod, "changed_config_files", return_value=[]),
            patch.object(run_mod, "container_status", return_value="running"),
            patch.object(
                run_mod, "_poll_stack", return_value=run_mod._HEALTHY
            ),
            patch.object(run_mod, "_sync_migrations", return_value=({}, [])),
        ):
            return run_mod._boot_backend(_MigArgs(), Output(json_mode=True))

    def test_already_running_reports_recorded_gui_url(self):
        data = self._already_running(
            {
                "endpoint": "http://localhost:3001",
                "gui_url": "http://localhost:54330",
            }
        )
        self.assertEqual(data["gui_url"], "http://localhost:54330")

    def test_already_running_reports_the_publishable_key_and_data_api_calls(
        self,
    ):
        cfg = {
            "project": {"name": "demo"},
            "local": {"endpoint": "http://localhost:3001"},
        }
        out = Output(json_mode=True)
        with (
            patch.object(run_mod, "_read_config", return_value=cfg),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=True),
            patch.object(run_mod, "changed_config_files", return_value=[]),
            patch.object(run_mod, "container_status", return_value="running"),
            patch.object(
                run_mod, "_poll_stack", return_value=run_mod._HEALTHY
            ),
            patch.object(run_mod, "_sync_migrations", return_value=({}, [])),
            patch.object(out, "success") as success,
        ):
            data = run_mod._boot_backend(_MigArgs(), out)
        self.assertEqual(data["publishable_key"], "hpk_v1.local")
        steps = success.call_args.kwargs["next_steps"]
        self.assertTrue(
            any(
                "--aws-sigv4" in s and "http://localhost:3001/rest/" in s
                for s in steps
            ),
            steps,
        )
        # A terminal ends with `local status` (after the mail catcher's restart
        # steps, as it is not running here); JSON never had it here.
        self.assertEqual(
            format_next_steps(steps)[-2:],
            [
                "  Check the local stack:",
                "    aws amplifygen3 local status",
            ],
        )
        self.assertNotIn(
            "aws amplifygen3 local status", json_next_steps(steps)
        )

    def test_already_running_prints_only_local_status_when_mail_runs(self):
        cfg = {
            "project": {"name": "demo"},
            "local": {"endpoint": "http://localhost:3001"},
        }
        out = Output(json_mode=True)
        with (
            patch.object(run_mod, "_read_config", return_value=cfg),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=True),
            patch.object(run_mod, "changed_config_files", return_value=[]),
            patch.object(run_mod, "container_status", return_value="running"),
            patch.object(
                run_mod, "_poll_stack", return_value=run_mod._HEALTHY
            ),
            patch.object(
                run_mod,
                "mail_status",
                return_value={
                    "status": "running",
                    "ui": "http://localhost:8025",
                },
            ),
            patch.object(run_mod, "_sync_migrations", return_value=({}, [])),
            patch.object(out, "success") as success,
        ):
            run_mod._boot_backend(_MigArgs(), out)
        self.assertEqual(
            format_next_steps(success.call_args.kwargs["next_steps"]),
            [
                "Next:",
                "  Check the local stack:",
                "    aws amplifygen3 local status",
            ],
        )

    def test_already_running_without_recorded_gui_omits_it(self):
        # A stack recorded before the GUI was published has no gui_url.
        data = self._already_running({"endpoint": "http://localhost:3001"})
        self.assertNotIn("gui_url", data)


class TestRebuildNeedsTheRegistry(_ChdirTmp):
    """A --rebuild whose verified pull fails stops; it never boots an older cached image."""

    def test_a_failed_rebuild_pull_is_an_error_not_a_cached_image(self):
        # Setup: an older verified digest is still cached.
        args = _MigArgs()
        args.rebuild = True
        with (
            patch.object(
                run_mod,
                "_read_config",
                return_value={"project": {"name": "demo"}},
            ),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=False),
            patch.object(run_mod, "ensure_db_password", return_value="pw"),
            patch.object(
                run_mod,
                "_resolve_image_uri",
                return_value=TestGuiHostFacts.IMAGE,
            ),
            patch.object(run_mod, "_verified_pull", return_value=None),
            patch.object(
                run_mod, "_cached_verified_image", return_value=_PINNED
            ) as cached,
        ):
            # Call + Verify
            with self.assertRaises(LocalCommandExit):
                run_mod._boot_backend(args, Output(json_mode=True))
        cached.assert_not_called()


class TestUnverifiedOfflineRun(_ChdirTmp):
    """Unverified and offline, only a digest-pinned reference runs from the cache."""

    def _boot(self, resolved, out=None):
        with (
            patch.object(
                run_mod,
                "_read_config",
                return_value={"project": {"name": "demo"}},
            ),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=False),
            patch.object(run_mod, "ensure_db_password", return_value="pw"),
            patch.object(run_mod, "verify_signatures", return_value=False),
            patch.object(run_mod, "_resolve_image_uri", return_value=resolved),
            patch.object(run_mod, "_verified_pull", return_value=None),
            patch.object(run_mod, "_image_exists", return_value=True),
            patch.object(run_mod, "_cached_verified_image", return_value=None),
            patch.object(run_mod, "ensure_mailpit_network"),
            patch.object(
                run_mod, "start_mailpit", side_effect=RuntimeError("booted")
            ) as mailpit,
        ):
            try:
                run_mod._boot_backend(
                    _MigArgs(), out or Output(json_mode=True)
                )
            except RuntimeError:
                pass
        return mailpit

    def test_a_digest_pinned_reference_runs_from_the_cache(self):
        mailpit = self._boot(_PINNED)
        self.assertTrue(mailpit.called)

    def test_a_tag_never_runs_from_the_cache(self):
        with self.assertRaises(LocalCommandExit):
            self._boot(TestGuiHostFacts.IMAGE)

    def test_a_refused_tag_says_how_to_pin_it_by_digest(self):
        out = MagicMock()
        self._boot(TestGuiHostFacts.IMAGE, out)
        code, _ = out.error.call_args[0]
        self.assertEqual(code, "pull_failed")
        self.assertIn(
            "AWS_AMPLIFY_LOCAL_IMAGE", out.error.call_args[1]["resolution"]
        )


class TestVerifiedOfflineRun(_ChdirTmp):
    """When the registry cannot be read, a tag runs only the digest it named when last verified."""

    RESOLVED = f"{run_mod._image.PUBLIC_IMAGE_REPOSITORY}:current"

    def _boot(self, cached, out, version="1.1.0"):
        with (
            patch.object(
                run_mod,
                "_read_config",
                return_value={"project": {"name": "demo"}},
            ),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=False),
            patch.object(run_mod, "ensure_db_password", return_value="pw"),
            patch.object(
                run_mod, "_resolve_image_uri", return_value=self.RESOLVED
            ),
            patch.object(run_mod, "_verified_pull", return_value=None),
            patch.object(
                run_mod._image, "recorded_version", return_value=version
            ),
            patch.object(
                run_mod, "_cached_verified_image", return_value=cached
            ) as lookup,
            patch.object(run_mod, "_mailpit_for", return_value="mailpit"),
            patch.object(run_mod, "ensure_mailpit_network"),
            patch.object(
                run_mod, "start_mailpit", side_effect=RuntimeError("booted")
            ) as mailpit,
        ):
            try:
                run_mod._boot_backend(_MigArgs(), out)
            except RuntimeError:
                pass
        return lookup, mailpit

    def test_the_tags_last_verified_digest_runs_with_a_warning(self):
        out = MagicMock()
        ref = f"{run_mod._image.PUBLIC_IMAGE_REPOSITORY}@sha256:" + "ab" * 32
        lookup, mailpit = self._boot((ref, 2 * 86400), out)
        self.assertEqual(
            lookup.call_args.args,
            ("current", run_mod._image.PUBLIC_IMAGE_REPOSITORY),
        )
        self.assertTrue(mailpit.called)
        warning = " ".join(c.args[0] for c in out.warn.call_args_list)
        self.assertIn(ref, warning)
        self.assertIn("2 days ago", warning)

    def test_nothing_runs_without_a_recent_verified_digest(self):
        out = MagicMock()
        self._boot(None, out)
        code, message = out.error.call_args[0]
        self.assertEqual(code, "pull_failed")
        self.assertIn("7 days", message)

    REF = f"{run_mod._image.PUBLIC_IMAGE_REPOSITORY}@sha256:" + "cd" * 32

    def test_a_cached_release_older_than_the_minimum_is_refused_offline(self):
        out = MagicMock()
        out.error.side_effect = LocalCommandExit(1)
        with self.assertRaises(LocalCommandExit):
            self._boot((self.REF, 3600), out, version="1.0.6")
        code, message = out.error.call_args[0]
        self.assertEqual(code, "image_too_old")
        self.assertIn("1.0.6", message)

    def test_a_cached_release_with_no_recorded_version_is_refused_offline(
        self,
    ):
        # A digest recorded with no version may be a release before the minimum.
        out = MagicMock()
        out.error.side_effect = LocalCommandExit(1)
        with self.assertRaises(LocalCommandExit):
            self._boot((self.REF, 3600), out, version=None)
        code, message = out.error.call_args[0]
        self.assertEqual(code, "pull_failed")
        self.assertIn("records no release version", message)


class TestGuiHostFacts(_ChdirTmp):
    """run passes the local GUI host-side facts and mounts migrations/ read-only."""

    IMAGE = (
        "123456789.dkr.ecr.us-east-1.amazonaws.com/amplify-local:latest-arm64"
    )

    def _cold_boot(
        self,
        mailpit_ui_port=8025,
        docker=True,
        secrets=False,
        mailpit_error=None,
        mailpit_pull_error=None,
        out=None,
    ):
        """Drive a cold _boot_backend with Docker mocked; return the docker-run argv.

        With `mailpit_pull_error`, the real start_mailpit runs instead of a stub, against a
        runtime that has no Mailpit image and fails every Mailpit pull with that output;
        `mailpit_pull_kwargs` records how each pull was run. `out` defaults to JSON mode."""
        from awscli.customizations.amplifygen3.local import _shared

        captured = {}
        self.mailpit_pulls = []
        self.mailpit_pull_kwargs = []

        def fake_run(argv, **kwargs):
            mailpit = any("amplify-local-mailpit" in a for a in argv)
            if (
                mailpit_pull_error is not None
                and mailpit
                and argv[1:3] == ["image", "inspect"]
            ):
                return _Proc(returncode=1)
            if (
                mailpit_pull_error is not None
                and mailpit
                and argv[1] == "pull"
            ):
                self.mailpit_pulls.append(argv)
                self.mailpit_pull_kwargs.append(kwargs)
                return _Proc(returncode=1, stderr=mailpit_pull_error)
            if argv[:2] == ["docker", "run"] and not mailpit:
                captured["argv"] = argv
            return _Proc(returncode=0)

        if mailpit_pull_error is None:
            mailpit_patch = patch.object(
                run_mod,
                "start_mailpit",
                return_value=("net", mailpit_ui_port),
                side_effect=mailpit_error,
            )
        else:
            # The real start_mailpit, so there is no call of a stub to record. The pinned
            # Mailpit image, whatever AWS_AMPLIFY_MAILPIT_IMAGE says, so fake_run recognises it.
            mailpit_patch = patch.multiple(
                _shared,
                runtime_path=MagicMock(return_value="/usr/bin/docker"),
                MAILPIT_IMAGE_OVERRIDE=None,
            )

        # `local run` runs only beside an amplify.jsonc; the console shows its name.
        if not Path("amplify.jsonc").exists():
            Path("amplify.jsonc").write_text(
                '{"name": "demo", "backend": {}}\n'
            )
        with (
            patch.object(
                run_mod,
                "_read_config",
                return_value={"project": {"name": "demo"}},
            ),
            patch.object(run_mod, "check_auth_config"),
            patch.object(
                run_mod, "check_client_secrets", return_value=secrets
            ),
            patch.object(
                run_mod,
                "require_runtime_answers",
                side_effect=None if docker else LocalCommandExit(1),
            ),
            patch.object(run_mod, "_container_running", return_value=False),
            patch.object(
                run_mod, "_find_free_port", side_effect=lambda p, avoid=(): p
            ),
            patch.object(run_mod, "ensure_db_password", return_value="pw"),
            patch.object(
                run_mod, "_resolve_image_uri", return_value=self.IMAGE
            ),
            patch.object(run_mod, "_verified_pull", return_value=_PULLED),
            mailpit_patch as mailpit,
            patch.object(_shared, "MAILPIT_RETRY_DELAY_SECONDS", 0),
            patch.object(
                run_mod, "_host_arch_tag", return_value="latest-arm64"
            ),
            patch.object(run_mod, "_wait_healthy", return_value=True),
            patch.object(run_mod, "_sync_migrations", return_value=({}, [])),
            patch.object(run_mod.subprocess, "run", side_effect=fake_run),
            patch.object(Output, "warn") as warn,
        ):
            run_mod._boot_backend(_MigArgs(), out or Output(json_mode=True))
        self.mailpit_call = (
            mailpit.call_args if mailpit_pull_error is None else None
        )
        self.warnings = [c.args[0] for c in warn.call_args_list]
        return captured["argv"]

    def test_runs_the_pinned_image_and_mailpit_from_its_registry(self):
        from awscli.customizations.amplifygen3.local import _shared

        with patch.object(_shared, "MAILPIT_IMAGE_OVERRIDE", None):
            argv = self._cold_boot()
        self.assertEqual(argv[-1], _PINNED)
        self.assertEqual(
            self.mailpit_call.args[1],
            "111122223333.dkr.ecr.us-east-1.amazonaws.com/amplify-local-mailpit:latest-arm64",
        )

    def _flag_values(self, argv, flag):
        return [argv[i + 1] for i, a in enumerate(argv) if a == flag]

    def _project_dir(self):
        # The working directory as run sees it: on Windows the temp folder
        # can be a short 8.3 name (RUNNER~1) that realpath would expand.
        return str(Path.cwd())

    def test_passes_host_facts(self):
        argv = self._cold_boot()
        env = self._flag_values(argv, "-e")
        for expected in [
            "AWS_AMPLIFY_APP_NAME=demo",
            "AWS_AMPLIFY_CONTAINER_NAME=amplify_demo",
            "AWS_AMPLIFY_HOST_DB_PORT=5432",
            f"AWS_AMPLIFY_HOST_APP_DIR={self._project_dir()}",
            "AWS_AMPLIFY_LOCAL_IMAGE_TAG=latest-arm64",
            "AWS_AMPLIFY_MAILPIT_URL=http://localhost:8025",
        ]:
            self.assertIn(expected, env)
        # None of the facts may carry the registry, which names the account.
        self.assertFalse(
            any("123456789" in e or "dkr.ecr" in e for e in env), env
        )

    def test_host_facts_stay_out_of_the_fingerprint(self):
        # So an upgraded CLI alone does not restart a running stack.
        os.mkdir("migrations")
        argv = self._cold_boot()
        labels = self._flag_values(argv, "--label")
        self.assertEqual(
            labels, run_mod.config_labels(run_mod.config_fingerprint())[1::2]
        )

    def test_omits_mailpit_url_when_mailpit_did_not_start(self):
        argv = self._cold_boot(
            mailpit_error=MailpitStartError(
                "could not pull reg/amplify-local-mailpit: TLS timeout"
            )
        )
        self.assertFalse(any("MAILPIT_URL=" in a for a in argv))
        self.assertIn("AWS_AMPLIFY_APP_NAME=demo", argv)
        # The runtime still joins the shared network, and the warning says why.
        self.assertEqual(
            self._flag_values(argv, "--network"), ["amplify_demo_net"]
        )
        (warning,) = [w for w in self.warnings if "Mailpit" in w]
        self.assertIn(
            "did not start (could not pull reg/amplify-local-mailpit: TLS timeout)",
            warning,
        )
        self.assertIn(
            "'aws amplifygen3 local stop', then 'aws amplifygen3 local run'",
            warning,
        )

    def test_a_refused_mailpit_pull_is_not_retried_and_says_a_retry_will_not_fix_it(
        self,
    ):
        argv = self._cold_boot(mailpit_pull_error=_REFUSED_PULL)
        # The backend still starts: Mailpit is a dev convenience.
        self.assertIn("AWS_AMPLIFY_APP_NAME=demo", argv)
        (warning,) = [w for w in self.warnings if "Mailpit" in w]
        self.assertNotIn("local stop", warning)
        self.assertIn("refused the pull", warning)
        self.assertIn(
            "is not authorized to perform: ecr:BatchGetImage", warning
        )
        self.assertEqual(len(self.mailpit_pulls), 1)

    def test_on_a_terminal_the_mailpit_pull_shows_the_runtime_progress(self):
        # A cold run pulls Mailpit after the backend image. The runtime's progress
        # shows, and its error output is read too, so a refusal is told apart.
        shown = io.StringIO()
        with (
            patch.object(_progress, "progress_enabled", return_value=True),
            redirect_stdout(shown),
        ):
            argv = self._cold_boot(
                mailpit_pull_error=_REFUSED_PULL,
                out=Output(json_mode=False, grouped=True),
            )
        self.assertIn("AWS_AMPLIFY_APP_NAME=demo", argv)
        self.assertIn("Pulling the Mailpit image...", shown.getvalue())
        (kwargs,) = self.mailpit_pull_kwargs
        self.assertFalse(kwargs.get("capture_output"))
        self.assertIsNone(kwargs.get("stdout"))
        self.assertEqual(kwargs.get("stderr"), subprocess.PIPE)
        (warning,) = (w for w in self.warnings if "Mailpit" in w)
        self.assertIn("refused the pull", warning)

    def test_mounts_existing_migrations_read_only(self):
        os.mkdir("migrations")
        self._write("migrations/20260101000000_init.sql", "select 1;")
        argv = self._cold_boot()
        mount = f"{os.path.join(self._project_dir(), 'migrations')}:/app/migrations:ro"
        self.assertIn(mount, self._flag_values(argv, "-v"))
        self.assertIn("AWS_AMPLIFY_MIGRATIONS_DIR=/app/migrations", argv)
        with open("migrations/20260101000000_init.sql") as f:
            self.assertEqual(f.read(), "select 1;")

    def test_the_auth_secret_is_version_2_only(self):
        argv = self._cold_boot()
        self.assertIn(
            f"AUTH_SECRETS={run_mod.LOCAL_AUTH_SECRETS}",
            self._flag_values(argv, "-e"),
        )
        [current] = json.loads(run_mod.LOCAL_AUTH_SECRETS)["secrets"]
        # Version 2 signs and seals.
        self.assertEqual(current["version"], 2)

    def test_creates_a_missing_migrations_folder_and_mounts_it(self):
        argv = self._cold_boot()
        self.assertTrue(os.path.isdir("migrations"))
        mount = f"{os.path.join(self._project_dir(), 'migrations')}:/app/migrations:ro"
        self.assertIn(mount, self._flag_values(argv, "-v"))

    def test_mounts_an_existing_email_templates_folder_read_only(self):
        os.mkdir("email-templates")
        self._write(
            "email-templates/verification.html",
            "<a href=\"{{confirmationUrl}}\">Verify</a>",
        )
        argv = self._cold_boot()
        mount = f"{os.path.join(self._project_dir(), 'email-templates')}:/app/email-templates:ro"
        self.assertIn(mount, self._flag_values(argv, "-v"))
        self.assertIn(
            "AWS_AMPLIFY_EMAIL_TEMPLATES_PATH=/app/email-templates", argv
        )

    def test_without_an_email_templates_folder_mounts_none_and_creates_none(
        self,
    ):
        argv = self._cold_boot()
        self.assertFalse(any("/app/email-templates" in a for a in argv))
        self.assertFalse(
            any(
                a.startswith("AWS_AMPLIFY_EMAIL_TEMPLATES_PATH=") for a in argv
            )
        )
        self.assertFalse(os.path.exists("email-templates"))

    def test_skips_the_migrations_mount_when_migrations_is_a_file(self):
        self._write("migrations", "not a folder")
        argv = self._cold_boot()
        self.assertFalse(any("/app/migrations" in a for a in argv))
        with open("migrations") as f:
            self.assertEqual(f.read(), "not a folder")

    def test_creates_no_migrations_folder_without_docker(self):
        with self.assertRaises(LocalCommandExit):
            self._cold_boot(docker=False)
        self.assertFalse(os.path.exists("migrations"))

    def test_image_tag_drops_the_registry(self):
        for image, tag in [
            (
                "123456789.dkr.ecr.us-east-1.amazonaws.com/amplify-local:latest-amd64",
                "latest-amd64",
            ),
            ("localhost:5000/amplify-local:dev", "dev"),
            ("amplify-local@sha256:abc123", "sha256:abc123"),
            (
                "123456789.dkr.ecr.us-east-1.amazonaws.com/amplify-local",
                "latest",
            ),
        ]:
            with self.subTest(image=image):
                self.assertEqual(run_mod._image_tag(image), tag)

    # --- What run says about the mail catcher -------------------------------

    def _boot_data(self, auth_config=None, **kwargs):
        """Cold-boot as `_cold_boot` does, with `auth_config` (a dict, or raw text) as
        the project's backend.auth, or none; return the `data` of run's last JSON
        line. Signatures are not verified, so a host without notation adds no warning."""
        if auth_config is None:
            Path("amplify.jsonc").unlink(missing_ok=True)
        else:
            _write_backend_auth(
                auth_config
                if isinstance(auth_config, str)
                else json.dumps(auth_config)
            )
        with (
            patch.object(run_mod, "verify_signatures", return_value=False),
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            self._cold_boot(**kwargs)
        return json.loads(stdout.getvalue().splitlines()[-1])["data"]

    @staticmethod
    def _no_mailpit():
        return MailpitStartError(
            "could not pull reg/amplify-local-mailpit: TLS timeout"
        )

    def test_a_missing_mail_catcher_warns_what_breaks_when_sign_in_needs_email(
        self,
    ):
        data = self._boot_data(
            {
                "emailAndPassword": {
                    "enabled": True,
                    "requireEmailVerification": True,
                }
            },
            mailpit_error=self._no_mailpit(),
        )
        needs = [
            w
            for w in self.warnings
            if "emailAndPassword.requireEmailVerification" in w
        ]
        self.assertEqual(
            len(needs), 1, f"no warning names the setting: {self.warnings}"
        )
        self.assertIn("cannot sign in", needs[0])
        self.assertEqual(
            data.get("mail"),
            {
                "status": "not running",
                "reason": "could not pull reg/amplify-local-mailpit: TLS timeout",
                "required_by": ["emailAndPassword.requireEmailVerification"],
            },
        )
        # Still non-fatal: the backend is up, and the did-not-start warning is unchanged.
        self.assertEqual(data["endpoint"], "http://localhost:3001")
        self.assertEqual(len(self.warnings), 2)
        self.assertIn(
            "Mailpit mail-catcher did not start (could not pull",
            self.warnings[0],
        )

    def test_a_custom_smtp_server_needs_no_mail_catcher(self):
        data = self._boot_data(
            {
                "emailAndPassword": {
                    "enabled": True,
                    "requireEmailVerification": True,
                },
                "platform": {
                    "customEmail": {
                        "smtp": {
                            "host": "smtp.example.com",
                            "port": 587,
                            "username": "${env:SMTP_USERNAME}",
                            "password": "${env:SMTP_PASSWORD}",
                            "from": "hello@example.com",
                        }
                    }
                },
            },
            mailpit_error=self._no_mailpit(),
        )
        self.assertEqual(data.get("mail", {}).get("required_by"), [])
        (warning,) = self.warnings
        self.assertIn("Mailpit mail-catcher did not start", warning)

    def test_only_settings_that_put_email_on_sign_up_or_sign_in_are_named(
        self,
    ):
        cases = [
            (
                {"plugins": {"magicLink": {"enabled": True}}},
                ["plugins.magicLink.enabled"],
                "magic link",
            ),
            (
                {"plugins": {"emailOtp": {"enabled": True}}},
                ["plugins.emailOtp.enabled"],
                "email code",
            ),
            (
                {
                    "plugins": {
                        "twoFactor": {
                            "enabled": True,
                            "otp": {"enabled": True},
                        }
                    }
                },
                ["plugins.twoFactor.otp.enabled"],
                "authenticator app",
            ),
            (
                {
                    "emailAndPassword": {
                        "enabled": True,
                        "requireEmailVerification": True,
                    },
                    "plugins": {
                        "magicLink": {"enabled": True},
                        "emailOtp": {"enabled": True},
                        "twoFactor": {
                            "enabled": True,
                            "otp": {"enabled": True},
                        },
                    },
                },
                [
                    "emailAndPassword.requireEmailVerification",
                    "plugins.magicLink.enabled",
                    "plugins.emailOtp.enabled",
                    "plugins.twoFactor.otp.enabled",
                ],
                "magic link",
            ),
            # TOTP needs no email; the OTP factor is off while the plugin is.
            ({"plugins": {"twoFactor": {"enabled": True}}}, [], None),
            ({"plugins": {"twoFactor": {"otp": {"enabled": True}}}}, [], None),
            # Required verification applies only while password sign-in is on.
            (
                {"emailAndPassword": {"requireEmailVerification": True}},
                [],
                None,
            ),
            # A sign-up email that blocks nothing.
            (
                {
                    "emailAndPassword": {"enabled": True},
                    "emailVerification": {"sendOnSignUp": True},
                },
                [],
                None,
            ),
            ({"plugins": {"magicLink": {"enabled": False}}}, [], None),
            # A file the auth server would refuse adds nothing here.
            ("{ not json", [], None),
            ({"plugins": "magicLink"}, [], None),
        ]
        for config, required_by, phrase in cases:
            with self.subTest(config=config):
                data = self._boot_data(
                    config, mailpit_error=self._no_mailpit()
                )
                self.assertEqual(
                    data.get("mail", {}).get("required_by"), required_by
                )
                self.assertEqual(
                    len(self.warnings), 2 if required_by else 1, self.warnings
                )
                if phrase:
                    self.assertIn(phrase, self.warnings[1])
                    for member in required_by:
                        self.assertIn(member, self.warnings[1])

    def test_an_empty_or_missing_file_is_read_as_the_shipped_default(self):
        # The real default needs no mail, so it is swapped for one that does: the
        # auth server boots the default for an empty or missing file, and so must this.
        from awscli.customizations.amplifygen3.local import _auth_config

        with tempfile.TemporaryDirectory() as assets:
            Path(
                assets, _auth_config.DEFAULT_BACKEND_AUTH_FILENAME
            ).write_text(
                json.dumps(
                    {
                        "emailAndPassword": {
                            "enabled": True,
                            "requireEmailVerification": True,
                        }
                    }
                )
            )
            for config in ({}, None):
                with (
                    self.subTest(config=config),
                    patch.object(_auth_config, "_ASSET_DIR", Path(assets)),
                ):
                    data = self._boot_data(
                        config, mailpit_error=self._no_mailpit()
                    )
                    self.assertEqual(
                        data["mail"]["required_by"],
                        ["emailAndPassword.requireEmailVerification"],
                    )
                    self.assertEqual(len(self.warnings), 2, self.warnings)

    def test_a_running_mail_catcher_is_reported_with_its_ui(self):
        data = self._boot_data(
            {
                "emailAndPassword": {
                    "enabled": True,
                    "requireEmailVerification": True,
                }
            },
        )
        self.assertEqual(
            data.get("mail"),
            {"status": "running", "ui": "http://localhost:8025"},
        )
        self.assertEqual(data["mailpit_ui"], "http://localhost:8025")
        self.assertEqual(self.warnings, [])


class TestRunFrontendBackendEnv(_ChdirTmp):
    """_run_frontend passes the local backend's AMPLIFY_BACKEND_* to the dev server."""

    _BACKEND = {"endpoint": "http://localhost:3001"}

    def setUp(self):
        super().setUp()
        self._write("package.json", "{}")
        env_patch = patch.dict(os.environ, {}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        for name in (
            run_mod.BACKEND_URL_ENV,
            run_mod.BACKEND_PUBLISHABLE_KEY_ENV,
        ):
            for prefix in ("",) + run_mod.PUBLIC_ENV_PREFIXES:
                os.environ.pop(prefix + name, None)

    def _env_passed(self, backend_data):
        with patch.object(run_mod, "subprocess") as sp:
            sp.Popen.return_value = _Proc(returncode=0)
            run_mod._run_frontend(
                _Args(), Output(json_mode=True), backend_data
            )
        return sp.Popen.call_args.kwargs["env"]

    def test_booted_backend_sets_both_variables(self):
        env = self._env_passed(self._BACKEND)
        self.assertEqual(env["AMPLIFY_BACKEND_URL"], "http://localhost:3001")
        self.assertEqual(
            env["AMPLIFY_BACKEND_PUBLISHABLE_KEY"], "hpk_v1.local"
        )

    def test_sets_the_vite_and_next_public_copies(self):
        env = self._env_passed(self._BACKEND)
        for prefix in ("VITE_", "NEXT_PUBLIC_"):
            self.assertEqual(
                env[prefix + "AMPLIFY_BACKEND_URL"], "http://localhost:3001"
            )
            self.assertEqual(
                env[prefix + "AMPLIFY_BACKEND_PUBLISHABLE_KEY"], "hpk_v1.local"
            )

    def test_copies_follow_a_customer_value_unless_set_themselves(self):
        os.environ["AMPLIFY_BACKEND_URL"] = "https://mine.example"
        os.environ["VITE_AMPLIFY_BACKEND_URL"] = "https://vite.example"
        env = self._env_passed(self._BACKEND)
        self.assertEqual(env["VITE_AMPLIFY_BACKEND_URL"], "https://vite.example")
        self.assertEqual(
            env["NEXT_PUBLIC_AMPLIFY_BACKEND_URL"], "https://mine.example"
        )

    def test_inherits_the_callers_environment(self):
        os.environ["SOME_APP_SETTING"] = "1"
        self.assertEqual(
            self._env_passed(self._BACKEND)["SOME_APP_SETTING"], "1"
        )

    def test_customer_values_are_preserved(self):
        os.environ["AMPLIFY_BACKEND_URL"] = "https://mine.example"
        os.environ["AMPLIFY_BACKEND_PUBLISHABLE_KEY"] = "hpk_v1.mine"
        env = self._env_passed(self._BACKEND)
        self.assertEqual(env["AMPLIFY_BACKEND_URL"], "https://mine.example")
        self.assertEqual(env["AMPLIFY_BACKEND_PUBLISHABLE_KEY"], "hpk_v1.mine")

    def test_no_backend_sets_nothing(self):
        for backend_data in (None, {}):
            env = self._env_passed(backend_data)
            for prefix in ("", "VITE_", "NEXT_PUBLIC_"):
                self.assertNotIn(prefix + "AMPLIFY_BACKEND_URL", env)
                self.assertNotIn(prefix + "AMPLIFY_BACKEND_PUBLISHABLE_KEY", env)

    def test_database_url_is_not_set(self):
        os.environ.pop("DATABASE_URL", None)
        self.assertNotIn("DATABASE_URL", self._env_passed(self._BACKEND))


class TestRuntimeAuthConfig(_ChdirTmp):
    """run mounts backend.auth from amplify.jsonc as the auth config file: it is
    already the format (and the ${env:NAME} reference syntax) the runtime reads."""

    IMAGE = TestGuiHostFacts.IMAGE
    _cold_boot = TestGuiHostFacts._cold_boot
    _flag_values = TestGuiHostFacts._flag_values
    _project_dir = TestGuiHostFacts._project_dir

    JSONC = (
        "// Auth config\n"
        "{\n"
        '  "emailAndPassword": { "enabled": true }, /* inline */\n'
        '  "socialProviders": {\n'
        '    "google": {\n'
        '      "clientId": "abc",\n'
        '      "clientSecret": "${env:GOOGLE_SECRET}"\n'
        "    }\n"
        "  },\n"
        '  "note": "not ${env:A} reference // nor a comment"\n'
        "}\n"
    )

    def _boot_with(self, secrets):
        _write_backend_auth(self.JSONC)
        return self._cold_boot(secrets=secrets)

    def test_reads_backend_auth_and_finds_env_refs(self):
        _write_backend_auth(self.JSONC)
        auth = _shared.project_auth_config()
        self.assertEqual(auth["socialProviders"]["google"]["clientId"], "abc")
        self.assertEqual(
            auth["note"], "not ${env:A} reference // nor a comment"
        )
        self.assertEqual(discover_secret_refs(auth), ["GOOGLE_SECRET"])
        self.assertEqual(discover_secret_refs(None), [])

    def test_mounts_the_whole_amplify_jsonc_read_at_backend_auth(self):
        argv = self._boot_with(secrets=False)
        project = os.path.join(self._project_dir(), "amplify.jsonc")
        self.assertIn(
            f"{project}:/app/amplify.jsonc:ro", self._flag_values(argv, "-v")
        )
        env = self._flag_values(argv, "-e")
        self.assertIn("AMPLIFY_CONFIG_PATH=/app/amplify.jsonc", env)
        self.assertIn("AUTH_CONFIG_POINTER=/backend/auth", env)
        # No other name for the same mount.
        self.assertFalse(any(e.startswith("AUTH_CONFIG_PATH=") for e in env))
        # Nothing is generated from it.
        self.assertEqual(
            sorted(p.name for p in Path(".secrets").glob("*.jsonc")), []
        )

    def test_secrets_file_is_the_runtime_env_file(self):
        argv = self._boot_with(secrets=True)
        env = self._flag_values(argv, "-e")
        self.assertIn("ENV_VARIABLES_PATH=/app/env_variables.env", env)
        secrets = str(
            Path(self._project_dir()) / run_mod.CLIENT_SECRETS_ENV_FILENAME
        )
        self.assertIn(
            f"{secrets}:/app/env_variables.env:ro",
            self._flag_values(argv, "-v"),
        )

    def test_no_auth_config_mounts_none(self):
        argv = self._cold_boot()
        self.assertFalse(
            any("AUTH_CONFIG_PATH" in e for e in self._flag_values(argv, "-e"))
        )

    def test_an_empty_backend_auth_is_no_auth_config(self):
        _write_backend_auth("{}")
        self.assertIsNone(_shared.project_auth_config())


class TestWarnUndeployableAppName(_ChdirTmp):
    """local run warns when the name deploy would use is not a valid app name."""

    RULES = (
        'An app name uses only lowercase letters, digits, ".", "_" and "-", starts with a letter '
        'or digit, and is at most 40 characters (pattern ^[a-z0-9][a-z0-9._-]*$).'
    )

    def _warning(self, config=None, project_dir=None):
        base = Path(project_dir or ".")
        if config is not None:
            (base / "amplify.jsonc").write_text(json.dumps(config) + "\n")
        out = MagicMock()
        warn_undeployable_app_name(out, project_dir=project_dir)
        self.assertLessEqual(out.warn.call_count, 1)
        return out.warn.call_args[0][0] if out.warn.called else None

    def test_a_name_with_capitals_gets_the_rules_and_a_valid_name(self):
        self.assertEqual(
            self._warning({"name": "PayPal", "backend": {}}),
            f'App name "PayPal" is not valid. {self.RULES} '
            'Try "paypal": set "name" in amplify.jsonc.',
        )

    def test_the_rules_come_from_the_check_itself(self):
        from awscli.customizations.amplifygen3.app.utils import (
            APP_NAME_MAX_LENGTH,
            APP_NAME_PATTERN,
        )

        warning = self._warning({"name": "PayPal"})
        self.assertIn(f"at most {APP_NAME_MAX_LENGTH} characters", warning)
        self.assertIn(f"(pattern {APP_NAME_PATTERN.pattern})", warning)

    def test_the_warning_does_not_talk_about_deploy(self):
        self.assertNotIn("deploy", self._warning({"name": "PayPal"}))

    def test_a_display_name_gets_a_slug(self):
        warning = self._warning({"name": "Ms. Rivera's Conferences"})
        self.assertIn(
            'Try "ms.-rivera-s-conferences": set "name" in amplify.jsonc.',
            warning,
        )

    def test_a_name_over_the_length_cap_gets_every_rule_and_a_shortened_name(
        self,
    ):
        self.assertEqual(
            self._warning({"name": "a" * 41}),
            f'App name "{"a" * 41}" is not valid. {self.RULES} '
            f'Try "{"a" * 40}": set "name" in amplify.jsonc.',
        )

    def test_a_name_with_no_valid_form_asks_for_one(self):
        self.assertEqual(
            self._warning({"name": "---"}),
            f'App name "---" is not valid. {self.RULES} '
            'Choose one and set it as "name" in amplify.jsonc.',
        )

    def test_a_valid_name_does_not_warn(self):
        self.assertIsNone(self._warning({"name": "aws-security"}))

    def test_with_no_name_it_checks_the_package_json_name_and_says_so(self):
        Path("package.json").write_text(json.dumps({"name": "@org/MyApp"}))
        self.assertTrue(
            self._warning({"backend": {}}).startswith(
                'App name "MyApp" (package.json\'s name; amplify.jsonc sets no name) is not valid.'
            )
        )

    def test_with_no_name_or_package_json_it_checks_the_directory_name_and_says_so(
        self,
    ):
        Path("My Project").mkdir()
        warning = self._warning({"backend": {}}, project_dir="My Project")
        self.assertTrue(
            warning.startswith(
                'App name "My Project" (the directory\'s name; amplify.jsonc sets no name) is not valid.'
            )
        )
        self.assertIn(
            'Try "my-project": set "name" in amplify.jsonc.', warning
        )

    def test_a_valid_fallback_name_does_not_warn(self):
        Path("package.json").write_text(json.dumps({"name": "my-app"}))
        self.assertIsNone(self._warning({"backend": {}}))

    def test_local_run_warns_and_still_boots(self):
        Path("amplify.jsonc").write_text(
            json.dumps({"name": "PayPal", "backend": {}}) + "\n"
        )
        with patch.object(Output, "warn") as warn:
            _, argv, _ = TestLocalGui._cold_boot(
                self, {"project": {"name": "demo"}}
            )
        self.assertTrue(
            any(
                'App name "PayPal" is not valid' in c.args[0]
                for c in warn.call_args_list
            )
        )
        self.assertEqual(argv[:2], ["docker", "run"])


class TestValidateAuthConfig(_ChdirTmp):
    """validate_auth_config reports JSONC problems instead of raising."""

    def _problems(self, text):
        Path("backend-auth.jsonc").write_text(text)
        return validate_auth_config(Path("backend-auth.jsonc"))

    def test_shipped_default_is_valid(self):
        self.assertEqual(self._problems(default_auth_config()), [])

    def test_empty_or_comment_only_is_no_config(self):
        self.assertEqual(self._problems("// nothing here\n/* at all */\n"), [])
        self.assertEqual(load_auth_config(Path("backend-auth.jsonc")), {})

    def test_unterminated_block_comment(self):
        problems = self._problems('{ "appName": "abc" /* oops\n}')
        self.assertEqual(len(problems), 1)
        self.assertIn("unterminated block comment", problems[0])

    def test_syntax_error(self):
        self.assertIn("not valid JSONC", self._problems('{ "appName": }')[0])

    def test_trailing_comma_is_refused_as_the_backend_refuses_it(self):
        # amplify.jsonc tolerates trailing commas; the auth server and the service
        # do not, so local validation must not either.
        self.assertIn(
            "not valid JSONC", self._problems('{ "appName": "abc", }')[0]
        )

    def test_non_object_top_level(self):
        self.assertIn("expected a JSON object", self._problems("[1, 2]")[0])

    def test_passkey_origins_across_hosts_need_rp_id(self):
        problems = self._problems(
            json.dumps(
                {
                    "trustedOrigins": [
                        "https://a.example.com",
                        "https://b.example.org",
                    ],
                    "plugins": {"passkey": {"enabled": True}},
                }
            )
        )
        self.assertTrue(
            any("plugins.passkey.rpId is required" in p for p in problems)
        )


_ORIGINS_3001 = [
    "http://localhost:3001",
    "http://127.0.0.1:3001",
    "https://localhost:3001",
    "https://127.0.0.1:3001",
]


class TestPlanFrontend(_ChdirTmp):
    """run plans the dev server's port before the backend boots, and keeps it."""

    def setUp(self):
        super().setUp()
        env_patch = patch.dict(os.environ, {}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop(run_mod.FRONTEND_PORT_ENV, None)

    def _package(self, dev="next dev"):
        self._write("package.json", json.dumps({"scripts": {"dev": dev}}))

    def _plan(self, busy=(), run_backend=True, args=None, out=None):
        with patch.object(
            run_mod, "_port_free", side_effect=lambda p: p not in busy
        ):
            return run_mod._plan_frontend(
                args or _Args(), out or _CollectOut(), run_backend
            )

    def test_without_package_json_plans_nothing(self):
        self.assertIsNone(self._plan())

    def test_a_fresh_project_gives_the_dev_server_3000_and_the_gateway_3001(
        self,
    ):
        self.assertEqual(
            [start for _, _, _, start in run_mod._BACKEND_PORTS],
            [3001, 5432, 54323],
        )
        self._package()
        self.assertEqual(self._plan().port, 3000)

    def test_frontend_only_starts_from_the_dev_server_default(self):
        self._package()
        self.assertEqual(
            self._plan(run_backend=False).port, run_mod.DEFAULT_FRONTEND_PORT
        )

    def test_a_server_that_ignores_port_starts_from_its_own_default(self):
        # The origin stays the one its docs and the default trustedOrigins name.
        for dev, port in (
            ("vite", 5173),
            ("vite dev", 5173),
            ("astro dev", 4321),
            ("ng serve", 3000),
        ):
            with self.subTest(dev=dev):
                Path("amplify.local.json").unlink(missing_ok=True)
                self._package(dev)
                self.assertEqual(self._plan().port, port)
                # The gateway takes 3001, so 3000's next free port is 3002.
                self.assertEqual(
                    self._plan(busy={port}).port,
                    port + (2 if port == 3000 else 1),
                )

    # Port 5173 was busy, so run started Vite on 5174. A Vite started
    # from the editor then got 5173, and the browser showed only a CORS error.
    def test_a_dev_server_moved_off_its_default_port_says_which_port_the_backend_trusts(
        self,
    ):
        self._package("vite")
        out = _CollectOut()
        self.assertEqual(self._plan(busy={5173}, out=out).port, 5174)
        notes = [i for i in out.infos if "5173" in i and "5174" in i]
        self.assertEqual(len(notes), 1, out.infos)
        self.assertIn("Port 5173 is in use", notes[0])
        self.assertIn("http://localhost:5174", notes[0])
        self.assertIn(
            f"trustedOrigins in {run_mod.PROJECT_AUTH_CONFIG}", notes[0]
        )
        # backend.auth may already list 5173, so the note must not say it is refused.
        self.assertNotIn("trusts only", notes[0])
        self.assertIn("If it does not", notes[0])
        self.assertIn('add "http://localhost:5173"', notes[0])
        self.assertIn('"http://127.0.0.1:5173"', notes[0])

    def test_a_recorded_port_off_the_default_says_so_too(self):
        # run keeps a recorded port while it is free, so the dev server stays on 5174.
        self._package("vite")
        self._plan(busy={5173})
        out = _CollectOut()
        self.assertEqual(self._plan(out=out).port, 5174)
        notes = [i for i in out.infos if "5173" in i and "5174" in i]
        self.assertEqual(len(notes), 1, out.infos)
        self.assertIn("last time", notes[0])

    def test_no_port_note_where_a_hand_started_dev_server_is_not_refused_for_it(
        self,
    ):
        # In each case a dev server started by hand is not refused because the port moved: the
        # project has no local backend, run cannot set the dev server's port, or the backend itself
        # uses the default port.
        gateway_on_the_default = _Args()
        gateway_on_the_default.port = 5173
        cases = {
            "frontend only": dict(
                dev="vite", plan=dict(busy={5173}, run_backend=False)
            ),
            "a port run cannot set": dict(
                dev="vite --port $VITE_PORT", plan=dict(busy={5173})
            ),
            "the backend's port": dict(
                dev="vite", plan=dict(args=gateway_on_the_default)
            ),
        }
        for name, case in cases.items():
            with self.subTest(case=name):
                Path("amplify.local.json").unlink(missing_ok=True)
                self._package(case["dev"])
                out = _CollectOut()
                self._plan(out=out, **case["plan"])
                self.assertFalse(
                    any("you start yourself" in i for i in out.infos),
                    out.infos,
                )

    def test_a_dev_server_on_its_default_port_gets_no_port_note(self):
        for dev, port in (
            ("vite", 5173),
            ("astro dev", 4321),
            ("next dev", 3000),
        ):
            with self.subTest(dev=dev):
                Path("amplify.local.json").unlink(missing_ok=True)
                self._package(dev)
                out = _CollectOut()
                self.assertEqual(self._plan(out=out).port, port)
                self.assertFalse(
                    any("trustedOrigins" in i for i in out.infos), out.infos
                )

    def test_skips_the_recorded_backend_ports(self):
        self._package()
        self._write(
            "amplify.local.json",
            json.dumps(
                {
                    "project": {"name": "demo"},
                    "local": {"port": 3000, "db_port": 3001, "gui_port": 3002},
                }
            ),
        )
        self.assertEqual(self._plan().port, 3003)

    def test_skips_the_recorded_mail_catcher_port(self):
        # Mailpit starts first and would move off the dev server's port, so its URL
        # would change.
        self._package()
        self._write(
            "amplify.local.json",
            json.dumps(
                {
                    "project": {"name": "demo"},
                    "local": {
                        "port": 3001,
                        "db_port": 5432,
                        "gui_port": 54323,
                        "mail_port": 3000,
                    },
                }
            ),
        )
        self.assertEqual(self._plan().port, 3002)

    def test_skips_an_explicit_gateway_port(self):
        self._package()
        args = _Args()
        args.port = 3000
        self.assertEqual(self._plan(args=args).port, 3001)
        args.port = 3001
        self.assertEqual(self._plan(args=args).port, 3000)

    def test_origins_are_both_loopback_forms_over_http_and_https(self):
        # An https dev server (next dev --experimental-https, a TLS plugin) sends
        # an https Origin, which the backend matches exactly.
        self._package()
        self.assertEqual(
            self._plan().origins,
            [
                "http://localhost:3000",
                "http://127.0.0.1:3000",
                "https://localhost:3000",
                "https://127.0.0.1:3000",
            ],
        )

    def test_a_schemes_default_port_is_written_without_it(self):
        # A browser sends http://localhost, never http://localhost:80, and the
        # backend trusts only the exact form.
        self._package()
        for port, origins in (
            (
                "80",
                [
                    "http://localhost",
                    "http://127.0.0.1",
                    "https://localhost:80",
                    "https://127.0.0.1:80",
                ],
            ),
            (
                "443",
                [
                    "http://localhost:443",
                    "http://127.0.0.1:443",
                    "https://localhost",
                    "https://127.0.0.1",
                ],
            ),
        ):
            with self.subTest(port=port):
                os.environ[run_mod.FRONTEND_PORT_ENV] = port
                self.assertEqual(self._plan().origins, origins)

    def test_the_port_is_recorded_and_reused(self):
        self._package()
        self.assertEqual(self._plan(busy={3000}).port, 3002)
        # Next run: 3000 is free again, but the dev server stays where it was.
        self.assertEqual(self._plan().port, 3002)

    def test_a_busy_recorded_port_moves_and_the_move_is_recorded(self):
        self._package()
        self._plan(busy={3000})
        self.assertEqual(self._plan(busy={3002}).port, 3000)
        self.assertEqual(self._plan().port, 3000)

    def test_a_recorded_port_the_backend_now_holds_is_replanned(self):
        self._package()
        self._plan(busy={3000})
        self._write(
            "amplify.local.json",
            json.dumps({"project": {"name": "demo"}, "local": {"port": 3002}}),
        )
        self.assertNotEqual(self._plan().port, 3002)

    def test_each_project_directory_has_its_own_port(self):
        self._package()
        self.assertEqual(self._plan(busy={3000}).port, 3002)
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        os.chdir(other.name)
        Path("package.json").write_text(
            json.dumps({"scripts": {"dev": "next dev"}})
        )
        self.assertEqual(self._plan().port, 3000)

    def test_a_corrupt_local_json_is_replanned_and_left_alone(self):
        self._package()
        self._write("amplify.local.json", "{not json")
        out = _CollectOut()
        self.assertEqual(self._plan(out=out).port, 3000)
        self.assertEqual(Path("amplify.local.json").read_text(), "{not json")
        self.assertTrue(
            any("not recorded" in w for w in out.warnings), out.warnings
        )

    def test_an_unwritable_record_only_warns(self):
        self._package()
        out = _CollectOut()
        with patch.object(
            run_mod, "write_json_object", side_effect=OSError("denied")
        ):
            plan = self._plan(out=out)
        self.assertEqual(plan.port, 3000)
        self.assertTrue(
            any("Could not record" in w for w in out.warnings), out.warnings
        )

    def test_customer_port_wins_and_is_not_recorded(self):
        self._package()
        os.environ[run_mod.FRONTEND_PORT_ENV] = "4321"
        plan = self._plan()
        self.assertEqual(plan.port, 4321)
        self.assertEqual(plan.origins[0], "http://localhost:4321")
        self.assertFalse(Path("amplify.local.json").exists())

    def test_a_port_the_dev_script_pins_wins(self):
        # The script's own -p overrides PORT, so its port is where the server listens.
        self._package("next dev -p 4000")
        os.environ[run_mod.FRONTEND_PORT_ENV] = "4321"
        plan = self._plan()
        self.assertEqual(
            (plan.port, plan.args), (4000, ["--hostname", "localhost"])
        )
        self.assertEqual(plan.origins[0], "http://localhost:4000")

    def test_a_vite_project_is_forced_onto_the_port(self):
        self._package("vite")
        self.assertEqual(self._plan().args, ["--port", "5173", "--strictPort"])

    def test_a_next_project_is_told_its_port_by_env_and_its_host_by_flag(self):
        self._package("next dev")
        self.assertEqual(self._plan().args, ["--hostname", "localhost"])

    def test_a_pinned_vite_port_is_held_with_strict_port(self):
        # A pinned port is the script's own --port; Vite still must not move off it.
        self._package("vite --port 5173")
        plan = self._plan()
        self.assertEqual((plan.port, plan.args), (5173, ["--strictPort"]))

    def test_a_port_the_framework_config_sets_wins_and_is_held(self):
        # Overriding it would move a server whose port an OAuth redirect URI or
        # another allowlist names.
        self._package("vite")
        self._write(
            "vite.config.ts",
            "export default defineConfig({ server: { port: 8080 } })",
        )
        os.environ[run_mod.FRONTEND_PORT_ENV] = "4321"
        out = _CollectOut()
        plan = self._plan(out=out)
        self.assertEqual((plan.port, plan.args), (8080, ["--strictPort"]))
        self.assertEqual(plan.origins[0], "http://localhost:8080")
        self.assertIn("Using port 8080 from vite.config.ts", out.infos)
        self.assertFalse(Path("amplify.local.json").exists())

    def test_a_config_port_run_cannot_read_is_left_alone_and_named(self):
        self._package("vite")
        self._write(
            "vite.config.ts",
            "export default { server: { port: Number(process.env.P) } }",
        )
        out = _CollectOut()
        plan = self._plan(out=out)
        self.assertEqual((plan.port, plan.args), (5173, []))
        self.assertTrue(
            any(
                i.startswith("vite.config.ts sets the dev server's port")
                and "5173" in i
                for i in out.infos
            ),
            out.infos,
        )
        self.assertFalse(
            any("Passing PORT" in i for i in out.infos), out.infos
        )

    # One local file per project, never committed.
    def test_the_port_is_kept_in_a_gitignored_amplify_local_json(self):
        self._package()
        self._plan(run_backend=False)
        doc = json.loads(Path("amplify.local.json").read_text())
        self.assertEqual(doc, {"local": {"frontend_port": 3000}})
        self.assertIn(
            "/amplify.local.json", Path(".gitignore").read_text().splitlines()
        )

    def test_recording_the_port_keeps_the_rest_of_the_file(self):
        self._package()
        backend = {"port": 3001, "db_port": 5432, "gui_port": 54323}
        self._write(
            "amplify.local.json",
            json.dumps(
                {
                    "project": {"name": "demo"},
                    "containerRuntime": "finch",
                    "local": backend,
                }
            ),
        )
        self._plan()
        doc = json.loads(Path("amplify.local.json").read_text())
        self.assertEqual(doc["project"], {"name": "demo"})
        self.assertEqual(doc["containerRuntime"], "finch")
        self.assertEqual(doc["local"], {**backend, "frontend_port": 3000})

    def test_recording_the_backend_keeps_the_frontend_port(self):
        self._write(
            "amplify.local.json",
            json.dumps(
                {"project": {"name": "demo"}, "local": {"frontend_port": 3005}}
            ),
        )
        run_mod._write_local_config(
            3001,
            5432,
            54323,
            "img@sha256:abc",
            "postgresql://amplify_admin@localhost:5432/amplify",
        )
        local = json.loads(Path("amplify.local.json").read_text())["local"]
        self.assertEqual((local["frontend_port"], local["port"]), (3005, 3001))

    def test_a_frontend_only_file_gets_the_project_name_when_the_backend_starts(
        self,
    ):
        self._write(
            "amplify.local.json",
            json.dumps({"local": {"frontend_port": 3000}}),
        )
        run_mod.ensure_project_scaffold("demo")
        doc = json.loads(Path("amplify.local.json").read_text())
        self.assertEqual(
            doc,
            {"local": {"frontend_port": 3000}, "project": {"name": "demo"}},
        )

    def _collision(
        self,
        dev,
        env=None,
        local=None,
        port_flag=None,
        running=False,
        mail_flag=None,
    ):
        """`cmd_run` (fullstack) with the dev script `dev`, the env `env`, recorded
        ports `local` and --port `port_flag`; return the PORT_IN_USE message and
        resolution, asserting nothing reached the runtime or the backend boot."""
        self._package(dev)
        if local:
            self._write(
                "amplify.local.json",
                json.dumps({"project": {"name": "demo"}, "local": local}),
            )
        args = _MigArgs()
        args.port = port_flag
        args.mail_port = mail_flag
        out = MagicMock()
        out.error.side_effect = LocalCommandExit(1)
        with (
            patch.dict(os.environ, env or {}),
            patch.object(
                run_mod, "_resolve_run_targets", return_value=(True, True)
            ),
            patch.object(run_mod, "_container_running", return_value=running),
            patch.object(run_mod, "_port_free", return_value=True),
            patch.object(run_mod, "_boot_backend") as boot,
            patch.object(run_mod.subprocess, "run") as runtime,
            self.assertRaises(LocalCommandExit),
        ):
            run_mod.cmd_run(args, out)
        boot.assert_not_called()
        runtime.assert_not_called()
        kind, message = out.error.call_args.args
        self.assertEqual(kind, run_mod.PORT_IN_USE)
        return message, out.error.call_args.kwargs["resolution"]

    def test_port_env_on_the_mail_port_flag_fails_before_docker(self):
        self.assertEqual(
            self._collision("next dev", {"PORT": "8031"}, mail_flag=8031),
            (
                "Port 8031 is used by both your dev server (PORT=8031) and the mail catcher "
                "(--mail-port 8031).",
                "Use a different port: set PORT to another port, or pass another --mail-port.",
            ),
        )

    def test_port_env_on_a_recorded_mail_port_is_not_a_collision(self):
        # Only a flag never moves: the recorded mail catcher port moves off the dev server's.
        self._package("next dev")
        self._write(
            "amplify.local.json",
            json.dumps(
                {"project": {"name": "demo"}, "local": {"mail_port": 8031}}
            ),
        )
        with (
            patch.dict(os.environ, {"PORT": "8031"}),
            patch.object(run_mod, "_port_free", return_value=True),
        ):
            plan = run_mod._plan_frontend(
                _MigArgs(), MagicMock(), run_backend=True
            )
        self.assertEqual(plan.port, 8031)

    def test_port_env_on_the_recorded_gateway_port_fails_before_docker(self):
        for running in (
            False,
            True,
        ):  # a running stack's ports are the recorded ones
            with self.subTest(running=running):
                self.assertEqual(
                    self._collision(
                        "next dev",
                        {"PORT": "3000"},
                        {"port": 3000},
                        running=running,
                    ),
                    (
                        "Port 3000 is used by both your dev server (PORT=3000) and the local "
                        "backend (local.port in amplify.local.json).",
                        "Use a different port: set PORT to another port, or pass --port to move "
                        "the local backend.",
                    ),
                )

    def test_a_dev_script_port_on_the_gateways_default_fails_before_docker(
        self,
    ):
        self.assertEqual(
            self._collision("next dev -p 3001"),
            (
                "Port 3001 is used by both your dev server (your dev script) and the local "
                "backend (its default port).",
                "Use a different port: change the port your dev script sets, or pass --port "
                "to move the local backend.",
            ),
        )

    def test_port_env_on_the_port_flag_fails_before_docker(self):
        self.assertEqual(
            self._collision("next dev", {"PORT": "4000"}, port_flag=4000),
            (
                "Port 4000 is used by both your dev server (PORT=4000) and the local backend "
                "(--port 4000).",
                "Use a different port: set PORT to another port, or pass another --port.",
            ),
        )

    def test_a_dev_port_on_the_recorded_database_port_fails_before_docker(
        self,
    ):
        message, resolution = self._collision(
            "next dev", {"PORT": "5433"}, {"db_port": 5433}
        )
        self.assertIn(
            "the local database (local.db_port in amplify.local.json)", message
        )
        self.assertIn("pass --db-port to move the local database", resolution)

    def test_a_pinned_dev_port_off_the_backends_ports_starts_as_before(self):
        self._package("next dev")
        self._write(
            "amplify.local.json",
            json.dumps({"project": {"name": "demo"}, "local": {"port": 3000}}),
        )
        with patch.dict(os.environ, {"PORT": "4000"}):
            out = _CollectOut()
            self.assertEqual(self._plan(out=out).port, 4000)
        self.assertEqual(out.warnings, [])
        # Without PORT the planned port skips the recorded gateway, as before.
        self.assertEqual(self._plan().port, 3001)

    def test_a_server_run_cannot_read_says_which_port_is_trusted(self):
        self._package("node server.js")
        out = _CollectOut()
        plan = self._plan(out=out)
        self.assertEqual(plan.args, [])
        self.assertTrue(
            any("Passing PORT=3000" in i for i in out.infos), out.infos
        )
        out = _CollectOut()
        self._package("next dev")
        self._plan(out=out)
        self.assertFalse(
            any("Passing PORT" in i for i in out.infos), out.infos
        )

    def test_port_zero_trusts_nothing_and_says_so(self):
        self._package("vite")
        os.environ[run_mod.FRONTEND_PORT_ENV] = "0"
        out = _CollectOut()
        plan = self._plan(out=out)
        self.assertEqual((plan.port, plan.args, plan.origins), (0, [], []))
        self.assertTrue(any("Port 0" in w for w in out.warnings), out.warnings)

    def test_a_dev_script_port_of_zero_trusts_nothing(self):
        self._package("vite --port 0")
        plan = self._plan()
        self.assertEqual((plan.port, plan.args, plan.origins), (0, [], []))

    def _app_row(self, plan):
        buf = io.StringIO()
        with redirect_stdout(buf):
            run_mod.print_links(None, plan)
        (row,) = (
            line
            for line in buf.getvalue().splitlines()
            if line.startswith("  App ")
        )
        return row.split()[-1]

    def test_the_local_console_gets_the_app_url_the_links_print(self):
        # One URL for the terminal's App row and the console's link, so they agree.
        for name in (
            "HOST",
            "HTTPS",
            "NUXT_HOST",
            "NITRO_HOST",
            "NUXT_PORT",
            "NITRO_PORT",
        ):
            os.environ.pop(name, None)
        for dev, url in (
            ("vite", "http://localhost:5173"),
            ("vite --port 4000", "http://localhost:4000"),
            ("next dev", "http://localhost:3000"),
            ("next dev -H 127.0.0.1", "http://127.0.0.1:3000"),
            ("next dev -H ::1", "http://[::1]:3000"),
            ("PORT=4100 next dev", "http://localhost:4100"),
            # Every interface, or a host run does not read that localhost names
            # or reaches.
            ("next dev -H 0.0.0.0", "http://localhost:3000"),
            ("vite --host", "http://localhost:5173"),
            ("vite --host 0.0.0.0", "http://localhost:5173"),
            ("vite --host 127.0.0.1", "http://localhost:5173"),
            ("vite --host localhost", "http://localhost:5173"),
            ("vite --host LOCALHOST", "http://localhost:5173"),
            ("vite --host ::1", "http://localhost:5173"),
            ("vite --host [::1]", "http://localhost:5173"),
            ("ng serve --host 127.0.0.1", "http://localhost:3000"),
            # The servers that read their host or https from variables, with no
            # wrapper that loads more.
            ("nuxt dev", "http://localhost:3000"),
            ("react-scripts start", "http://localhost:3000"),
        ):
            with self.subTest(dev=dev):
                Path("amplify.local.json").unlink(missing_ok=True)
                self._package(dev)
                plan = self._plan()
                self.assertEqual(plan.app_url, url)
                self.assertEqual(self._app_row(plan), url)

    def test_no_app_url_where_run_cannot_tell_where_the_dev_server_serves_it(
        self,
    ):
        unread_config = (
            "vite.config.ts",
            "export default { server: { port: Number(process.env.P) } }",
        )
        cases = {
            "port 0": dict(dev="vite --port 0"),
            "PORT=0": dict(dev="vite", env={"PORT": "0"}),
            # The image takes the URL as an exact origin, which has no :80.
            "http's default port": dict(dev="next dev -p 80"),
            "a port past 65535": dict(dev="vite --port 99999"),
            "a config port run cannot read": dict(
                dev="vite", file=unread_config
            ),
            "a port flag run cannot read": dict(dev="vite --port $VITE_PORT"),
            "a server that may not read PORT": dict(dev="node server.js"),
            "PORT alone, for a server that may not read it": dict(
                dev="PORT=4000 node server.js"
            ),
            # Run does not know how it reads a host or https.
            "a server run does not recognize, with a port": dict(
                dev="webpack serve --port 8080 --host 192.168.1.5"
            ),
            "a host name given to Vite": dict(dev="vite --host devbox.local"),
            "a host that is not loopback": dict(dev="next dev -H 192.168.1.5"),
            "a host name run cannot resolve": dict(
                dev="next dev -H devbox.local"
            ),
            "a Vite host run does not read": dict(
                dev="vite --host 192.168.1.5"
            ),
            "an Astro host run does not read": dict(
                dev="astro dev --host 10.0.0.2"
            ),
            "a Nuxt HOST": dict(dev="nuxt dev", env={"HOST": "10.0.0.2"}),
            # A loopback address localhost does not reach.
            "a Vite host on another loopback address": dict(
                dev="vite --host 127.0.0.2"
            ),
            "an Angular host on another loopback address": dict(
                dev="ng serve --host 127.0.0.2"
            ),
            "an IPv4-mapped loopback host": dict(
                dev="vite --host ::ffff:127.0.0.1"
            ),
            # Nuxt reads these before PORT.
            "NUXT_PORT in the dev script": dict(dev="NUXT_PORT=4000 nuxt dev"),
            "NITRO_PORT in the dev script": dict(
                dev="NITRO_PORT=4000 nuxi dev"
            ),
            "NUXT_PORT in the environment": dict(
                dev="nuxt dev", env={"NUXT_PORT": "4000"}
            ),
            "NITRO_PORT in the environment": dict(
                dev="nuxt dev", env={"NITRO_PORT": "4000"}
            ),
            # The variables a wrapper loads from a file are not read.
            "Nuxt past a wrapper that loads variables": dict(
                dev="dotenv -e .env.lan -- nuxt dev"
            ),
            "Create React App past a wrapper that loads variables": dict(
                dev="dotenv -e .env.lan -- react-scripts start"
            ),
            "Next.js over https": dict(dev="next dev --experimental-https"),
            "Create React App over https": dict(
                dev="HTTPS=true react-scripts start"
            ),
            "Angular over https": dict(dev="ng serve --ssl"),
            "Nuxt over https": dict(dev="nuxt dev --https"),
        }
        for name, case in cases.items():
            with (
                self.subTest(case=name),
                patch.dict(os.environ, case.get("env", {})),
            ):
                Path("amplify.local.json").unlink(missing_ok=True)
                Path(unread_config[0]).unlink(missing_ok=True)
                self._package(case["dev"])
                if "file" in case:
                    self._write(*case["file"])
                plan = self._plan()
                self.assertIsNone(plan.app_url)
                if plan.port:
                    # The terminal still prints its App row, as before.
                    self.assertTrue(self._app_row(plan).startswith("http://"))

    def test_a_nuxt_port_flag_beats_its_port_variables(self):
        os.environ.pop("HOST", None)
        os.environ["NUXT_PORT"] = "5000"
        self._package("nuxt dev --port 4000")
        self.assertEqual(self._plan().app_url, "http://localhost:4000")

    def test_an_invalid_customer_port_fails_before_the_backend_boots(self):
        self._package()
        os.environ[run_mod.FRONTEND_PORT_ENV] = "foo"
        with (
            patch.object(
                run_mod, "_resolve_run_targets", return_value=(True, True)
            ),
            patch.object(run_mod, "_boot_backend") as boot,
            self.assertRaises(LocalCommandExit),
        ):
            run_mod.cmd_run(_Args(), Output(json_mode=True))
        boot.assert_not_called()


class TestCmdRunPlansTheFrontendFirst(_ChdirTmp):
    def _cmd_run(self, targets):
        calls = []
        plan = run_mod.FrontendPlan(3001, [], _ORIGINS_3001)
        with (
            patch.object(
                run_mod, "_resolve_run_targets", return_value=targets
            ),
            patch.object(
                run_mod,
                "_plan_frontend",
                side_effect=lambda *a, **k: calls.append("plan") or plan,
            ) as planner,
            patch.object(
                run_mod,
                "_boot_backend",
                side_effect=lambda *a, **k: calls.append("boot")
                or {"endpoint": "http://localhost:3000"},
            ) as boot,
            patch.object(
                run_mod,
                "_warn_untrusted_origins",
                side_effect=lambda *a, **k: calls.append("check"),
            ) as check,
            patch.object(run_mod, "_run_frontend", return_value=0) as fe,
        ):
            run_mod.cmd_run(_Args(), Output(json_mode=True))
        return calls, plan, planner, boot, check, fe

    def test_the_frontend_is_planned_before_the_backend_boots(self):
        calls, plan, _, boot, check, fe = self._cmd_run((True, True))
        self.assertEqual(calls, ["plan", "boot", "check"])
        self.assertIs(boot.call_args.kwargs["frontend"], plan)
        self.assertIs(fe.call_args.args[3], plan)
        # The localhost form: the URL run prints and the app is opened at.
        check.assert_called_once_with(
            ANY, "http://localhost:3000", "http://localhost:3001"
        )

    def test_no_dev_server_plans_no_frontend(self):
        calls, _, planner, boot, check, _ = self._cmd_run((True, False))
        planner.assert_not_called()
        self.assertIsNone(boot.call_args.kwargs["frontend"])
        check.assert_not_called()

    def test_frontend_only_checks_no_backend(self):
        calls, _, _, boot, check, _ = self._cmd_run((False, True))
        self.assertEqual(calls, ["plan"])
        boot.assert_not_called()
        check.assert_not_called()


class TestTrustedOriginsReachTheBackend(_ChdirTmp):
    """A cold boot tells the container which frontend origins to trust."""

    IMAGE = (
        "123456789.dkr.ecr.us-east-1.amazonaws.com/amplify-local:latest-arm64"
    )

    def _cold_boot(
        self, frontend, stamped=None, rebuild=False, container_env=None
    ):
        """The `docker run` argv of a boot. With `stamped` (the labels of a running
        container), the container is running and is recreated; `container_env` is
        the environment it was started with. The config and env the check of a
        changed config would boot with land in `self.check_args` (None when no
        check ran)."""
        captured = {"calls": []}
        self.check_args = None

        def fake_run(argv, **kwargs):
            captured["calls"].append(argv[:2])
            if argv[:2] == ["docker", "run"]:
                captured["argv"] = argv
            return _Proc(returncode=0)

        def check(_out, _project, _image, config_args, *_rest):
            self.check_args = config_args

        def labels(_name):
            # Docker reports the labels the container was started with until it is removed.
            removed = ["docker", "rm"] in captured["calls"]
            return {} if removed else dict(stamped or {})

        def env_value(_name, env_name):
            # And its environment, the same way.
            removed = ["docker", "rm"] in captured["calls"]
            return None if removed else (container_env or {}).get(env_name)

        args = _MigArgs()
        args.rebuild = rebuild

        with (
            patch.object(
                run_mod,
                "_read_config",
                return_value={"project": {"name": "demo"}},
            ),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(
                run_mod, "_container_running", return_value=stamped is not None
            ),
            patch.object(
                _shared, "container_config_fingerprint", side_effect=labels
            ),
            patch.object(run_mod, "container_env", side_effect=env_value),
            patch.object(run_mod, "_port_free", return_value=True),
            patch.object(run_mod, "ensure_db_password", return_value="pw"),
            patch.object(
                run_mod, "_resolve_image_uri", return_value=self.IMAGE
            ),
            patch.object(run_mod, "_verified_pull", return_value=_PULLED),
            patch.object(run_mod, "start_mailpit", return_value=("net", 8025)),
            patch.object(run_mod, "_wait_healthy", return_value=True),
            patch.object(run_mod, "_sync_migrations", return_value=({}, [])),
            patch.object(
                run_mod, "_check_changed_config_boots", side_effect=check
            ),
            patch.object(run_mod.subprocess, "run", side_effect=fake_run),
        ):
            run_mod._boot_backend(
                args, Output(json_mode=True), frontend=frontend
            )
        return captured["argv"]

    @staticmethod
    def _flag_values(argv, flag):
        return [argv[i + 1] for i, a in enumerate(argv) if a == flag]

    def test_passes_both_origins_of_the_planned_dev_server(self):
        argv = self._cold_boot(run_mod.FrontendPlan(3001, [], _ORIGINS_3001))
        self.assertIn(
            "AWS_AMPLIFY_LOCAL_TRUSTED_ORIGINS=http://localhost:3001,http://127.0.0.1:3001,"
            "https://localhost:3001,https://127.0.0.1:3001",
            self._flag_values(argv, "-e"),
        )

    def _mounted_config(self, argv):
        mounts = [
            v
            for v in self._flag_values(argv, "-v")
            if v.endswith(":/app/amplify.jsonc:ro")
        ]
        self.assertEqual(len(mounts), 1)
        return Path(mounts[0].rsplit(":", 2)[0])

    def test_the_project_file_is_mounted_as_is_whatever_the_dev_server(self):
        # The dev server's origins reach the backend as TRUSTED_ORIGINS_ENV only: no copy
        # of backend.auth adds them, and amplify.jsonc (it deploys) is untouched.
        _write_backend_auth(
            '{\n  // comment\n  "emailAndPassword": { "enabled": true }\n}'
        )
        written = Path("amplify.jsonc").read_text()
        for frontend in (run_mod.FrontendPlan(3001, [], _ORIGINS_3001), None):
            with self.subTest(frontend=frontend):
                argv = self._cold_boot(frontend)
                self.assertEqual(
                    self._mounted_config(argv), Path.cwd() / "amplify.jsonc"
                )
        self.assertEqual(Path("amplify.jsonc").read_text(), written)
        self.assertEqual(
            sorted(p.name for p in Path(".secrets").glob("*.jsonc")), []
        )

    def test_no_or_an_empty_backend_auth_still_mounts_the_project_file(self):
        # The auth server reads no section, or an empty one, as the default auth config.
        for text in ('{"backend": {}}\n', '{"backend": {"auth": {}}}\n'):
            with self.subTest(text=text):
                Path("amplify.jsonc").write_text(text)
                argv = self._cold_boot(
                    run_mod.FrontendPlan(3001, [], _ORIGINS_3001)
                )
                self.assertEqual(
                    self._mounted_config(argv), Path.cwd() / "amplify.jsonc"
                )

    def test_no_dev_server_passes_no_origins(self):
        argv = self._cold_boot(None)
        self.assertFalse(
            any(
                e.startswith(run_mod.TRUSTED_ORIGINS_ENV)
                for e in self._flag_values(argv, "-e")
            )
        )
        self.assertFalse(
            any(
                _shared.FRONTEND_ORIGINS_KEY in label
                for label in self._flag_values(argv, "--label")
            )
        )

    def test_the_origins_are_stamped_on_the_container(self):
        argv = self._cold_boot(run_mod.FrontendPlan(3001, [], _ORIGINS_3001))
        self.assertIn(
            f"{_shared.CONFIG_LABEL_PREFIX}.{_shared.FRONTEND_ORIGINS_KEY}="
            f"{_shared.origins_fingerprint(_ORIGINS_3001)}",
            self._flag_values(argv, "--label"),
        )

    def test_a_restart_with_no_dev_server_keeps_the_running_origins(self):
        # The dev server the container trusts may still be running against it:
        # a run with no dev server that recreates the container (an edited config, or
        # --rebuild) must not stop trusting it.
        trusted = {
            **{
                name: _shared.CONFIG_ABSENT
                for name in _shared.LOCAL_CONFIG_FILES
            },
            _shared.AMPLIFY_CONFIG_FILENAME: "an-older-digest",
            _shared.FRONTEND_ORIGINS_KEY: _shared.origins_fingerprint(
                _ORIGINS_3001
            ),
        }
        for rebuild in (False, True):
            with self.subTest(rebuild=rebuild):
                argv = self._cold_boot(None, stamped=trusted, rebuild=rebuild)
                self.assertIn(
                    f"{run_mod.TRUSTED_ORIGINS_ENV}={','.join(_ORIGINS_3001)}",
                    self._flag_values(argv, "-e"),
                )
                self.assertIn(
                    f"{_shared.CONFIG_LABEL_PREFIX}.{_shared.FRONTEND_ORIGINS_KEY}="
                    f"{_shared.origins_fingerprint(_ORIGINS_3001)}",
                    self._flag_values(argv, "--label"),
                )
                # The check of the edited config boots with the origins the stack
                # will trust; --rebuild runs no check.
                if rebuild:
                    self.assertIsNone(self.check_args)
                else:
                    self.assertIn(
                        f"{run_mod.TRUSTED_ORIGINS_ENV}={','.join(_ORIGINS_3001)}",
                        self._flag_values(self.check_args, "-e"),
                    )

    def test_a_restart_with_no_dev_server_of_a_container_trusting_none_trusts_none(
        self,
    ):
        stamped = {
            _shared.AMPLIFY_CONFIG_FILENAME: "an-older-digest",
            _shared.FRONTEND_ORIGINS_KEY: _shared.CONFIG_ABSENT,
        }
        argv = self._cold_boot(None, stamped=stamped)
        for booted in (argv, self.check_args):
            self.assertFalse(
                any(
                    e.startswith(run_mod.TRUSTED_ORIGINS_ENV)
                    for e in self._flag_values(booted, "-e")
                )
            )

    def test_the_gateway_skips_the_planned_frontend_port(self):
        # A recorded frontend port of 3000 on a project whose gateway has no recorded port.
        plan = run_mod.FrontendPlan(
            3000, [], ["http://localhost:3000", "http://127.0.0.1:3000"]
        )
        argv = self._cold_boot(plan)
        self.assertIn(
            f"127.0.0.1:3001:{run_mod.GATEWAY_PORT}",
            self._flag_values(argv, "-p"),
        )

    def test_an_already_running_stack_compares_the_origins(self):
        cfg = {
            "project": {"name": "demo"},
            "local": {"endpoint": "http://localhost:3000"},
        }
        with (
            patch.object(run_mod, "_read_config", return_value=cfg),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=True),
            patch.object(
                run_mod, "changed_config_files", return_value=[]
            ) as changed,
            patch.object(run_mod, "container_status", return_value="running"),
            patch.object(
                run_mod, "_poll_stack", return_value=run_mod._HEALTHY
            ),
            patch.object(run_mod, "_sync_migrations", return_value=({}, [])),
        ):
            run_mod._boot_backend(
                _MigArgs(),
                Output(json_mode=True),
                frontend=run_mod.FrontendPlan(3001, [], _ORIGINS_3001),
            )
        self.assertEqual(changed.call_args.kwargs["origins"], _ORIGINS_3001)

    def _app_url_env(self, argv):
        return [
            e
            for e in self._flag_values(argv, "-e")
            if e.startswith(f"{run_mod.APP_URL_ENV}=")
        ]

    def _planned(self, dev):
        """The FrontendPlan `run` makes for a package.json whose dev script is `dev`."""
        Path("amplify.local.json").unlink(missing_ok=True)
        Path("package.json").write_text(json.dumps({"scripts": {"dev": dev}}))
        with (
            patch.dict(os.environ),
            patch.object(run_mod, "_port_free", return_value=True),
        ):
            os.environ.pop(run_mod.FRONTEND_PORT_ENV, None)
            return run_mod._plan_frontend(_Args(), _CollectOut(), True)

    def _labels_for(self, origins):
        """The labels of a stack started from this checkout's files trusting
        `origins`: what `run` stamps, whatever app URL it passes."""
        return {
            f"{_shared.CONFIG_LABEL_PREFIX}.{key}={value}"
            for key, value in _shared.config_fingerprint(
                origins=origins
            ).items()
        }

    def test_a_vite_plan_gives_the_local_console_its_app_url(self):
        plan = self._planned("vite")
        argv = self._cold_boot(plan)
        self.assertEqual(
            self._app_url_env(argv),
            ["AWS_AMPLIFY_APP_URL=http://localhost:5173"],
        )
        # A host-side fact: not in the config fingerprint, so a CLI that passes
        # it, or a new one, does not recreate a running stack.
        self.assertEqual(
            set(self._flag_values(argv, "--label")),
            self._labels_for(plan.origins),
        )

    def test_no_app_url_where_run_cannot_tell_where_the_dev_server_serves_it(
        self,
    ):
        for dev in (
            "vite --port 0",
            "vite --port 99999",
            "node server.js",
            "PORT=4000 node server.js",
            "next dev -H 192.168.1.5",
            "vite --host 192.168.1.5",
            "vite --host 127.0.0.2",
            "next dev --experimental-https",
            "NUXT_PORT=4000 nuxt dev",
            "dotenv -e .env.lan -- nuxt dev",
        ):
            with self.subTest(dev=dev):
                argv = self._cold_boot(self._planned(dev))
                self.assertEqual(self._app_url_env(argv), [])

    def test_no_dev_server_gives_no_app_url(self):
        # --backend-only, and a project with no package.json (_plan_frontend plans
        # none): the backend boots with no frontend.
        self.assertIsNone(run_mod._plan_frontend(_Args(), _CollectOut(), True))
        self.assertEqual(self._app_url_env(self._cold_boot(None)), [])

    def test_a_running_stack_is_not_recreated_for_a_new_or_changed_app_url(
        self,
    ):
        # The running stack was started from the same files and origins, by a CLI
        # that passed no app URL or with another host on the same port: its labels
        # are these either way, since no label carries the URL.
        plan = self._planned("next dev -H 127.0.0.1")
        self.assertEqual(plan.app_url, "http://127.0.0.1:3000")
        self.assertEqual(plan.origins, self._planned("next dev").origins)
        stamped = _shared.config_fingerprint(origins=plan.origins)
        calls = []
        with (
            patch.object(
                run_mod,
                "_read_config",
                return_value={
                    "project": {"name": "demo"},
                    "local": {"endpoint": "http://localhost:3001"},
                },
            ),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=True),
            patch.object(
                _shared, "container_config_fingerprint", return_value=stamped
            ),
            patch.object(run_mod, "container_env", return_value=None),
            patch.object(run_mod, "container_status", return_value="running"),
            patch.object(
                run_mod, "_poll_stack", return_value=run_mod._HEALTHY
            ),
            patch.object(run_mod, "_sync_migrations", return_value=({}, [])),
            patch.object(
                run_mod.subprocess,
                "run",
                side_effect=lambda argv, **_: calls.append(argv[:2])
                or _Proc(returncode=0),
            ),
        ):
            data = run_mod._boot_backend(
                _MigArgs(), Output(json_mode=True), frontend=plan
            )
        self.assertEqual(data["endpoint"], "http://localhost:3001")
        self.assertNotIn(["docker", "rm"], calls)
        self.assertNotIn(["docker", "run"], calls)

    def test_a_recreate_with_no_dev_server_keeps_the_running_app_url(self):
        # As for the origins: the dev server the stack links to may still be
        # running, so a run with no dev server that recreates the container (an
        # edited config, or --rebuild) passes the URL it was started with.
        stamped = {
            **_shared.config_fingerprint(origins=_ORIGINS_3001),
            _shared.AMPLIFY_CONFIG_FILENAME: "an-older-digest",
        }
        url = "AWS_AMPLIFY_APP_URL=http://localhost:3001"
        for rebuild in (False, True):
            with self.subTest(rebuild=rebuild):
                argv = self._cold_boot(
                    None,
                    stamped=stamped,
                    rebuild=rebuild,
                    container_env={
                        run_mod.APP_URL_ENV: "http://localhost:3001"
                    },
                )
                self.assertEqual(self._app_url_env(argv), [url])
                if rebuild:
                    self.assertIsNone(self.check_args)
                else:
                    self.assertEqual(self._app_url_env(self.check_args), [url])
        # A stack started without one gets none.
        argv = self._cold_boot(None, stamped=stamped)
        for booted in (argv, self.check_args):
            self.assertEqual(self._app_url_env(booted), [])


class TestOriginChangeIsAConfigChange(unittest.TestCase):
    """changed_config_files reports a change of the frontend origins the container trusts."""

    FILES = {
        name: _shared.CONFIG_ABSENT for name in _shared.LOCAL_CONFIG_FILES
    }

    def _changed(self, stamped, origins):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.object(
            _shared, "container_config_fingerprint", return_value=stamped
        ):
            return _shared.changed_config_files(
                "amplify_demo", Path(tmp.name), origins=origins
            )

    def test_a_container_without_origins_restarts_for_a_planned_frontend(self):
        self.assertEqual(
            self._changed(self.FILES, _ORIGINS_3001),
            [_shared.FRONTEND_ORIGINS_KEY],
        )

    def test_the_same_origins_do_not_restart(self):
        stamped = {
            **self.FILES,
            _shared.FRONTEND_ORIGINS_KEY: _shared.origins_fingerprint(
                _ORIGINS_3001
            ),
        }
        self.assertEqual(self._changed(stamped, list(_ORIGINS_3001)), [])

    def test_a_moved_port_restarts(self):
        moved = ["http://localhost:3002", "http://127.0.0.1:3002"]
        stamped = {
            **self.FILES,
            _shared.FRONTEND_ORIGINS_KEY: _shared.origins_fingerprint(moved),
        }
        self.assertEqual(
            self._changed(stamped, _ORIGINS_3001),
            [_shared.FRONTEND_ORIGINS_KEY],
        )

    def test_a_run_with_no_dev_server_keeps_the_running_origins(self):
        stamped = {
            **self.FILES,
            _shared.FRONTEND_ORIGINS_KEY: _shared.origins_fingerprint(
                _ORIGINS_3001
            ),
        }
        self.assertEqual(self._changed(stamped, None), [])

    def test_unreadable_labels_are_no_evidence(self):
        self.assertEqual(self._changed({}, _ORIGINS_3001), [])

    def test_no_origins_is_the_absent_fingerprint(self):
        self.assertEqual(
            _shared.origins_fingerprint([]), _shared.CONFIG_ABSENT
        )


class TestUntrustedOriginWarning(unittest.TestCase):
    """After boot, run checks the stack trusts the dev server's origin, and says how to fix it."""

    def _warn(self, allowed):
        out = _CollectOut()
        with patch.object(
            run_mod._health_mod, "cors_allows", return_value=allowed
        ) as probe:
            run_mod._warn_untrusted_origins(
                out, "http://localhost:3005", "http://localhost:3001"
            )
        return out, probe

    def test_an_untrusted_origin_warns_with_the_fix(self):
        out, _ = self._warn(False)
        (warning,) = out.warnings
        self.assertIn("http://localhost:3001", warning)
        self.assertIn('"http://localhost:3001"', warning)
        self.assertIn("trustedOrigins", warning)
        self.assertIn("backend.auth in amplify.jsonc", warning)

    def test_probes_the_session_and_data_api_routes_on_ipv4_loopback(self):
        out, probe = self._warn(True)
        self.assertEqual(
            [c.args[:2] for c in probe.call_args_list],
            [
                (
                    "http://127.0.0.1:3005/auth/get-session",
                    "http://localhost:3001",
                ),
                ("http://127.0.0.1:3005/rest/", "http://localhost:3001"),
            ],
        )
        self.assertEqual(out.warnings, [])

    def test_an_unanswered_probe_does_not_warn(self):
        out, _ = self._warn(None)
        self.assertEqual(out.warnings, [])

    def test_an_endpoint_without_a_usable_port_is_not_probed(self):
        for endpoint in ("http://localhost", "http://localhost:abc", ""):
            with (
                self.subTest(endpoint=endpoint),
                patch.object(run_mod._health_mod, "cors_allows") as probe,
            ):
                run_mod._warn_untrusted_origins(
                    _CollectOut(), endpoint, "http://localhost:3001"
                )
            probe.assert_not_called()


class TestRunFrontendUsesThePlan(_ChdirTmp):
    def test_the_lock_file_picks_the_manager_that_forwards_the_port_args(self):
        # Only npm needs the `--` before the script's arguments.
        self._write("package.json", json.dumps({"scripts": {"dev": "vite"}}))
        plan = run_mod.FrontendPlan(
            3001, ["--port", "3001", "--strictPort"], _ORIGINS_3001
        )
        for lock_file, argv in (
            (
                "pnpm-lock.yaml",
                ["pnpm", "dev", "--port", "3001", "--strictPort"],
            ),
            ("yarn.lock", ["yarn", "dev", "--port", "3001", "--strictPort"]),
        ):
            with self.subTest(lock_file=lock_file):
                self._write(lock_file, "")
                with patch.object(run_mod, "subprocess") as sp:
                    sp.Popen.return_value = _Proc(returncode=0)
                    run_mod._run_frontend(
                        _Args(), Output(json_mode=True), None, plan
                    )
                os.remove(lock_file)
                self.assertEqual(sp.Popen.call_args.args[0], argv)

    def test_the_dev_script_gets_the_port_args(self):
        self._write("package.json", json.dumps({"scripts": {"dev": "vite"}}))
        plan = run_mod.FrontendPlan(
            3001, ["--port", "3001", "--strictPort"], _ORIGINS_3001
        )
        out = Output(json_mode=True)
        with (
            patch.object(run_mod, "subprocess") as sp,
            patch.object(out, "info") as info,
        ):
            sp.Popen.return_value = _Proc(returncode=0)
            run_mod._run_frontend(
                _Args(), out, {"endpoint": "http://localhost:3000"}, plan
            )
        self.assertEqual(
            sp.Popen.call_args.args[0],
            ["npm", "run", "dev", "--", "--port", "3001", "--strictPort"],
        )
        self.assertEqual(
            sp.Popen.call_args.kwargs["env"][run_mod.FRONTEND_PORT_ENV], "3001"
        )
        data = info.call_args.kwargs["data"]
        self.assertEqual(
            data["command"], "npm run dev -- --port 3001 --strictPort"
        )
        self.assertEqual(data["trusted_origins"], _ORIGINS_3001)


class TestMailpitImage(unittest.TestCase):
    REGISTRY = "111122223333.dkr.ecr.us-east-1.amazonaws.com"

    def test_an_image_that_is_not_a_release_runs_the_mailpit_beside_it(
        self,
    ):
        from awscli.customizations.amplifygen3.local import _shared

        with patch.object(_shared, "MAILPIT_IMAGE_OVERRIDE", None):
            self.assertEqual(
                _shared.mailpit_image(
                    f"{self.REGISTRY}/amplify-local@sha256:ab", "arm64"
                ),
                f"{self.REGISTRY}/amplify-local-mailpit:latest-arm64",
            )

    def test_a_namespaced_image_keeps_its_namespace(self):
        # An ECR Public alias is part of the repository path.
        from awscli.customizations.amplifygen3.local import _shared

        with patch.object(_shared, "MAILPIT_IMAGE_OVERRIDE", None):
            self.assertEqual(
                _shared.mailpit_image(
                    "public.ecr.aws/ns/amplify-local:latest-arm64", "arm64"
                ),
                "public.ecr.aws/ns/amplify-local-mailpit:latest-arm64",
            )

    def test_the_mailpit_repository_beside_an_image_is_amplify_local_mailpit(
        self,
    ):
        # Beside any image but the release (`_mailpit_for`).
        from awscli.customizations.amplifygen3.local import _shared

        with patch.object(_shared, "MAILPIT_IMAGE_OVERRIDE", None):
            for backend, mailpit in (
                (
                    "111122223333.dkr.ecr.us-east-2.amazonaws.com/amplify-local:current",
                    "111122223333.dkr.ecr.us-east-2.amazonaws.com/amplify-local-mailpit",
                ),
                ("reg/my-backend:dev", "reg/amplify-local-mailpit"),
                ("reg/amplify-local-me:dev", "reg/amplify-local-mailpit"),
            ):
                with self.subTest(backend=backend):
                    self.assertEqual(
                        _shared.mailpit_image(backend, "arm64"),
                        f"{mailpit}:latest-arm64",
                    )

    def test_override_wins(self):
        from awscli.customizations.amplifygen3.local import _shared

        with patch.object(_shared, "MAILPIT_IMAGE_OVERRIDE", "m@sha256:cd"):
            self.assertEqual(
                _shared.mailpit_image("r/amplify-local@sha256:ab", "amd64"),
                "m@sha256:cd",
            )

    def test_override_is_read_from_its_variable(self):
        from tests.unit.customizations.amplifygen3.local.test_db_core import (
            override_read_at_import,
        )

        for env, expected in (
            ({"AWS_AMPLIFY_MAILPIT_IMAGE": "new@sha256:1"}, "new@sha256:1"),
            ({}, "None"),
        ):
            self.assertEqual(
                override_read_at_import(
                    "local._shared", "MAILPIT_IMAGE_OVERRIDE", env
                ),
                expected,
            )


class TestEnsureStackNetwork(unittest.TestCase):
    """The stack's network: a runtime that cannot create it says why, never "not found" later."""

    POOLS = (
        "Error response from daemon: all predefined address pools have been fully subnetted: "
        "could not find an available, non-overlapping IPv4 address pool among the defaults "
        "to assign to the network"
    )

    def setUp(self):
        from awscli.customizations.amplifygen3.local import _shared

        self.shared = _shared
        for name, value in (
            ("runtime_path", "/usr/bin/docker"),
            ("runtime_cli", "docker"),
            ("runtime_name", "Docker"),
        ):
            patcher = patch.object(_shared, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _ensure(self, inspects, create):
        """`inspects`: the return codes of successive `network inspect` calls."""
        inspects = list(inspects)

        def fake(cmd, **_):
            if cmd[1:3] == ["network", "inspect"]:
                return _Proc(returncode=inspects.pop(0))
            if cmd[1:3] == ["network", "create"]:
                return create
            if cmd[1:3] == ["network", "ls"]:
                # No stack networks to reclaim (TestStackNetworkReclaim has some).
                return _Proc()
            raise AssertionError(cmd)

        with patch.object(
            self.shared.subprocess, "run", side_effect=fake
        ) as run:
            try:
                self.shared.ensure_mailpit_network("amplify_demo_net")
                return None, run
            except self.shared.NetworkCreateError as e:
                return e, run

    def test_an_existing_network_is_left_alone(self):
        error, run = self._ensure([0], None)
        self.assertIsNone(error)
        self.assertEqual(run.call_count, 1)

    def test_a_missing_network_is_created(self):
        error, _ = self._ensure([1], _Proc())
        self.assertIsNone(error)

    def test_exhausted_address_pools_are_reported_with_their_fix(self):
        error, _ = self._ensure([1, 1], _Proc(returncode=1, stderr=self.POOLS))
        self.assertIsInstance(error, self.shared.NetworkCreateError)
        self.assertTrue(error.pools_exhausted)
        self.assertIn(
            "could not create the Docker network amplify_demo_net", str(error)
        )
        self.assertIn("non-overlapping IPv4 address pool", str(error))
        resolution = self.shared.network_create_resolution(error)
        # Never a blanket prune: the networks are not all this CLI's.
        self.assertNotIn("prune", resolution)
        self.assertIn("docker network rm", resolution)
        self.assertIn("default-address-pools", resolution)

    def test_another_create_failure_names_the_runtimes_error(self):
        error, _ = self._ensure(
            [1, 1], _Proc(returncode=1, stderr="permission denied")
        )
        self.assertFalse(error.pools_exhausted)
        self.assertIn("permission denied", str(error))
        self.assertNotIn("prune", self.shared.network_create_resolution(error))

    def test_finch_is_not_told_to_prune(self):
        # Finch removes a network a stopped container still references, stranding its ports.
        error, _ = self._ensure(
            [1, 1], _Proc(returncode=1, stderr="no available subnet")
        )
        self.assertTrue(error.pools_exhausted)
        with (
            patch.object(self.shared, "runtime_cli", return_value="finch"),
            patch.object(self.shared, "runtime_name", return_value="Finch"),
        ):
            resolution = self.shared.network_create_resolution(error)
        self.assertNotIn("prune", resolution)
        self.assertIn("finch network rm", resolution)

    def test_a_network_another_process_created_meanwhile_is_no_error(self):
        error, _ = self._ensure(
            [1, 0], _Proc(returncode=1, stderr="network with name exists")
        )
        self.assertIsNone(error)

    def test_stop_and_destroy_restore_the_network_on_a_best_effort_basis(self):
        failure = self.shared.NetworkCreateError(
            "could not create", pools_exhausted=True
        )
        with (
            patch.object(
                self.shared, "_any_container_may_exist", return_value=True
            ),
            patch.object(
                self.shared, "ensure_mailpit_network", side_effect=failure
            ) as ensure,
        ):
            self.shared.restore_stack_network("demo")
        ensure.assert_called_once_with("amplify_demo_net")


class TestStackNetworkReclaim(unittest.TestCase):
    """When the address pools are used up, `run` frees the networks of local backends
    that are not running and tries once more; a running stack keeps its network."""

    def setUp(self):
        from awscli.customizations.amplifygen3.local import _shared

        self.shared = _shared
        self.finch = FakeFinch()
        self.finch.max_networks = 3
        for name, value in (
            ("runtime_path", "/usr/bin/docker"),
            ("runtime_cli", "docker"),
            ("runtime_name", "Docker"),
        ):
            patcher = patch.object(_shared, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = patch.object(_shared, "STOPPED_LOGS_DIR", Path(tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(
            _shared.subprocess, "run", side_effect=self.finch
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _stack(self, project, state):
        """A project's stack and Mailpit containers on its network, in `state`."""
        network = f"amplify_{project}_net"
        self.finch.networks.add(network)
        self.finch.add_container(
            f"amplify_{project}", network, (), state=state, output="ready\n"
        )
        self.finch.add_container(
            f"amplify_{project}_mailpit", network, (), state=state
        )
        self.finch.volumes.add(f"amplify_{project}_data")

    def test_a_stopped_stacks_network_is_freed_for_the_new_one(self):
        self._stack("old", "exited")
        self._stack("live", "running")
        self.finch.networks.add("someone-elses")
        self.shared.ensure_mailpit_network("amplify_new_net")
        self.assertIn("amplify_new_net", self.finch.networks)
        # The stopped stack went as `local stop` removes it: output kept, data kept.
        self.assertNotIn("amplify_old_net", self.finch.networks)
        self.assertNotIn("amplify_old", self.finch.containers)
        self.assertNotIn("amplify_old_mailpit", self.finch.containers)
        self.assertIn("amplify_old_data", self.finch.volumes)
        self.assertTrue(self.shared.stopped_logs_path("amplify_old").is_file())
        # A running stack, and a network that is not a stack's, are left alone.
        self.assertIn("amplify_live_net", self.finch.networks)
        self.assertEqual(self.finch.containers["amplify_live"]["state"], "running")
        self.assertIn("someone-elses", self.finch.networks)

    def test_a_leftover_network_with_no_containers_is_freed(self):
        self.finch.networks.update(
            {"amplify_gone_net", "amplify_gone2_net", "amplify_gone3_net"}
        )
        self.shared.ensure_mailpit_network("amplify_new_net")
        self.assertEqual(self.finch.networks, {"amplify_new_net"})

    def test_running_stacks_are_named_when_nothing_could_be_freed(self):
        self._stack("a", "running")
        self._stack("b", "running")
        self.finch.networks.add("someone-elses")
        with self.assertRaises(self.shared.NetworkCreateError) as caught:
            self.shared.ensure_mailpit_network("amplify_new_net")
        error = caught.exception
        self.assertTrue(error.pools_exhausted)
        self.assertEqual(error.held, ("a", "b"))
        resolution = self.shared.network_create_resolution(error)
        self.assertIn("a, b", resolution)
        self.assertIn("aws amplifygen3 local stop", resolution)
        self.assertNotIn("prune", resolution)
        self.assertEqual(
            {c["state"] for c in self.finch.containers.values()}, {"running"}
        )

    def test_a_stopped_stack_whose_output_cannot_be_saved_keeps_its_network(self):
        self._stack("old", "exited")
        self.finch.networks.update({"x", "y"})
        self.finch.logs_error = "no such file"
        with self.assertRaises(self.shared.NetworkCreateError):
            self.shared.ensure_mailpit_network("amplify_new_net")
        self.assertIn("amplify_old_net", self.finch.networks)
        self.assertIn("amplify_old", self.finch.containers)


class TestNetworkCreateFailureStopsRun(_ChdirTmp):
    """`run` stops at a network it cannot create: Mailpit and the stack would both fail on it."""

    def test_the_runtimes_reason_and_its_fix_are_the_error(self):
        failure = run_mod.NetworkCreateError(
            "could not create the Docker network amplify_demo_net: could not find an available, "
            "non-overlapping IPv4 address pool",
            pools_exhausted=True,
        )
        out = MagicMock()
        out.error.side_effect = LocalCommandExit(1)
        with (
            patch.object(
                run_mod,
                "_read_config",
                return_value={"project": {"name": "demo"}},
            ),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=False),
            patch.object(run_mod, "ensure_db_password", return_value="pw"),
            patch.object(run_mod, "verify_signatures", return_value=False),
            patch.object(run_mod, "_resolve_image_uri", return_value=_PINNED),
            patch.object(run_mod, "_verified_pull", return_value=None),
            patch.object(run_mod, "_image_exists", return_value=True),
            patch.object(
                run_mod, "ensure_mailpit_network", side_effect=failure
            ),
            patch.object(run_mod, "start_mailpit") as mailpit,
            self.assertRaises(LocalCommandExit),
        ):
            run_mod._boot_backend(_MigArgs(), out)
        code, message = out.error.call_args.args
        self.assertEqual(code, "network_create_failed")
        self.assertIn("non-overlapping IPv4 address pool", message)
        self.assertNotIn("not found", message)
        resolution = out.error.call_args.kwargs["resolution"]
        self.assertNotIn("prune", resolution)
        self.assertIn("docker network rm", resolution)
        mailpit.assert_not_called()


class TestMailpitPullProgress(unittest.TestCase):
    """The Mailpit pull, like the backend image pull (`TestPullImageProgress`), lets
    the container runtime print its progress on a terminal, and captures it in JSON
    mode and off a terminal. Its error output is captured either way, so a pull the
    registry refuses is still told apart (`_pull_refused`) and quoted."""

    TAG = "reg/amplify-local-mailpit:latest-arm64"
    DIGEST = "reg/amplify-local-mailpit@sha256:ab"

    def _pull(
        self,
        out,
        image=TAG,
        present=False,
        ticking=True,
        returncode=0,
        stderr="",
    ):
        """Run `_pull_mailpit_image`; return (the kwargs of each pull, the error raised)."""
        pulls = []

        def fake(cmd, **kwargs):
            if cmd[1:3] == ["image", "inspect"]:
                return _Proc(returncode=0 if present else 1)
            pulls.append(kwargs)
            return _Proc(returncode=returncode, stderr=stderr)

        with (
            patch.object(_shared.subprocess, "run", side_effect=fake),
            patch.object(_shared, "runtime_cli", return_value="docker"),
            patch.object(_progress, "progress_enabled", return_value=ticking),
            patch.object(_shared.time, "sleep"),
        ):
            try:
                _shared._pull_mailpit_image(image, out=out)
            except MailpitStartError as e:
                return pulls, e
        return pulls, None

    @staticmethod
    def _captures_stdout(kwargs):
        return (
            bool(kwargs.get("capture_output"))
            or kwargs.get("stdout") == subprocess.PIPE
        )

    def test_on_a_terminal_the_runtime_prints_its_progress(self):
        out = _CollectOut(json_mode=False)
        (kwargs,), error = self._pull(out)
        self.assertIsNone(error)
        self.assertFalse(self._captures_stdout(kwargs))
        self.assertEqual(kwargs.get("stderr"), subprocess.PIPE)
        self.assertEqual(out.infos, ["Pulling the Mailpit image..."])

    def test_json_mode_and_a_pipe_capture_it(self):
        for name, out, ticking in (
            ("json", _CollectOut(json_mode=True), True),
            ("pipe", _CollectOut(json_mode=False), False),
        ):
            with self.subTest(name):
                (kwargs,), _ = self._pull(out, ticking=ticking)
                self.assertTrue(self._captures_stdout(kwargs))
                self.assertEqual(kwargs.get("stderr"), subprocess.PIPE)
                self.assertEqual(out.infos, ["Pulling the Mailpit image..."])

    def test_a_refusal_on_a_terminal_is_still_read_and_not_retried(self):
        pulls, error = self._pull(
            _CollectOut(json_mode=False), returncode=1, stderr=_REFUSED_PULL
        )
        self.assertEqual(len(pulls), 1)
        self.assertTrue(error.pull_refused)
        self.assertIn(
            "is not authorized to perform: ecr:BatchGetImage", str(error)
        )

    def test_a_present_digest_is_not_pulled_or_announced(self):
        out = _CollectOut(json_mode=False)
        pulls, error = self._pull(out, image=self.DIGEST, present=True)
        self.assertEqual((pulls, error, out.infos), ([], None, []))

    def test_a_present_tag_is_checked_quietly(self):
        # Pulled on every start to see whether it moved: no download to watch.
        out = _CollectOut(json_mode=False)
        (kwargs,), error = self._pull(out, present=True)
        self.assertIsNone(error)
        self.assertTrue(self._captures_stdout(kwargs))
        self.assertEqual(out.infos, [])


class TestStartMailpit(unittest.TestCase):
    """start_mailpit with the container runtime mocked: retries, and the reason when it gives up."""

    IMAGE = "reg/amplify-local-mailpit@sha256:ab"

    def setUp(self):
        from awscli.customizations.amplifygen3.local import _shared

        self.shared = _shared
        for name, value in (
            ("runtime_path", "/usr/bin/docker"),
            ("runtime_cli", "docker"),
            ("container_running", False),
            ("ensure_mailpit_network", None),
            ("ports_outlive_containers", False),
        ):
            patcher = patch.object(_shared, name, return_value=value)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        sleep = patch.object(_shared.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def _runtime(
        self,
        image_present=True,
        pulls=(),
        runs=(),
        pull_stderr="TLS handshake timeout",
        run_stderr="port is already allocated",
    ):
        """A fake `subprocess.run`: `pulls` and `runs` are the return codes of successive
        `pull` / `run` calls (0 once they run out), a failed pull printing `pull_stderr`
        and a failed run `run_stderr`; every other command succeeds."""
        pulls, runs = list(pulls), list(runs)

        def fake(cmd, **_):
            if cmd[1:3] == ["image", "inspect"]:
                return _Proc(returncode=0 if image_present else 1)
            proc = _Proc()
            if cmd[1] == "pull":
                proc.returncode = pulls.pop(0) if pulls else 0
                proc.stderr = pull_stderr
            elif cmd[1] == "run":
                proc.returncode = runs.pop(0) if runs else 0
                proc.stderr = run_stderr
            return proc

        return fake

    def _start(self, fake, ports=None):
        with (
            patch.object(
                self.shared.subprocess, "run", side_effect=fake
            ) as run,
            patch.object(
                self.shared,
                "find_free_port",
                side_effect=ports or (lambda p, *a, **k: p),
            ),
        ):
            try:
                return self.shared.start_mailpit(
                    "demo", self.IMAGE, _CollectOut()
                ), run
            except self.shared.MailpitStartError as e:
                return e, run

    @staticmethod
    def _calls(run, sub):
        return [c.args[0] for c in run.call_args_list if c.args[0][1] == sub]

    def test_starts_on_loopback_without_pulling_a_present_image(self):
        result, run = self._start(self._runtime(), ports=[8125, 1099])
        self.assertEqual(result, ("amplify_demo_net", 8125))
        (cmd,) = self._calls(run, "run")
        self.assertIn("127.0.0.1:1099:1025", cmd)
        self.assertIn("127.0.0.1:8125:8025", cmd)
        self.assertEqual(cmd[cmd.index("--network") + 1], "amplify_demo_net")
        self.assertEqual(self._calls(run, "pull"), [])

    def test_a_present_tag_is_pulled_again_since_it_moves(self):
        with patch.object(
            self, "IMAGE", "reg/amplify-local-mailpit:latest-arm64"
        ):
            result, run = self._start(self._runtime())
        self.assertEqual(
            result, ("amplify_demo_net", self.shared.MAILPIT_UI_PORT)
        )
        self.assertEqual(
            self._calls(run, "pull"),
            [["docker", "pull", "reg/amplify-local-mailpit:latest-arm64"]],
        )

    def test_a_present_tag_runs_when_its_pull_fails(self):
        with patch.object(
            self, "IMAGE", "reg/amplify-local-mailpit:latest-arm64"
        ):
            for stderr in ("TLS handshake timeout", _REFUSED_PULL):
                with self.subTest(stderr=stderr[:30]):
                    result, run = self._start(
                        self._runtime(
                            pulls=[1] * self.shared.MAILPIT_ATTEMPTS,
                            pull_stderr=stderr,
                        )
                    )
                    self.assertEqual(
                        result,
                        ("amplify_demo_net", self.shared.MAILPIT_UI_PORT),
                    )
                    self.assertEqual(len(self._calls(run, "run")), 1)

    def test_an_absent_tag_that_cannot_be_pulled_says_why(self):
        with patch.object(
            self, "IMAGE", "reg/amplify-local-mailpit:latest-arm64"
        ):
            result, _ = self._start(
                self._runtime(
                    image_present=False,
                    pulls=[1] * self.shared.MAILPIT_ATTEMPTS,
                )
            )
        self.assertIsInstance(result, self.shared.MailpitStartError)
        self.assertIn(
            "could not pull reg/amplify-local-mailpit:latest-arm64",
            str(result),
        )

    def test_retries_a_failed_pull(self):
        result, run = self._start(
            self._runtime(image_present=False, pulls=[1, 1, 0])
        )
        self.assertEqual(
            result, ("amplify_demo_net", self.shared.MAILPIT_UI_PORT)
        )
        self.assertEqual(len(self._calls(run, "pull")), 3)

    def test_says_why_when_the_pull_keeps_failing(self):
        result, run = self._start(
            self._runtime(
                image_present=False, pulls=[1] * self.shared.MAILPIT_ATTEMPTS
            )
        )
        self.assertIsInstance(result, self.shared.MailpitStartError)
        self.assertIn(
            f"could not pull {self.IMAGE}: TLS handshake timeout", str(result)
        )
        self.assertFalse(result.pull_refused)
        self.assertEqual(self._calls(run, "run"), [])
        # The network exists anyway, so the runtime container can still join it.
        self.ensure_mailpit_network.assert_called_once_with("amplify_demo_net")

    def test_a_network_gone_since_run_created_it_is_a_mailpit_failure_not_a_crash(
        self,
    ):
        self.ensure_mailpit_network.side_effect = (
            self.shared.NetworkCreateError("could not create")
        )
        result, run = self._start(self._runtime())
        self.assertIsInstance(result, self.shared.MailpitStartError)
        self.assertIn("could not create", str(result))
        self.assertEqual(self._calls(run, "run"), [])

    def test_does_not_retry_a_refused_pull(self):
        for stderr in (
            _REFUSED_PULL,
            # ECR's answer for a repository that does not exist.
            "Error response from daemon: pull access denied for reg/amplify-local-mailpit, "
            "repository does not exist or may require 'docker login': denied: The repository "
            "with name 'amplify-local-mailpit' does not exist in the registry with id '444455556666'",
        ):
            with self.subTest(stderr=stderr[-60:]):
                result, run = self._start(
                    self._runtime(
                        image_present=False,
                        pulls=[1] * self.shared.MAILPIT_ATTEMPTS,
                        pull_stderr=stderr,
                    )
                )
                self.assertEqual(len(self._calls(run, "pull")), 1)
                self.assertIsInstance(result, self.shared.MailpitStartError)
                self.assertTrue(result.pull_refused)
                self.assertIn(
                    f"could not pull {self.IMAGE}: Error response from daemon",
                    str(result),
                )

    def test_retries_a_failure_that_is_not_the_registry_refusing(self):
        for stderr in (
            # The next `local run` logs in again.
            "Error response from daemon: denied: Your authorization token has expired. "
            "Reauthenticate and try again.",
            "Error response from daemon: Head \"https://reg/v2/amplify-local-mailpit/manifests/"
            "sha256:ab\": no basic auth credentials",
            # Local problems, not the registry's answer.
            "permission denied while trying to connect to the Docker daemon socket at "
            "unix:///var/run/docker.sock: dial unix /var/run/docker.sock: connect: permission denied",
            "Error response from daemon: failed to register layer: open /x: permission denied: unknown",
        ):
            with self.subTest(stderr=stderr[:60]):
                result, run = self._start(
                    self._runtime(
                        image_present=False,
                        pulls=[1] * self.shared.MAILPIT_ATTEMPTS,
                        pull_stderr=stderr,
                    )
                )
                self.assertEqual(
                    len(self._calls(run, "pull")), self.shared.MAILPIT_ATTEMPTS
                )
                self.assertFalse(result.pull_refused)

    def test_starts_with_the_runs_output_for_its_pull(self):
        out = _CollectOut(json_mode=False)
        with (
            patch.object(self.shared, "_pull_mailpit_image") as pull,
            patch.object(
                self.shared.subprocess, "run", side_effect=self._runtime()
            ),
            patch.object(
                self.shared, "find_free_port", side_effect=lambda p, *a, **k: p
            ),
        ):
            self.shared.start_mailpit("demo", self.IMAGE, out=out)
        pull.assert_called_once_with(self.IMAGE, out=out)

    def test_retries_on_fresh_ports(self):
        result, run = self._start(
            self._runtime(runs=[1, 0]), ports=[8025, 1025, 8026, 1026]
        )
        self.assertEqual(result, ("amplify_demo_net", 8026))
        first, second = self._calls(run, "run")
        self.assertIn("127.0.0.1:8025:8025", first)
        self.assertIn("127.0.0.1:8026:8025", second)

    def test_skips_a_port_held_on_either_loopback(self):
        # A dev server on [::1]:8025 is invisible to an IPv4-only probe, and the mail
        # URL's `localhost` reaches it first where it resolves to ::1 (macOS).
        with (
            patch.object(
                self.shared, "port_free", side_effect=lambda port: port != 8025
            ),
            patch.object(
                self.shared.subprocess, "run", side_effect=self._runtime()
            ),
        ):
            result = self.shared.start_mailpit(
                "demo", self.IMAGE, _CollectOut()
            )
        self.assertEqual(result, ("amplify_demo_net", 8026))

    def _start_recorded(self, fake, out=None, from_flag=False, free=True):
        """start_mailpit on port 8026, recorded or (`from_flag`) a flag's, each port
        probing as `free` says; return (its result or MailpitPortInUse, its `run`s)."""
        probe = (
            {"return_value": free}
            if isinstance(free, bool)
            else {"side_effect": free}
        )
        with (
            patch.object(self.shared, "port_free", **probe),
            patch.object(
                self.shared.subprocess, "run", side_effect=fake
            ) as run,
        ):
            try:
                result = self.shared.start_mailpit(
                    "demo",
                    self.IMAGE,
                    out or _CollectOut(),
                    port=8026,
                    from_flag=from_flag,
                )
            except self.shared.MailpitPortInUse as e:
                result = e
        return result, self._calls(run, "run")

    def test_a_busy_flag_port_is_refused_not_moved(self):
        out = _CollectOut()
        result, runs = self._start_recorded(
            self._runtime(), out, from_flag=True, free=lambda p: p != 8026
        )
        self.assertIsInstance(result, self.shared.MailpitPortInUse)
        self.assertEqual((result.port, result.claimed), (8026, False))
        self.assertEqual((runs, out.warnings), ([], []))

    def test_a_flag_port_the_runtime_refuses_is_refused_not_moved(self):
        refused = "Bind for 127.0.0.1:8026 failed: port is already allocated"
        result, runs = self._start_recorded(
            self._runtime(runs=[1, 0], run_stderr=refused), from_flag=True
        )
        self.assertIsInstance(result, self.shared.MailpitPortInUse)
        self.assertEqual(len(runs), 1)

    def test_a_flag_port_one_of_this_runs_ports_is_refused_as_claimed(self):
        for running in (False, True):
            with self.subTest(running=running):
                self.container_running.return_value = running
                with (
                    patch.object(self.shared, "port_free", return_value=True),
                    patch.object(
                        self.shared, "published_host_port", return_value=8026
                    ),
                    patch.object(
                        self.shared.subprocess,
                        "run",
                        side_effect=self._runtime(),
                    ) as run,
                ):
                    with self.assertRaises(
                        self.shared.MailpitPortInUse
                    ) as raised:
                        self.shared.start_mailpit(
                            "demo",
                            self.IMAGE,
                            _CollectOut(),
                            port=8026,
                            from_flag=True,
                            avoid={8026},
                        )
                self.assertTrue(raised.exception.claimed)
                self.assertEqual(self._calls(run, "run"), [])

    def test_a_running_sidecar_on_another_port_than_the_flags_is_recreated(
        self,
    ):
        self.container_running.return_value = True
        with patch.object(
            self.shared, "published_host_port", return_value=8025
        ):
            result, runs = self._start_recorded(
                self._runtime(), from_flag=True
            )
        self.assertEqual(result, ("amplify_demo_net", 8026))
        self.assertIn("127.0.0.1:8026:8025", runs[0])

    def test_a_running_sidecar_on_another_port_than_the_recorded_one_is_kept(
        self,
    ):
        self.container_running.return_value = True
        with patch.object(
            self.shared, "published_host_port", return_value=8025
        ):
            result, runs = self._start_recorded(self._runtime())
        self.assertEqual((result, runs), (("amplify_demo_net", 8025), []))

    def test_a_recorded_port_the_runtime_refuses_moves_to_a_free_one(self):
        # Docker without its userland proxy: the probe sees a published port free.
        out = _CollectOut()
        refused = "Bind for 127.0.0.1:8026 failed: port is already allocated"
        result, (first, second) = self._start_recorded(
            self._runtime(runs=[1, 0], run_stderr=refused), out
        )
        self.assertEqual(result, ("amplify_demo_net", 8025))
        self.assertIn("127.0.0.1:8026:8025", first)
        self.assertIn("127.0.0.1:8025:8025", second)
        [moved] = out.warnings
        self.assertIn("local.mail_port", moved)

    def test_a_failed_start_that_names_no_port_keeps_the_recorded_one(self):
        result, runs = self._start_recorded(self._runtime(runs=[1, 0]))
        self.assertEqual(result, ("amplify_demo_net", 8026))
        self.assertEqual(len(runs), 2)
        for cmd in runs:
            self.assertIn("127.0.0.1:8026:8025", cmd)

    def test_says_why_when_every_start_fails(self):
        result, run = self._start(
            self._runtime(runs=[1] * self.shared.MAILPIT_ATTEMPTS)
        )
        self.assertIsInstance(result, self.shared.MailpitStartError)
        self.assertIn("port is already allocated", str(result))
        self.assertEqual(
            len(self._calls(run, "run")), self.shared.MAILPIT_ATTEMPTS
        )
        # No half-started container is left behind.
        self.assertEqual(
            run.call_args.args[0],
            ["docker", "rm", "-f", "amplify_demo_mailpit"],
        )

    def test_returns_a_running_sidecar_as_is(self):
        self.container_running.return_value = True
        with patch.object(
            self.shared, "published_host_port", return_value=8025
        ):
            result, run = self._start(self._runtime())
        self.assertEqual(result, ("amplify_demo_net", 8025))
        self.assertEqual(self._calls(run, "run"), [])

    def test_restarts_a_running_sidecar_whose_port_cannot_be_read(self):
        self.container_running.return_value = True
        with patch.object(
            self.shared, "published_host_port", return_value=None
        ):
            result, run = self._start(self._runtime())
        self.assertEqual(
            result, ("amplify_demo_net", self.shared.MAILPIT_UI_PORT)
        )
        self.assertEqual(len(self._calls(run, "run")), 1)

    def test_raises_without_a_container_runtime(self):
        self.runtime_path.return_value = None
        result, _ = self._start(self._runtime())
        self.assertIsInstance(result, self.shared.MailpitStartError)


# Docker's refusals of a `run`, as Docker Engine 25 prints them.
_ALLOCATED = (
    "docker: Error response from daemon: driver failed programming external connectivity "
    "on endpoint amplify_demo (80f31adb): Bind for 127.0.0.1:{port} failed: port is already "
    "allocated."
)
_ADDRESS_IN_USE = (
    "docker: Error response from daemon: driver failed programming external connectivity "
    "on endpoint amplify_demo (5bbc2a51): Error starting userland proxy: listen tcp4 "
    "127.0.0.1:{port}: bind: address already in use."
)


class TestTakenPort(unittest.TestCase):
    """_taken_port reads the host port out of a runtime's refusal to publish it."""

    def test_reads_the_port_each_runtime_names(self):
        for stderr, port in [
            # Another container holds it (another `local run`).
            (_ALLOCATED.format(port=3001), 3001),
            # Another process holds it.
            (_ADDRESS_IN_USE.format(port=5433), 5433),
            # Docker Desktop on macOS and Windows.
            (
                "docker: Error response from daemon: Ports are not available: exposing port "
                "TCP 127.0.0.1:54324 -> 0.0.0.0:0: listen tcp 127.0.0.1:54324: bind: address "
                "already in use.",
                54324,
            ),
            (
                "docker: Error response from daemon: Ports are not available: exposing port "
                "TCP 127.0.0.1:3000 -> 0.0.0.0:0: listen tcp 127.0.0.1:3000: bind: Only one "
                "usage of each socket address (protocol/network address/port) is normally "
                "permitted.",
                3000,
            ),
        ]:
            with self.subTest(port=port):
                self.assertEqual(run_mod._taken_port(stderr), port)

    def test_none_when_no_port_is_held(self):
        name_taken = [
            runtime_stderr.stderr(r, "name_taken", "amplify_demo")
            for r in runtime_stderr.STDERR
        ]
        for stderr in [
            *name_taken,
            "docker: no space left on device",
            "",
            None,
        ]:
            with self.subTest(stderr=stderr):
                self.assertIsNone(run_mod._taken_port(stderr))


class TestPortRace(_ChdirTmp):
    """Two `local run` started together probe the same free ports and only the first
    start gets them. A port `run` picked itself is probed just before the start and,
    when taken anyway, retried; a port --port, --db-port or amplify.local.json sets
    is reported, never moved."""

    def _boot(
        self,
        refusals,
        cfg=None,
        args=None,
        held_after=(),
        held=(),
        frontend=None,
        runtime_run=None,
    ):
        """Cold-boot with Docker mocked. `refusals` are the stderr of successive refused
        `run`s; the starts after them succeed. The probe sees `held` busy, and
        `held_after` too once the first start is refused (the stack that won).
        `runtime_run` replaces that runtime fake. Returns the boot's data and `out`, and
        sets self.runs (each `run` argv), self.calls (every runtime argv) and
        self.events (the order of port probes, the image pull and the Mailpit start)."""
        refusals = list(refusals)
        busy = set(held)
        self.runs, self.calls, self.events = [], [], []

        def fake_run(argv, **kwargs):
            self.calls.append(argv)
            if argv[:2] == ["docker", "run"]:
                self.runs.append(argv)
                if refusals:
                    busy.update(held_after)
                    proc = _Proc(returncode=125)
                    proc.stderr = refusals.pop(0)
                    return proc
            return _Proc(returncode=0)

        def port_free(port):
            self.events.append("probe")
            return port not in busy

        def pulled(*a, **k):
            self.events.append("pull")
            return _PULLED

        def mailpit(*a, **k):
            self.events.append("mailpit")
            return ("amplify_demo_net", None)

        out = MagicMock()
        with (
            patch.object(
                run_mod,
                "_read_config",
                return_value=cfg or {"project": {"name": "demo"}},
            ),
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(run_mod, "_container_running", return_value=False),
            patch.object(run_mod, "_port_free", side_effect=port_free),
            patch.object(run_mod, "ensure_db_password", return_value="pw"),
            patch.object(
                run_mod,
                "_resolve_image_uri",
                return_value=TestGuiHostFacts.IMAGE,
            ),
            patch.object(run_mod, "_verified_pull", side_effect=pulled),
            patch.object(run_mod, "start_mailpit", side_effect=mailpit),
            patch.object(run_mod, "remove_mailpit") as remove_mailpit,
            patch.object(
                run_mod, "_host_arch_tag", return_value="latest-arm64"
            ),
            patch.object(run_mod, "_wait_healthy", return_value=True),
            patch.object(run_mod, "_sync_migrations", return_value=({}, [])),
            patch.object(
                run_mod.subprocess, "run", side_effect=runtime_run or fake_run
            ),
        ):
            data = run_mod._boot_backend(
                args or _MigArgs(), out, frontend=frontend
            )
        self.remove_mailpit = remove_mailpit
        return data, out

    _flag_values = TestGuiHostFacts._flag_values

    def _ports(self, gateway, db, gui):
        return [
            f"127.0.0.1:{gateway}:{run_mod.GATEWAY_PORT}",
            f"127.0.0.1:{db}:5432",
            f"127.0.0.1:{gui}:{run_mod.LOCAL_GUI_PORT}",
        ]

    def _recorded(self):
        path = Path("amplify.local.json")
        return (
            json.loads(path.read_text()).get("local")
            if path.exists()
            else None
        )

    def test_a_port_another_stack_took_after_the_probe_is_retried_on_fresh_ports(
        self,
    ):
        # The other stack probed the same ports and started first, so it holds them all.
        data, out = self._boot(
            [_ALLOCATED.format(port=3001)], held_after=(3001, 5432, 54323)
        )
        out.error.assert_not_called()
        first, second = self.runs
        self.assertEqual(
            self._flag_values(first, "-p"), self._ports(3001, 5432, 54323)
        )
        self.assertEqual(
            self._flag_values(second, "-p"), self._ports(3002, 5433, 54324)
        )
        self.assertIn("AUTH_BASE_URL=http://localhost:3002", second)
        self.assertIn("AWS_AMPLIFY_HOST_DB_PORT=5433", second)
        # Docker created the refused container before the publish failed; its name would
        # block the retry.
        between = self.calls[
            self.calls.index(first) + 1 : self.calls.index(second)
        ]
        self.assertIn(["docker", "rm", "-f", "amplify_demo"], between)
        self.assertTrue(
            any("3001" in c.args[0] for c in out.info.call_args_list)
        )
        # The result and amplify.local.json name only the ports the stack started on.
        self.assertEqual(data["endpoint"], "http://localhost:3002")
        recorded = self._recorded()
        self.assertEqual(
            (recorded["port"], recorded["db_port"], recorded["gui_port"]),
            (3002, 5433, 54324),
        )

    def test_the_refused_port_is_skipped_even_when_it_probes_free(self):
        # Ports the probe still sees free keep their defaults.
        data, out = self._boot([_ALLOCATED.format(port=5432)])
        out.error.assert_not_called()
        self.assertEqual(
            self._flag_values(self.runs[1], "-p"),
            self._ports(3001, 5433, 54323),
        )

    def test_every_picked_port_can_move_once(self):
        refusals = [_ALLOCATED.format(port=p) for p in (3001, 5432, 54323)]
        data, out = self._boot(refusals)
        out.error.assert_not_called()
        self.assertEqual(
            self._flag_values(self.runs[-1], "-p"),
            self._ports(3002, 5433, 54324),
        )

    def test_a_port_another_process_holds_is_a_port_conflict_not_a_name_conflict(
        self,
    ):
        # "address already in use": the start is retried with that port skipped, not
        # re-run on the same ports.
        data, out = self._boot([_ADDRESS_IN_USE.format(port=5432)])
        out.error.assert_not_called()
        self.assertEqual(len(self.runs), 2)
        self.assertEqual(
            self._flag_values(self.runs[1], "-p"),
            self._ports(3001, 5433, 54323),
        )

    def test_ports_are_probed_just_before_the_start(self):
        # Not before the image pull and the Mailpit start, which can take a minute.
        self._boot([])
        self.assertEqual(self.events[:2], ["pull", "mailpit"])
        self.assertGreaterEqual(self.events.count("probe"), 3, self.events)

    def test_gives_up_after_run_attempts(self):
        refusals = [
            _ALLOCATED.format(port=3000 + i)
            for i in range(run_mod.RUN_ATTEMPTS)
        ]
        data, out = self._boot(refusals)
        self.assertIsNone(data)
        self.assertEqual(len(self.runs), run_mod.RUN_ATTEMPTS)
        kind, message = out.error.call_args.args
        self.assertEqual(kind, run_mod.PORT_IN_USE)
        self.assertIn("port is already allocated", message)
        resolution = out.error.call_args.kwargs["resolution"]
        self.assertIn("aws amplifygen3 local run", resolution)
        self.assertIn("--port", resolution)
        self.assertIn("--gui-port", resolution)
        self.assertNotIn("ps -a", resolution)
        # Nothing is left behind and nothing is recorded.
        self.assertEqual(
            self.calls[-1], ["docker", "rm", "-f", "amplify_demo"]
        )
        self.remove_mailpit.assert_called_once_with("demo")
        self.assertIsNone(self._recorded())

    def test_no_free_port_is_reported_and_mailpit_removed(self):
        data, out = self._boot([], held=range(3001, 3101))
        self.assertIsNone(data)
        self.assertEqual(self.runs, [])
        kind, message = out.error.call_args.args
        self.assertEqual(kind, run_mod.PORT_IN_USE)
        self.assertIn("3001", message)
        self.remove_mailpit.assert_called_once_with("demo")

    def test_a_port_set_with_a_flag_is_reported_not_moved(self):
        args = _MigArgs()
        args.port = 3005
        data, out = self._boot([_ALLOCATED.format(port=3005)], args=args)
        self.assertIsNone(data)
        self.assertEqual(len(self.runs), 1)
        kind, message = out.error.call_args.args
        self.assertEqual(kind, run_mod.PORT_IN_USE)
        self.assertIn("3005", message)
        resolution = out.error.call_args.kwargs["resolution"]
        self.assertIn("--port 3005", resolution)
        self.assertNotIn("amplify.local.json", resolution)
        self.assertEqual(
            self.calls[-1], ["docker", "rm", "-f", "amplify_demo"]
        )
        self.assertIsNone(self._recorded())

    _RECORDED = {
        "project": {"name": "demo"},
        "local": {"port": 3001, "db_port": 5433, "gui_port": 54324},
    }

    def _warned(self, out, port):
        return [
            c.args[0]
            for c in out.warn.call_args_list
            if str(port) in c.args[0]
        ]

    def test_free_recorded_ports_are_reused(self):
        data, out = self._boot([], cfg=self._RECORDED)
        out.error.assert_not_called()
        self.assertFalse(
            any(
                "amplify.local.json" in c.args[0]
                for c in out.warn.call_args_list
            )
        )
        self.assertEqual(
            self._flag_values(self.runs[0], "-p"),
            self._ports(3001, 5433, 54324),
        )

    def test_recorded_ports_another_stack_holds_are_moved_before_the_start(
        self,
    ):
        # Another project's stack holds this one's recorded ports. The start
        # moves them instead of reaching (or failing on) that stack.
        data, out = self._boot([], cfg=self._RECORDED, held=(3001, 54324))
        out.error.assert_not_called()
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(
            self._flag_values(self.runs[0], "-p"),
            self._ports(3002, 5433, 54323),
        )
        self.assertIn("AUTH_BASE_URL=http://localhost:3002", self.runs[0])
        for port, key in ((3001, "local.port"), (54324, "local.gui_port")):
            warned = self._warned(out, port)
            self.assertEqual(len(warned), 1, out.warn.call_args_list)
            self.assertIn(key, warned[0])
        self.assertEqual(data["endpoint"], "http://localhost:3002")
        recorded = self._recorded()
        self.assertEqual(
            (recorded["port"], recorded["db_port"], recorded["gui_port"]),
            (3002, 5433, 54323),
        )
        self.assertEqual(recorded["endpoint"], "http://localhost:3002")

    def test_two_recorded_ports_with_one_busy_value_both_move(self):
        # A hand-edited amplify.local.json can record one value for two keys.
        cfg = {
            "project": {"name": "demo"},
            "local": {"port": 5000, "db_port": 5000},
        }
        _, out = self._boot([], cfg=cfg, held=(5000,))
        out.error.assert_not_called()
        self.assertEqual(len(self.runs), 1)
        self.assertNotIn(
            "5000", " ".join(self._flag_values(self.runs[0], "-p"))
        )

    def test_a_moved_recorded_port_skips_the_dev_servers_port(self):
        frontend = run_mod.FrontendPlan(3000, [], [])
        _, out = self._boot(
            [], cfg=self._RECORDED, held=(3001,), frontend=frontend
        )
        out.error.assert_not_called()
        self.assertEqual(
            self._flag_values(self.runs[0], "-p"),
            self._ports(3002, 5433, 54324),
        )

    def test_a_recorded_port_the_runtime_refuses_is_moved_and_retried(self):
        # The probe can miss a port another container publishes without a userland proxy.
        data, out = self._boot(
            [_ALLOCATED.format(port=5433)], cfg=self._RECORDED
        )
        out.error.assert_not_called()
        self.assertEqual(len(self.runs), 2)
        self.assertEqual(
            self._flag_values(self.runs[1], "-p"),
            self._ports(3001, 5432, 54324),
        )
        self.assertIn("local.db_port", self._warned(out, 5433)[0])
        self.assertEqual(self._recorded()["db_port"], 5432)

    def test_a_recorded_port_written_as_text_is_still_recognized(self):
        cfg = {"project": {"name": "demo"}, "local": {"port": "3001"}}
        self._boot([], cfg=cfg)
        self.assertEqual(
            self._flag_values(self.runs[0], "-p")[0],
            f"127.0.0.1:3001:{run_mod.GATEWAY_PORT}",
        )
        self._boot([], cfg=cfg, held=(3001,))
        self.assertEqual(
            self._flag_values(self.runs[0], "-p")[0],
            f"127.0.0.1:3002:{run_mod.GATEWAY_PORT}",
        )

    def test_a_busy_flag_port_fails_before_the_runtime_is_asked(self):
        # Finch starts the container even when the host port is held, then health
        # polling reaches the holder; the probe is what catches it.
        args = _MigArgs()
        args.db_port = 5440
        data, out = self._boot([], args=args, cfg=self._RECORDED, held=(5440,))
        self.assertIsNone(data)
        self.assertEqual(self.runs, [])
        kind, message = out.error.call_args.args
        self.assertEqual(kind, run_mod.PORT_IN_USE)
        self.assertIn("5440", message)
        self.assertIn(
            "--db-port 5440", out.error.call_args.kwargs["resolution"]
        )
        self.remove_mailpit.assert_called_once_with("demo")
        # The recorded ports are left as they were.
        self.assertIsNone(self._recorded())

    def test_a_recorded_port_that_is_not_a_port_number_is_reported_before_the_pull(
        self,
    ):
        # A hand edit can leave anything there; nothing is pulled, started or recorded.
        for value in (
            [3000],
            {"port": 3000},
            True,
            3000.5,
            "30a1",
            "\u00b2",
            70000,
            -1,
        ):
            with self.subTest(value=value):
                cfg = {"project": {"name": "demo"}, "local": {"port": value}}
                data, out = self._boot([], cfg=cfg)
                self.assertIsNone(data)
                kind, message = out.error.call_args.args
                self.assertEqual(kind, "invalid_port")
                self.assertIn("local.port", message)
                self.assertIn(
                    "local.port", out.error.call_args.kwargs["resolution"]
                )
                self.assertEqual((self.events, self.calls), ([], []))
                self.assertEqual(self._recorded(), None)

    def test_a_port_flag_that_is_not_a_port_number_is_reported_before_the_pull(
        self,
    ):
        # The flags' integer type does not bound them.
        for key, flag, value in (
            ("port", "--port", 70000),
            ("port", "--port", -1),
            ("db_port", "--db-port", 65536),
        ):
            with self.subTest(flag=flag, value=value):
                args = _MigArgs()
                setattr(args, key, value)
                data, out = self._boot([], args=args)
                self.assertIsNone(data)
                kind, message = out.error.call_args.args
                self.assertEqual(kind, "invalid_port")
                self.assertIn(f"{flag} {value}", message)
                self.assertIn(flag, out.error.call_args.kwargs["resolution"])
                self.assertEqual((self.events, self.calls), ([], []))
                self.assertEqual(self._recorded(), None)

    def test_a_recorded_port_written_as_text_is_used_as_a_number(self):
        cfg = {"project": {"name": "demo"}, "local": {"port": "3001"}}
        data, out = self._boot([], cfg=cfg)
        out.error.assert_not_called()
        self.assertEqual(
            self._flag_values(self.runs[0], "-p")[0],
            f"127.0.0.1:3001:{run_mod.GATEWAY_PORT}",
        )
        self.assertEqual(self._recorded()["port"], 3001)

    def test_a_refused_recorded_gui_port_is_moved(self):
        cfg = {"project": {"name": "demo"}, "local": {"gui_port": 54324}}
        data, out = self._boot([_ALLOCATED.format(port=54324)], cfg=cfg)
        out.error.assert_not_called()
        self.assertEqual(len(self.runs), 2)
        self.assertEqual(
            self._flag_values(self.runs[1], "-p")[2],
            f"127.0.0.1:54323:{run_mod.LOCAL_GUI_PORT}",
        )
        self.assertIn("local.gui_port", self._warned(out, 54324)[0])
        self.assertEqual(self._recorded()["gui_port"], 54323)

    def test_only_the_picked_ports_move_on_a_retry(self):
        cfg = {"project": {"name": "demo"}, "local": {"port": 3001}}
        data, out = self._boot(
            [_ALLOCATED.format(port=5432)], cfg=cfg, held_after=(5432, 54323)
        )
        out.error.assert_not_called()
        self.assertEqual(
            self._flag_values(self.runs[1], "-p"),
            self._ports(3001, 5433, 54324),
        )
        self.assertEqual(data["endpoint"], "http://localhost:3001")

    def test_any_other_refusal_is_not_retried(self):
        data, out = self._boot(
            ["docker: Error response from daemon: no space left on device"]
        )
        self.assertIsNone(data)
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(
            out.error.call_args.args[0], run_mod.RUNTIME_RUN_FAILED
        )
        self.remove_mailpit.assert_called_once_with("demo")

    def test_a_port_refusal_without_a_readable_port_is_not_rerun_on_the_same_ports(
        self,
    ):
        # Not mistaken for a taken container name: re-running would be refused the same way.
        _, out = self._boot(
            ["listen tcp4 :3000: bind: address already in use"]
        )
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(
            out.error.call_args.args[0], run_mod.RUNTIME_RUN_FAILED
        )

    def test_an_earlier_stopped_stack_is_removed_before_the_start(self):
        # It holds the name; each runtime words that refusal its own way.
        for runtime in runtime_stderr.STDERR:
            with self.subTest(runtime=runtime):
                stale = {"amplify_demo"}
                refusal = runtime_stderr.stderr(
                    runtime, "name_taken", "amplify_demo"
                )

                def runtime_run(argv, **kwargs):
                    self.calls.append(argv)
                    if argv[1:3] == ["rm", "-f"]:
                        stale.discard(argv[-1])
                    elif argv[1] == "run":
                        self.runs.append(argv)
                        if "amplify_demo" in stale:
                            return _Proc(returncode=1, stderr=refusal)
                    return _Proc()

                data, out = self._boot([], runtime_run=runtime_run)
                out.error.assert_not_called()
                # Started once, on the ports it would have had anyway.
                (started,) = self.runs
                self.assertEqual(
                    self._flag_values(started, "-p"),
                    self._ports(3001, 5432, 54323),
                )
                self.assertEqual(data["endpoint"], "http://localhost:3001")


class TestFinchStackLifecycle(_ChdirTmp):
    """The stack's own containers, network and port reservations across stop, crash,
    failed start and run, on a runtime that keeps them as Finch does (fake_finch)."""

    NET = "amplify_demo_net"
    RECORDED = {"port": 3000, "db_port": 5432, "gui_port": 54323}

    def setUp(self):
        super().setUp()
        self.finch = FakeFinch()
        self.finch.networks.add(self.NET)
        self._record({})

    def _record(self, local=None):
        doc = {
            "project": {"name": "demo"},
            "local": dict(self.RECORDED if local is None else local),
        }
        Path("amplify.local.json").write_text(json.dumps(doc))

    def _recorded(self):
        return json.loads(Path("amplify.local.json").read_text())["local"]

    def _run(self, args=None, late=True, mailpit=False, frontend=None):
        """`local run` against self.finch, on a runtime whose removed containers'
        ports look held a while (`late`: Finch in its VM); return (data, out).
        `mailpit`: start the Mailpit sidecar on self.finch too, rather than a
        stand-in that starts none. `frontend`: the dev server's FrontendPlan."""
        finch = self.finch

        def no_mailpit(project, *a, **k):
            # start_mailpit creates the network before anything can fail.
            net = _shared.mailpit_network_name(project)
            finch.networks.add(net)
            return (net, None)

        out = MagicMock()
        with (
            contextlib.ExitStack() as sidecar,
            patch.object(run_mod, "check_auth_config"),
            patch.object(run_mod, "check_client_secrets", return_value=False),
            patch.object(run_mod, "require_runtime_answers"),
            patch.object(
                _shared, "runtime_path", return_value="/usr/bin/docker"
            ),
            patch.object(
                run_mod, "ports_outlive_containers", return_value=late
            ),
            patch.object(run_mod, "_port_free", side_effect=finch.port_free),
            patch.object(run_mod, "ensure_db_password", return_value="pw"),
            patch.object(
                run_mod,
                "_resolve_image_uri",
                return_value=TestGuiHostFacts.IMAGE,
            ),
            patch.object(run_mod, "_verified_pull", return_value=_PULLED),
            patch.object(
                run_mod, "_host_arch_tag", return_value="latest-arm64"
            ),
            patch.object(run_mod, "_wait_healthy", return_value=True),
            patch.object(run_mod, "_sync_migrations", return_value=({}, [])),
            patch.object(
                run_mod.time, "monotonic", side_effect=finch.monotonic
            ),
            patch.object(run_mod.time, "sleep", side_effect=finch.sleep),
            patch.object(run_mod.subprocess, "run", side_effect=finch),
        ):
            if mailpit:
                sidecar.enter_context(
                    patch.object(
                        run_mod,
                        "_mailpit_for",
                        return_value=self.MAILPIT_IMAGE,
                    )
                )
                sidecar.enter_context(
                    patch.object(
                        _shared, "port_free", side_effect=finch.port_free
                    )
                )
                sidecar.enter_context(
                    patch.object(
                        _shared, "ports_outlive_containers", return_value=late
                    )
                )
            else:
                sidecar.enter_context(
                    patch.object(
                        run_mod, "start_mailpit", side_effect=no_mailpit
                    )
                )
            data = run_mod._boot_backend(
                args or _MigArgs(), out, frontend=frontend
            )
        return data, out

    def _moved(self, out):
        return [
            c.args[0]
            for c in out.warn.call_args_list
            if "moves it" in c.args[0]
        ]

    def _destroy(self, late=True):
        """`local destroy --yes` against self.finch."""
        finch = self.finch
        args = type("Args", (), {"yes": True})()
        with (
            patch.object(
                _shared, "runtime_path", return_value="/usr/bin/docker"
            ),
            patch(
                "awscli.customizations.amplifygen3.local._runtime.runtime_path",
                return_value="/usr/bin/docker",
            ),
            patch.object(
                destroy_mod, "ports_outlive_containers", return_value=late
            ),
            patch.object(
                destroy_mod, "port_free", side_effect=finch.port_free
            ),
            patch.object(
                run_mod.time, "monotonic", side_effect=finch.monotonic
            ),
            patch.object(run_mod.time, "sleep", side_effect=finch.sleep),
            patch.object(destroy_mod.subprocess, "run", side_effect=finch),
        ):
            destroy_mod.cmd_destroy(args, MagicMock())

    def _stop(self, late=True):
        """`local stop` against self.finch; return its output."""
        finch = self.finch
        with (
            patch.object(
                _shared, "runtime_path", return_value="/usr/bin/docker"
            ),
            patch(
                "awscli.customizations.amplifygen3.local._runtime.runtime_path",
                return_value="/usr/bin/docker",
            ),
            patch.object(stop_mod, "port_free", side_effect=finch.port_free),
            patch.object(
                _shared.time, "monotonic", side_effect=finch.monotonic
            ),
            patch.object(_shared.time, "sleep", side_effect=finch.sleep),
            patch.object(stop_mod.subprocess, "run", side_effect=finch),
        ):
            out = MagicMock()
            stop_mod.cmd_stop(None, out)
        return out

    def _save_stopped_logs(self):
        """The output a `local stop` on Finch in its VM kept of the container it removed."""
        saved = _shared.stopped_logs_path("amplify_demo")
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_text("the stopped stack's output\n")
        return saved

    def test_the_stack_names_its_database_amplify(self):
        # The image names the database after its default unless the launcher passes
        # POSTGRES_DB.
        def db_env(start):
            return [
                v
                for f, v in zip(start, start[1:])
                if f == "-e" and v.startswith("POSTGRES_DB")
            ]

        self._record()
        data, out = self._run()
        [start] = [c for c in self.finch.calls if c[1] == "run"]
        self.assertEqual(db_env(start), ["POSTGRES_DB=amplify"])

    def test_the_database_url_names_the_login_the_stack_hands_out(self):
        # Not the developer login: the stack hands out amplify_admin,
        # the login the `local db` commands and a deployed backend's use.
        self._record()
        answer = {
            "port": 5432,
            "user": "amplify_admin",
            "database": "amplify",
            "password": "pw",
        }
        with patch.object(
            _db, "_get_database_connection", return_value=answer
        ):
            data, out = self._run()
        out.error.assert_not_called()
        self.assertEqual(
            data["db_url"], "postgresql://amplify_admin@localhost:5432/amplify"
        )
        self.assertEqual(self._recorded()["db_url"], data["db_url"])

    def test_the_database_url_falls_back_when_the_stack_does_not_say(self):
        # No answer, an answer that is not the route's, or a stack on the port that is
        # another app's: amplify_admin, which every image `run` starts has.
        def not_found(body):
            return urllib.error.HTTPError(
                "u", 404, "Not Found", {}, io.BytesIO(body)
            )

        others = {
            "port": 5432,
            "user": "amplify_admin",
            "database": "amplify",
            "password": "theirs",
        }
        cases = [
            (not_found(b"{}"), "amplify_admin"),
            (not_found(b'{"code":"NOT_FOUND"}'), "amplify_admin"),
            (ConnectionRefusedError(), "amplify_admin"),
            (others, "amplify_admin"),
        ]
        for answer, login in cases:
            self.finch = FakeFinch()
            self.finch.networks.add(self.NET)
            self._record()
            stub = (
                {"side_effect": answer}
                if isinstance(answer, Exception)
                else {"return_value": answer}
            )
            with (
                self.subTest(answer=answer),
                patch.object(_db, "_get_database_connection", **stub),
            ):
                data, out = self._run()
                out.error.assert_not_called()
                # On the database `run` started the stack with.
                self.assertEqual(
                    data["db_url"],
                    f"postgresql://{login}@localhost:5432/amplify",
                )
                self.assertEqual(self._recorded()["db_url"], data["db_url"])

    def test_stop_then_run_where_a_stopped_container_keeps_its_ports(self):
        # Finch on macOS forwards a stopped container's ports until it is removed.
        self.finch.stop_keeps_forward = True
        self._record()
        self.finch.add_container(
            "amplify_demo", self.NET, (3000, 5432, 54323), state="running"
        )
        self._stop()
        self.assertTrue(
            all(self.finch.port_free(p) for p in (3000, 5432, 54323))
        )
        data, out = self._run()
        out.error.assert_not_called()
        self.assertEqual(self._moved(out), [])
        self.assertEqual(data["endpoint"], "http://localhost:3000")
        self.assertFalse(_shared.stopped_logs_path("amplify_demo").exists())

    def test_run_drops_the_output_a_stop_kept(self):
        saved = self._save_stopped_logs()
        data, out = self._run()
        out.error.assert_not_called()
        self.assertFalse(saved.exists())

    def test_destroy_drops_the_output_a_stop_kept(self):
        saved = self._save_stopped_logs()
        self._destroy()
        self.assertFalse(saved.exists())

    def test_a_failed_start_leaves_no_container_and_then_removes_the_network(
        self,
    ):
        # Finch cannot remove a container once its network is gone.
        self._record()
        self.finch.fail_next_start = (
            "OCI runtime create failed: exec: no such file or directory"
        )
        data, out = self._run()
        self.assertIsNone(data)
        self.assertEqual(
            out.error.call_args.args[0], run_mod.RUNTIME_RUN_FAILED
        )
        self.assertNotIn("amplify_demo", self.finch.containers)
        self.assertNotIn(self.NET, self.finch.networks)
        calls = self.finch.calls
        self.assertLess(
            max(
                i
                for i, c in enumerate(calls)
                if c == ["docker", "rm", "-f", "amplify_demo"]
            ),
            calls.index(["docker", "network", "rm", self.NET]),
        )

    def test_the_network_stays_while_the_stack_container_cannot_be_removed(
        self,
    ):
        self._record()
        self.finch.fail_next_start = "OCI runtime create failed"
        self.finch.stuck.add("amplify_demo")
        self._run()
        self.assertIn("amplify_demo", self.finch.containers)
        self.assertIn(self.NET, self.finch.networks)

    def test_a_crashed_stack_restarts_on_its_recorded_ports(self):
        # An exited container still reserves its ports until it is removed.
        self._record()
        self.finch.add_container("amplify_demo", self.NET, (3000, 5432, 54323))
        data, out = self._run()
        out.error.assert_not_called()
        self.assertEqual(self._moved(out), [])
        self.assertEqual(data["endpoint"], "http://localhost:3000")
        self.assertEqual(self.finch.leaked, set())

    def test_stop_then_run_keeps_the_ports_the_runtime_releases_late(self):
        # Finch's VM forwards a removed container's ports a few seconds more, so a
        # probe right after the removal sees them held.
        self.finch.linger = 3.0
        self._record()
        self.finch.add_container("amplify_demo", self.NET, (3000, 5432, 54323))
        data, out = self._run()
        out.error.assert_not_called()
        self.assertEqual(self._moved(out), [])
        self.assertEqual(data["endpoint"], "http://localhost:3000")
        recorded = self._recorded()
        self.assertEqual(
            (recorded["port"], recorded["db_port"], recorded["gui_port"]),
            (3000, 5432, 54323),
        )
        self.assertTrue(
            any("Waiting up to" in c.args[0] for c in out.info.call_args_list)
        )
        self.assertLess(self.finch.now, run_mod.PORT_RELEASE_WAIT_SECONDS)

    def test_a_flag_port_the_runtime_releases_late_is_waited_for(self):
        self.finch.linger = 3.0
        self._record()
        self.finch.add_container("amplify_demo", self.NET, (3000, 5432, 54323))
        args = _MigArgs()
        args.port = 3000
        data, out = self._run(args)
        out.error.assert_not_called()
        self.assertEqual(data["endpoint"], "http://localhost:3000")

    def test_the_wait_is_bounded_and_then_the_recorded_port_moves(self):
        self.finch.linger = run_mod.PORT_RELEASE_WAIT_SECONDS + 5
        self._record()
        self.finch.add_container("amplify_demo", self.NET, (3000, 5432, 54323))
        data, out = self._run()
        out.error.assert_not_called()
        self.assertEqual(len(self._moved(out)), 3)
        self.assertGreaterEqual(
            self.finch.now, run_mod.PORT_RELEASE_WAIT_SECONDS
        )
        self.assertLess(self.finch.now, run_mod.PORT_RELEASE_WAIT_SECONDS + 1)
        self.assertEqual(data["endpoint"], "http://localhost:3001")

    def test_a_rebuild_waits_for_the_ports_of_the_stack_it_removed(self):
        # The running stack is removed before the start, not by it.
        self.finch.linger = 3.0
        self._record()
        self.finch.add_container(
            "amplify_demo", self.NET, (3000, 5432, 54323), state="running"
        )
        args = _MigArgs()
        args.rebuild = True
        data, out = self._run(args)
        out.error.assert_not_called()
        self.assertEqual(self._moved(out), [])
        self.assertEqual(data["endpoint"], "http://localhost:3000")

    def test_destroy_then_run_keeps_the_recorded_ports(self):
        # destroy keeps amplify.local.json, and the run after it reuses its ports.
        self.finch.linger = 3.0
        self._record()
        self.finch.add_container("amplify_demo", self.NET, (3000, 5432, 54323))
        self._destroy()
        self.assertNotIn("amplify_demo", self.finch.containers)
        data, out = self._run()
        out.error.assert_not_called()
        self.assertEqual(self._moved(out), [])
        self.assertEqual(data["endpoint"], "http://localhost:3000")

    def test_destroy_does_not_wait_where_ports_are_released_with_the_container(
        self,
    ):
        self._record()
        self.finch.add_container("amplify_demo", self.NET, (3000, 5432, 54323))
        self.finch.leaked.add(3000)
        self._destroy(late=False)
        self.assertEqual(self.finch.sleeps, [])

    def test_no_wait_where_ports_are_released_with_the_container(self):
        # Docker, and Finch on Linux: a port still held is another process's.
        self._record()
        self.finch.add_container("amplify_demo", self.NET, (3000, 5432, 54323))
        self.finch.leaked.add(3000)
        data, out = self._run(late=False)
        self.assertEqual(self.finch.sleeps, [])
        self.assertEqual(data["endpoint"], "http://localhost:3001")

    def test_no_wait_without_a_previous_container(self):
        # Another process's port is moved at once, as before.
        self._record()
        self.finch.leaked.add(3000)
        data, out = self._run()
        self.assertEqual(self.finch.sleeps, [])
        self.assertEqual(data["endpoint"], "http://localhost:3001")

    def test_a_reservation_finch_leaked_names_the_way_to_clear_it(self):
        # No container publishes the port, yet Finch refuses it.
        self.finch.leaked.add(3005)
        args = _MigArgs()
        args.port = 3005
        with patch.object(
            run_mod,
            "stale_port_hint",
            side_effect=lambda port: f" HINT {port}",
        ):
            data, out = self._run(args)
        self.assertIsNone(data)
        self.assertEqual(out.error.call_args.args[0], run_mod.PORT_IN_USE)
        resolution = out.error.call_args.kwargs["resolution"]
        self.assertIn("--port 3005", resolution)
        self.assertTrue(resolution.endswith(" HINT 3005"), resolution)

    def test_gui_port_flag_sets_the_local_gui_port(self):
        args = _MigArgs()
        args.gui_port = 54400
        data, out = self._run(args)
        out.error.assert_not_called()
        self.assertEqual(data["gui_url"], "http://localhost:54400")
        self.assertEqual(self._recorded()["gui_port"], 54400)

    def test_a_busy_gui_port_flag_is_reported_not_moved(self):
        self.finch.leaked.add(54400)
        args = _MigArgs()
        args.gui_port = 54400
        data, out = self._run(args)
        self.assertIsNone(data)
        self.assertEqual(out.error.call_args.args[0], run_mod.PORT_IN_USE)
        self.assertIn(
            "--gui-port 54400", out.error.call_args.kwargs["resolution"]
        )

    def test_a_gui_port_flag_that_is_not_a_port_number_is_refused(self):
        args = _MigArgs()
        args.gui_port = 70000
        data, out = self._run(args)
        self.assertIsNone(data)
        kind, message = out.error.call_args.args
        self.assertEqual(kind, "invalid_port")
        self.assertIn("--gui-port 70000", message)

    def test_run_has_a_gui_port_flag(self):
        names = [a["name"] for a in run_mod.LocalRunCommand.ARG_TABLE]
        self.assertIn("gui-port", names)

    # The mail catcher's web UI and API port. A port picked again on each start
    # moved between this app's restarts, and an agent that remembered one sent
    # `DELETE /api/v1/messages` to another app's inbox.
    MAILPIT_IMAGE = "reg/amplify-local-mailpit@sha256:ab"
    MAIL = _shared.mailpit_container_name("demo")

    def _mail_ui(self, data):
        return data["mail"].get("ui")

    def _stack_with_mailpit(self, mail_port, state="exited"):
        """This app's stack and its sidecar on the recorded `mail_port`, in `state`,
        each still holding its ports."""
        self._record({**self.RECORDED, "mail_port": mail_port})
        self.finch.add_container(
            "amplify_demo", self.NET, (3000, 5432, 54323), state=state
        )
        self.finch.add_container(
            self.MAIL,
            self.NET,
            (1025, mail_port),
            state=state,
            published={_shared.MAILPIT_UI_PORT: mail_port},
        )

    def _assert_mail_kept(self, data, out, port):
        out.error.assert_not_called()
        self.assertEqual(self._moved(out), [])
        self.assertEqual(self._mail_ui(data), f"http://localhost:{port}")

    def test_a_run_records_the_mail_catchers_port_and_url(self):
        data, out = self._run(mailpit=True)
        out.error.assert_not_called()
        recorded = self._recorded()
        self.assertEqual(recorded.get("mail_port"), 8025)
        self.assertEqual(recorded.get("mail_url"), "http://localhost:8025")
        self.assertEqual(self._mail_ui(data), recorded.get("mail_url"))

    def test_a_restart_keeps_the_recorded_mail_port_while_a_lower_one_is_free(
        self,
    ):
        # This app took 8027 while two other apps held 8025 and 8026, and all three
        # have stopped since.
        self._record({**self.RECORDED, "mail_port": 8027})
        data, out = self._run(mailpit=True)
        out.error.assert_not_called()
        self.assertEqual(self._mail_ui(data), "http://localhost:8027")
        self.assertEqual(
            self.finch.containers[self.MAIL]["published"][
                _shared.MAILPIT_UI_PORT
            ],
            8027,
        )
        self.assertEqual(self._moved(out), [])

    def test_a_mail_port_another_app_holds_moves_and_the_move_is_recorded(
        self,
    ):
        # Another app took it while this one was stopped, or a copied
        # amplify.local.json names the port of the checkout it was copied from.
        self._record({**self.RECORDED, "mail_port": 8026})
        self.finch.add_container(
            "amplify_other_mailpit",
            "amplify_other_net",
            (1025, 8026),
            state="running",
        )
        data, out = self._run(mailpit=True)
        out.error.assert_not_called()
        self.assertEqual(self._mail_ui(data), "http://localhost:8025")
        self.assertEqual(self._recorded().get("mail_port"), 8025)
        [moved] = self._moved(out)
        self.assertIn("local.mail_port", moved)
        self.assertIn(_shared.PORT_HELD, moved)
        # This app had no sidecar to remove, so nothing of its own can free the port.
        self.assertEqual(self.finch.sleeps, [])

    def test_a_mail_port_this_run_gives_the_stack_moves_and_says_so(self):
        self._record({**self.RECORDED, "mail_port": 8025})
        args = _MigArgs()
        args.gui_port = 8025
        data, out = self._run(args, mailpit=True)
        out.error.assert_not_called()
        self.assertEqual(data["gui_url"], "http://localhost:8025")
        self.assertEqual(self._mail_ui(data), "http://localhost:8026")
        [moved] = self._moved(out)
        self.assertIn(_shared.PORT_CLAIMED, moved)

    def test_stop_then_run_keeps_the_mail_port_the_runtime_releases_late(self):
        self.finch.linger = 3.0
        self._stack_with_mailpit(8025, state="running")
        self._stop()
        data, out = self._run(mailpit=True)
        self._assert_mail_kept(data, out, 8025)

    def test_a_run_after_a_crash_waits_for_the_mail_port_the_removed_sidecar_held(
        self,
    ):
        # The exited sidecar reserves its ports until `run` removes it.
        self.finch.linger = 3.0
        self._stack_with_mailpit(8025)
        data, out = self._run(mailpit=True)
        self._assert_mail_kept(data, out, 8025)
        self.assertLess(self.finch.now, run_mod.PORT_RELEASE_WAIT_SECONDS)

    def test_a_held_mail_port_moves_at_once_where_ports_go_with_the_container(
        self,
    ):
        # Docker, and Finch on Linux: a port still held once the sidecar is removed is
        # another process's, so waiting for it would only delay the move.
        self._stack_with_mailpit(8025)
        self.finch.leaked.add(8025)
        data, out = self._run(late=False, mailpit=True)
        out.error.assert_not_called()
        [moved] = self._moved(out)
        self.assertIn("local.mail_port", moved)
        self.assertEqual(self._mail_ui(data), "http://localhost:8026")
        self.assertEqual(self.finch.sleeps, [])

    def test_stop_reports_the_mail_port_with_the_stacks_ports(self):
        self._stack_with_mailpit(8025, state="running")
        out = self._stop()
        self.assertEqual(
            out.success.call_args.kwargs["data"]["backend"]["ports"],
            [3000, 5432, 54323, 8025],
        )

    def test_destroy_then_run_keeps_the_recorded_mail_port(self):
        self.finch.linger = 3.0
        self._stack_with_mailpit(8027)
        self._destroy()
        data, out = self._run(mailpit=True)
        self._assert_mail_kept(data, out, 8027)

    def test_a_rebuild_keeps_the_recorded_mail_port(self):
        self.finch.linger = 3.0
        self._stack_with_mailpit(8027, state="running")
        args = _MigArgs()
        args.rebuild = True
        data, out = self._run(args, mailpit=True)
        self._assert_mail_kept(data, out, 8027)

    def test_the_mail_catcher_keeps_off_the_stacks_and_the_dev_servers_ports(
        self,
    ):
        # It starts first, so on one of those ports it would move the stack's
        # recorded port, or take the dev server's.
        self._record({**self.RECORDED, "gui_port": 8025})
        frontend = run_mod.FrontendPlan(
            8026, [], run_mod._loopback_origins(8026), {}
        )
        data, out = self._run(mailpit=True, frontend=frontend)
        out.error.assert_not_called()
        self.assertEqual(self._moved(out), [])
        self.assertEqual(data["gui_url"], "http://localhost:8025")
        self.assertEqual(self._mail_ui(data), "http://localhost:8027")

    def test_a_mail_catcher_that_did_not_start_records_no_mail_port_or_url(
        self,
    ):
        # Either would reach whatever takes the port next.
        self._record(
            {
                **self.RECORDED,
                "mail_port": 8026,
                "mail_url": "http://localhost:8026",
            }
        )
        with patch.object(
            _shared,
            "_pull_mailpit_image",
            side_effect=_shared.MailpitStartError("could not pull it"),
        ):
            data, out = self._run(mailpit=True)
        out.error.assert_not_called()
        self.assertIsNone(self._mail_ui(data))
        recorded = self._recorded()
        self.assertNotIn("mail_port", recorded)
        self.assertNotIn("mail_url", recorded)

    def test_a_recorded_mail_port_that_is_not_a_port_is_refused_before_the_pull(
        self,
    ):
        for value in ("80x", 70000, True, [8026]):
            with self.subTest(value=value):
                self.finch = FakeFinch()
                self.finch.networks.add(self.NET)
                self._record({**self.RECORDED, "mail_port": value})
                with patch.object(run_mod, "_verified_pull") as pull:
                    data, out = self._run(mailpit=True)
                self.assertIsNone(data)
                kind, message = out.error.call_args.args
                self.assertEqual(kind, "invalid_port")
                self.assertIn("local.mail_port in amplify.local.json", message)
                pull.assert_not_called()

    # --mail-port, as --port, --db-port and --gui-port: it forces the port.
    def _mail_flag(self, port, **others):
        args = _MigArgs()
        args.mail_port = port
        for key, value in others.items():
            setattr(args, key, value)
        return args

    def test_a_mail_port_flag_forces_the_port_and_is_recorded(self):
        self._record({**self.RECORDED, "mail_port": 8025})
        data, out = self._run(self._mail_flag(8031), mailpit=True)
        self._assert_mail_kept(data, out, 8031)
        self.assertEqual(self._recorded()["mail_port"], 8031)

    def test_a_busy_mail_port_flag_is_reported_not_moved(self):
        self.finch.leaked.add(8031)
        data, out = self._run(self._mail_flag(8031), mailpit=True)
        self.assertIsNone(data)
        self.assertEqual(out.error.call_args.args[0], run_mod.PORT_IN_USE)
        self.assertIn(
            "--mail-port 8031", out.error.call_args.kwargs["resolution"]
        )
        self.assertEqual(self._moved(out), [])
        # The stack never started, and the sidecar and network went with the start.
        self.assertNotIn("amplify_demo", self.finch.containers)
        self.assertNotIn(self.MAIL, self.finch.containers)

    def test_a_mail_port_flag_on_another_of_this_apps_ports_is_refused_before_the_pull(
        self,
    ):
        # As two port flags on one port: neither moves.
        for args, local, other in (
            (
                self._mail_flag(8031, gui_port=8031),
                self.RECORDED,
                "--gui-port 8031",
            ),
            (
                self._mail_flag(8031),
                {**self.RECORDED, "gui_port": 8031},
                "local.gui_port in amplify.local.json",
            ),
        ):
            with self.subTest(other=other):
                self._record(local)
                with patch.object(run_mod, "_verified_pull") as pull:
                    data, out = self._run(args, mailpit=True)
                self.assertIsNone(data)
                kind, message = out.error.call_args.args
                self.assertEqual(kind, run_mod.PORT_IN_USE)
                self.assertIn("--mail-port 8031", message)
                self.assertIn(other, message)
                pull.assert_not_called()

    def test_a_mail_port_flag_off_a_sidecar_does_not_wait_for_a_port_it_never_held(
        self,
    ):
        # The removed sidecar held 8025; 8031 is another process's, so it fails at once.
        self.finch.linger = 3.0
        self._stack_with_mailpit(8025)
        self.finch.leaked.add(8031)
        data, out = self._run(self._mail_flag(8031), mailpit=True)
        self.assertIsNone(data)
        self.assertEqual(out.error.call_args.args[0], run_mod.PORT_IN_USE)
        self.assertEqual(self.finch.sleeps, [])

    def test_a_mail_port_flag_the_runtime_releases_late_is_waited_for(self):
        self.finch.linger = 3.0
        self._stack_with_mailpit(8031)
        data, out = self._run(self._mail_flag(8031), mailpit=True)
        self._assert_mail_kept(data, out, 8031)

    def test_a_mail_port_flag_that_is_not_a_port_number_is_refused(self):
        with patch.object(run_mod, "_verified_pull") as pull:
            data, out = self._run(self._mail_flag(70000), mailpit=True)
        self.assertIsNone(data)
        kind, message = out.error.call_args.args
        self.assertEqual(kind, "invalid_port")
        self.assertIn("--mail-port 70000", message)
        pull.assert_not_called()

    def test_a_mail_port_flag_moves_a_sidecar_the_restarted_stack_keeps(self):
        # The stack is not running, so this run starts it, and with it the flag applies.
        self._stack_with_mailpit(8025, state="running")
        self.finch.crash("amplify_demo")
        data, out = self._run(self._mail_flag(8031), mailpit=True)
        self._assert_mail_kept(data, out, 8031)

    def test_run_has_a_mail_port_flag(self):
        names = [a["name"] for a in run_mod.LocalRunCommand.ARG_TABLE]
        self.assertIn("mail-port", names)


class TestRecordedPorts(unittest.TestCase):
    """recorded_ports: the ports `local stop` and `local destroy` wait on and report,
    read as `local run` reads them."""

    def test_reads_the_stacks_and_the_mail_catchers_ports_as_run_does(self):
        local = {
            "port": 3001,
            "db_port": "5433",
            "gui_port": 54323,
            "mail_port": 8025,
        }
        self.assertEqual(
            _shared.recorded_ports({"local": local}), [3001, 5433, 54323, 8025]
        )

    def test_skips_what_is_no_port(self):
        local = {
            "port": 70000,
            "db_port": 0,
            "gui_port": True,
            "mail_port": "80x",
        }
        self.assertEqual(_shared.recorded_ports({"local": local}), [])

    def test_no_local_section_is_no_ports(self):
        for config in ({}, {"local": "x"}, []):
            with self.subTest(config=config):
                self.assertEqual(_shared.recorded_ports(config), [])


class TestLinksBlock(unittest.TestCase):
    """In a terminal, `local run` ends with one block of every link, after the
    dev server's own start-up output."""

    BACKEND = {
        "endpoint": "http://localhost:3001",
        "publishable_key": "hpk_v1.local",
        "db_url": "postgresql://amplify_admin@localhost:5432/amplify",
        "gui_url": "http://localhost:54323",
        "mail": {"status": "running", "ui": "http://localhost:8025"},
    }
    FRONTEND = run_mod.FrontendPlan(3000, [], [], {}, "localhost")
    RULE = "  " + "─" * 45
    # A failed block comparison shows every row, so a moved row is visible.
    maxDiff = None

    def _links(self, *args, **kwargs):
        buf = io.StringIO()
        with redirect_stdout(buf):
            run_mod.print_links(*args, **kwargs)
        return buf.getvalue()

    def test_backend_and_dev_server(self):
        # By what the developer opens next: the app, the console and the mail a
        # sign-up sends, then the values the app's code is given.
        self.assertEqual(
            self._links(self.BACKEND, self.FRONTEND),
            "\n".join(
                [
                    "",
                    "  ✓ Your app is running locally",
                    self.RULE,
                    "  App              http://localhost:3000",
                    "  Local console    http://localhost:54323",
                    "  Mail (auth)      http://localhost:8025",
                    "  Backend          http://localhost:3001  (AMPLIFY_BACKEND_URL)",
                    "  Publishable key  hpk_v1.local  (AMPLIFY_BACKEND_PUBLISHABLE_KEY, safe in browser code)",
                    "  Database         postgresql://amplify_admin@localhost:5432/amplify",
                    self.RULE,
                    "  Ctrl-C stops the dev server · 'aws amplifygen3 local stop' stops the backend",
                ]
            )
            + "\n",
        )

    def test_backend_alone(self):
        # No app to link, so the heading names the local backend, as the line
        # above it does.
        self.assertEqual(
            self._links(self.BACKEND),
            "\n".join(
                [
                    "",
                    "  ✓ Local backend is ready",
                    self.RULE,
                    "  Local console    http://localhost:54323",
                    "  Mail (auth)      http://localhost:8025",
                    "  Backend          http://localhost:3001  (AMPLIFY_BACKEND_URL)",
                    "  Publishable key  hpk_v1.local  (AMPLIFY_BACKEND_PUBLISHABLE_KEY, safe in browser code)",
                    "  Database         postgresql://amplify_admin@localhost:5432/amplify",
                    self.RULE,
                ]
            )
            + "\n",
        )

    def test_a_dev_server_alone_lists_only_its_app(self):
        self.assertEqual(
            self._links(None, self.FRONTEND),
            "\n".join(
                [
                    "",
                    "  ✓ Dev server is ready",
                    self.RULE,
                    "  App              http://localhost:3000",
                    self.RULE,
                    "  Ctrl-C stops the dev server",
                ]
            )
            + "\n",
        )

    def test_mail_that_is_not_running_has_no_row(self):
        backend = {
            **self.BACKEND,
            "mail": {"status": "not running", "reason": "x"},
        }
        self.assertNotIn("Mail (auth)", self._links(backend, self.FRONTEND))

    def test_a_dev_server_that_does_not_answer_is_not_called_ready(self):
        text = self._links(self.BACKEND, self.FRONTEND, serving=False)
        self.assertEqual(
            text.splitlines()[1],
            "  Warning: The dev server is not answering on port 3000",
        )
        self.assertIn(
            "  App              http://localhost:3000 (not answering yet)",
            text,
        )
        self.assertNotIn("✓", text)

    def test_a_wildcard_host_is_linked_as_localhost(self):
        frontend = self.FRONTEND._replace(host="0.0.0.0")
        self.assertIn("http://localhost:3000", self._links(None, frontend))


class TestTheLocalConsoleHasOneName(unittest.TestCase):
    """The CLI calls the browser UI at `gui_url` what it calls itself, the local
    console (its tab title and pages). The name is human text only: `gui_url`,
    `gui_port` and `--gui-port` keep theirs."""

    def test_the_help_names_it_and_keeps_the_flag(self):
        (gui_port,) = (
            a
            for a in run_mod.LocalRunCommand.ARG_TABLE
            if a["name"] == "gui-port"
        )
        self.assertTrue(gui_port["help_text"].startswith("Local console port"))
        self.assertIn("local console", run_mod.LocalRunCommand.DESCRIPTION)
        self.assertIn(
            "local console URL", status_mod.LocalStatusCommand.DESCRIPTION
        )


class TestLinksWhenServing(unittest.TestCase):
    """The links wait for the dev server's port to answer, and never print once
    the dev server has exited."""

    FRONTEND = run_mod.FrontendPlan(3000, [], [], {}, "localhost")

    def _run(self, answers, stopped=None, timeout=5):
        import threading

        stopped = stopped or threading.Event()
        with patch.object(run_mod, "print_links") as links:
            run_mod._print_links_when_serving(
                {"endpoint": "e"},
                self.FRONTEND,
                stopped,
                answers=answers,
                timeout=timeout,
                settle=0,
                interval=0,
            )
        return links

    def test_prints_once_the_port_answers(self):
        calls = iter([False, False, True])
        links = self._run(lambda port, host: next(calls))
        links.assert_called_once_with(
            {"endpoint": "e"}, self.FRONTEND, serving=True
        )

    def test_prints_as_not_serving_after_the_timeout(self):
        links = self._run(lambda port, host: False, timeout=0)
        links.assert_called_once_with(
            {"endpoint": "e"}, self.FRONTEND, serving=False
        )

    def test_prints_nothing_once_the_dev_server_exited(self):
        import threading

        stopped = threading.Event()
        stopped.set()
        links = self._run(lambda port, host: True, stopped=stopped)
        links.assert_not_called()

    def test_a_listener_on_loopback_answers(self):
        import socket

        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            self.assertTrue(
                run_mod._dev_server_answers(server.getsockname()[1])
            )


class TestBackendReady(unittest.TestCase):
    """`local run` with no dev server, in a terminal, ends with the links, then its next
    steps; the JSON result is unchanged."""

    DATA = {
        "endpoint": "http://localhost:3001",
        "publishable_key": "hpk_v1.local",
    }

    def _ready(self, json_mode, defer=False):
        buf = io.StringIO()
        with redirect_stdout(buf):
            run_mod._backend_ready(
                Output(json_mode=json_mode),
                "Local backend is running",
                dict(self.DATA),
                defer,
                next_steps=["aws amplifygen3 local status"],
            )
        return buf.getvalue()

    def test_terminal(self):
        text = self._ready(False)
        self.assertIn("✓ Local backend is running", text)
        self.assertIn("  ✓ Local backend is ready\n", text)
        self.assertLess(
            text.index("Backend          http://localhost:3001"),
            text.index("Next:"),
        )
        self.assertNotIn("endpoint:", text)

    def test_json_is_the_success_document(self):
        self.assertEqual(
            json.loads(self._ready(True)),
            {
                "ok": True,
                "data": self.DATA,
                "next_steps": ["aws amplifygen3 local status"],
            },
        )

    def test_deferred_json_is_the_info_event(self):
        self.assertEqual(
            json.loads(self._ready(True, defer=True)),
            {
                "ok": True,
                "info": "Local backend is running",
                "data": self.DATA,
            },
        )


class TestTrustLine(unittest.TestCase):
    """The backend says it trusts the dev server's origin only when every
    preflight shows it does."""

    def _trust(self, answers):
        out = _CollectOut()
        with patch.object(
            run_mod._health_mod, "cors_allows", side_effect=answers
        ):
            run_mod._warn_untrusted_origins(
                out, "http://localhost:3001", "http://localhost:3000"
            )
        return out

    def test_trusted(self):
        out = self._trust([True, True])
        self.assertEqual(
            out.infos,
            [
                "Trusts the dev server's origin http://localhost:3000 (and https, 127.0.0.1)"
            ],
        )
        self.assertEqual(out.warnings, [])

    def test_unanswered_says_nothing(self):
        out = self._trust([True, None])
        self.assertEqual((out.infos, out.warnings), ([], []))

    def test_refused_warns_and_does_not_say_trusted(self):
        out = self._trust([False, True])
        self.assertEqual(out.infos, [])
        self.assertEqual(len(out.warnings), 1)


class TestReviewedEdges(unittest.TestCase):
    """Paths the links and groups must not lose or misplace."""

    FRONTEND = run_mod.FrontendPlan(
        3000, [], ["http://localhost:3000"], {}, "localhost"
    )
    DATA = {
        "endpoint": "http://localhost:3001",
        "publishable_key": "hpk_v1.local",
    }

    def test_the_cloud_db_wrapper_takes_the_terminal_only_options(self):
        from awscli.customizations.amplifygen3 import pg_container

        notes = pg_container._NotesToStderr(Output(json_mode=True))
        notes.info(
            "Verified the local backend image 0.5.0 (sha256:ab)",
            data={"image": {}},
            show_data=False,
        )

    def test_backend_notes_after_the_plan_are_not_held_for_the_frontend(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            out = Output(json_mode=False)
            out.hold()
            out.info("Passing PORT=3000 to your dev script.")
            out.stop_holding()
            out.warn("backend.auth sets no trustedOrigins")
            out.info(
                "Starting the local backend (app)...",
                style="group",
                json_event=False,
            )
            out.info(
                "Starting the frontend dev server...",
                style="group",
                json_event=False,
            )
            out.release()
        text = buf.getvalue()
        self.assertLess(
            text.index("sets no trustedOrigins"),
            text.index("Starting the local backend"),
        )
        self.assertGreater(
            text.index("Passing PORT=3000"),
            text.index("Starting the frontend dev server"),
        )

    def test_in_a_terminal_the_origin_check_comes_before_the_result_line(self):
        buf = io.StringIO()
        with (
            redirect_stdout(buf),
            patch.object(
                run_mod._health_mod, "cors_allows", return_value=True
            ),
        ):
            run_mod._backend_ready(
                Output(json_mode=False),
                "Local backend is running",
                dict(self.DATA),
                True,
                next_steps=[],
                frontend=self.FRONTEND,
            )
        text = buf.getvalue()
        self.assertLess(
            text.index("Trusts the dev server's origin"),
            text.index("✓ Local backend is running"),
        )

    def test_in_json_the_deferred_event_is_unchanged_and_runs_no_check(self):
        buf = io.StringIO()
        with (
            redirect_stdout(buf),
            patch.object(run_mod, "_warn_untrusted_origins") as check,
        ):
            run_mod._backend_ready(
                Output(json_mode=True),
                "Local backend is running",
                dict(self.DATA),
                True,
                next_steps=[],
                frontend=self.FRONTEND,
            )
        self.assertEqual(
            json.loads(buf.getvalue()),
            {
                "ok": True,
                "info": "Local backend is running",
                "data": self.DATA,
            },
        )
        check.assert_not_called()

    def test_the_terminal_json_events_match_json_mode(self):
        """The deferred backend event in a terminal emits nothing extra to JSON."""
        buf = io.StringIO()
        with (
            redirect_stdout(buf),
            patch.object(
                run_mod._health_mod, "cors_allows", return_value=True
            ),
        ):
            run_mod._backend_ready(
                Output(json_mode=False),
                "Local backend is running",
                dict(self.DATA),
                True,
                next_steps=[],
                frontend=self.FRONTEND,
            )
        self.assertNotIn("{", buf.getvalue())

    def test_a_host_the_dev_server_keeps_is_probed_too(self):
        import socket

        with socket.socket() as server:
            try:
                server.bind(("127.0.0.2", 0))
            except OSError:
                # Only Linux configures all of 127.0.0.0/8; macOS has 127.0.0.1 alone.
                self.skipTest("127.0.0.2 is not bindable on this platform")
            server.listen()
            port = server.getsockname()[1]
            self.assertTrue(run_mod._dev_server_answers(port, "127.0.0.2"))

    def test_an_ipv6_host_is_bracketed(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            run_mod.print_links(None, self.FRONTEND._replace(host="::1"))
        self.assertIn("http://[::1]:3000", buf.getvalue())


class TestAmplifyConfigMount(_ChdirTmp):
    """What restarts the stack (any edit to amplify.jsonc), and the oldest image that
    reads the mounted file."""

    def _fingerprint(self, config):
        Path("amplify.jsonc").write_text(json.dumps(config))
        with patch.object(
            _shared, "container_config_fingerprint", return_value={}
        ):
            return _shared.config_fingerprint()[
                _shared.AMPLIFY_CONFIG_FILENAME
            ]

    def test_the_whole_file_is_fingerprinted(self):
        base = {
            "name": "shop",
            "deploy": {"build": "npm run build"},
            "backend": {"auth": {"trustedOrigins": ["https://shop.example"]}},
        }
        digest = self._fingerprint(base)
        self.assertEqual(self._fingerprint(base), digest)
        self.assertNotEqual(
            self._fingerprint({**base, "deploy": {"build": "vite build"}}),
            digest,
        )
        self.assertNotEqual(
            self._fingerprint({**base, "name": "store"}), digest
        )
        self.assertNotEqual(
            self._fingerprint(
                {**base, "backend": {"auth": {"trustedOrigins": []}}}
            ),
            digest,
        )

    def test_a_template_change_changes_the_fingerprint(self):
        key = "email-templates/"
        with patch.object(
            _shared, "container_config_fingerprint", return_value={}
        ):
            self.assertEqual(
                _shared.config_fingerprint()[key], _shared.CONFIG_ABSENT
            )
            os.mkdir("email-templates")
            self.assertEqual(
                _shared.config_fingerprint()[key], _shared.CONFIG_ABSENT
            )
            Path("email-templates/verification.html").write_text("one")
            first = _shared.config_fingerprint()[key]
            self.assertNotEqual(first, _shared.CONFIG_ABSENT)
            Path("email-templates/verification.html").write_text("two")
            self.assertNotEqual(_shared.config_fingerprint()[key], first)

    def test_a_custom_smtp_host_the_backend_cannot_reach_over_tls_is_named(
        self,
    ):
        def problem(host):
            return _shared.local_smtp_host_problem(
                {"platform": {"customEmail": {"smtp": {"host": host}}}}
            )

        for host in (
            "localhost",
            "mailpit",
            "127.0.0.1",
            "::1",
            "mail.local",
            "smtp.localhost",
        ):
            with self.subTest(host=host):
                self.assertIn("Mailpit", problem(host))
        for host in (
            "email-smtp.us-east-1.amazonaws.com",
            "smtp.sendgrid.net",
        ):
            with self.subTest(host=host):
                self.assertIsNone(problem(host))
        self.assertIsNone(_shared.local_smtp_host_problem({}))
        self.assertIsNone(_shared.local_smtp_host_problem(None))

    def test_a_missing_file_is_absent(self):
        with patch.object(
            _shared, "container_config_fingerprint", return_value={}
        ):
            self.assertEqual(
                _shared.config_fingerprint()[_shared.AMPLIFY_CONFIG_FILENAME],
                _shared.CONFIG_ABSENT,
            )

    def _check(self, text):
        Path("amplify.jsonc").write_text(text)
        out = MagicMock()
        out.error.side_effect = LocalCommandExit(1)
        try:
            _shared.check_auth_config(out)
        except LocalCommandExit:
            return out.error.call_args
        return None

    def test_what_the_image_would_refuse_fails_before_docker(self):
        for text, says in [
            ('{"name": "shop", "deploy": {"build": "x",}}', "not valid JSONC"),
            ('{"backend": {"auth": null}}', '"backend.auth" is null'),
            ('{"backend": "shop"}', '"backend" is not an object'),
        ]:
            with self.subTest(text=text):
                call = self._check(text)
                self.assertIsNotNone(call, text)
                self.assertEqual(call.args[0], "invalid_config")
                self.assertIn(says, call.args[1])

    def test_what_the_image_reads_passes(self):
        for text in (
            '{"name": "shop"}',
            '{"backend": {}}',
            '{"backend": {"auth": {}}}',
            '// comment\n{"backend": {"auth": {"trustedOrigins": ["http://localhost:5173"]}}}',
        ):
            with self.subTest(text=text):
                self.assertIsNone(self._check(text))

    def test_an_image_older_than_the_minimum_is_refused(self):
        out = MagicMock()
        out.error.side_effect = LocalCommandExit(1)
        with self.assertRaises(LocalCommandExit):
            run_mod._fail_if_image_too_old(out, "1.0.6")
        self.assertEqual(out.error.call_args.args[0], "image_too_old")
        self.assertIn("older than 1.1.0", out.error.call_args.args[1])
        self.assertIn(
            "1.1.0 or later", out.error.call_args.kwargs["resolution"]
        )

    def test_the_minimum_a_newer_release_and_an_unversioned_image_run(self):
        out = MagicMock()
        for label in (
            "1.1.0",
            "1.1.3",
            "2.0.0",
            "current",
            "sha256:abc",
            None,
        ):
            run_mod._fail_if_image_too_old(out, label)
        out.error.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class TestPullImageProgress(unittest.TestCase):
    """The image pull hands the terminal to the container runtime.

    A cold ``local run`` pulls hundreds of megabytes, and Docker and Finch
    print per-layer progress for it, on stdout. Captured, the pull is one
    "Pulling..." line and then minutes of silence, which is what a hang looks
    like. Their errors go to stderr, which is captured either way, so a refusal
    is told apart and quoted.
    """

    def _pull(self, out, returncode=0, stderr='', ticking=True):
        seen = {}

        def fake_run(argv, **kwargs):
            seen['argv'] = argv
            seen['kwargs'] = kwargs
            return _Proc(returncode=returncode, stderr=stderr)

        # Anonymous auth (no username), so the only subprocess run is the
        # pull itself rather than a login before it.
        auth = run_mod.RegistryAuth('r.example', None, None)
        with (
            patch.object(run_mod.subprocess, 'run', side_effect=fake_run),
            patch.object(
                run_mod,
                'progress_enabled',
                return_value=ticking,
            ),
        ):
            ok = run_mod._pull_image(out, 'r.example/h@sha256:ab', auth)
        return ok, seen

    def test_human_mode_on_a_terminal_does_not_capture_the_output(self):
        ok, seen = self._pull(_CollectOut(json_mode=False))
        self.assertTrue(ok)
        self.assertEqual(
            seen['argv'], ['docker', 'pull', 'r.example/h@sha256:ab']
        )
        # Not captured: the runtime writes its progress straight to the
        # terminal the CLI is attached to. Its errors are read.
        self.assertIsNone(seen['kwargs'].get('stdout'))
        self.assertEqual(seen['kwargs'].get('stderr'), subprocess.PIPE)

    def test_json_mode_still_captures_so_stdout_holds_only_events(self):
        ok, seen = self._pull(_CollectOut(json_mode=True))
        self.assertTrue(ok)
        self.assertEqual(seen['kwargs'].get('stdout'), subprocess.PIPE)

    def test_off_a_terminal_still_captures(self):
        # In a file or a CI log an in-place redraw is a trail of
        # half-erased lines, so the output is captured there.
        ok, seen = self._pull(_CollectOut(json_mode=False), ticking=False)
        self.assertTrue(ok)
        self.assertEqual(seen['kwargs'].get('stdout'), subprocess.PIPE)

    def test_a_captured_failure_quotes_the_runtime_error(self):
        out = _CollectOut(json_mode=True)
        with patch.object(run_mod.time, 'sleep'):
            ok, _ = self._pull(out, returncode=1, stderr='no such manifest')
        self.assertFalse(ok)
        self.assertIn('no such manifest', out.warnings[0])

    def test_a_failure_on_a_terminal_quotes_the_runtime_error_too(self):
        out = _CollectOut(json_mode=False)
        with patch.object(run_mod.time, 'sleep'):
            ok, _ = self._pull(
                out,
                returncode=1,
                stderr='Error response from daemon: unexpected EOF',
            )
        self.assertFalse(ok)
        self.assertIn('Image pull failed', out.warnings[0])
        self.assertIn('unexpected EOF', out.warnings[0])


class TestBootSpinner(unittest.TestCase):
    """`local run`'s wait for the stack to answer draws the shared spinner, with
    which parts of the stack are up in its label."""

    def test_the_label_names_the_parts_that_are_up(self):
        label = run_mod._boot_label
        self.assertEqual(
            label("Starting", False, False),
            "Starting (gateway waiting, database waiting)",
        )
        self.assertEqual(
            label("Starting", True, False),
            "Starting (gateway ready, database waiting)",
        )
        self.assertEqual(
            label("Checking", True, None), "Checking (gateway ready)"
        )
        self.assertEqual(
            label("Checking the changed config", False, None),
            "Checking the changed config (gateway waiting)",
        )

    def _poll(self, ticking, json_mode=False):
        """Run the real poll loop on a fake clock: the first check finds the
        database down, the second (3.1 fake seconds later) finds everything up.
        Returns (state, what it drew on stdout)."""
        clock = {"t": 1000.0}

        def sleep(_):
            clock["t"] += 3.1

        fake_time = type(
            "T",
            (),
            {
                "time": staticmethod(lambda: clock["t"]),
                "sleep": staticmethod(sleep),
                "monotonic": staticmethod(lambda: clock["t"]),
            },
        )
        port_free = iter([True, False])
        resp = MagicMock(status=200)
        resp.__enter__.return_value = resp
        buf = io.StringIO()
        with (
            patch.object(run_mod, "time", fake_time),
            patch.object(run_mod, "progress_enabled", return_value=ticking),
            patch.object(
                run_mod, "_port_free", side_effect=lambda port: next(port_free)
            ),
            patch.object(run_mod.urllib.request, "urlopen", return_value=resp),
            patch.object(run_mod._health_mod, "probe_http", return_value=None),
            patch.object(
                run_mod._health_mod,
                "_classify_proxied",
                return_value=run_mod._health_mod.HEALTHY,
            ),
            redirect_stdout(buf),
        ):
            state = run_mod._poll_stack(
                3001, 5432, _CollectOut(json_mode=json_mode), 60, None
            )
        return state, buf.getvalue()

    def test_a_terminal_sees_the_shared_spinner_and_then_a_clean_line(self):
        state, drawn = self._poll(ticking=True)
        self.assertEqual(state, run_mod._HEALTHY)
        self.assertRegex(
            drawn,
            r"\r  \| Starting \(gateway waiting, database waiting\)\.\.\. [\d.]+s",
        )
        # The line is erased, not left behind the next output.
        self.assertRegex(drawn, r"\r {20,}\r$")
        # No second animation: not the old wave, and not its Gateway:/DB: marks.
        self.assertFalse(any(c in drawn for c in "▁▂▃▄▅▆▇█"))
        self.assertNotIn("Gateway:", drawn)

    def test_nothing_is_drawn_off_a_terminal_or_in_json_mode(self):
        for ticking, json_mode in ((False, False), (True, True)):
            with self.subTest(ticking=ticking, json_mode=json_mode):
                state, drawn = self._poll(ticking=ticking, json_mode=json_mode)
                self.assertEqual(state, run_mod._HEALTHY)
                self.assertEqual(drawn, "")
