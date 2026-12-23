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
"""End-to-end tests for targeting several environments at once (repeated ``-e``/``--env``).

``multi_env.run_multi_env`` is shared by six commands (``var set``,
``env edit``, ``integration connect``, and the three ``access-control``
mutations). Its behaviour is the same for all of them, so it is exercised once
here through ``var set`` -- the cheapest of the six to set up and tear down --
rather than repeated per command.

The three properties under test, all from ``run_multi_env`` /
``_aggregate_exit_code``:

1. **Every environment is applied** when all succeed, and the call exits 0.
2. **Continue-on-failure**: one environment failing does not stop the others.
   Writes already applied are deliberately not rolled back, so a partial
   success is a real reported outcome.
3. **The aggregate exit code** is the failures' shared code -- so a
   multi-env call reports the same code the equivalent single-env call would,
   instead of a generic one that exists only because the command *can* take
   several environments.

Note that a single ``-e`` does not reach ``run_multi_env`` at all: ``var set``
branches to a direct write with its own ``Set <key> in <env> environment``
message. Only two or more environments produce the one-line-per-env rendering.

Marked ``end_to_end`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials. Uses the session-shared
app and creates a second environment on it. The tests that create one are
also marked ``pro_plan`` (``AMPLIFYGEN3_PRO_TESTS=1``): every app already has
the two environments Basic allows.
"""

import json
import os
import uuid

import pytest

from awscli.customizations.amplifygen3.exit_codes import SERVICE_NOT_FOUND_RC
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    CROSS_MARK,
)
from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    cleanup,
    service_env,
    shown,
)


def _random_env_name():
    # Environment names: lowercase letters/digits, letter-led.
    return f'integ{uuid.uuid4().hex[:8]}'


def _random_key():
    return f'INTEG_{uuid.uuid4().hex[:8].upper()}'


def _absent_env_name():
    """A syntactically valid environment name that does not exist.

    Must pass ``resolve_target_envs``' local shape checks so the failure comes
    from the backend (a genuine not-found) rather than from local validation,
    which would never reach ``run_multi_env``.
    """
    return f'missing{uuid.uuid4().hex[:8]}'


