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
"""End-to-end tests for the ``aws amplifygen3 network`` connector commands.

One connector lifecycle per session: ``create``, ``get``, ``list``,
``edit``, ``connect`` to the session's shared app, ``delete`` refused while
attached, ``disconnect``, ``delete``, and a check that the delete removed
every network interface the connector made. Traffic through the connector
is not exercised: nothing here deploys with it attached.

The connector needs a VPC, security groups and an operator role. The test
uses two subnets of the account's default VPC and skips when there is
none. It creates the rest and deletes it afterwards:

* two security groups with no inbound rules (outbound is EC2's default);
* an operator role the connector service may assume, allowed to create
  network interfaces only in those subnets and groups, and to delete them
  only in the default VPC. The delete is scoped by ``ec2:Vpc`` because the
  interfaces the connector makes carry no ``ec2:ManagedResourceOperator``,
  so a condition on that refuses every delete the service makes. The trust
  policy has no ``aws:SourceAccount`` condition: the service cannot assume
  a role that has one.

A connector takes about five minutes to create and five to update.

Marked ``end_to_end`` and ``pro_plan`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1`` and ``AMPLIFYGEN3_PRO_TESTS=1``); requires
credentials (including EC2 and IAM).
"""

import json
import os
import shutil
import tempfile
import time
import warnings

import pytest

from awscli.customizations.amplifygen3.exit_codes import (
    SERVICE_CONFLICT_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    cleanup,
    dig,
    json_or_none,
    poll_until,
    random_name,
    service_env,
)

CONNECTOR_PRINCIPAL = 'network-connectors.amplifygen3.amazonaws.com'
ATTACH_ENV = 'preview'
WATCH = '--watch --timeout 15m'
# How long a deleted connector and its network interfaces take to go.
GONE_WAIT_SECS = 5 * 60
# IAM is eventually consistent: the service may not see a new role yet.
ROLE_PROPAGATION_SECS = 15


def _text(env, command):
    """One-line stdout of a plain AWS CLI call, failing the caller if it
    fails."""
    p = aws(command, env_vars=env)
    assert p.rc == 0, f'{command}\n{p.stderr}'
    return p.stdout.strip()


def _write_json(directory, name, document):
    path = os.path.join(directory, name)
    with open(path, 'w') as f:
        json.dump(document, f)
    return f'file://{path}'


def operator_policy(region, account, vpc_id, subnets, groups):
    ec2 = f'arn:aws:ec2:{region}:{account}'
    return {
        'Version': '2012-10-17',
        'Statement': [
            {
                'Effect': 'Allow',
                'Action': 'ec2:CreateNetworkInterface',
                'Resource': (
                    [f'{ec2}:subnet/{s}' for s in subnets]
                    + [f'{ec2}:security-group/{g}' for g in groups]
                    + [f'{ec2}:network-interface/*']
                ),
            },
            {
                'Effect': 'Allow',
                'Action': 'ec2:DeleteNetworkInterface',
                'Resource': f'{ec2}:network-interface/*',
                'Condition': {
                    'StringEquals': {'ec2:Vpc': f'{ec2}:vpc/{vpc_id}'},
                },
            },
            {
                # EC2 has no resource-level permissions for these two.
                'Effect': 'Allow',
                'Action': [
                    'ec2:DescribeSubnets',
                    'ec2:DescribeSecurityGroups',
                ],
                'Resource': '*',
            },
        ],
    }


def interfaces_in(env, groups):
    return _text(
        env,
        'ec2 describe-network-interfaces --filters '
        f"Name=group-id,Values={','.join(groups)} "
        "--query 'NetworkInterfaces[].NetworkInterfaceId' --output text",
    ).split()


