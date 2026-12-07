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
"""Tests for ``DeploymentResolver`` active-deployment resolution.

``purge`` and ``revalidate`` both mock the resolver, so the real
active-deployment failure path is only reachable here.
"""

import unittest
from unittest.mock import MagicMock

from awscli.customizations.amplifygen3.cache.utils import DeploymentResolver
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    SERVICE_NOT_FOUND_RC,
)


class TestResolveActiveDeployment(unittest.TestCase):
    """No active deployment is an absent resource, not an unclassified
    failure."""

    def _resolve(self, aliases):
        api = MagicMock()
        api.list_aliases.return_value = aliases
        return DeploymentResolver(api, 'proj', 'preview').resolve()

    def _assert_not_found(self, aliases):
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            self._resolve(aliases)
        self.assertIn(
            "No active deployment found for environment 'preview'.",
            str(ctx.exception),
        )
        self.assertEqual(ctx.exception.exit_code, SERVICE_NOT_FOUND_RC)

    def test_no_environment_alias(self):
        self._assert_not_found(
            [
                {'AliasName': 'branch-x', 'Type': 'BRANCH'},
            ]
        )

    def test_no_aliases_at_all(self):
        self._assert_not_found([])

    def test_environment_alias_with_empty_routing_config(self):
        self._assert_not_found(
            [
                {
                    'AliasName': 'preview',
                    'Type': 'ENVIRONMENT',
                    'RoutingConfig': [],
                },
            ]
        )

    def test_environment_alias_with_absent_routing_config(self):
        self._assert_not_found(
            [
                {'AliasName': 'preview', 'Type': 'ENVIRONMENT'},
            ]
        )

    def test_returns_the_active_deployment_id(self):
        result = self._resolve(
            [
                {
                    'AliasName': 'preview',
                    'Type': 'ENVIRONMENT',
                    'RoutingConfig': [{'DeploymentId': 'abcdefghij'}],
                },
            ]
        )
        self.assertEqual(result, 'abcdefghij')


class TestResolveSuppliedDeployment(unittest.TestCase):
    """``-d`` must name a deployment of ``-e``. GetDeployment answers for
    another environment's id too, so the resolver checks the environment
    the response names."""

    def _resolve(self, deployment=None, side_effect=None):
        api = MagicMock()
        if side_effect is not None:
            api.get_deployment.side_effect = side_effect
        else:
            api.get_deployment.return_value = deployment
        resolver = DeploymentResolver(api, 'proj', 'production')
        return resolver.resolve('prevbld001'), api

    def test_returns_an_id_of_the_environment(self):
        result, api = self._resolve(
            {'DeploymentId': 'prevbld001', 'EnvironmentName': 'production'},
        )
        self.assertEqual(result, 'prevbld001')
        api.get_deployment.assert_called_once_with(
            'proj',
            'production',
            'prevbld001',
        )
        api.list_aliases.assert_not_called()

    def test_another_environments_id_is_not_found(self):
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            self._resolve(
                {'DeploymentId': 'prevbld001', 'EnvironmentName': 'preview'},
            )
        self.assertEqual(
            str(ctx.exception),
            "Deployment 'prevbld001' was not found in environment "
            "'production' of app 'proj'. It is a deployment of "
            "environment 'preview'.",
        )
        self.assertEqual(ctx.exception.exit_code, SERVICE_NOT_FOUND_RC)

    def test_a_response_without_an_environment_is_accepted(self):
        result, _ = self._resolve({'DeploymentId': 'prevbld001'})
        self.assertEqual(result, 'prevbld001')

    def test_a_missing_id_propagates_not_found(self):
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            self._resolve(
                side_effect=AmplifyResourceNotFoundError('no such deployment'),
            )
        self.assertEqual(str(ctx.exception), 'no such deployment')
