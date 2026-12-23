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
"""End-to-end tests for ``aws amplifygen3 logs-config edit`` (sampling).

``logs-config edit`` updates an environment's access-log sampling rates.
It resolves/updates the environment, so it runs against the shared
DEPLOYED app (an undeployed app has no resolvable ``preview`` environment).

Log *reading* tests (``logs get`` streaming, ``--type`` routing, and the
0%-sampling warning) are intentionally NOT here: they require driven
traffic. See the follow-up note in memory.

These leave the shared app's sampling rates wherever the last one set them.
Deliberate: the rate governs log volume, which nothing else reads, so
restoring would cost a write per test for nothing. Contrast
``test_deployment_control.py``, where the mutation is *which deployment is
active* and other suites do read it.

S3 delivery is the exception. It needs a bucket, so the S3 test creates
one, turns S3 delivery off again afterwards, and then deletes the bucket,
leaving the shared app delivering nowhere it cannot reach.

Marked ``end_to_end`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials.
"""

import json

import pytest

from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    DEPLOYED_APP_ENV,
    cleanup,
    create_s3_bucket,
    delete_s3_bucket_checked,
    dig,
    random_name,
    service_env,
)


@pytest.mark.end_to_end
@pytest.mark.usefixtures('use_shared_deployed_app')
class TestLogsConfigEdit(unittest.TestCase):
    """Set CloudWatch and S3 access-log sampling rates on an environment."""

    def setUp(self):
        self.app = self.deployed_app_name
        self.env_name = DEPLOYED_APP_ENV
        self.svc_env = service_env()

    def _base(self):
        return f'--app {self.app} --env {self.env_name}'

    # One ``<setting>: <value>`` line per applied change. Match label and
    # value together: a bare assertIn('10', ...) would also match the app
    # name, a defaulted rate, or any other number in the summary.
    def _assert_summary_reports(self, stdout, label, value):
        self.assertRegex(stdout, rf'{label}:\s+{value}\b')

    def test_edit_sets_cloudwatch_sampling_rate(self):
        p = aws(
            'amplifygen3 logs-config edit --access-log-cwl-sampling-rate 10 '
            f'{self._base()}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        self._assert_summary_reports(
            p.stdout,
            'access-log-cwl-sampling-rate',
            10,
        )

    def test_edit_sets_s3_sampling_rate(self):
        bucket = random_name('amplifygen3-e2e-logs')
        p = create_s3_bucket(self.svc_env, bucket)
        self.assertEqual(p.rc, 0, p.stderr)
        self.addCleanup(delete_s3_bucket_checked, self.svc_env, bucket)
        p = aws(
            'amplifygen3 logs-config edit --access-log-s3-sampling-rate 25 '
            f'--access-log-s3-bucket {bucket} {self._base()}',
            env_vars=self.svc_env,
        )
        # Cleanups run last in, first out, so delivery is off before the
        # bucket is deleted.
        self.addCleanup(
            cleanup,
            self.svc_env,
            'amplifygen3 logs-config edit --access-log-s3-sampling-rate 0 '
            f'{self._base()}',
            f"S3 access-log delivery of '{self.app}'",
        )
        self.assertEqual(p.rc, 0, p.stderr)
        self._assert_summary_reports(
            p.stdout,
            'access-log-s3-sampling-rate',
            25,
        )

    def test_get_reports_what_edit_set(self):
        # `get` is the other half of the group and had no coverage. Setting a
        # distinctive rate first makes this self-contained rather than
        # dependent on the order the other tests ran in.
        p = aws(
            'amplifygen3 logs-config edit --access-log-cwl-sampling-rate 35 '
            f'{self._base()}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        p = aws(
            f'amplifygen3 logs-config get {self._base()} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        # The field, not a bare '35'. Note the path is shallower than
        # `env get`'s: logs-config get lifts AccessLogConfig to the top level.
        body = json.loads(p.stdout)
        self.assertEqual(
            dig(
                body, 'AccessLogConfig', 'CloudWatchLogsConfig', 'SamplingRate'
            ),
            35,
            json.dumps(body),
        )
