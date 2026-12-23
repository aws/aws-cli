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
"""End-to-end tests for ``aws amplifygen3 env`` (environment CRUD).

Creates a new environment on the session-shared app, reads it back via
``get`` and ``list``, then deletes it. Marked ``baseline`` and gated by the package conftest
(``AMPLIFYGEN3_BASELINE_TESTS=1``, which the release pipeline sets, or
``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials
(including IAM, since env create provisions roles). The tests that create
an environment are also marked ``pro_plan`` (``AMPLIFYGEN3_PRO_TESTS=1``):
every app already has the two environments Basic allows.
"""

import json
import uuid

import pytest

from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    cleanup,
    dig,
    service_env,
)


def _random_env_name():
    # Environment names: keep to lowercase letters/digits, letter-led.
    return f'integ{uuid.uuid4().hex[:8]}'


@pytest.mark.baseline
@pytest.mark.usefixtures('use_shared_app')
class TestEnvLifecycle(unittest.TestCase):
    """create -> get -> list -> delete for an environment."""

    def setUp(self):
        self.app = self.shared_app_name
        self.svc_env = service_env()
        self.env_name = _random_env_name()
        self.addCleanup(self._delete_env)

    def _delete_env(self):
        # 249 is tolerated, not retried: unlike `app delete` this is NOT
        # idempotent (it reads the environment first for the role ARN), so a
        # test that deleted its own lands there.
        cleanup(
            self.svc_env,
            f'amplifygen3 env delete --app {self.app} '
            f'--env {self.env_name} --yes',
            f"environment '{self.env_name}'",
        )

    def _get_env(self):
        """``env get`` for the test environment, parsed."""
        p = aws(
            f'amplifygen3 env get --app {self.app} '
            f'--env {self.env_name} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        return json.loads(p.stdout)

    @pytest.mark.pro_plan
    def test_env_create_get_list_delete(self):
        # create a new environment on the shared app
        p = aws(
            f'amplifygen3 env create --app {self.app} --name {self.env_name}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        # These two do not even agree on the envelope -- `env get` is
        # unwrapped, `env list` nests under `environments` -- so a substring
        # cannot tell a shape change from a working read.
        self.assertEqual(
            dig(self._get_env(), 'EnvironmentName'), self.env_name
        )

        # list -- the new environment appears
        p = aws(
            f'amplifygen3 env list --app {self.app} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        listed = [
            e.get('EnvironmentName')
            for e in json.loads(p.stdout)['environments']
        ]
        self.assertIn(self.env_name, listed)

        # delete -- removal succeeds
        p = aws(
            f'amplifygen3 env delete --app {self.app} '
            f'--env {self.env_name} --yes',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        # get after delete -- environment is gone, reported as not-found
        p = aws(
            f'amplifygen3 env get --app {self.app} --env {self.env_name}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, SERVICE_NOT_FOUND_RC, p.stderr)

    @pytest.mark.pro_plan
    def test_env_edit_updates_setting(self):
        p = aws(
            f'amplifygen3 env create --app {self.app} --name {self.env_name}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        # edit a setting on the environment
        p = aws(
            f'amplifygen3 env edit --app {self.app} --env {self.env_name} '
            f'--access-log-cwl-sampling-rate 20',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        # get reflects the updated sampling rate. Assert the specific field
        # rather than searching the payload for '20', which would also match
        # a timestamp, an account id or an ARN fragment.
        body = self._get_env()
        rate = dig(
            body,
            'Web',
            'AccessLogConfig',
            'CloudWatchLogsConfig',
            'SamplingRate',
        )
        self.assertEqual(rate, 20, json.dumps(body))

    def test_delete_of_an_absent_env_reports_not_found(self):
        """``env delete`` is not idempotent, unlike ``app delete``.

        It reads the environment first for the role ARN (``env/delete.py``),
        so one already gone fails the read and surfaces as 249 rather than
        exiting 0. Pinned because the two delete commands differ here.
        """
        p = aws(
            f'amplifygen3 env delete --app {self.app} '
            f'--env {_random_env_name()} --yes',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, SERVICE_NOT_FOUND_RC, p.stderr)

    def test_builtin_env_cannot_be_deleted(self):
        """``preview`` and ``production`` are refused, before any wire call.

        The guard runs ahead of ``validate_aws_credentials`` so no STS or
        service call is issued for a reserved name (``env/delete.py``).
        A validation rejection (252), not a not-found. ``--env`` defaults to
        ``preview``, so this is what stops a bare ``env delete``.
        """
        for env_name in ('preview', 'production'):
            with self.subTest(env=env_name):
                p = aws(
                    f'amplifygen3 env delete --app {self.app} '
                    f'--env {env_name} --yes',
                    env_vars=self.svc_env,
                )
                self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
                self.assertIn('built-in', p.stderr)

    @pytest.mark.pro_plan
    def test_duplicate_env_create_fails(self):
        create = (
            f'amplifygen3 env create --app {self.app} --name {self.env_name}'
        )
        p = aws(create, env_vars=self.svc_env)
        self.assertEqual(p.rc, 0, p.stderr)

        # a second create of the same environment name is a conflict (248),
        # distinct from a validation rejection or a generic failure
        p = aws(create, env_vars=self.svc_env)
        self.assertEqual(p.rc, SERVICE_CONFLICT_RC, p.stderr)