@pytest.fixture(scope='class')
def network_resources(request, shared_app):
    """The default VPC's subnets, plus security groups and an operator role
    made for this class and deleted after it."""
    env = service_env()
    region = env.get('AWS_REGION') or env['AWS_DEFAULT_REGION']
    vpc_id = _text(
        env,
        'ec2 describe-vpcs --filters Name=is-default,Values=true '
        "--query 'Vpcs[0].VpcId' --output text",
    )
    if vpc_id in ('', 'None'):
        pytest.skip(f'no default VPC in {region}')
    subnets = _text(
        env,
        f'ec2 describe-subnets --filters Name=vpc-id,Values={vpc_id} '
        'Name=default-for-az,Values=true '
        "--query 'Subnets[0:2].SubnetId' --output text",
    ).split()
    if not subnets:
        pytest.skip(f'the default VPC {vpc_id} has no default subnets')
    account = _text(
        env,
        'sts get-caller-identity --query Account --output text',
    )
    name = random_name('amplifygen3-integ-net')
    workdir = tempfile.mkdtemp(prefix=f'{name}-')
    groups = []
    role_created = False
    try:
        for suffix in ('a', 'b'):
            groups.append(
                _text(
                    env,
                    f'ec2 create-security-group --vpc-id {vpc_id} '
                    f'--group-name {name}-{suffix} '
                    '--description "amplifygen3 integ test, no inbound rules" '
                    '--query GroupId --output text',
                )
            )
        trust = {
            'Version': '2012-10-17',
            'Statement': [
                {
                    'Effect': 'Allow',
                    'Principal': {'Service': CONNECTOR_PRINCIPAL},
                    'Action': 'sts:AssumeRole',
                }
            ],
        }
        role_arn = _text(
            env,
            f'iam create-role --role-name {name} --assume-role-policy-'
            f"document {_write_json(workdir, 'trust.json', trust)} "
            '--query Role.Arn --output text',
        )
        role_created = True
        policy = operator_policy(region, account, vpc_id, subnets, groups)
        _text(
            env,
            f'iam put-role-policy --role-name {name} --policy-name '
            f"connector --policy-document "
            f"{_write_json(workdir, 'policy.json', policy)}",
        )
        time.sleep(ROLE_PROPAGATION_SECS)
        request.cls.env = env
        request.cls.connector = name
        request.cls.subnets = subnets
        request.cls.groups = groups
        request.cls.role_arn = role_arn
        yield
    finally:
        _teardown(env, name, groups, role_created, shared_app)
        shutil.rmtree(workdir, ignore_errors=True)


def _connector_status(env, name):
    """The connector's status, or ``None`` once it is gone."""
    p = aws(
        f'amplifygen3 network get --name {name} --output json', env_vars=env
    )
    return dig(json_or_none(p), 'Status') if p.rc == 0 else None


def _teardown(env, name, groups, role_created, app):
    """Remove what the class made, whatever step its test stopped at: the
    connector (detached first, and once it is not mid-change), then the
    groups once its interfaces are gone, then the role. Each step warns
    rather than fails, like ``cleanup``."""
    cleanup(
        env,
        f'amplifygen3 network disconnect --app {app} --env {ATTACH_ENV}',
        f"network attachment of '{app}'",
    )
    poll_until(
        lambda: _connector_status(env, name),
        lambda status: status not in ('CREATING', 'UPDATING'),
        3 * GONE_WAIT_SECS,
        interval=20,
    )
    cleanup(
        env,
        f'amplifygen3 network delete --name {name} --yes',
        f"network connector '{name}'",
    )
    poll_until(
        lambda: _connector_status(env, name),
        lambda status: status is None,
        GONE_WAIT_SECS,
        interval=15,
    )
    for group in groups:
        # Refused while the connector's interfaces still use the group.
        rc = poll_until(
            lambda: (
                aws(
                    f'ec2 delete-security-group --group-id {group}',
                    env_vars=env,
                ).rc
            ),
            lambda rc: rc == 0,
            GONE_WAIT_SECS,
            interval=20,
        )
        if rc != 0:
            warnings.warn(
                f"teardown of security group '{group}' failed; it, and the "
                'network interfaces holding it, may still be in the account.',
                stacklevel=2,
            )
    if role_created:
        aws(
            f'iam delete-role-policy --role-name {name} '
            '--policy-name connector',
            env_vars=env,
        )
        cleanup(env, f'iam delete-role --role-name {name}', f"role '{name}'")


