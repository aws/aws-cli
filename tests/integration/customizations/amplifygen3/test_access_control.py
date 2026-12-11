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
"""End-to-end tests for access control and backend auth on one app.

One app with a backend per module, and one Amazon Cognito user pool as the
OpenID Connect identity provider, both created and deleted with it. The
fixture walks the flow once and records each step; the tests check what it
recorded:

1. ``access-control edit --type oidc`` sets the user pool as the app's
   identity provider, and ``access-control enable`` turns access control
   on for preview.
2. An anonymous request to the site is redirected to the user pool's
   sign-in page: the denial comes from the gate, not from the site.
3. With access control on, the app's backend auth works on its own: a user
   made with ``backend user create`` signs in with their password, and a
   wrong password is refused.
4. ``access-control disable`` makes the site public again.

``access-control list`` is read while access control is on and again after
it is off.

Signing in through the identity provider needs a browser, so a visitor who
signs in and is let through is not exercised.

Marked ``end_to_end`` and ``pro_plan`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1`` and ``AMPLIFYGEN3_PRO_TESTS=1``); requires
credentials (including IAM, since the first deploy creates the app and its
roles, and Amazon Cognito).
"""

import json
import secrets
import shutil
import tempfile
import urllib.parse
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
ACCESS_WAIT = '--watch --timeout 10m'
EFFECT_WAIT_SECS = 3 * 60
CLEAR_WAIT_SECS = 5 * 60
POLL_SECS = 10
PROVIDER_DOMAIN_WAIT_SECS = 5 * 60
PROVIDER_NOT_ROUTABLE_YET = 'authorizationEndpoint is not allowed'


def anonymous_request(site):
    """``(status, location)`` of a fresh request to ``site`` that does not
    follow a redirect."""
    status, headers, _ = http_request(
        f'{site}/?e2e={uuid.uuid4().hex}',
        follow_redirects=False,
    )
    return status, headers.get('location', '')


def cognito(env, command):
    p = aws(f'cognito-idp {command} --output json', env_vars=env)
    assert p.rc == 0, f'cognito-idp {command}\n{p.stderr}'
    return json_or_none(p) or {}


def create_identity_provider(env, name, site):
    """A user pool with a hosted sign-in domain and an app client that uses
    the authorization-code flow; returns what the app is configured with."""
    region = env.get('AWS_REGION') or env['AWS_DEFAULT_REGION']
    pool_id = cognito(env, f'create-user-pool --pool-name {name}')['UserPool'][
        'Id'
    ]
    provider = {'pool_id': pool_id, 'domain': None}
    try:
        cognito(
            env,
            f'create-user-pool-domain --user-pool-id {pool_id} '
            f'--domain {name}',
        )
        provider['domain'] = name
        client = cognito(
            env,
            f'create-user-pool-client --user-pool-id {pool_id} '
            '--client-name e2e --generate-secret '
            '--allowed-o-auth-flows code '
            '--allowed-o-auth-scopes openid email '
            '--allowed-o-auth-flows-user-pool-client '
            f'--supported-identity-providers COGNITO --callback-urls {site}/',
        )['UserPoolClient']
    except AssertionError:
        delete_identity_provider(env, provider)
        raise
    provider.update(
        issuer=f'https://cognito-idp.{region}.amazonaws.com/{pool_id}',
        client_id=client['ClientId'],
        client_secret=client['ClientSecret'],
        sign_in_host=f'{name}.auth.{region}.amazoncognito.com',
    )
    return provider


def delete_identity_provider(env, provider):
    if provider.get('domain'):
        aws(
            'cognito-idp delete-user-pool-domain --user-pool-id '
            f"{provider['pool_id']} --domain {provider['domain']}",
            env_vars=env,
        )
    aws(
        f"cognito-idp delete-user-pool --user-pool-id {provider['pool_id']}",
        env_vars=env,
    )


