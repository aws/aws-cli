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
"""End-to-end tests for ``aws amplifygen3 deployment promote``.

``AmplifyApiClient``, ``resolve_app_name``, and
``validate_aws_credentials`` are mocked at the command's import site.
The tests assert that the environment leader alias (env name lowercased)
is repointed at the requested deployment via ``update_alias_routing``.
"""

import io
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.deploy.deployer import (
    TRAFFIC_PROPAGATION_NOTE,
)
from awscli.customizations.amplifygen3.deploy.promote import (
    DeploymentPromoteCommand,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)

_NOTE = TRAFFIC_PROPAGATION_NOTE + '\n'


def _make_parsed_args(
    deployment_id='d-abc123',
    app=None,
    env='preview',
    config='amplify.jsonc',
):
    args = MagicMock()
    args.id = deployment_id
    args.app = app
    args.env = env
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


_DEFAULT_ALIAS = object()


def _run(
    response=None,
    side_effect=None,
    parsed_args=None,
    parsed_globals=None,
    resolved_app='my-app',
    alias=_DEFAULT_ALIAS,
    deployment_environment=None,
    get_deployment_side_effect=None,
):
    cmd = DeploymentPromoteCommand(MagicMock())
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()
    # GetDeployment names the environment the deployment belongs to. By
    # default it is the one promoted in; pass ``deployment_environment``
    # to simulate an id of another environment.
    if deployment_environment is None:
        deployment_environment = getattr(parsed_args, 'env', 'preview')

    # The leader alias is resolved by type (Type == 'ENVIRONMENT') before
    # the routing write; its AliasName is what gets repointed. By default
    # return an alias whose name matches the environment (the built-in
    # convention), so existing assertions hold; tests can pass ``alias``
    # to simulate a custom-environment alias ('env-<name>') or ``None``
    # to simulate "no leader alias yet".
    if alias is _DEFAULT_ALIAS:
        env_name = getattr(parsed_args, 'env', 'preview') or 'preview'
        alias = {
            'AliasName': env_name.lower(),
            'Type': 'ENVIRONMENT',
            'RoutingConfig': [],
        }

    with (
        patch(
            'awscli.customizations.amplifygen3.deploy.promote.AmplifyApiClient'
        ) as mock_client_cls,
        patch(
            'awscli.customizations.amplifygen3.deploy.promote.resolve_app_name',
            return_value=resolved_app,
        ) as mock_resolve,
        patch(
            'awscli.customizations.amplifygen3.deploy.promote.validate_aws_credentials'
        ) as mock_validate,
    ):
        api = mock_client_cls.return_value
        api.get_environment_alias.return_value = alias
        if get_deployment_side_effect is not None:
            api.get_deployment.side_effect = get_deployment_side_effect
        else:
            api.get_deployment.return_value = {
                'DeploymentId': getattr(parsed_args, 'id', None),
                'EnvironmentName': deployment_environment,
                'Status': 'SUCCEEDED',
            }
        if side_effect is not None:
            api.update_alias_routing.side_effect = side_effect
        else:
            api.update_alias_routing.return_value = response or {}
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)
    return (
        rc,
        stdout.getvalue(),
        stderr.getvalue(),
        mock_client_cls,
        mock_resolve,
        mock_validate,
    )


