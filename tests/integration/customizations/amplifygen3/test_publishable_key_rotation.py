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
"""End-to-end tests for rotating a backend's publishable key.

Rotation is two commands in one order: ``deploy --create-publishable-key``
mints a new key and moves the deployment onto it, then ``backend
publishable-key revoke`` retires the old one. One rotation per session, on
the shared backend app (``shared_backend_app``); the tests check the keys
before and after it, and that the guard refuses to revoke the key the live
deployment uses.

The app is long-lived, so the revoked keys of earlier sessions stay listed
as INACTIVE. Teardown revokes the keys this session rotated away from, and
the one it minted, if they are still ACTIVE and the live deployment does
not use them; for example after a run that stopped before the old key's
revoke. It leaves every other key alone, so it cannot revoke a key a
concurrent run has just minted. The tests themselves still assume no other
run rotates the key at the same time.

Marked ``end_to_end`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials.
"""

import pytest

from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    BACKEND_APP_ENV,
    cleanup,
    deploy_backend_app,
    dig,
    json_or_none,
    service_env,
)


def list_keys(env, app):
    """The ``publishable-key list`` entries, with their ``Deployed`` mark."""
    p = aws(
        f'amplifygen3 backend publishable-key list --app {app} '
        f'--env {BACKEND_APP_ENV} --output json',
        env_vars=env,
    )
    assert p.rc == 0, p.stderr
    return (json_or_none(p) or {}).get('ApiKeys', [])


def key_status(env, app, key_id):
    p = aws(
        f'amplifygen3 backend publishable-key get --app {app} '
        f'--env {BACKEND_APP_ENV} --id {key_id} --output json',
        env_vars=env,
    )
    assert p.rc == 0, p.stderr
    return (json_or_none(p) or {}).get('Status')


def revoke(env, app, key_id, extra=''):
    return aws(
        f'amplifygen3 backend publishable-key revoke --app {app} '
        f'--env {BACKEND_APP_ENV} --id {key_id} --yes --output json {extra}',
        env_vars=env,
    )


def by_id(keys):
    return {k['ApiKeyId']: k for k in keys}


@pytest.fixture(scope='class')
def rotation(request, shared_backend_app):
    """Rotate the key once and record the keys either side of the deploy.

    Stores ``self.before`` / ``self.after`` (``publishable-key list``
    entries), ``self.old_ids`` (the keys the live deployment used before)
    and ``self.deploy`` (the deploy's Result).
    """
    env = service_env()
    app = shared_backend_app.name
    before = list_keys(env, app)
    deploy = deploy_backend_app(
        env,
        shared_backend_app.project_dir,
        extra='--create-publishable-key',
    )
    request.cls.before = before
    request.cls.old_ids = {
        k['ApiKeyId'] for k in before if k.get('Deployed') is True
    }
    request.cls.deploy = deploy
    request.cls.after = list_keys(env, app)
    # Only keys this session touched: the ones it rotated away from, and
    # the one its deploy minted. Another session's key, minted but not yet
    # deployed, is never in this set.
    minted = dig(json_or_none(deploy), 'Branch', 'Backend', 'PublishableKeyId')
    ours = request.cls.old_ids | ({minted} if minted else set())
    yield
    for key in list_keys(env, app):
        # ``Deployed`` is None when it could not be checked: leave that key.
        if (
            key['ApiKeyId'] in ours
            and key.get('Status') == 'ACTIVE'
            and key.get('Deployed') is False
        ):
            cleanup(
                env,
                f'amplifygen3 backend publishable-key revoke --app {app} '
                f"--env {BACKEND_APP_ENV} --id {key['ApiKeyId']} --yes",
                f"publishable key '{key['ApiKeyId']}'",
            )


@pytest.mark.end_to_end
@pytest.mark.usefixtures('use_shared_backend_app', 'rotation')
class TestPublishableKeyRotation(unittest.TestCase):
    """Deploy with a new key, then revoke the old one."""

    def setUp(self):
        self.env = service_env()
        self.app = self.backend_app.name

    def _new_id(self):
        self.assertEqual(self.deploy.rc, 0, self.deploy.stderr)
        new_id = dig(
            json_or_none(self.deploy),
            'Branch',
            'Backend',
            'PublishableKeyId',
        )
        self.assertTrue(new_id, 'the deployment reports no PublishableKeyId')
        return new_id

    def _old_id(self):
        self.assertEqual(
            len(self.old_ids),
            1,
            f'expected one deployed key before the rotation: {self.before}',
        )
        return next(iter(self.old_ids))

    def test_the_deploy_succeeds_with_the_backend_serving(self):
        self.assertEqual(self.deploy.rc, 0, self.deploy.stderr)
        readiness = dig(json_or_none(self.deploy), 'Readiness') or {}
        self.assertEqual(
            dig(readiness, 'Backend', 'Health', 'Status'),
            'SERVING',
            readiness,
        )

    def test_the_deployment_carries_a_new_key(self):
        new_id = self._new_id()
        self.assertNotIn(new_id, by_id(self.before))
        new = by_id(self.after).get(new_id)
        self.assertIsNotNone(new, f'{new_id} is not listed: {self.after}')
        self.assertEqual(new['Status'], 'ACTIVE')
        self.assertIs(new['Deployed'], True)

    def test_the_old_key_stays_active_but_is_no_longer_deployed(self):
        old = by_id(self.after).get(self._old_id())
        self.assertIsNotNone(old, f'the old key is not listed: {self.after}')
        self.assertEqual(old['Status'], 'ACTIVE')
        self.assertIs(old['Deployed'], False)

    def test_revoking_the_deployed_key_is_refused(self):
        new_id = self._new_id()
        p = revoke(self.env, self.app, new_id)
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn('Nothing was revoked', p.stderr)
        self.assertIn('--allow-deployed-key', p.stderr)
        self.assertEqual(key_status(self.env, self.app, new_id), 'ACTIVE')

    def test_revoking_the_old_key_succeeds(self):
        old_id = self._old_id()
        # Only once the deployment is on the new key: before, the old key
        # is the live one and revoking it would break the app.
        self._new_id()
        p = revoke(self.env, self.app, old_id)
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertEqual((json_or_none(p) or {}).get('Status'), 'INACTIVE')
        self.assertEqual(key_status(self.env, self.app, old_id), 'INACTIVE')


if __name__ == '__main__':
    unittest.main()