def backend_sign_in(info, site, email, password):
    """``(status, body)`` of a password sign-in, the way the app's site
    calls the backend."""
    status, _, body = http_request(
        f"{info.get('BackendUrl')}/auth/sign-in/email",
        method='POST',
        data=json.dumps({'email': email, 'password': password}).encode(),
        headers={
            'apikey': info.get('PublishableKey', ''),
            'content-type': 'application/json',
            'origin': site,
        },
        timeout=30,
    )
    try:
        return status, json.loads(body)
    except ValueError:
        return status, {'body': body}


@pytest.fixture(scope='module')
def access_flow():
    """Run the flow in the module docstring once; return what each step
    reported, keyed by step."""
    env = service_env()
    name = random_name('amplifygen3-e2e-ac')
    root = tempfile.mkdtemp(prefix=f'{name}-')
    steps = {'name': name}
    provider = None
    app = f'--app {name}'
    try:
        write_file(root, 'package.json', '{"name": "e2e-access-site"}\n')
        write_file(root, 'dist/index.html', '<h1>access control</h1>\n')
        with in_directory(root):
            init = aws(
                f'amplifygen3 local init --type fullstack {app} '
                '--skip-install',
                env_vars=env,
            )
        assert init.rc == 0, init.stderr
        deploy = deploy_backend_app(
            env,
            root,
            name,
            environment=ENVIRONMENT,
            extra='--prebuilt dist',
        )
        if deploy.rc != 0:
            pytest.skip(f'could not deploy the app: {deploy.stderr}')
        site = dig(json_or_none(deploy), 'Readiness', 'Site', 'Url')
        steps['site'] = site
        steps['before'] = anonymous_request(site)

        provider = create_identity_provider(env, name, site)
        steps['provider'] = provider
        # The service checks that the issuer's sign-in endpoint is publicly
        # routable, and a user pool domain made moments ago may not resolve
        # yet. Retry only that refusal, until the domain does.
        steps['set_provider'] = poll_until(
            lambda: aws(
                f"amplifygen3 access-control edit {app} --type oidc "
                f"--issuer {provider['issuer']} "
                f"--client-id {provider['client_id']} --client-secret "
                f'{ACCESS_WAIT}',
                env_vars=env,
                input_data=provider['client_secret'].encode(),
            ),
            lambda p: PROVIDER_NOT_ROUTABLE_YET not in p.stderr,
            PROVIDER_DOMAIN_WAIT_SECS,
            interval=POLL_SECS,
        )
        steps['enable'] = aws(
            f'amplifygen3 access-control enable {app} -e {ENVIRONMENT} '
            f'{ACCESS_WAIT}',
            env_vars=env,
        )
        steps['enabled'] = json_or_none(
            aws(
                f'amplifygen3 access-control get {app} -e {ENVIRONMENT} '
                '--output json',
                env_vars=env,
            )
        )
        steps['listed_enabled'] = aws(
            f'amplifygen3 access-control list {app} --output json',
            env_vars=env,
        )
        steps['while_enabled'] = poll_until(
            lambda: anonymous_request(site),
            lambda response: response[0] == 302,
            EFFECT_WAIT_SECS,
            interval=POLL_SECS,
        )

        email = f'e2e-{uuid.uuid4().hex[:12]}@example.com'
        # Mixed classes, so any password policy's character rules pass.
        password = secrets.token_urlsafe(18) + 'Aa1!'
        steps['create_user'] = aws(
            f'amplifygen3 backend user create {app} --env {ENVIRONMENT} '
            f'--email {email} --email-verified',
            env_vars=env,
            input_data=password.encode(),
        )
        info = (
            json_or_none(
                aws(
                    f'amplifygen3 backend info {app} --env {ENVIRONMENT} '
                    '--output json',
                    env_vars=env,
                )
            )
            or {}
        )
        steps['email'] = email
        steps['sign_in'] = backend_sign_in(info, site, email, password)
        steps['wrong_password'] = backend_sign_in(
            info,
            site,
            email,
            'wrong-' + password,
        )

        steps['disable'] = aws(
            f'amplifygen3 access-control disable {app} -e {ENVIRONMENT} '
            f'{ACCESS_WAIT}',
            env_vars=env,
        )
        steps['after'] = poll_until(
            lambda: anonymous_request(site),
            lambda response: response[0] == 200,
            EFFECT_WAIT_SECS,
            interval=POLL_SECS,
        )
        steps['listed_after'] = aws(
            f'amplifygen3 access-control list {app} --output json',
            env_vars=env,
        )
        yield steps
    finally:
        if provider:
            # The provider can be removed only once no environment has
            # access control on, and not while a change is settling.
            aws(
                f'amplifygen3 access-control disable {app} -e {ENVIRONMENT}',
                env_vars=env,
            )
            poll_until(
                lambda: (
                    aws(
                        f'amplifygen3 access-control edit {app} --clear',
                        env_vars=env,
                    ).rc
                ),
                lambda rc: rc == 0,
                CLEAR_WAIT_SECS,
                interval=20,
            )
        delete_app_checked(env, name)
        if provider:
            delete_identity_provider(env, provider)
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope='class')
def use_access_flow(request, access_flow):
    request.cls.steps = access_flow