class TestPromoteHappyPath(unittest.TestCase):
    def test_returns_rc_0(self):
        rc, _, stderr, _, _, _ = _run(response={'Url': 'https://a.com'})
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, _NOTE)

    def test_validates_credentials(self):
        _, _, _, _, _, mock_validate = _run(response={})
        mock_validate.assert_called_once()

    def test_repoints_leader_alias_at_deployment(self):
        _, _, _, mock_client_cls, _, _ = _run(
            response={},
            parsed_args=_make_parsed_args(
                deployment_id='d-xyz', env='production'
            ),
        )
        api = mock_client_cls.return_value
        # The alias name comes from the resolved leader alias (here it
        # matches the env); the target deployment is the promoted id.
        api.update_alias_routing.assert_called_once_with(
            'my-app',
            'production',
            'production',
            'd-xyz',
        )

    def test_env_defaults_to_preview(self):
        _, _, _, mock_client_cls, _, _ = _run(response={})
        api = mock_client_cls.return_value
        args, _ = api.update_alias_routing.call_args
        self.assertEqual(args[1], 'preview')
        self.assertEqual(args[2], 'preview')

    def test_success_message_names_deployment_and_env(self):
        _, stdout, _, _, _, _ = _run(
            response={},
            parsed_args=_make_parsed_args(
                deployment_id='d-abc123', env='production'
            ),
        )
        self.assertIn('d-abc123', stdout)
        self.assertIn('production', stdout)

    def test_success_message_shows_url_when_present(self):
        # UpdateAliasRouting returns only GradualRolloutState now, so the
        # URL comes from the leader alias resolved before the write. An
        # alias URL is stable across a routing change.
        _, stdout, _, _, _, _ = _run(
            response={},
            alias={
                'AliasName': 'preview',
                'Type': 'ENVIRONMENT',
                'RoutingConfig': [],
                'Url': 'https://production.my-app.example.com',
            },
        )
        self.assertIn('https://production.my-app.example.com', stdout)

    def test_resolves_app_with_app_and_config(self):
        _, _, _, _, mock_resolve, _ = _run(
            response={},
            parsed_args=_make_parsed_args(
                app='explicit', config='custom.jsonc'
            ),
        )
        mock_resolve.assert_called_once_with('explicit', 'custom.jsonc')


class TestPromoteHelp(unittest.TestCase):
    def test_help_says_the_change_takes_seconds_to_reach_visitors(self):
        description = ' '.join(DeploymentPromoteCommand.DESCRIPTION.split())
        self.assertIn(
            'the change reaches all visitors in about 5 to 10 seconds',
            description,
        )
        self.assertNotIn('right away', description)

    def test_the_note_names_visitors(self):
        self.assertEqual(
            TRAFFIC_PROPAGATION_NOTE,
            'The change reaches all visitors in about 5 to 10 seconds.',
        )