@pytest.mark.end_to_end
@pytest.mark.usefixtures('use_shared_app')
class TestMultiEnvTargeting(unittest.TestCase):
    """``var set`` against several environments in one call."""

    def setUp(self):
        self.app = self.shared_app_name
        self.first_env = os.environ.get('AMPLIFYGEN3_TEST_ENV', 'preview')
        self.svc_env = service_env()
        self.second_env = None

    def _create_second_env(self):
        """Create a second real environment, so "several" is not simulated.

        On demand rather than in ``setUp``: env create provisions IAM roles,
        and the three failure-path tests only need one real environment plus
        an absent name.
        """
        self.second_env = _random_env_name()
        p = aws(
            f'amplifygen3 env create --app {self.app} '
            f'--name {self.second_env}',
            env_vars=self.svc_env,
        )
        if p.rc != 0:
            self.skipTest(f'could not create second environment: {p.stderr}')
        self.addCleanup(self._delete_second_env)
        return self.second_env

    def _delete_second_env(self):
        cleanup(
            self.svc_env,
            f'amplifygen3 env delete --app {self.app} '
            f'--env {self.second_env} --yes',
            f"environment '{self.second_env}'",
        )

    def _unset_everywhere(self, key):
        # Tolerates a key that was never written to an env (the failure-path
        # tests only write to some of them). ``second_env`` is skipped when
        # the test never created one.
        envs = [self.first_env]
        if self.second_env:
            envs.append(self.second_env)
        for env in envs:
            cleanup(
                self.svc_env,
                f'amplifygen3 var unset {key} --app {self.app} --env {env}',
                f"variable '{key}' in '{env}'",
            )

    def _assert_value(self, key, env, expected):
        """Assert ``key`` reads back as ``expected`` in ``env``.

        The entry is emitted bare, so the value is a field.
        """
        p = aws(
            f'amplifygen3 var get {key} --app {self.app} --env {env} '
            f'--output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)['Value'], expected)

    def test_single_env_does_not_use_the_multi_env_rendering(self):
        """One ``-e`` takes the direct-write branch, not ``run_multi_env``.

        The premise the rest of the file rests on: ``var set`` branches on
        ``len(envs) == 1`` and writes its own ``Set <key> in <env>
        environment`` line, so only two or more produce the one-line-per-env
        rendering. A wrong threshold would make every other test here exercise
        a different path than it claims.
        """
        key = _random_key()
        self.addCleanup(self._unset_everywhere, key)

        p = aws(
            f'amplifygen3 var set {key} single-env-value --app {self.app} '
            f'-e {self.first_env}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertIn(
            shown(
                f'{CHECK_MARK} Set {key} in {self.first_env} environment',
                self.svc_env,
            ),
            p.stdout,
        )
        # The multi-env rendering is a bare "<mark> <env>" line per env.
        self.assertNotIn(
            shown(f'{CHECK_MARK} {self.first_env}\n', self.svc_env), p.stdout
        )

    @pytest.mark.pro_plan
    def test_set_applies_to_every_targeted_env(self):
        second_env = self._create_second_env()
        key = _random_key()
        value = 'multi-env-value'
        self.addCleanup(self._unset_everywhere, key)

        p = aws(
            f'amplifygen3 var set {key} {value} --app {self.app} '
            f'-e {self.first_env} -e {second_env}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        for env in (self.first_env, second_env):
            with self.subTest(env=env):
                # One result line per environment, each marked a success.
                self.assertIn(
                    shown(f'{CHECK_MARK} {env}', self.svc_env), p.stdout
                )
                # ... and the write actually landed, not just the first.
                self._assert_value(key, env, value)

    @pytest.mark.pro_plan
    def test_comma_separated_envs_match_repeated_flags(self):
        # `-e a,b` is documented as identical to `-e a -e b`.
        second_env = self._create_second_env()
        key = _random_key()
        value = 'comma-form-value'
        self.addCleanup(self._unset_everywhere, key)

        p = aws(
            f'amplifygen3 var set {key} {value} --app {self.app} '
            f'-e {self.first_env},{second_env}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        for env in (self.first_env, second_env):
            with self.subTest(env=env):
                self._assert_value(key, env, value)

    def test_absent_env_reports_not_found(self):
        key = _random_key()
        absent = _absent_env_name()
        self.addCleanup(self._unset_everywhere, key)

        p = aws(
            f'amplifygen3 var set {key} value --app {self.app} '
            f'-e {self.first_env} -e {absent}',
            env_vars=self.svc_env,
        )
        # Every failure shares one code, so the aggregate is that code rather
        # than a generic unclassified failure.
        self.assertEqual(p.rc, SERVICE_NOT_FOUND_RC, p.stderr)

    def test_aggregate_code_matches_the_single_env_code(self):
        """The invariant behind ``_aggregate_exit_code``.

        A multi-env call whose failures all share one code must report that
        code -- the same one the equivalent single-env call reports. Comparing
        the two runs asserts the invariant itself rather than restating the
        number, so it holds even if the backend's classification of a missing
        environment changes.
        """
        key = _random_key()
        absent = _absent_env_name()
        self.addCleanup(self._unset_everywhere, key)

        single = aws(
            f'amplifygen3 var set {key} value --app {self.app} -e {absent}',
            env_vars=self.svc_env,
        )
        self.assertNotEqual(single.rc, 0, 'expected the absent env to fail')

        multi = aws(
            f'amplifygen3 var set {key} value --app {self.app} '
            f'-e {self.first_env} -e {absent}',
            env_vars=self.svc_env,
        )
        self.assertEqual(multi.rc, single.rc, multi.stderr)

    def test_failure_does_not_stop_the_remaining_envs(self):
        """Continue-on-failure, with the failing env deliberately first.

        Ordering matters: if the loop aborted on the first error, the valid
        environment listed after it would silently never be written. That is
        the regression this guards, and it is invisible when the good env
        comes first.
        """
        key = _random_key()
        value = 'written-after-a-failure'
        absent = _absent_env_name()
        self.addCleanup(self._unset_everywhere, key)

        p = aws(
            f'amplifygen3 var set {key} {value} --app {self.app} '
            f'-e {absent} -e {self.first_env}',
            env_vars=self.svc_env,
        )
        # The absent env is the only failure, so the aggregate is its code.
        self.assertEqual(p.rc, SERVICE_NOT_FOUND_RC, p.stderr)

        # Both environments are reported, each with its own outcome.
        self.assertIn(shown(f'{CROSS_MARK} {absent}', self.svc_env), p.stdout)
        self.assertIn(
            shown(f'{CHECK_MARK} {self.first_env}', self.svc_env), p.stdout
        )

        # The env after the failure was still written.
        self._assert_value(key, self.first_env, value)
