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
"""End-to-end tests for ``aws amplifygen3 deployment disable``.

Disable deletes the routing alias(es) pointing at a non-active
deployment (its branch/PR preview URLs) so they stop serving it, while
keeping the deployment in history. Its own URL is not affected. Targeting the environment's active
(ENVIRONMENT-aliased) deployment is an error.
"""

import io
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.deploy.disable import (
    DeploymentDisableCommand,
)
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    SERVICE_CONFLICT_RC,
    SERVICE_NOT_FOUND_RC,
)


def _make_parsed_args(
    deployment_id='d-preview',
    env='preview',
    app=None,
    config='amplify.jsonc',
):
    args = MagicMock()
    args.id = deployment_id
    args.env = env
    args.app = app
    args.config = config
    return args


def _make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    g = MagicMock()
    g.region = region
    g.endpoint_url = endpoint_url
    g.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    g.query = None
    g.color = 'off'
    return g


def _deployment(aliases):
    return {
        'DeploymentId': 'd-preview',
        'Status': 'SUCCEEDED',
        'EnvironmentName': 'preview',
        'Aliases': aliases,
    }


def _run(
    get_deployment=None,
    delete_side_effect=None,
    parsed_args=None,
    parsed_globals=None,
    resolved_app='my-app',
):
    cmd = DeploymentDisableCommand(MagicMock())
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with (
        patch(
            'awscli.customizations.amplifygen3.deploy.disable.AmplifyApiClient'
        ) as mock_client_cls,
        patch(
            'awscli.customizations.amplifygen3.deploy.disable.resolve_app_name',
            return_value=resolved_app,
        ),
        patch(
            'awscli.customizations.amplifygen3.deploy.disable.validate_aws_credentials'
        ),
    ):
        api = mock_client_cls.return_value
        api.get_deployment.return_value = get_deployment or {}
        if delete_side_effect is not None:
            api.delete_alias.side_effect = delete_side_effect
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)
    return rc, stdout.getvalue(), stderr.getvalue(), mock_client_cls