class TestPromoteJsonOutput(unittest.TestCase):
    def test_json_output_dumps_response_without_metadata(self):
        response = {
            'AliasName': 'preview',
            'Url': 'https://a.com',
            'ResponseMetadata': {'HTTPStatusCode': 200},
        }
        _, stdout, _, _, _, _ = _run(
            response=response,
            parsed_globals=_make_parsed_globals(output='json'),
        )
        payload = json.loads(stdout)
        self.assertEqual(payload['AliasName'], 'preview')
        self.assertNotIn('ResponseMetadata', payload)

    def test_json_output_keeps_the_propagation_note_on_stderr(self):
        _, stdout, stderr, _, _, _ = _run(
            response={'GradualRolloutState': 'NOT_STARTED'},
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertNotIn(TRAFFIC_PROPAGATION_NOTE, stdout)
        json.loads(stdout)
        self.assertEqual(stderr, _NOTE)

    def test_json_output_carries_the_alias_url(self):
        # UpdateAliasRouting returns only GradualRolloutState, so the URL
        # is injected from the leader alias. Without that injection
        # --output json would stop reporting a URL that the text path
        # still prints, silently breaking scripted consumers.
        _, stdout, _, _, _, _ = _run(
            response={'GradualRolloutState': 'NOT_STARTED'},
            alias={
                'AliasName': 'preview',
                'Type': 'ENVIRONMENT',
                'RoutingConfig': [],
                'Url': 'https://production.my-app.example.com',
            },
            parsed_globals=_make_parsed_globals(output='json'),
        )
        payload = json.loads(stdout)
        self.assertEqual(
            payload['Url'],
            'https://production.my-app.example.com',
        )
        self.assertEqual(payload['GradualRolloutState'], 'NOT_STARTED')

    def test_json_output_omits_url_when_the_alias_has_none(self):
        # No URL to report is reported as an absent key rather than a
        # null one.
        _, stdout, _, _, _, _ = _run(
            response={'GradualRolloutState': 'NOT_STARTED'},
            parsed_globals=_make_parsed_globals(output='json'),
        )
        payload = json.loads(stdout)
        self.assertNotIn('Url', payload)


class TestPromoteCustomEnvironment(unittest.TestCase):
    def test_uses_resolved_alias_name_for_custom_env(self):
        # A custom environment's leader alias is named 'env-<name>'.
        # Promote must repoint THAT alias, not a name guessed from the
        # environment string.
        _, _, _, mock_client_cls, _, _ = _run(
            response={},
            alias={
                'AliasName': 'env-staging',
                'Type': 'ENVIRONMENT',
                'RoutingConfig': [],
            },
            parsed_args=_make_parsed_args(
                deployment_id='d-xyz',
                env='staging',
            ),
        )
        api = mock_client_cls.return_value
        api.get_environment_alias.assert_called_once_with('my-app', 'staging')
        api.update_alias_routing.assert_called_once_with(
            'my-app',
            'staging',
            'env-staging',
            'd-xyz',
        )


class TestPromoteErrors(unittest.TestCase):
    def test_api_error_returns_rc_1_and_writes_stderr(self):
        rc, stdout, stderr, _, _, _ = _run(
            side_effect=AmplifyError('Deployment d-abc123 has not succeeded.')
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('has not succeeded', stderr)
        self.assertNotIn(TRAFFIC_PROPAGATION_NOTE, stderr)

    def test_no_leader_alias_returns_rc_1_and_skips_write(self):
        # No ENVIRONMENT alias yet -> promote must error clearly and not
        # attempt a routing write against a guessed name.
        rc, _, stderr, mock_client_cls, _, _ = _run(alias=None)
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('has no active deployment yet', stderr)
        mock_client_cls.return_value.update_alias_routing.assert_not_called()


class TestPromoteOtherEnvironment(unittest.TestCase):
    """The service accepts any succeeded deployment of the app, so promote
    must refuse another environment's id itself: a preview build serving
    production would run with preview's variables."""

    def _run_preview_id_in_production(self, **kwargs):
        return _run(
            response={'GradualRolloutState': 'NOT_STARTED'},
            parsed_args=_make_parsed_args(
                deployment_id='prevbld001',
                env='production',
            ),
            deployment_environment='preview',
            **kwargs,
        )

    def test_another_environments_id_exits_not_found(self):
        rc, stdout, stderr, _, _, _ = self._run_preview_id_in_production()
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn(
            "Deployment 'prevbld001' was not found in environment "
            "'production' of app 'my-app'. It is a deployment of "
            "environment 'preview'.",
            stderr,
        )
        self.assertIn('deployment list --env preview', stderr)
        self.assertNotIn('Promoted', stdout)

    def test_another_environments_id_changes_nothing(self):
        _, _, _, mock_client_cls, _, _ = self._run_preview_id_in_production()
        mock_client_cls.return_value.update_alias_routing.assert_not_called()

    def test_another_environments_id_with_json_output_prints_nothing(self):
        _, stdout, _, _, _, _ = self._run_preview_id_in_production(
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(stdout, '')

    def test_looks_the_id_up_in_the_target_environment(self):
        _, _, _, mock_client_cls, _, _ = _run(
            response={},
            parsed_args=_make_parsed_args(
                deployment_id='d-xyz',
                env='production',
            ),
        )
        mock_client_cls.return_value.get_deployment.assert_called_once_with(
            'my-app',
            'production',
            'd-xyz',
        )

    def test_a_response_without_an_environment_is_accepted(self):
        rc, _, _, mock_client_cls, _, _ = _run(
            response={},
            get_deployment_side_effect=lambda *a: {'Status': 'SUCCEEDED'},
        )
        self.assertEqual(rc, 0)
        mock_client_cls.return_value.update_alias_routing.assert_called_once()

    def test_a_missing_id_exits_not_found_before_the_write(self):
        rc, _, stderr, mock_client_cls, _, _ = _run(
            response={},
            get_deployment_side_effect=AmplifyResourceNotFoundError(
                "Deployment 'zzzzzzzzzz' not found"
            ),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn("Deployment 'zzzzzzzzzz' not found", stderr)
        mock_client_cls.return_value.update_alias_routing.assert_not_called()


if __name__ == '__main__':
    unittest.main()