@pytest.mark.end_to_end
@pytest.mark.pro_plan
@pytest.mark.usefixtures('use_shared_app', 'network_resources')
class TestNetworkConnectorLifecycle(unittest.TestCase):
    def _get(self):
        p = aws(
            f'amplifygen3 network get --name {self.connector} --output json',
            env_vars=self.env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        return json_or_none(p) or {}

    def _run(self, command):
        return aws(f'amplifygen3 {command}', env_vars=self.env)

    def test_create_get_list_edit_connect_disconnect_delete(self):
        name, app = self.connector, self.shared_app_name

        p = self._run(
            f'network create --name {name} '
            + ' '.join(f'--subnet {s}' for s in self.subnets)
            + ' '
            f'--security-group {self.groups[0]} '
            f'--operator-role-arn {self.role_arn} {WATCH}'
        )
        self.assertEqual(p.rc, 0, p.stderr)
        connector = self._get()
        self.assertEqual(connector.get('Status'), 'ACTIVE', connector)
        self.assertEqual(
            sorted(connector.get('SubnetIds')),
            sorted(self.subnets),
        )
        self.assertEqual(connector.get('SecurityGroupIds'), [self.groups[0]])
        self.assertEqual(
            connector.get('NetworkConnectorRoleArn'),
            self.role_arn,
        )
        self.assertEqual(connector.get('AttachedEnvironments'), [])

        p = self._run('network list --output json')
        self.assertEqual(p.rc, 0, p.stderr)
        listed = {
            c['NetworkConnectorName']: c['Status']
            for c in (json_or_none(p) or {}).get('NetworkConnectors', [])
        }
        self.assertEqual(listed.get(name), 'ACTIVE', listed)

        p = self._run(
            f'network edit --name {name} '
            + ' '.join(f'--security-group {g}' for g in self.groups)
            + f' {WATCH}'
        )
        self.assertEqual(p.rc, 0, p.stderr)
        connector = self._get()
        self.assertEqual(connector.get('Status'), 'ACTIVE', connector)
        self.assertEqual(
            sorted(connector.get('SecurityGroupIds')),
            sorted(self.groups),
        )

        p = self._run(
            f'network connect --name {name} --app {app} --env {ATTACH_ENV}'
        )
        self.assertEqual(p.rc, 0, p.stderr)
        attached = self._get().get('AttachedEnvironments') or []
        self.assertEqual(
            [(a.get('AppName'), a.get('EnvironmentName')) for a in attached],
            [(app, ATTACH_ENV)],
        )
        self.assertEqual(
            sorted(attached[0].get('ConnectionTypes') or []),
            ['build', 'runtime'],
        )

        p = self._run(f'network delete --name {name} --yes')
        self.assertEqual(p.rc, SERVICE_CONFLICT_RC, p.stderr)
        self.assertIn(app, p.stderr)
        self.assertEqual(self._get().get('Status'), 'ACTIVE')

        p = self._run(f'network disconnect --app {app} --env {ATTACH_ENV}')
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertEqual(self._get().get('AttachedEnvironments'), [])

        p = self._run(f'network delete --name {name} --yes')
        self.assertEqual(p.rc, 0, p.stderr)
        rc = poll_until(
            lambda: self._run(f'network get --name {name}').rc,
            lambda rc: rc == SERVICE_NOT_FOUND_RC,
            GONE_WAIT_SECS,
            interval=15,
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC, 'the connector stayed')
        left = poll_until(
            lambda: interfaces_in(self.env, self.groups),
            lambda found: not found,
            GONE_WAIT_SECS,
            interval=20,
        )
        self.assertEqual(left, [], 'the delete left network interfaces')

        # Deleting a connector that no longer exists does nothing.
        p = self._run(f'network delete --name {name} --yes')
        self.assertEqual(p.rc, 0, p.stderr)


if __name__ == '__main__':
    unittest.main()
