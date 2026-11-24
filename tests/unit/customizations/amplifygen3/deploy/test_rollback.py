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
"""End-to-end tests for ``aws amplifygen3 deployment rollback``.

Rollback moves the environment's ENVIRONMENT (leader) alias off the
currently active deployment onto the newest succeeded deployment created
before it. The current leader is discovered from ``GetAlias``'s
``RoutingConfig``. ``--id`` is an optional guard.
"""

import io
import json
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.deploy.deployer import (
    TRAFFIC_PROPAGATION_NOTE,
)
from awscli.customizations.amplifygen3.deploy.rollback import (
    DeploymentRollbackCommand,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)


def _make_parsed_args(
    env='production',
    deployment_id=None,
    app=None,
    config='amplify.jsonc',
):
    args = MagicMock()
    args.env = env
    args.id = deployment_id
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


def _alias(leader='d-leader', alias_name='production'):
    return {
        'AliasName': alias_name,
        'Type': 'ENVIRONMENT',
        'RoutingConfig': [{'DeploymentId': leader, 'Weight': 100}],
    }


def _deployments():
    return [
        {
            'DeploymentId': 'd-leader',
            'Status': 'SUCCEEDED',
            'CreatedAt': '2026-04-27T12:00:00Z',
        },
        {
            'DeploymentId': 'd-old',
            'Status': 'SUCCEEDED',
            'CreatedAt': '2026-04-25T12:00:00Z',
        },
        {
            'DeploymentId': 'd-older',
            'Status': 'SUCCEEDED',
            'CreatedAt': '2026-04-20T12:00:00Z',
        },
        {
            'DeploymentId': 'd-broken',
            'Status': 'FAILED',
            'CreatedAt': '2026-04-26T12:00:00Z',
        },
    ]


def _run(
    alias=None,
    alias_side_effect=None,
    deployments=None,
    update_response=None,
    update_side_effect=None,
    parsed_args=None,
    parsed_globals=None,
    resolved_app='my-app',
    get_deployment_side_effect=None,
):
    cmd = DeploymentRollbackCommand(MagicMock())
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with (
        patch(
            'awscli.customizations.amplifygen3.deploy.rollback.AmplifyApiClient'
        ) as mock_client_cls,
        patch(
            'awscli.customizations.amplifygen3.deploy.rollback.resolve_app_name',
            return_value=resolved_app,
        ),
        patch(
            'awscli.customizations.amplifygen3.deploy.rollback.validate_aws_credentials'
        ),
    ):
        api = mock_client_cls.return_value
        if get_deployment_side_effect is not None:
            api.get_deployment.side_effect = get_deployment_side_effect
        else:
            api.get_deployment.return_value = {'Status': 'SUCCEEDED'}
        if alias_side_effect is not None:
            api.get_environment_alias.side_effect = alias_side_effect
        else:
            api.get_environment_alias.return_value = (
                alias if alias is not None else {}
            )
        api.list_deployments.return_value = deployments or []
        if update_side_effect is not None:
            api.update_alias_routing.side_effect = update_side_effect
        else:
            api.update_alias_routing.return_value = update_response or {}
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)
    return rc, stdout.getvalue(), stderr.getvalue(), mock_client_cls


