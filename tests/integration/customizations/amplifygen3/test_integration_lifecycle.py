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
"""End-to-end tests for ``aws amplifygen3 integration`` (S3 type).

Full lifecycle: connect an S3 bucket as an integration, read it back via
``get`` and ``list``, ``disconnect`` it from the environment, then
``delete`` the integration configuration. The bucket is a real, throwaway
S3 bucket created and deleted by the test.

Integration configurations are account-scoped by name, so ``get`` /
``list`` / ``delete`` take only ``--name``; ``connect`` / ``disconnect``
additionally take ``--app`` / ``--env`` to wire the integration to an
environment. The app is the session-shared app.

Marked ``end_to_end`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials (including S3
create/delete). The target environment defaults to ``preview`` and can be
overridden with ``AMPLIFYGEN3_TEST_ENV``.
"""

import json
import os

import pytest

from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    cleanup,
    create_s3_bucket,
    delete_s3_bucket_checked,
    dig,
    random_name,
    service_env,
)


@pytest.mark.end_to_end
@pytest.mark.usefixtures('use_shared_app')
class TestIntegrationLifecycle(unittest.TestCase):
    """connect -> get -> list -> disconnect -> delete for an S3 integration."""

    def setUp(self):
        self.app = self.shared_app_name
        self.env_name = os.environ.get('AMPLIFYGEN3_TEST_ENV', 'preview')
        self.svc_env = service_env()
        self.integration = random_name('intg')
        # Created on demand by _create_bucket, not here: three of these tests
        # never reference it, and a bucket is the slowest thing in the file.
        self.bucket = random_name('amplifygen3-integ-bkt')

    def _create_bucket(self):
        """Create the throwaway bucket and register its teardown."""
        p = create_s3_bucket(self.svc_env, self.bucket)
        self.assertEqual(p.rc, 0, p.stderr)
        # Cleanups run LIFO: remove the integration first, then the bucket.
        self.addCleanup(delete_s3_bucket_checked, self.svc_env, self.bucket)
        self.addCleanup(self._delete_integration)

    def _connect_s3(self, ref_flag='--id', ref_value=None):
        """``integration connect s3``, wiring the bucket to the env."""
        p = aws(
            f'amplifygen3 integration connect s3 '
            f'--name {self.integration} --app {self.app} '
            f'--env {self.env_name} '
            f'{ref_flag} {ref_value or self.bucket}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        return p

    def _get_integration(self):
        """``integration get``, parsed.

        Unwrapped (plus a ``connections`` key), unlike ``integration list``
        which nests under ``integrations``.
        """
        p = aws(
            f'amplifygen3 integration get --name {self.integration} '
            f'--output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        return json.loads(p.stdout)

    def _bucket_arn(self):
        return f'arn:aws:s3:::{self.bucket}'

    def _delete_integration(self):
        # Disconnect first: delete is refused while still connected, and
        # tests that don't disconnect in the body rely on this. 249 is
        # tolerated for the disconnect (a test that already did it).
        cleanup(
            self.svc_env,
            f'amplifygen3 integration disconnect '
            f'--name {self.integration} --env {self.env_name} '
            f'--app {self.app}',
            f"integration '{self.integration}' connection",
        )
        cleanup(
            self.svc_env,
            f'amplifygen3 integration delete --name {self.integration} --yes',
            f"integration '{self.integration}'",
        )

    def test_connect_get_list_disconnect_delete(self):
        self._create_bucket()

        # connect -- register the existing bucket and wire it to the env
        self._connect_s3()

        # `--id` builds the ARN from a bare name, so the stored ARN is what
        # proves it was built correctly.
        body = self._get_integration()
        self.assertEqual(body.get('IntegrationName'), self.integration)
        self.assertEqual(
            dig(body, 'ResourceConfiguration', 'S3', 'BucketArn'),
            self._bucket_arn(),
            json.dumps(body),
        )

        p = aws(
            'amplifygen3 integration list --output json', env_vars=self.svc_env
        )
        self.assertEqual(p.rc, 0, p.stderr)
        names = [
            i.get('IntegrationName')
            for i in json.loads(p.stdout)['integrations']
        ]
        self.assertIn(self.integration, names)

        # disconnect -- detach from the environment
        p = aws(
            f'amplifygen3 integration disconnect '
            f'--name {self.integration} --env {self.env_name} '
            f'--app {self.app}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        # delete -- remove the integration configuration
        p = aws(
            f'amplifygen3 integration delete --name {self.integration} --yes',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        # get after delete -- integration is gone, reported as not-found
        p = aws(
            f'amplifygen3 integration get --name {self.integration}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, SERVICE_NOT_FOUND_RC, p.stderr)

    def test_connect_by_arn(self):
        """``--arn`` stores the same ARN that ``--id`` builds.

        Separate code paths -- ``--id`` constructs the ARN, ``--arn`` takes it
        whole -- so the claim worth asserting is that they converge.
        """
        self._create_bucket()
        self._connect_s3(ref_flag='--arn', ref_value=self._bucket_arn())

        body = self._get_integration()
        self.assertEqual(
            dig(body, 'ResourceConfiguration', 'S3', 'BucketArn'),
            self._bucket_arn(),
            json.dumps(body),
        )

    def test_delete_of_an_absent_integration_succeeds(self):
        # Deliberately idempotent: the API wrapper swallows a 404, so the
        # success branch runs whether the integration existed or not -- the
        # user asked for it to be gone and it is. Pinned because the obvious
        # alternative (404 -> 249) is what a reader would assume, and a change
        # to that would silently break cleanup code that relies on this.
        p = aws(
            f'amplifygen3 integration delete '
            f'--name {random_name("absent-intg")} --yes',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

    def test_delete_while_still_connected_fails(self):
        """A connected integration cannot be deleted out from under the env.

        It has to be disconnected first, and the suite's own teardown depends
        on that, so it is asserted. There is no client-side guard: the refusal
        is the service's 409 arriving as a conflict (248). "Not zero" would
        also accept a 249 from a connect that silently did nothing.
        """
        self._create_bucket()
        self._connect_s3()

        p = aws(
            f'amplifygen3 integration delete --name {self.integration} --yes',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, SERVICE_CONFLICT_RC, p.stderr)

        # It survived: the failed delete left the configuration in place.
        p = aws(
            f'amplifygen3 integration get --name {self.integration}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

    def test_edit_updates_the_env_var_prefix(self):
        """``--prefix`` renames the deployed key of every contributed var.

        S3 does not set ``supports_customer_env_vars``, so ``--prefix`` takes
        the catalog path: ``compute_env_overrides`` emits one
        ``{Key, KeyOverride}`` per descriptor. Asserted on those entries, not
        by searching the payload -- an echoed-back request would satisfy that.
        Non-empty is checked too: an empty descriptor list yields an empty
        override list.
        """
        self._create_bucket()
        self._connect_s3()

        p = aws(
            f'amplifygen3 integration edit --name {self.integration} '
            f'--prefix INTEG_TEST',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        body = self._get_integration()
        overrides = [
            v.get('KeyOverride')
            for v in body.get('EnvironmentVariables') or []
        ]
        self.assertTrue(overrides, json.dumps(body))
        for deployed_key in overrides:
            with self.subTest(key=deployed_key):
                self.assertTrue(
                    deployed_key.startswith('INTEG_TEST'), deployed_key
                )

    def test_disconnect_of_an_absent_integration_reports_not_found(self):
        p = aws(
            f'amplifygen3 integration disconnect '
            f'--name {random_name("absent-intg")} --app {self.app} '
            f'--env {self.env_name}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, SERVICE_NOT_FOUND_RC, p.stderr)

    def test_connect_rejects_invalid_bucket_name(self):
        # The S3 plugin validates the bucket name (after credentials, so
        # this lives here rather than in the local argument-validation
        # suite). An uppercase/underscore name is illegal for S3.
        # The plugin raises ValidationError, so this is a client-side
        # rejection (252) -- not the service's 251.
        p = aws(
            f'amplifygen3 integration connect s3 '
            f'--name {self.integration} --app {self.app} '
            f'--env {self.env_name} --id Invalid_Upper_Name',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn('Invalid S3 bucket name', p.stderr)