@pytest.mark.end_to_end
@pytest.mark.pro_plan
@pytest.mark.usefixtures('use_access_flow')
class TestAccessControlAndBackendAuthOnOneApp(unittest.TestCase):
    def test_the_site_is_public_before_access_control(self):
        self.assertEqual(self.steps['before'][0], 200)

    def test_the_identity_provider_is_set_and_access_control_enabled(self):
        for step in ('set_provider', 'enable'):
            with self.subTest(step=step):
                p = self.steps[step]
                self.assertEqual(p.rc, 0, f'{step}: {p.stderr}{p.stdout}')
        enabled = self.steps['enabled'] or {}
        self.assertEqual(
            (enabled.get('ProviderType'), enabled.get('Status')),
            ('OIDC', 'ENABLED'),
            enabled,
        )

    def test_list_shows_the_enabled_environment(self):
        p = self.steps['listed_enabled']
        self.assertEqual(p.rc, 0, p.stderr)
        listed = {
            summary.get('EnvironmentName'): summary
            for summary in json.loads(p.stdout)
        }
        self.assertIn(ENVIRONMENT, listed, listed)
        summary = listed[ENVIRONMENT]
        self.assertEqual(
            (summary.get('ProviderType'), summary.get('Status')),
            ('OIDC', 'ENABLED'),
            summary,
        )

    def test_list_no_longer_shows_it_enabled_after_disable(self):
        p = self.steps['listed_after']
        self.assertEqual(p.rc, 0, p.stderr)
        enabled = [
            summary
            for summary in json.loads(p.stdout)
            if summary.get('EnvironmentName') == ENVIRONMENT
            and summary.get('Status') == 'ENABLED'
        ]
        self.assertEqual(enabled, [])

    def test_an_anonymous_visitor_is_sent_to_the_identity_provider(self):
        status, location = self.steps['while_enabled']
        self.assertEqual(status, 302, location)
        redirect = urllib.parse.urlsplit(location)
        query = urllib.parse.parse_qs(redirect.query)
        provider = self.steps['provider']
        self.assertEqual(redirect.hostname, provider['sign_in_host'])
        self.assertEqual(redirect.path, '/oauth2/authorize')
        self.assertEqual(query.get('client_id'), [provider['client_id']])
        self.assertEqual(query.get('response_type'), ['code'])

    def test_backend_sign_in_works_with_access_control_on(self):
        create = self.steps['create_user']
        self.assertEqual(create.rc, 0, create.stderr)
        status, body = self.steps['sign_in']
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get('token'), body)
        self.assertEqual(dig(body, 'user', 'email'), self.steps['email'])

    def test_backend_refuses_a_wrong_password(self):
        status, body = self.steps['wrong_password']
        self.assertEqual(status, 401, body)

    def test_disable_makes_the_site_public_again(self):
        disable = self.steps['disable']
        self.assertEqual(disable.rc, 0, disable.stderr)
        self.assertEqual(self.steps['after'][0], 200)


if __name__ == '__main__':
    unittest.main()
