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
"""End-to-end tests for associating an AWS WAF web ACL with an app and
disassociating it, with ``aws amplifygen3 app edit --firewall-web-acl``.

One static site per module, and one web ACL, created and deleted with it.
The web ACL allows everything except requests whose ``x-amplifygen3-e2e``
header carries this run's marker, so it changes nothing for other traffic
and its effect is visible from outside. The fixture walks the flow once and
records each step; the tests check what it recorded:

1. Associate the web ACL; a disassociate sent at once is refused, since the
   association is still in progress.
2. A request with the marker header is blocked while one without it is
   served, and the app reports the web ACL as ``ASSOCIATED``.
3. Disassociate; the marker header is served again and the app reports no
   firewall.

The block applies within seconds of associating, but the app can take
several minutes to report ``ASSOCIATED`` (between two and seven in live
runs); removing the web ACL takes about one.

Marked ``end_to_end`` and ``pro_plan`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1`` and ``AMPLIFYGEN3_PRO_TESTS=1``); requires
credentials (including IAM, since the first deploy creates the app and its
roles, and AWS WAF).
"""

import base64
import json
import os
import shutil
import tempfile
import uuid

import pytest

from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    delete_app_checked,
    deploy_backend_app,
    dig,
    http_request,
    in_directory,
    json_or_none,
    poll_until,
    random_name,
    service_env,
    write_file,
)

ENVIRONMENT = 'preview'
# A CloudFront-scope web ACL, which the app's firewall must be, lives here.
WAF_REGION = 'us-east-1'
BLOCK_HEADER = 'x-amplifygen3-e2e'
ASSOCIATED_WAIT_SECS = 15 * 60
REMOVED_WAIT_SECS = 5 * 60
EFFECT_WAIT_SECS = 3 * 60
POLL_SECS = 15


def firewall(env, app):
    """The app's first ``WafConfigs`` entry, or ``None`` with no firewall."""
    p = aws(
        f'amplifygen3 app get --app {app} --output json',
        env_vars=env,
    )
    configs = dig(json_or_none(p), 'App', 'WafConfigs') or []
    return configs[0] if configs else None


def firewall_edit(env, app, web_acl):
    return aws(
        f'amplifygen3 app edit --app {app} --firewall-web-acl "{web_acl}"',
        env_vars=env,
    )


def status_with_header(site, marker):
    """The status of a fresh request to ``site``, carrying the marker
    header when ``marker`` is given."""
    headers = {BLOCK_HEADER: marker} if marker else {}
    query = uuid.uuid4().hex
    return http_request(f'{site}/?e2e={query}', headers=headers)[0]


def create_web_acl(env, name, marker, workdir):
    """A web ACL that blocks only requests carrying ``marker``; its ARN."""
    rules = [
        {
            'Name': 'block-e2e-marker',
            'Priority': 0,
            'Action': {'Block': {}},
            'Statement': {
                'ByteMatchStatement': {
                    'FieldToMatch': {'SingleHeader': {'Name': BLOCK_HEADER}},
                    'PositionalConstraint': 'EXACTLY',
                    # The CLI reads a blob as base64.
                    'SearchString': base64.b64encode(marker.encode()).decode(),
                    'TextTransformations': [{'Priority': 0, 'Type': 'NONE'}],
                }
            },
            'VisibilityConfig': {
                'SampledRequestsEnabled': False,
                'CloudWatchMetricsEnabled': False,
                'MetricName': 'block-e2e-marker',
            },
        }
    ]
    path = os.path.join(workdir, 'rules.json')
    with open(path, 'w') as f:
        json.dump(rules, f)
    p = aws(
        f'wafv2 create-web-acl --region {WAF_REGION} --scope CLOUDFRONT '
        f'--name {name} --default-action Allow={{}} --rules file://{path} '
        '--visibility-config SampledRequestsEnabled=false,'
        f'CloudWatchMetricsEnabled=false,MetricName={name} --output json',
        env_vars=env,
    )
    assert p.rc == 0, p.stderr
    return dig(json_or_none(p), 'Summary', 'ARN')


def delete_web_acl(env, name, arn):
    """Delete the web ACL, retrying while WAF still counts it as in use."""
    web_acl_id = arn.rsplit('/', 1)[-1]
    base = (
        f'wafv2 {{}} --region {WAF_REGION} --scope CLOUDFRONT '
        f'--name {name} --id {web_acl_id}'
    )

    def attempt():
        got = aws(base.format('get-web-acl') + ' --output json', env_vars=env)
        if got.rc != 0:
            return True
        token = dig(json_or_none(got), 'LockToken')
        deleted = aws(
            base.format('delete-web-acl') + f' --lock-token {token}',
            env_vars=env,
        )
        return deleted.rc == 0

    if not poll_until(attempt, bool, REMOVED_WAIT_SECS, interval=20):
        pytest.fail(f'could not delete web ACL {arn}; delete it by hand')


