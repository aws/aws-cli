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
"""End-to-end tests for the ``bedrock`` and ``custom`` integration types.

``test_integration_lifecycle.py`` covers the S3 type and the shared
connect/get/list/disconnect/delete flow. This file covers the two types that
need no AWS resource provisioned, so they are nearly as cheap as an offline
test:

* **bedrock** -- omitting ``--arn`` grants access to every foundation model in
  the region, so no specific model (and no model-access grant) is required.
* **custom** -- ``--arn`` is optional. Omitting it creates an env-var-only
  integration with no backing AWS resource at all. It does, however, require an
  environment whose role permission mode is FULL: the type cannot express
  scoped permissions, so it is refused on a SCOPED environment (which is what
  the shared app's default environment is). The positive cases therefore run
  against a purpose-made FULL environment, and the refusal gets a test of its
  own.

The ``custom`` type also unlocks a cross-feature check that has no other cheap
setup: an integration that contributes an environment variable makes that key
*owned by the integration*, so ``var set`` on it must be refused rather than
silently overriding it.

DSQL is deliberately absent: it needs a real cluster, which puts it in the
standing-fixture tier.

Marked ``end_to_end`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials. Uses the session-shared
app; the target environment defaults to ``preview`` and can be overridden with
``AMPLIFYGEN3_TEST_ENV``. The ``custom`` tests that create a FULL environment
are also marked ``pro_plan`` (``AMPLIFYGEN3_PRO_TESTS=1``): every app already
has the two environments Basic allows.
"""

import json
import os
import uuid

import pytest

from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
)
from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    cleanup,
    dig,
    random_name,
    service_env,
)


def _delete_env(svc_env, app, env_name):
    """Delete an environment. Module-level so ``addClassCleanup`` can call it
    without an instance."""
    cleanup(
        svc_env,
        f'amplifygen3 env delete --app {app} --env {env_name} --yes',
        f"environment '{env_name}'",
    )


