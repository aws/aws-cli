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
import pytest

from awscli.customizations.multiregion.allowlist import ALLOWED_OPERATIONS

# The checks of every entry against the models are in
# tests/functional/test_multi_regions_allowlist.py.


@pytest.mark.parametrize(
    'cli_service_name, operation_name',
    [
        # Mutating.
        ('ec2', 'terminate-instances'),
        ('lambda', 'delete-function'),
        # Credentials, secrets and pre-signed URLs.
        ('sts', 'get-session-token'),
        ('dataexchange', 'list-jobs'),
        ('ecr', 'get-authorization-token'),
        ('secretsmanager', 'get-secret-value'),
        ('datazone', 'list-connections'),
        ('mailmanager', 'list-address-list-import-jobs'),
        # Global or account-wide.
        ('iam', 'list-users'),
        ('s3api', 'list-buckets'),
        ('controlcatalog', 'list-controls'),
        # Data-plane reads, some of them marked ``readonly`` by the model.
        ('dynamodb', 'scan'),
        ('sqs', 'receive-message'),
        ('s3vectors', 'get-vectors'),
        ('qconnect', 'list-messages'),
    ],
)
def test_command_that_is_not_allowlisted_is_rejected(
    cli_service_name, operation_name
):
    assert operation_name not in ALLOWED_OPERATIONS.get(cli_service_name, ())


@pytest.mark.parametrize(
    'cli_service_name, operation_name',
    [
        # The same account-wide data in every region.
        ('ec2', 'describe-regions'),
        # A multi-region trail is returned by every region it covers.
        ('cloudtrail', 'describe-trails'),
        ('cloudtrail', 'list-trails'),
        # System tables are enabled for the whole account.
        ('athena', 'list-system-table-statuses'),
        # One landing zone per account, and the call can create its ARN.
        ('controltower', 'list-landing-zones'),
        # Catalogs provided by AWS rather than the account's resources.
        ('controltower', 'list-baselines'),
        ('resiliencehubv2', 'list-test-templates'),
        ('ssm-sap', 'list-configuration-check-definitions'),
        ('ec2', 'describe-instance-types'),
        ('bedrock', 'list-foundation-models'),
        ('launch-wizard', 'list-workloads'),
        ('guardduty', 'list-custom-detection-rules'),
        ('bedrock-agentcore-control', 'list-evaluators'),
        ('mpa', 'list-policies'),
        # Without a type filter, the profiles or routers defined by AWS.
        ('bedrock', 'list-inference-profiles'),
        ('bedrock', 'list-prompt-routers'),
        # Without filters, every public image or snapshot in the region.
        ('ec2', 'describe-images'),
        ('ec2', 'describe-snapshots'),
    ],
)
def test_command_returning_the_same_data_everywhere_is_not_eligible(
    cli_service_name, operation_name
):
    assert operation_name not in ALLOWED_OPERATIONS.get(cli_service_name, ())


@pytest.mark.parametrize(
    'cli_service_name, operation_name',
    [
        # One of several identifier members has to be given, although the
        # model marks none of them as required.
        ('elbv2', 'describe-listeners'),
        ('elbv2', 'describe-rules'),
        ('logs', 'describe-log-streams'),
        ('odb', 'list-db-nodes'),
        ('s3vectors', 'list-indexes'),
        ('s3tables', 'list-table-migrations'),
        ('s3files', 'list-mount-targets'),
        ('vpc-lattice', 'list-service-network-service-associations'),
        ('vpc-lattice', 'list-service-network-vpc-associations'),
        # Without --clusters it only describes the "default" cluster.
        ('ecs', 'describe-clusters'),
    ],
)
def test_command_requiring_one_of_several_identifiers_is_not_eligible(
    cli_service_name, operation_name
):
    assert operation_name not in ALLOWED_OPERATIONS.get(cli_service_name, ())