class TestRollbackHappyPath(unittest.TestCase):
    def test_repoints_alias_to_most_recent_other_succeeded(self):
        rc, stdout, stderr, mock_client_cls = _run(
            alias=_alias(leader='d-leader'),
            deployments=_deployments(),
            update_response={'Url': 'https://prod.example.com'},
        )
        self.assertEqual(rc, 0)
        api = mock_client_cls.return_value
        api.update_alias_routing.assert_called_once_with(
            'my-app',
            'production',
            'production',
            'd-old',
        )

    def test_no_id_required(self):
        rc, _, _, _ = _run(
            alias=_alias(),
            deployments=_deployments(),
            update_response={},
        )
        self.assertEqual(rc, 0)

    def test_discovers_leader_from_alias_routing(self):
        # The leader alias is resolved by (app, environment) and
        # matched by Type == 'ENVIRONMENT' -- no alias name is passed.
        _, _, _, mock_client_cls = _run(
            alias=_alias(),
            deployments=_deployments(),
            update_response={},
        )
        api = mock_client_cls.return_value
        api.get_environment_alias.assert_called_once_with(
            'my-app',
            'production',
        )

    def test_success_message_names_previous_and_fallback(self):
        _, stdout, _, _ = _run(
            alias=_alias(leader='d-leader'),
            deployments=_deployments(),
            update_response={},
        )
        self.assertIn('d-leader', stdout)
        self.assertIn('d-old', stdout)

    def test_a_rollback_notes_the_propagation_window_on_stderr(self):
        _, stdout, stderr, _ = _run(
            alias=_alias(leader='d-leader'),
            deployments=_deployments(),
            update_response={},
        )
        self.assertNotIn(TRAFFIC_PROPAGATION_NOTE, stdout)
        self.assertEqual(stderr, TRAFFIC_PROPAGATION_NOTE + '\n')

    def test_env_defaults_to_preview(self):
        _, _, _, mock_client_cls = _run(
            alias=_alias(alias_name='preview'),
            deployments=[
                {
                    'DeploymentId': 'd-leader',
                    'Status': 'SUCCEEDED',
                    'CreatedAt': '2026-04-27T12:00:00Z',
                },
                {
                    'DeploymentId': 'd-old',
                    'Status': 'SUCCEEDED',
                    'CreatedAt': '2026-04-25T12:00:00Z',
                },
            ],
            update_response={},
            parsed_args=_make_parsed_args(env='preview'),
        )
        api = mock_client_cls.return_value
        api.get_environment_alias.assert_called_once_with('my-app', 'preview')

    def test_errors_when_no_other_succeeded_deployment(self):
        rc, _, stderr, mock_client_cls = _run(
            alias=_alias(leader='d-leader'),
            deployments=[
                {
                    'DeploymentId': 'd-leader',
                    'Status': 'SUCCEEDED',
                    'CreatedAt': '2026-04-27T12:00:00Z',
                },
                {
                    'DeploymentId': 'd-bad',
                    'Status': 'FAILED',
                    'CreatedAt': '2026-04-26T12:00:00Z',
                },
            ],
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('only succeeded deployment', stderr)
        mock_client_cls.return_value.update_alias_routing.assert_not_called()


class TestRollbackOnlyMovesBack(unittest.TestCase):
    """The target is the newest succeeded deployment OLDER than the
    leader, so a newer build that is not serving (a cancelled canary, a
    build already rolled back from) never becomes the target."""

    def _after_a_cancelled_canary(self):
        return [
            {
                'DeploymentId': 'd-canary',
                'Status': 'SUCCEEDED',
                'CreatedAt': '2026-04-27T12:00:00Z',
            },
            {
                'DeploymentId': 'd-leader',
                'Status': 'SUCCEEDED',
                'CreatedAt': '2026-04-25T12:00:00Z',
            },
            {
                'DeploymentId': 'd-older',
                'Status': 'SUCCEEDED',
                'CreatedAt': '2026-04-20T12:00:00Z',
            },
        ]

    def _target(self, mock_client_cls):
        call = mock_client_cls.return_value.update_alias_routing.call_args
        return call.args[3]

    def test_a_newer_succeeded_deployment_is_skipped(self):
        rc, _, _, mock_client_cls = _run(
            alias=_alias(leader='d-leader'),
            deployments=self._after_a_cancelled_canary(),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(self._target(mock_client_cls), 'd-older')

    def test_only_newer_deployments_fails_and_names_promote(self):
        rc, _, stderr, mock_client_cls = _run(
            alias=_alias(leader='d-leader'),
            deployments=self._after_a_cancelled_canary()[:2],
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn(
            "no succeeded deployment is older than 'd-leader'",
            stderr,
        )
        self.assertIn(
            'deployment promote --id <id> --env production',
            stderr,
        )
        mock_client_cls.return_value.update_alias_routing.assert_not_called()

    def test_leader_missing_from_the_list_is_looked_up(self):
        rc, _, _, mock_client_cls = _run(
            alias=_alias(leader='d-leader'),
            deployments=[
                d
                for d in self._after_a_cancelled_canary()
                if d['DeploymentId'] != 'd-leader'
            ],
            get_deployment_side_effect=lambda app, env, deployment_id: {
                'DeploymentId': deployment_id,
                'Status': 'SUCCEEDED',
                'CreatedAt': '2026-04-25T12:00:00Z',
            },
        )
        self.assertEqual(rc, 0)
        mock_client_cls.return_value.get_deployment.assert_called_once_with(
            'my-app',
            'production',
            'd-leader',
        )
        self.assertEqual(self._target(mock_client_cls), 'd-older')

    def test_leader_without_a_usable_created_at_names_that_cause(self):
        for created_at in (None, 'not-a-timestamp'):
            with self.subTest(created_at=created_at):
                deployments = self._after_a_cancelled_canary()
                deployments[1]['CreatedAt'] = created_at
                rc, _, stderr, mock_client_cls = _run(
                    alias=_alias(leader='d-leader'),
                    deployments=deployments,
                )
                self.assertEqual(rc, GENERAL_ERROR_RC)
                self.assertIn(
                    "did not return a usable creation time for 'd-leader'",
                    stderr,
                )
                self.assertIn(
                    'deployment get --id d-leader --env production',
                    stderr,
                )
                self.assertNotIn('no succeeded deployment is older', stderr)
                self.assertNotIn('switch to a newer deployment', stderr)
                api = mock_client_cls.return_value
                api.update_alias_routing.assert_not_called()

    def test_a_deployment_without_created_at_is_skipped(self):
        deployments = self._after_a_cancelled_canary() + [
            {'DeploymentId': 'd-undated', 'Status': 'SUCCEEDED'},
        ]
        rc, _, _, mock_client_cls = _run(
            alias=_alias(leader='d-leader'),
            deployments=deployments,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(self._target(mock_client_cls), 'd-older')

    def test_naive_and_aware_timestamps_compare(self):
        rc, _, _, mock_client_cls = _run(
            alias=_alias(leader='d-leader'),
            deployments=[
                {
                    'DeploymentId': 'd-leader',
                    'Status': 'SUCCEEDED',
                    'CreatedAt': datetime(2026, 4, 25, 12, 0),
                },
                {
                    'DeploymentId': 'd-older',
                    'Status': 'SUCCEEDED',
                    'CreatedAt': '2026-04-20T12:00:00Z',
                },
            ],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(self._target(mock_client_cls), 'd-older')

    def test_success_message_names_the_target_and_its_creation_date(self):
        _, stdout, _, _ = _run(
            alias=_alias(leader='d-leader'),
            deployments=self._after_a_cancelled_canary(),
        )
        created = format_timestamp('2026-04-20T12:00:00Z')
        self.assertIn(
            f"from deployment 'd-leader' to deployment 'd-older' "
            f"(created {created}), the newest succeeded deployment older "
            f"than 'd-leader'.",
            stdout,
        )

    def test_json_reports_the_target_creation_date(self):
        _, stdout, _, _ = _run(
            alias=_alias(leader='d-leader'),
            deployments=self._after_a_cancelled_canary(),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        payload = json.loads(stdout)
        self.assertEqual(payload['ToDeploymentId'], 'd-older')
        self.assertEqual(
            payload['ToDeploymentCreatedAt'],
            '2026-04-20T12:00:00Z',
        )


class TestRollbackHelp(unittest.TestCase):
    def test_help_says_the_change_takes_seconds_to_reach_visitors(self):
        description = ' '.join(DeploymentRollbackCommand.DESCRIPTION.split())
        self.assertIn(
            'the change reaches all visitors in about 5 to 10 seconds',
            description,
        )
        self.assertNotIn('right away', description)


class TestRollbackGuard(unittest.TestCase):
    def test_guard_match_proceeds(self):
        rc, _, _, mock_client_cls = _run(
            alias=_alias(leader='d-leader'),
            deployments=_deployments(),
            update_response={},
            parsed_args=_make_parsed_args(deployment_id='d-leader'),
        )
        self.assertEqual(rc, 0)
        mock_client_cls.return_value.update_alias_routing.assert_called_once()

    def test_guard_mismatch_is_noop(self):
        rc, stdout, stderr, mock_client_cls = _run(
            alias=_alias(leader='d-leader'),
            deployments=_deployments(),
            parsed_args=_make_parsed_args(deployment_id='d-other'),
        )
        self.assertEqual(rc, 0)
        self.assertIn("active deployment is 'd-leader'", stdout)
        # Nothing switched, so there is nothing to propagate.
        self.assertNotIn(TRAFFIC_PROPAGATION_NOTE, stdout + stderr)
        api = mock_client_cls.return_value
        # The guard id exists (it was looked up), it just isn't live.
        api.get_deployment.assert_called_once_with(
            'my-app',
            'production',
            'd-other',
        )
        api.update_alias_routing.assert_not_called()
        api.list_deployments.assert_not_called()

    def test_no_guard_does_not_look_up_a_deployment(self):
        _, _, _, mock_client_cls = _run(
            alias=_alias(),
            deployments=_deployments(),
        )
        mock_client_cls.return_value.get_deployment.assert_not_called()


class TestRollbackGuardNotFound(unittest.TestCase):
    """A guard naming no deployment of the environment is an input error,
    distinguishable from the deliberate no-op of a guard that isn't live."""

    def _run_missing(self, deployment_id='zzzzzzzzzz', **kwargs):
        return _run(
            alias=_alias(leader='d-leader'),
            deployments=_deployments(),
            parsed_args=_make_parsed_args(deployment_id=deployment_id),
            get_deployment_side_effect=AmplifyResourceNotFoundError(
                "Deployment 'zzzzzzzzzz' not found"
            ),
            **kwargs,
        )

    def test_missing_deployment_exits_not_found(self):
        rc, stdout, stderr, _ = self._run_missing()
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn(
            "Deployment 'zzzzzzzzzz' was not found in environment "
            "'production' of app 'my-app'.",
            stderr,
        )
        self.assertIn('deployment list --env production', stderr)
        self.assertNotIn('No rollback performed', stdout)

    def test_missing_deployment_changes_nothing(self):
        _, _, _, mock_client_cls = self._run_missing()
        api = mock_client_cls.return_value
        api.get_environment_alias.assert_not_called()
        api.list_deployments.assert_not_called()
        api.update_alias_routing.assert_not_called()

    def test_missing_deployment_fails_even_with_nothing_live(self):
        # With no active deployment the old code declined before looking at
        # the guard at all; an unknown id is still an error.
        rc, _, _, _ = _run(
            alias={'AliasName': 'production', 'RoutingConfig': []},
            parsed_args=_make_parsed_args(deployment_id='zzzzzzzzzz'),
            get_deployment_side_effect=AmplifyResourceNotFoundError('gone'),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)

    def test_missing_deployment_with_json_output_emits_no_noop_payload(self):
        rc, stdout, _, _ = self._run_missing(
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertNotIn('RolledBack', stdout)

    def test_other_lookup_errors_keep_their_own_exit_code(self):
        # e.g. a malformed id the service rejects: not a silent no-op, and
        # not relabelled as not-found.
        rc, _, stderr, mock_client_cls = _run(
            alias=_alias(leader='d-leader'),
            parsed_args=_make_parsed_args(deployment_id='bad id!'),
            get_deployment_side_effect=AmplifyError('Invalid deployment id'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Invalid deployment id', stderr)
        mock_client_cls.return_value.update_alias_routing.assert_not_called()


def _deployment_of(environment):
    """A GetDeployment stub naming the environment the id belongs to."""
    return lambda app, env, deployment_id: {
        'DeploymentId': deployment_id,
        'EnvironmentName': environment,
        'Status': 'SUCCEEDED',
    }


class TestRollbackGuardOtherEnvironment(unittest.TestCase):
    """GetDeployment answers for another environment's id under this
    environment's path, so the guard checks the environment it names. An
    id of another environment is not a deployment of this one, so it fails
    like an id the app does not have."""

    def _run_preview_guard(self, leader='d-leader', **kwargs):
        return _run(
            alias=_alias(leader=leader),
            deployments=_deployments(),
            parsed_args=_make_parsed_args(deployment_id='prevbld001'),
            get_deployment_side_effect=_deployment_of('preview'),
            **kwargs,
        )

    def test_another_environments_id_exits_not_found(self):
        rc, stdout, stderr, _ = self._run_preview_guard()
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn(
            "Deployment 'prevbld001' was not found in environment "
            "'production' of app 'my-app'. It is a deployment of "
            "environment 'preview'.",
            stderr,
        )
        self.assertIn('deployment list --env preview', stderr)
        self.assertNotIn('No rollback performed', stdout)

    def test_another_environments_id_changes_nothing(self):
        _, _, _, mock_client_cls = self._run_preview_guard()
        api = mock_client_cls.return_value
        api.get_environment_alias.assert_not_called()
        api.update_alias_routing.assert_not_called()

    def test_another_environments_id_fails_even_when_it_is_live(self):
        # An earlier promote may have left production serving a preview
        # build; the guard still names no deployment of production.
        rc, _, _, mock_client_cls = self._run_preview_guard(
            leader='prevbld001',
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        mock_client_cls.return_value.update_alias_routing.assert_not_called()

    def test_another_environments_id_with_json_output_emits_no_payload(self):
        rc, stdout, _, _ = self._run_preview_guard(
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertNotIn('RolledBack', stdout)

    def test_this_environments_live_id_rolls_back(self):
        rc, _, _, mock_client_cls = _run(
            alias=_alias(leader='d-leader'),
            deployments=_deployments(),
            parsed_args=_make_parsed_args(deployment_id='d-leader'),
            get_deployment_side_effect=_deployment_of('production'),
        )
        self.assertEqual(rc, 0)
        mock_client_cls.return_value.update_alias_routing.assert_called_once_with(
            'my-app',
            'production',
            'production',
            'd-old',
        )

    def test_this_environments_id_that_is_not_live_is_noop(self):
        rc, stdout, _, mock_client_cls = _run(
            alias=_alias(leader='d-leader'),
            deployments=_deployments(),
            parsed_args=_make_parsed_args(deployment_id='d-old'),
            get_deployment_side_effect=_deployment_of('production'),
        )
        self.assertEqual(rc, 0)
        self.assertIn("active deployment is 'd-leader'", stdout)
        mock_client_cls.return_value.update_alias_routing.assert_not_called()


class TestRollbackNoLeader(unittest.TestCase):
    def test_alias_not_found_is_noop(self):
        rc, stdout, _, mock_client_cls = _run(
            alias_side_effect=AmplifyResourceNotFoundError('missing'),
        )
        self.assertEqual(rc, 0)
        self.assertIn('no active deployment', stdout)
        mock_client_cls.return_value.update_alias_routing.assert_not_called()

    def test_empty_routing_is_noop(self):
        rc, stdout, _, mock_client_cls = _run(
            alias={'AliasName': 'production', 'RoutingConfig': []},
        )
        self.assertEqual(rc, 0)
        self.assertIn('no active deployment', stdout)
        mock_client_cls.return_value.update_alias_routing.assert_not_called()


class TestRollbackJsonOutput(unittest.TestCase):
    def test_json_on_rollback_dumps_response(self):
        response = {
            'AliasName': 'production',
            'Url': 'https://a.com',
            'ResponseMetadata': {'HTTPStatusCode': 200},
        }
        _, stdout, stderr, _ = _run(
            alias=_alias(),
            deployments=_deployments(),
            update_response=response,
            parsed_globals=_make_parsed_globals(output='json'),
        )
        payload = json.loads(stdout)
        self.assertEqual(payload['AliasName'], 'production')
        self.assertNotIn('ResponseMetadata', payload)
        # The note goes to stderr, so stdout stays one document.
        self.assertEqual(stderr, TRAFFIC_PROPAGATION_NOTE + '\n')

    def test_json_on_rollback_carries_the_alias_url(self):
        # UpdateAliasRouting returns only GradualRolloutState, so the URL
        # is injected from the leader alias. Without that injection
        # --output json would stop reporting a URL that the text path
        # still prints, silently breaking scripted consumers.
        _, stdout, _, _ = _run(
            alias=dict(_alias(), Url='https://prod.example.com'),
            deployments=_deployments(),
            update_response={'GradualRolloutState': 'NOT_STARTED'},
            parsed_globals=_make_parsed_globals(output='json'),
        )
        payload = json.loads(stdout)
        self.assertEqual(payload['Url'], 'https://prod.example.com')
        self.assertEqual(payload['GradualRolloutState'], 'NOT_STARTED')

    def test_json_on_rollback_omits_url_when_the_alias_has_none(self):
        # No URL to report is reported as an absent key rather than a
        # null one.
        _, stdout, _, _ = _run(
            alias=_alias(),
            deployments=_deployments(),
            update_response={'GradualRolloutState': 'NOT_STARTED'},
            parsed_globals=_make_parsed_globals(output='json'),
        )
        payload = json.loads(stdout)
        self.assertNotIn('Url', payload)

    def test_json_on_noop_reports_rolled_back_false(self):
        _, stdout, _, _ = _run(
            alias=_alias(leader='d-leader'),
            parsed_args=_make_parsed_args(deployment_id='d-other'),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        payload = json.loads(stdout)
        self.assertIs(payload['RolledBack'], False)
        self.assertEqual(payload['EnvironmentName'], 'production')
        self.assertEqual(payload['ActiveDeploymentId'], 'd-leader')
        self.assertIn("'d-other'", payload['Reason'])

    def test_json_on_noop_without_a_live_deployment_omits_active_id(self):
        _, stdout, _, _ = _run(
            alias={'AliasName': 'production', 'RoutingConfig': []},
            parsed_globals=_make_parsed_globals(output='json'),
        )
        payload = json.loads(stdout)
        self.assertIs(payload['RolledBack'], False)
        self.assertNotIn('ActiveDeploymentId', payload)

    def test_json_on_rollback_reports_rolled_back_and_both_ids(self):
        _, stdout, _, _ = _run(
            alias=dict(
                _alias(leader='d-leader'), Url='https://prod.example.com'
            ),
            deployments=_deployments(),
            update_response={'GradualRolloutState': 'NOT_STARTED'},
            parsed_globals=_make_parsed_globals(output='json'),
        )
        payload = json.loads(stdout)
        self.assertEqual(payload['EnvironmentName'], 'production')
        self.assertIs(payload['RolledBack'], True)
        self.assertEqual(payload['FromDeploymentId'], 'd-leader')
        self.assertEqual(payload['ToDeploymentId'], 'd-old')
        self.assertEqual(payload['Url'], 'https://prod.example.com')
        self.assertEqual(payload['GradualRolloutState'], 'NOT_STARTED')

    def test_json_outcomes_share_the_leading_keys(self):
        _, rolled, _, _ = _run(
            alias=_alias(),
            deployments=_deployments(),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        _, declined, _, _ = _run(
            alias=_alias(leader='d-leader'),
            parsed_args=_make_parsed_args(deployment_id='d-other'),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(
            list(json.loads(rolled))[:2],
            ['EnvironmentName', 'RolledBack'],
        )
        self.assertEqual(
            list(json.loads(declined))[:2],
            ['EnvironmentName', 'RolledBack'],
        )

    def test_json_response_keys_cannot_override_the_outcome(self):
        _, stdout, _, _ = _run(
            alias=_alias(leader='d-leader'),
            deployments=_deployments(),
            update_response={'RolledBack': 'x', 'ToDeploymentId': 'x'},
            parsed_globals=_make_parsed_globals(output='json'),
        )
        payload = json.loads(stdout)
        self.assertIs(payload['RolledBack'], True)
        self.assertEqual(payload['ToDeploymentId'], 'd-old')


class TestRollbackErrors(unittest.TestCase):
    def test_update_error_returns_rc1(self):
        rc, _, stderr, _ = _run(
            alias=_alias(),
            deployments=_deployments(),
            update_side_effect=AmplifyError('conflict'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('conflict', stderr)


class TestDeploymentRollbackIsAnAliasOfRollback(unittest.TestCase):
    """``aws amplifygen3 deployment rollback`` is ``aws amplifygen3 rollback``,
    listed with the other commands that switch deployments."""

    def setUp(self):
        import os
        import tempfile

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.no_aliases = os.path.join(tmp.name, 'no-alias-file')
        env = patch.dict(os.environ, {
            'HOME': tmp.name, 'AWS_CONFIG_FILE': os.devnull,
            'AWS_AMPLIFY_TELEMETRY': '0', 'AWS_DEFAULT_REGION': 'us-east-2',
            'AWS_EC2_METADATA_DISABLED': 'true',
        })
        env.start()
        self.addCleanup(env.stop)

    def _driver(self):
        from awscli import clidriver

        return clidriver.create_clidriver()

    def _group(self, *path):
        node = self._driver().subcommand_table['amplifygen3']
        node = node._resolve() if hasattr(node, '_resolve') else node
        for name in path:
            node = node.subcommand_table[name]
            node = node._resolve() if hasattr(node, '_resolve') else node
        return node

    def _run(self, *argv):
        """What ``_execute`` receives, and the exit code, for ``aws amplifygen3 <argv>``."""
        from awscli import clidriver
        from awscli.alias import AliasLoader

        seen = []

        def execute(command, parsed_args, parsed_globals):
            seen.append((type(command), command.lineage_names, parsed_args))
            return 0

        with patch.object(DeploymentRollbackCommand, '_execute', execute), \
                patch.object(clidriver, 'AliasLoader', lambda: AliasLoader(self.no_aliases)), \
                patch('sys.stderr', io.StringIO()):
            rc = clidriver.create_clidriver().main(['amplifygen3', *argv])
        return rc, seen

    def test_deployment_lists_rollback_with_the_other_ways_to_switch(self):
        names = set(self._group('deployment').subcommand_table)
        self.assertLessEqual({'promote', 'rollback', 'abort'}, names)

    def test_it_is_the_same_command_class_as_the_top_level_one(self):
        top = self._group('rollback')
        alias = self._group('deployment', 'rollback')
        self.assertIs(type(alias), type(top))
        self.assertIs(type(alias), DeploymentRollbackCommand)

    def test_both_forms_parse_the_same_options_the_same_way(self):
        options = ('--env', 'production', '--id', 'dleader001', '--app', 'my-app')
        rc_top, top = self._run('rollback', *options)
        rc_alias, alias = self._run('deployment', 'rollback', *options)
        self.assertEqual((rc_top, rc_alias), (0, 0))
        self.assertEqual(len(top), 1)
        self.assertEqual(len(alias), 1)
        self.assertEqual(vars(top[0][2]), vars(alias[0][2]))
        self.assertEqual(alias[0][2].env, 'production')
        self.assertEqual(alias[0][2].id, 'dleader001')

    def test_the_short_options_work_under_deployment_too(self):
        _, alias = self._run('deployment', 'rollback', '-e', 'production', '-a', 'my-app')
        self.assertEqual((alias[0][2].env, alias[0][2].app), ('production', 'my-app'))

    def test_the_alias_is_named_for_where_it_was_typed(self):
        # Help, errors and telemetry name the command the user typed.
        _, top = self._run('rollback')
        _, alias = self._run('deployment', 'rollback')
        self.assertEqual(top[0][1][-2:], ['amplifygen3', 'rollback'])
        self.assertEqual(alias[0][1][-3:], ['amplifygen3', 'deployment', 'rollback'])

    def test_an_unknown_deployment_subcommand_now_lists_rollback(self):
        from awscli import clidriver
        from awscli.alias import AliasLoader

        err = io.StringIO()
        with patch('sys.stderr', err), \
                patch.object(clidriver, 'AliasLoader', lambda: AliasLoader(self.no_aliases)):
            rc = clidriver.create_clidriver().main(['amplifygen3', 'deployment', 'rollbak'])
        self.assertNotEqual(rc, 0)
        self.assertIn('Maybe you meant:\n  * rollback', err.getvalue())


if __name__ == '__main__':
    unittest.main()
