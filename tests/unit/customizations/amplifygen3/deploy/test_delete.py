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
"""End-to-end tests for ``aws amplifygen3 deployment delete``.

Delete reads the deployment to refuse one that a URL still routes to
(naming the command that clears it) before it asks for confirmation,
then calls ``DeleteDeployment``. Runs go through ``_run_main`` so the error
envelope, and therefore the real exit codes, are under test.
"""

import contextlib
import io
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.deploy.command import (
    DeploymentCommand,
)
from awscli.customizations.amplifygen3.deploy.delete import (
    DeploymentDeleteCommand,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
    SERVICE_NOT_FOUND_RC,
)

_MODULE = 'awscli.customizations.amplifygen3.deploy.delete'


def _make_parsed_args(
    deployment_id='d-old',
    env='preview',
    app=None,
    config='amplify.jsonc',
    yes=True,
):
    args = MagicMock()
    args.id = deployment_id
    args.env = env
    args.app = app
    args.config = config
    args.yes = yes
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


def _deployment(aliases=(), env='preview', deployment_id='d-old'):
    return {
        'DeploymentId': deployment_id,
        'Status': 'SUCCEEDED',
        'EnvironmentName': env,
        'Aliases': list(aliases),
    }


def _run(
    get_deployment=None,
    get_side_effect=None,
    delete_side_effect=None,
    parsed_args=None,
    parsed_globals=None,
    confirm_return=True,
    patch_confirm=True,
):
    """Return ``(rc, stdout, stderr, api, mock_creds, mock_confirm)``.

    With ``patch_confirm=False`` the real ``confirm_deletion`` runs and
    ``mock_confirm`` is ``None``.
    """
    cmd = DeploymentDeleteCommand(MagicMock())
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()
    confirm_patch = (
        patch(f'{_MODULE}.confirm_deletion', return_value=confirm_return)
        if patch_confirm
        else contextlib.nullcontext()
    )
    with (
        patch(f'{_MODULE}.AmplifyApiClient') as mock_client_cls,
        patch(f'{_MODULE}.resolve_app_name', return_value='my-app'),
        patch(f'{_MODULE}.validate_aws_credentials') as mock_creds,
        confirm_patch as mock_confirm,
    ):
        api = mock_client_cls.return_value
        if get_side_effect is not None:
            api.get_deployment.side_effect = get_side_effect
        else:
            api.get_deployment.return_value = (
                get_deployment if get_deployment is not None else _deployment()
            )
        if delete_side_effect is not None:
            api.delete_deployment.side_effect = delete_side_effect
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)
    return (
        rc,
        stdout.getvalue(),
        stderr.getvalue(),
        api,
        mock_creds,
        mock_confirm,
    )


class TestRegistration(unittest.TestCase):
    def test_deployment_group_has_delete_subcommand(self):
        entry = next(
            s for s in DeploymentCommand.SUBCOMMANDS if s['name'] == 'delete'
        )
        self.assertIs(entry['command_class'], DeploymentDeleteCommand)


class TestArgTable(unittest.TestCase):
    def setUp(self):
        self.table = DeploymentDeleteCommand(MagicMock())._build_arg_table()

    def test_id_is_required(self):
        self.assertTrue(self.table['id'].required)

    def test_short_forms(self):
        self.assertEqual(self.table['env']._short_name, '-e')
        self.assertEqual(self.table['app']._short_name, '-a')
        self.assertEqual(self.table['config']._short_name, '-c')
        self.assertEqual(self.table['yes']._short_name, '-y')

    def test_env_defaults_to_preview(self):
        self.assertEqual(self.table['env']._default, 'preview')

    def test_yes_defaults_to_false(self):
        self.assertFalse(self.table['yes']._default)