class _IntegrationTypeTestCase(unittest.TestCase):
    """Shared wiring: one throwaway integration name, always cleaned up."""

    def setUp(self):
        self.app = self.shared_app_name
        self.env_name = os.environ.get('AMPLIFYGEN3_TEST_ENV', 'preview')
        self.svc_env = service_env()
        self.integration = random_name('intg')
        self.addCleanup(self._teardown_integration)

    def _teardown_integration(self):
        # Disconnect first: delete is refused while still connected. 249 is
        # tolerated -- what `disconnect` reports when nothing was connected.
        cleanup(
            self.svc_env,
            f'amplifygen3 integration disconnect '
            f'--name {self.integration} --app {self.app} '
            f'--env {self.env_name}',
            f"integration '{self.integration}' connection",
        )
        cleanup(
            self.svc_env,
            f'amplifygen3 integration delete --name {self.integration} --yes',
            f"integration '{self.integration}'",
        )

    def _get_integration(self):
        """``integration get``, parsed (the config is emitted unwrapped)."""
        p = aws(
            f'amplifygen3 integration get --name {self.integration} '
            f'--output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        return json.loads(p.stdout)

    def _contributed_env_var_keys(self):
        """The Keys this integration contributes, from its stored record."""
        body = self._get_integration()
        return [v.get('Key') for v in body.get('EnvironmentVariables') or []]


@pytest.mark.end_to_end
@pytest.mark.usefixtures('use_shared_app')
class TestBedrockIntegrationType(_IntegrationTypeTestCase):
    """``integration connect bedrock``."""

    def test_connect_without_an_arn_grants_the_whole_region(self):
        # Omitting --arn is the documented "every foundation model in the
        # region" case. Preferred over naming a model because it does not
        # depend on which models this account has been granted access to --
        # the CLI neither requests nor grants model access.
        p = aws(
            f'amplifygen3 integration connect bedrock '
            f'--name {self.integration} --app {self.app} '
            f'--env {self.env_name}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        body = self._get_integration()
        # The absent ModelId is how the wire expresses "all models"
        # (type_plugins/bedrock.py). A substring check for 'Bedrock' would
        # match the type id and pass for a single-model integration too.
        self.assertTrue(
            dig(body, 'ResourceConfiguration', 'Bedrock', 'RegionName'),
            json.dumps(body),
        )
        self.assertIsNone(
            dig(body, 'ResourceConfiguration', 'Bedrock', 'ModelId'),
            json.dumps(body),
        )

    def test_bedrock_does_not_offer_an_id_flag(self):
        """``--id`` is not a bedrock option at all, so argparse refuses it.

        A bare id carries no region, so the flag has no reachable success case
        and the plugin does not register it. The refusal therefore comes from
        argument parsing ("Unknown options"), not from the plugin -- which
        means the plugin's own "use --arn instead" ValidationError is
        unreachable through the CLI.

        Pinned as an unknown option rather than as guidance: registering
        ``--id`` later to give a friendlier message would be a deliberate
        change, and this test is what would flag it.
        """
        p = aws(
            f'amplifygen3 integration connect bedrock '
            f'--name {self.integration} --app {self.app} '
            f'--env {self.env_name} --id some-model',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn('--id', p.stderr)
        self.assertIn('Unknown options', p.stderr)


@pytest.mark.end_to_end
@pytest.mark.usefixtures('use_shared_app')
class TestCustomIntegrationTypeRequiresFullPermissions(
    _IntegrationTypeTestCase
):
    """``custom`` is refused on a SCOPED environment.

    The type cannot express scoped permissions, so it is only connectable to an
    environment whose role permission mode is FULL. The shared app's default
    environment is SCOPED, which makes it the right place to assert the
    refusal.
    """

    def test_connect_to_a_scoped_environment_is_refused(self):
        p = aws(
            f'amplifygen3 integration connect custom '
            f'--name {self.integration} --app {self.app} '
            f'--env {self.env_name} --integ-env-var FEATURE_FLAG=on',
            env_vars=self.svc_env,
        )
        # The actionable text is the real contract: the message must say which
        # mode is required and how to fix it.
        self.assertIn('SCOPED', p.stderr)
        self.assertIn('FULL', p.stderr)
        # Pinned even though 255 is the unclassified catch-all: giving this
        # refusal its own code should be deliberate, and this flags it.
        self.assertEqual(p.rc, GENERAL_ERROR_RC, p.stderr)


@pytest.mark.end_to_end
@pytest.mark.pro_plan
@pytest.mark.usefixtures('use_shared_app')
class TestCustomIntegrationType(_IntegrationTypeTestCase):
    """``integration connect custom`` -- no backing AWS resource.

    Runs against a dedicated environment created with
    ``--role-permissions-mode full``, because ``custom`` cannot be connected to
    a SCOPED environment (see the class above). A purpose-made environment
    rather than editing the shared app's default one, so the permission mode
    other suites rely on is left untouched.
    """

    #: Created once for the whole class, not per test: env create provisions
    #: IAM roles, and all three tests want the same kind of environment.
    full_env = None

    def setUp(self):
        self.svc_env = service_env()
        self.app = self.shared_app_name

        cls = type(self)
        if cls.full_env is None:
            name = f'full{uuid.uuid4().hex[:8]}'
            p = aws(
                f'amplifygen3 env create --app {self.app} '
                f'--name {name} --role-permissions-mode full',
                env_vars=self.svc_env,
            )
            if p.rc != 0:
                self.skipTest(
                    f'could not create a FULL-permissions environment: '
                    f'{p.stderr}'
                )
            cls.full_env = name
            # A class cleanup runs after every per-test cleanup, which
            # matters: `integration delete` is refused while connected, so
            # tearing the environment down first strands the configuration.
            self.addClassCleanup(
                _delete_env,
                self.svc_env,
                self.app,
                name,
            )

        super().setUp()
        # Point the inherited helpers at the FULL-permissions environment
        # rather than the shared app's default SCOPED one.
        self.env_name = cls.full_env

    def test_connect_with_only_env_vars(self):
        # The env-var-only case: no --arn, so nothing is provisioned and
        # nothing external is referenced.
        p = aws(
            f'amplifygen3 integration connect custom '
            f'--name {self.integration} --app {self.app} '
            f'--env {self.env_name} --integ-env-var FEATURE_FLAG=on',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        self.assertIn('FEATURE_FLAG', self._contributed_env_var_keys())

    def test_repeated_env_var_flags_all_land(self):
        p = aws(
            f'amplifygen3 integration connect custom '
            f'--name {self.integration} --app {self.app} '
            f'--env {self.env_name} '
            f'--integ-env-var ONE=1 --integ-env-var TWO=2',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        # Keys this short match inside ARNs, so a substring would pass
        # whether or not they were contributed.
        keys = self._contributed_env_var_keys()
        for key in ('ONE', 'TWO'):
            with self.subTest(key=key):
                self.assertIn(key, keys)

    def test_var_set_cannot_override_an_integration_key(self):
        """A key an integration contributes is owned by that integration.

        Cross-feature, and the only check here that spans two command groups:
        ``var set`` consults the integration-contributed keys before writing,
        so overriding one is refused as a conflict (248) naming the owning
        integration. Silently accepting the write would leave the environment
        with a value the integration owner would later overwrite.
        """
        key = 'OWNED_BY_INTEGRATION'
        p = aws(
            f'amplifygen3 integration connect custom '
            f'--name {self.integration} --app {self.app} '
            f'--env {self.env_name} --integ-env-var {key}=from-integration',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        p = aws(
            f'amplifygen3 var set {key} mine --app {self.app} '
            f'--env {self.env_name}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, SERVICE_CONFLICT_RC, p.stderr)
        # The message has to name the owner, otherwise the user cannot tell
        # which integration to go change the value through.
        self.assertIn(self.integration, p.stderr)