class TestDisableNonActive(unittest.TestCase):
    def test_deletes_branch_alias_and_returns_0(self):
        rc, stdout, stderr, mock_client_cls = _run(
            get_deployment=_deployment(
                [{'Type': 'BRANCH', 'AliasName': 'feature-x'}]
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api = mock_client_cls.return_value
        api.delete_alias.assert_called_once_with(
            'my-app',
            'preview',
            'feature-x',
        )

    def test_deletes_all_routing_aliases(self):
        _, _, _, mock_client_cls = _run(
            get_deployment=_deployment(
                [
                    {'Type': 'BRANCH', 'AliasName': 'feature-x'},
                    {'Type': 'PULL_REQUEST', 'AliasName': 'pr-42'},
                ]
            ),
        )
        api = mock_client_cls.return_value
        self.assertEqual(api.delete_alias.call_count, 2)
        removed = [c.args[2] for c in api.delete_alias.call_args_list]
        self.assertEqual(removed, ['feature-x', 'pr-42'])

    def test_success_message_names_deployment_and_aliases(self):
        _, stdout, _, _ = _run(
            get_deployment=_deployment(
                [{'Type': 'PULL_REQUEST', 'AliasName': 'pr-42'}]
            ),
        )
        self.assertIn('d-preview', stdout)
        self.assertIn('pr-42', stdout)

    def test_env_forwarded(self):
        _, _, _, mock_client_cls = _run(
            get_deployment=dict(
                _deployment([{'Type': 'BRANCH', 'AliasName': 'b1'}]),
                EnvironmentName='production',
            ),
            parsed_args=_make_parsed_args(env='production'),
        )
        api = mock_client_cls.return_value
        api.get_deployment.assert_called_once_with(
            'my-app',
            'production',
            'd-preview',
        )
        api.delete_alias.assert_called_once_with(
            'my-app',
            'production',
            'b1',
        )


class TestDisableOtherEnvironment(unittest.TestCase):
    """GetDeployment answers for another environment's id too. Its Aliases
    are then that environment's, and deleting them by name in --env would
    remove this environment's aliases of the same names."""

    def _run_production_id_in_preview(self, **kwargs):
        return _run(
            get_deployment=dict(
                _deployment([{'Type': 'BRANCH', 'AliasName': 'main'}]),
                DeploymentId='prodbld001',
                EnvironmentName='production',
            ),
            parsed_args=_make_parsed_args(deployment_id='prodbld001'),
            **kwargs,
        )

    def test_another_environments_id_exits_not_found(self):
        rc, stdout, stderr, _ = self._run_production_id_in_preview()
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn(
            "Deployment 'prodbld001' was not found in environment "
            "'preview' of app 'my-app'. It is a deployment of environment "
            "'production'.",
            stderr,
        )
        self.assertEqual(stdout, '')

    def test_another_environments_id_deletes_nothing(self):
        _, _, _, mock_client_cls = self._run_production_id_in_preview()
        mock_client_cls.return_value.delete_alias.assert_not_called()

    def test_another_environments_active_id_is_not_found_not_conflict(self):
        # Its ENVIRONMENT alias is production's, so the active guard would
        # otherwise blame preview's domain.
        rc, _, stderr, _ = _run(
            get_deployment=dict(
                _deployment(
                    [{'Type': 'ENVIRONMENT', 'AliasName': 'production'}]
                ),
                EnvironmentName='production',
            ),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertNotIn('active deployment', stderr)


class TestDisableActiveDeploymentGuard(unittest.TestCase):
    def test_active_deployment_errors(self):
        rc, _, stderr, mock_client_cls = _run(
            get_deployment=_deployment(
                [{'Type': 'ENVIRONMENT', 'AliasName': 'preview'}]
            ),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertIn('active deployment', stderr)
        # No alias deleted.
        mock_client_cls.return_value.delete_alias.assert_not_called()

    def test_active_error_points_to_promote_or_rollback(self):
        _, _, stderr, _ = _run(
            get_deployment=_deployment(
                [{'Type': 'ENVIRONMENT', 'AliasName': 'preview'}]
            ),
        )
        self.assertIn('promote', stderr)
        self.assertIn('rollback', stderr)

    def test_active_with_mixed_aliases_still_errors(self):
        # If it is the leader AND has a branch alias, it is still active.
        rc, _, _, mock_client_cls = _run(
            get_deployment=_deployment(
                [
                    {'Type': 'ENVIRONMENT', 'AliasName': 'preview'},
                    {'Type': 'BRANCH', 'AliasName': 'b1'},
                ]
            ),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        mock_client_cls.return_value.delete_alias.assert_not_called()


class TestDisableNoAlias(unittest.TestCase):
    def test_no_alias_is_noop_rc0(self):
        rc, stdout, _, mock_client_cls = _run(
            get_deployment=_deployment([]),
        )
        self.assertEqual(rc, 0)
        self.assertIn('no routing alias', stdout.lower())
        mock_client_cls.return_value.delete_alias.assert_not_called()

    def test_missing_aliases_key_is_noop(self):
        rc, _, _, mock_client_cls = _run(
            get_deployment={'DeploymentId': 'd-preview', 'Status': 'FAILED'},
        )
        self.assertEqual(rc, 0)
        mock_client_cls.return_value.delete_alias.assert_not_called()


class TestDisableJsonOutput(unittest.TestCase):
    def test_json_lists_removed_aliases(self):
        _, stdout, _, _ = _run(
            get_deployment=_deployment(
                [{'Type': 'BRANCH', 'AliasName': 'feature-x'}]
            ),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        payload = json.loads(stdout)
        self.assertEqual(payload['RemovedAliases'], ['feature-x'])

    def test_json_noop_has_empty_removed(self):
        _, stdout, _, _ = _run(
            get_deployment=_deployment([]),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        payload = json.loads(stdout)
        self.assertEqual(payload['RemovedAliases'], [])


class TestDisableErrors(unittest.TestCase):
    def test_delete_error_returns_rc1(self):
        rc, _, stderr, _ = _run(
            get_deployment=_deployment(
                [{'Type': 'BRANCH', 'AliasName': 'feature-x'}]
            ),
            delete_side_effect=AmplifyError('alias in use'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('alias in use', stderr)


if __name__ == '__main__':
    unittest.main()