class TestDelete(unittest.TestCase):
    def test_deletes_and_returns_0(self):
        rc, stdout, stderr, api, _, _ = _run()
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api.delete_deployment.assert_called_once_with(
            'my-app', 'preview', 'd-old'
        )
        self.assertIn(
            "Deleted deployment 'd-old' from environment 'preview' of "
            "app 'my-app'",
            stdout,
        )

    def test_env_forwarded(self):
        _, _, _, api, _, _ = _run(
            get_deployment=_deployment(env='production'),
            parsed_args=_make_parsed_args(env='production'),
        )
        api.get_deployment.assert_called_once_with(
            'my-app', 'production', 'd-old'
        )
        api.delete_deployment.assert_called_once_with(
            'my-app', 'production', 'd-old'
        )

    def test_missing_aliases_key_deletes(self):
        rc, _, _, api, _, _ = _run(
            get_deployment={'DeploymentId': 'd-old', 'Status': 'FAILED'},
        )
        self.assertEqual(rc, 0)
        api.delete_deployment.assert_called_once()

    def test_json_output(self):
        _, stdout, _, _, _, _ = _run(
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(
            json.loads(stdout),
            {
                'DeploymentId': 'd-old',
                'EnvironmentName': 'preview',
                'AppName': 'my-app',
                'deleted': True,
            },
        )


class TestConfirmation(unittest.TestCase):
    def test_skip_comes_from_yes_flag(self):
        for yes in (True, False):
            with self.subTest(yes=yes):
                *_, mock_confirm = _run(parsed_args=_make_parsed_args(yes=yes))
                self.assertIs(mock_confirm.call_args.kwargs['skip'], yes)

    def test_prompt_names_deployment_env_and_app(self):
        *_, mock_confirm = _run()
        prompt = mock_confirm.call_args.args[0]
        self.assertIn("'d-old'", prompt)
        self.assertIn("'preview'", prompt)
        self.assertIn("'my-app'", prompt)
        self.assertIn('cannot be undone', prompt)

    def test_declining_deletes_nothing(self):
        rc, stdout, _, api, _, _ = _run(confirm_return=False)
        self.assertEqual(rc, 0)
        self.assertIn("Deployment 'd-old' was not deleted.", stdout)
        api.delete_deployment.assert_not_called()

    def test_declining_json_output(self):
        _, stdout, _, _, _, _ = _run(
            confirm_return=False,
            parsed_globals=_make_parsed_globals(output='json'),
        )
        payload = json.loads(stdout)
        self.assertEqual(payload['DeploymentId'], 'd-old')
        self.assertFalse(payload['deleted'])

    def test_ci_without_yes_is_refused_before_the_delete(self):
        with patch.dict('os.environ', {'CI': 'true'}):
            rc, _, stderr, api, _, _ = _run(
                parsed_args=_make_parsed_args(yes=False),
                patch_confirm=False,
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--yes', stderr)
        api.delete_deployment.assert_not_called()


class TestRoutedDeploymentGuard(unittest.TestCase):
    def test_active_deployment_is_refused(self):
        rc, _, stderr, api, _, mock_confirm = _run(
            get_deployment=_deployment(
                [{'Type': 'ENVIRONMENT', 'AliasName': 'preview'}]
            ),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertIn('active deployment', stderr)
        self.assertIn('deployment promote', stderr)
        self.assertIn('rollback', stderr)
        api.delete_deployment.assert_not_called()
        mock_confirm.assert_not_called()

    def test_active_is_refused_before_the_prompt_runs(self):
        # The real prompt in CI without --yes would fail with a --yes
        # error; the active-deployment refusal must come first.
        with patch.dict('os.environ', {'CI': 'true'}):
            rc, _, stderr, _, _, _ = _run(
                get_deployment=_deployment(
                    [{'Type': 'ENVIRONMENT', 'AliasName': 'preview'}]
                ),
                parsed_args=_make_parsed_args(yes=False),
                patch_confirm=False,
            )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertIn('active deployment', stderr)
        self.assertNotIn('--yes', stderr)

    def test_active_with_preview_alias_points_at_promote(self):
        _, _, stderr, api, _, _ = _run(
            get_deployment=_deployment(
                [
                    {'Type': 'ENVIRONMENT', 'AliasName': 'preview'},
                    {'Type': 'BRANCH', 'AliasName': 'feature-x'},
                ]
            ),
        )
        self.assertIn('deployment promote', stderr)
        self.assertNotIn('deployment disable', stderr)
        api.delete_deployment.assert_not_called()

    def test_preview_urls_are_refused_with_disable_hint(self):
        rc, _, stderr, api, _, mock_confirm = _run(
            get_deployment=_deployment(
                [
                    {'Type': 'BRANCH', 'AliasName': 'feature-x'},
                    {'Type': 'PULL_REQUEST', 'AliasName': 'pr-42'},
                ]
            ),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertIn('feature-x, pr-42', stderr)
        self.assertIn(
            'aws amplifygen3 deployment disable --id d-old -e preview',
            stderr,
        )
        api.delete_deployment.assert_not_called()
        mock_confirm.assert_not_called()

    def test_service_conflict_is_reworded(self):
        rc, _, stderr, _, _, _ = _run(
            delete_side_effect=AmplifyResourceConflictError(
                'Deployment d-old is still routed to by alias pr-7.',
                code='ConflictException',
                status=409,
            ),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertIn('still routes to it', stderr)
        self.assertIn('deployment promote', stderr)
        self.assertIn('deployment disable --id d-old -e preview', stderr)


class TestNotFound(unittest.TestCase):
    def test_unknown_id_exits_not_found(self):
        rc, _, _, api, _, mock_confirm = _run(
            get_side_effect=AmplifyResourceNotFoundError(
                "Deployment 'd-old' not found.",
                status=404,
            ),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        api.delete_deployment.assert_not_called()
        mock_confirm.assert_not_called()

    def test_another_environments_id_exits_not_found(self):
        rc, _, stderr, api, _, mock_confirm = _run(
            get_deployment=_deployment(
                [{'Type': 'ENVIRONMENT', 'AliasName': 'production'}],
                env='production',
            ),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn("It is a deployment of environment 'production'", stderr)
        self.assertNotIn('active deployment', stderr)
        api.delete_deployment.assert_not_called()
        mock_confirm.assert_not_called()


class TestErrors(unittest.TestCase):
    def test_delete_error_returns_rc1(self):
        rc, _, stderr, _, _, _ = _run(
            delete_side_effect=AmplifyError('boom'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('boom', stderr)


if __name__ == '__main__':
    unittest.main()