@pytest.fixture(scope='module')
def firewall_flow():
    """Run the flow in the module docstring once; return what each step
    reported, keyed by step."""
    env = service_env()
    name = random_name('amplifygen3-e2e-waf')
    marker = f'e2e{uuid.uuid4().hex}'
    root = tempfile.mkdtemp(prefix=f'{name}-')
    steps = {'name': name}
    web_acl = None
    try:
        write_file(root, 'package.json', '{"name": "e2e-waf-site"}\n')
        write_file(root, 'dist/index.html', '<h1>firewall</h1>\n')
        with in_directory(root):
            init = aws(f'amplifygen3 local init --app {name}', env_vars=env)
        assert init.rc == 0, init.stderr
        deploy = deploy_backend_app(
            env,
            root,
            name,
            environment=ENVIRONMENT,
            extra='--prebuilt dist',
        )
        if deploy.rc != 0:
            pytest.skip(f'could not deploy the site: {deploy.stderr}')
        site = dig(json_or_none(deploy), 'Readiness', 'Site', 'Url')
        steps['before'] = (
            status_with_header(site, marker),
            status_with_header(site, None),
        )

        web_acl = create_web_acl(env, name, marker, root)
        steps['web_acl'] = web_acl
        steps['associate'] = firewall_edit(env, name, web_acl)
        steps['early_disassociate'] = firewall_edit(env, name, '')
        steps['associated'] = poll_until(
            lambda: firewall(env, name),
            lambda config: (config or {}).get('WafStatus') == 'ASSOCIATED',
            ASSOCIATED_WAIT_SECS,
            interval=POLL_SECS,
        )
        steps['while_associated'] = (
            poll_until(
                lambda: status_with_header(site, marker),
                lambda status: status == 403,
                EFFECT_WAIT_SECS,
                interval=POLL_SECS,
            ),
            status_with_header(site, None),
        )

        steps['disassociate'] = firewall_edit(env, name, '')
        steps['removed'] = poll_until(
            lambda: firewall(env, name),
            lambda config: config is None,
            REMOVED_WAIT_SECS,
            interval=POLL_SECS,
        )
        steps['after'] = poll_until(
            lambda: status_with_header(site, marker),
            lambda status: status == 200,
            EFFECT_WAIT_SECS,
            interval=POLL_SECS,
        )
        yield steps
    finally:
        if web_acl:
            # A run stopped partway may leave it associated, and a web ACL
            # in use cannot be deleted.
            if firewall(env, name) is not None:
                poll_until(
                    lambda: firewall_edit(env, name, '').rc,
                    lambda rc: rc == 0,
                    ASSOCIATED_WAIT_SECS,
                    interval=30,
                )
        delete_app_checked(env, name)
        if web_acl:
            delete_web_acl(env, name, web_acl)
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope='class')
def use_firewall_flow(request, firewall_flow):
    request.cls.steps = firewall_flow


@pytest.mark.end_to_end
@pytest.mark.pro_plan
@pytest.mark.usefixtures('use_firewall_flow')
class TestAssociateAndDisassociateAWebAcl(unittest.TestCase):
    def test_the_site_serves_everything_before_the_firewall(self):
        self.assertEqual(self.steps['before'], (200, 200))

    def test_associate_is_accepted_and_reaches_associated(self):
        associate = self.steps['associate']
        self.assertEqual(associate.rc, 0, associate.stderr)
        self.assertIn('Firewall association requested', associate.stdout)
        config = self.steps['associated'] or {}
        self.assertEqual(config.get('WebAclArn'), self.steps['web_acl'])
        self.assertEqual(config.get('WafStatus'), 'ASSOCIATED', config)

    def test_disassociate_during_the_association_is_refused(self):
        early = self.steps['early_disassociate']
        self.assertNotEqual(early.rc, 0, early.stdout)
        self.assertIn('in progress', early.stderr)

    def test_the_web_acl_blocks_only_matching_requests(self):
        # (with the marker header, without it)
        self.assertEqual(self.steps['while_associated'], (403, 200))

    def test_disassociate_removes_the_firewall(self):
        disassociate = self.steps['disassociate']
        self.assertEqual(disassociate.rc, 0, disassociate.stderr)
        self.assertIn('Firewall removal requested', disassociate.stdout)
        self.assertIsNone(self.steps['removed'])

    def test_matching_requests_are_served_again_after_removal(self):
        self.assertEqual(self.steps['after'], 200)


if __name__ == '__main__':
    unittest.main()
