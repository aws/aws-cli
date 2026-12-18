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
"""Tests for ``aws amplifygen3 backend publishable-key [list|get|revoke]``.

Commands are driven through ``_run_main`` with a mocked
``AmplifyApiClient`` (the same harness the cache tests use) or a real one
over a botocore ``Stubber``. A ``Stubber`` checks params against the
vendored model only, so it passes whatever that model says;
``TestKeyWireMatchesServiceModel`` pins the HTTP requests botocore builds
from it to the requests the service's model defines.
"""

import argparse
import datetime
import io
import json
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from botocore.exceptions import (
    ParamValidationError as BotoParamValidationError,
)

from awscli.botocore.session import Session
from awscli.botocore.stub import Stubber
from awscli.customizations.amplifygen3.api import (
    SERVICE_NAME,
    AmplifyApiClient,
)
from awscli.customizations.amplifygen3.backend import publishable_key
from awscli.customizations.amplifygen3.backend import utils as backend_utils
from awscli.customizations.amplifygen3.backend import _db
from awscli.customizations.amplifygen3.backend.command import BackendCommand
from awscli.customizations.amplifygen3.backend.publishable_key import (
    PublishableKeyCommand,
    PublishableKeyGetCommand,
    PublishableKeyListCommand,
    PublishableKeyRevokeCommand,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)
from tests import ClientHTTPStubber

_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/myapp/environment/'
    'preview/backend-branch/br-0123abcd_main'
)
# The ARN form ListApiKeys, GetApiKey and RevokeApiKey take: names only.
_BRANCH_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/myapp/environment/'
    'preview/branch/6f1c2a9e-4b7d-4c3e-9a51-0d2e8f7b3c41'
)
_BRANCH = {
    'BranchName': '6f1c2a9e-4b7d-4c3e-9a51-0d2e8f7b3c41',
    'BranchArn': _BRANCH_ARN,
    'CreatedAt': datetime.datetime(2026, 10, 31),
}


def _globals(output=None):
    return argparse.Namespace(
        region=None,
        endpoint_url=None,
        output=output,
        query=None,
    )


def _key_args(**overrides):
    """The parsed args of a list, get or revoke leaf."""
    base = dict(
        app=None,
        env='preview',
        branch_arn=None,
        branch_name=None,
        allow_deployed_key=False,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


def _run_leaf(cmd, args, parsed_globals=None):
    """Run a leaf's ``_run_main``: ``(rc, stdout, stderr)``."""
    stdout, stderr = io.StringIO(), io.StringIO()
    with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
        rc = cmd._run_main(args, parsed_globals or _globals())
    return rc, stdout.getvalue(), stderr.getvalue()


def _real_api():
    """A real ``AmplifyApiClient`` over the vendored model, and the
    botocore client under it."""
    session = Session()
    session.set_credentials('AKID', 'SECRET')
    real = session.create_client(
        SERVICE_NAME,
        region_name='us-east-1',
        endpoint_url='https://example.invalid',
    )
    wrapper = MagicMock()
    wrapper.create_client.return_value = real
    return AmplifyApiClient(wrapper), real


def _patch_key_leaf(test, api):
    """Run the key leaves on ``api``, with credentials and the app
    (``myapp``) resolved, so ``--env`` resolution goes to ``api``."""
    root = 'awscli.customizations.amplifygen3.backend'
    for target, kwargs in (
        ('publishable_key.AmplifyApiClient', {'return_value': api}),
        ('publishable_key.validate_aws_credentials', {}),
        ('utils._resolve_app_or_exit', {'return_value': 'myapp'}),
    ):
        patcher = patch(f'{root}.{target}', **kwargs)
        patcher.start()
        test.addCleanup(patcher.stop)


def _stub_no_live_deployment(stubber):
    """Queue the deployed-key check's ``ListAliases`` with no alias: no
    deployment is live, so the check reads nothing more."""
    stubber.add_response(
        'list_aliases',
        {'Aliases': []},
        {'AppName': 'myapp', 'EnvironmentName': 'preview'},
    )


def _stubbed_api(test):
    """``_real_api()`` with an active ``Stubber``: ``(api, stubber)``."""
    api, real = _real_api()
    stubber = Stubber(real)
    stubber.activate()
    test.addCleanup(stubber.deactivate)
    return api, stubber


class TestRelayConnectionFromGetBranch(unittest.TestCase):
    """The relay connection rides GetBranch's Backend in the bundled model."""

    def test_the_model_carries_the_relay_connection(self):
        relay_conn = {
            'Host': 'br-1.db.amplify.app',
            'Port': 5432,
            'Username': 'amplify_admin',
            'DatabaseName': 'br-1',
        }
        api, stubber = _stubbed_api(self)
        stubber.add_response(
            'get_branch',
            {
                'AppName': 'myapp',
                'EnvironmentName': 'preview',
                'BranchName': _BRANCH_ARN.rsplit('/', 1)[1],
                'BranchArn': _BRANCH_ARN,
                'CreatedAt': datetime.datetime(2026, 11, 7),
                'Backend': {
                    'Url': 'https://br-1.example',
                    'DatabaseConnection': relay_conn,
                },
            },
            {
                'AppName': 'myapp',
                'EnvironmentName': 'preview',
                'BranchName': _BRANCH_ARN.rsplit('/', 1)[1],
            },
        )
        conn = _db.relay_target(api, _BRANCH_ARN)
        self.assertEqual(conn['endpoint'], relay_conn['Host'])
        self.assertEqual(conn['username'], 'amplify_admin')


class TestResolveBranchArn(unittest.TestCase):
    """The branch ARN the key reads and revoke address."""

    def _resolve(self, branches=(), **overrides):
        api = MagicMock()
        api.list_branches.return_value = list(branches)
        args = _key_args(**overrides)
        with patch(
            'awscli.customizations.amplifygen3.backend.utils.'
            '_resolve_app_or_exit',
            return_value='myapp',
        ) as resolve_app:
            result = backend_utils.resolve_branch_arn(api, args, 'preview')
        return result, api, resolve_app

    def test_the_environments_only_branch(self):
        (arn, app), api, _ = self._resolve([_BRANCH])
        self.assertEqual((arn, app), (_BRANCH_ARN, 'myapp'))
        api.list_branches.assert_called_once_with('myapp', 'preview')
        api.get_deployment.assert_not_called()

    def test_an_environment_without_a_branch_is_not_found(self):
        with self.assertRaises(AmplifyResourceNotFoundError) as cm:
            self._resolve([])
        message = str(cm.exception)
        self.assertIn("environment 'preview' of app 'myapp'", message)
        self.assertIn('deploy', message)

    def _other_branch(self):
        return dict(
            _BRANCH,
            BranchName='source-upload',
            GitBranchName='feature/x',
            BranchArn=_BRANCH_ARN.rsplit('/', 1)[0] + '/source-upload',
        )

    def test_several_branches_are_refused_naming_each_arn_and_the_flag(self):
        other = self._other_branch()
        with (
            patch.dict('os.environ', {'CI': 'true'}),
            patch.object(backend_utils, 'pick_required_option') as pick,
        ):
            with self.assertRaises(ValidationError) as cm:
                self._resolve([_BRANCH, other])
        pick.assert_not_called()
        message = str(cm.exception)
        self.assertIn(_BRANCH_ARN, message)
        self.assertIn(other['BranchArn'], message)
        self.assertIn('--branch-arn', message)

    def test_several_branches_are_picked_from_outside_ci(self):
        other = self._other_branch()
        with patch.object(
            backend_utils,
            'pick_required_option',
            return_value=other['BranchArn'],
        ) as pick:
            (arn, app), api, _ = self._resolve([_BRANCH, other])
        self.assertEqual((arn, app), (other['BranchArn'], 'myapp'))
        api.list_branches.assert_called_once_with('myapp', 'preview')
        title, rows = pick.call_args.args
        self.assertIn(
            "environment 'preview' of app 'myapp' has 2 branches", title
        )
        self.assertEqual(
            rows,
            {
                _BRANCH['BranchName']: _BRANCH_ARN,
                'source-upload (git branch feature/x)': other['BranchArn'],
            },
        )

    def test_the_post_deploy_lint_never_picks(self):
        # single_branch_arn without pick is the deploy's own resolution:
        # nobody asked it for a branch, so it refuses rather than asks.
        api = MagicMock()
        api.list_branches.return_value = [_BRANCH, self._other_branch()]
        with patch.object(backend_utils, 'pick_required_option') as pick:
            with self.assertRaises(ValidationError):
                backend_utils.single_branch_arn(api, 'myapp', 'preview')
        pick.assert_not_called()

    def test_branch_arn_flag_skips_every_lookup(self):
        (arn, app), api, resolve_app = self._resolve(
            branch_arn=_BRANCH_ARN,
        )
        self.assertEqual((arn, app), (_BRANCH_ARN, None))
        resolve_app.assert_not_called()
        api.list_branches.assert_not_called()

    def test_any_value_is_left_to_the_service(self):
        # --branch-arn is forwarded verbatim; the service validates the
        # shape, so the CLI accepts a bare name or any other string.
        for value in ('main', _ARN):
            (arn, app), api, _ = self._resolve(branch_arn=value)
            self.assertEqual((arn, app), (value, None))
            api.list_branches.assert_not_called()


class TestKeyLeafTargeting(unittest.TestCase):
    """Every key leaf takes a branch ARN, never the backend branch ARN."""

    def test_reads_and_revoke_take_a_branch_arn(self):
        for command in (
            PublishableKeyListCommand,
            PublishableKeyGetCommand,
            PublishableKeyRevokeCommand,
        ):
            table = command(MagicMock()).arg_table
            self.assertIn('branch-arn', table, command.NAME)
            self.assertNotIn('backend-branch-arn', table, command.NAME)
            self.assertNotIn('deployment-id', table, command.NAME)

    def test_reads_and_revoke_take_a_branch_name_too(self):
        for command in (
            PublishableKeyListCommand,
            PublishableKeyGetCommand,
            PublishableKeyRevokeCommand,
        ):
            table = command(MagicMock()).arg_table
            self.assertIn('branch-name', table, command.NAME)


class TestBackendGroup(unittest.TestCase):
    def test_subcommands(self):
        self.assertEqual(
            [s['name'] for s in BackendCommand.SUBCOMMANDS],
            [
                'info',
                'publishable-key',
                'user',
                'seed',
                'gen-types',
                'resume',
                'restore-window',
                'restore',
            ],
        )

    def test_registered_on_root(self):
        from awscli.customizations.amplifygen3.amplify_command import (
            AmplifyCommand,
        )

        self.assertIn(
            BackendCommand,
            [s['command_class'] for s in AmplifyCommand.SUBCOMMANDS],
        )


class TestWireContract(unittest.TestCase):
    """Validate the API methods against the vendored service model."""

    def setUp(self):
        self.api, self.stubber = _stubbed_api(self)

    def test_get_deployment_carries_backend_branch(self):
        shape = self.api._client.meta.service_model.operation_model(
            'GetDeployment'
        ).output_shape
        self.assertIn('Branch', shape.members)


class TestKeyWireMatchesServiceModel(unittest.TestCase):
    """The HTTP requests the key commands send, as the service reads them.

    Each test serializes a real request through the vendored model and
    compares it with the request written out from the service's model.
    The service's model is not read here: when it changes, these expectations
    change with the vendored model.
    """

    def setUp(self):
        self.api, real = _real_api()
        self.http = ClientHTTPStubber(real)
        self.http.start()
        self.addCleanup(self.http.stop)

    def _respond(self, *payloads):
        """Queue one JSON response per request; a request past the last
        one raises."""
        for payload in payloads:
            self.http.add_response(
                headers={'Content-Type': 'application/json'},
                body=json.dumps(payload).encode(),
            )

    def _request(self, index=0):
        """``(method, path, query, json body)`` of a sent request."""
        request = self.http.requests[index]
        url = urlsplit(request.url)
        body = json.loads(request.body) if request.body else None
        return request.method, url.path, parse_qs(url.query), body

    def test_list_api_keys_reads_the_api_keys_wire_member(self):
        self._respond(
            {
                'ApiKeys': [
                    {
                        'ApiKeyId': _KEY_ID,
                        'Status': 'ACTIVE',
                        'CreatedAt': 1794264349.0,
                        'UpdatedAt': 1794264349.0,
                    }
                ]
            }
        )
        items = self.api.list_api_keys(_BRANCH_ARN)
        self.assertEqual([i['ApiKeyId'] for i in items], [_KEY_ID])

    def test_list_api_keys_sends_the_branch_arn_query_member(self):
        self._respond({'ApiKeys': []})
        self.api.list_api_keys(_BRANCH_ARN)
        # Only the branch: there is one kind of data-plane key now, so
        # the request carries no key-type filter.
        self.assertEqual(
            self._request(),
            (
                'GET',
                '/branches/api-keys',
                {'branchArn': [_BRANCH_ARN]},
                None,
            ),
        )

    def test_get_api_key_sends_the_branch_arn_query_member(self):
        self._respond({'ApiKeyId': _KEY_ID, 'Status': 'ACTIVE'})
        self.api.get_api_key(_BRANCH_ARN, _KEY_ID)
        self.assertEqual(
            self._request(),
            (
                'GET',
                f'/branches/api-keys/{_KEY_ID}',
                {'branchArn': [_BRANCH_ARN]},
                None,
            ),
        )

    def test_revoke_api_key_sends_the_branch_arn_body_member(self):
        self._respond({'ApiKeyId': _KEY_ID, 'Status': 'INACTIVE'})
        self.api.revoke_api_key(_BRANCH_ARN, _KEY_ID)
        self.assertEqual(
            self._request(),
            (
                'POST',
                f'/branches/api-keys/{_KEY_ID}/revoke',
                {},
                {'BranchArn': _BRANCH_ARN},
            ),
        )

    def test_list_branches_reads_every_page_of_the_environment(self):
        # On the wire a timestamp is epoch seconds.
        first = dict(_BRANCH, CreatedAt=1793404800)
        second = dict(first, BranchName='source-upload')
        self._respond(
            {'Branches': [first], 'NextToken': 'p2'},
            {'Branches': [second]},
        )
        branches = self.api.list_branches('myapp', 'preview')
        self.assertEqual(
            [b['BranchName'] for b in branches],
            [_BRANCH['BranchName'], 'source-upload'],
        )
        self.assertEqual(
            self._request(0),
            (
                'GET',
                '/apps/myapp/environments/preview/branches',
                {},
                None,
            ),
        )
        self.assertEqual(
            self._request(1),
            (
                'GET',
                '/apps/myapp/environments/preview/branches',
                {'nextToken': ['p2']},
                None,
            ),
        )

    def test_key_reads_and_revoke_require_the_branch_arn(self):
        model = self.api._client.meta.service_model
        for operation in ('ListApiKeys', 'GetApiKey', 'RevokeApiKey'):
            shape = model.operation_model(operation).input_shape
            self.assertIn('BranchArn', shape.required_members, operation)
            self.assertNotIn('BackendBranchArn', shape.members, operation)


_KEY_ID = 'k-' + '1' * 32
_ITEM = {
    'ApiKeyId': _KEY_ID,
    'Status': 'ACTIVE',
    'CreatedAt': datetime.datetime(2026, 9, 29),
    'UpdatedAt': datetime.datetime(2026, 9, 29),
}


class _StubbedKeyCommandBase(unittest.TestCase):
    """Drive a key leaf against a real client with a botocore ``Stubber``.

    The leaf's ``AmplifyApiClient`` is the real wrapper over a stubbed
    client, so the request params are checked against the vendored model
    and the rendered output comes from model-shaped responses.
    """

    COMMAND = None

    def setUp(self):
        self.api, self.stubber = _stubbed_api(self)
        root = 'awscli.customizations.amplifygen3.backend.publishable_key'
        for target, kwargs in (
            ('AmplifyApiClient', {'return_value': self.api}),
            ('validate_aws_credentials', {}),
            ('resolve_branch_arn', {'return_value': (_BRANCH_ARN, 'myapp')}),
        ):
            patcher = patch(f'{root}.{target}', **kwargs)
            setattr(self, target, patcher.start())
            self.addCleanup(patcher.stop)
        self.cmd = self.COMMAND(MagicMock())

    def run_cmd(self, parsed_globals=None, **overrides):
        return _run_leaf(self.cmd, _key_args(**overrides), parsed_globals)

    def stub_no_live_deployment(self):
        """The deployed-key check finds no alias, so it reads nothing
        more."""
        _stub_no_live_deployment(self.stubber)


class TestPublishableKeyListCommand(_StubbedKeyCommandBase):
    COMMAND = PublishableKeyListCommand

    def test_follows_next_token_and_lists_every_key(self):
        second = dict(_ITEM, ApiKeyId='k-' + '2' * 32, Status='INACTIVE')
        self.stubber.add_response(
            'list_api_keys',
            {'ApiKeys': [_ITEM], 'NextToken': 'p2'},
            {'BranchArn': _BRANCH_ARN},
        )
        self.stubber.add_response(
            'list_api_keys',
            {'ApiKeys': [second]},
            {'BranchArn': _BRANCH_ARN, 'NextToken': 'p2'},
        )
        self.stub_no_live_deployment()
        rc, out, _ = self.run_cmd(status=None)
        self.assertEqual(rc, 0)
        self.stubber.assert_no_pending_responses()
        self.assertIn(_KEY_ID, out)
        self.assertIn(second['ApiKeyId'], out)
        self.assertIn('INACTIVE', out)

    def test_status_filter_forwarded(self):
        self.stubber.add_response(
            'list_api_keys',
            {'ApiKeys': []},
            {'BranchArn': _BRANCH_ARN, 'Status': 'ACTIVE'},
        )
        rc, out, _ = self.run_cmd(status='ACTIVE')
        self.assertEqual(rc, 0)
        self.assertIn('No publishable keys', out)

    def test_never_prints_a_key_value(self):
        # ListApiKeys carries no value: the summary shape has no ApiKey
        # member, so neither rendering can leak one.
        summary = self.api._client.meta.service_model.shape_for(
            'ApiKeySummary'
        )
        self.assertNotIn('ApiKey', summary.members)
        for output in (None, 'json'):
            self.stubber.add_response(
                'list_api_keys',
                {'ApiKeys': [_ITEM]},
                {'BranchArn': _BRANCH_ARN},
            )
            self.stub_no_live_deployment()
            rc, out, _ = self.run_cmd(_globals(output), status=None)
            self.assertEqual(rc, 0)
            self.assertNotIn('"ApiKey"', out)
            self.assertNotIn('eyJ', out)

    def test_json_output(self):
        self.stubber.add_response(
            'list_api_keys',
            {'ApiKeys': [_ITEM]},
            {'BranchArn': _BRANCH_ARN},
        )
        self.stub_no_live_deployment()
        rc, out, _ = self.run_cmd(_globals('json'), status=None)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)['ApiKeys'][0]['ApiKeyId'], _KEY_ID)


class TestPublishableKeyGetCommand(_StubbedKeyCommandBase):
    COMMAND = PublishableKeyGetCommand

    def _stub_get(self):
        self.stubber.add_response(
            'get_api_key',
            dict(_ITEM, ApiKey='eyJhbGciOi.payload.sig'),
            {'BranchArn': _BRANCH_ARN, 'ApiKeyId': _KEY_ID},
        )

    def test_prints_the_value(self):
        self._stub_get()
        rc, out, _ = self.run_cmd(id=_KEY_ID)
        self.assertEqual(rc, 0)
        self.stubber.assert_no_pending_responses()
        self.assertIn('eyJhbGciOi.payload.sig', out)
        self.assertIn('status: ACTIVE', out)

    def test_json_output_carries_the_value(self):
        self._stub_get()
        rc, out, _ = self.run_cmd(_globals('json'), id=_KEY_ID)
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload['ApiKey'], 'eyJhbGciOi.payload.sig')
        self.assertNotIn('ResponseMetadata', payload)


class TestPublishableKeyRevokeCommand(_StubbedKeyCommandBase):
    COMMAND = PublishableKeyRevokeCommand

    def _stub_revoke(self):
        self.stub_no_live_deployment()
        self.stubber.add_response(
            'revoke_api_key',
            {'ApiKeyId': _KEY_ID, 'Status': 'INACTIVE'},
            {'BranchArn': _BRANCH_ARN, 'ApiKeyId': _KEY_ID},
        )

    def test_yes_revokes(self):
        self._stub_revoke()
        rc, out, _ = self.run_cmd(id=_KEY_ID, yes=True)
        self.assertEqual(rc, 0)
        self.stubber.assert_no_pending_responses()
        self.assertIn(f'Revoked key {_KEY_ID}', out)
        self.assertIn('INACTIVE', out)

    def test_confirmed_prompt_revokes(self):
        self._stub_revoke()
        with (
            patch.dict('os.environ', {}, clear=False) as env,
            patch('builtins.input', return_value='y'),
        ):
            env.pop('CI', None)
            rc, _, err = self.run_cmd(id=_KEY_ID, yes=False)
        self.assertEqual(rc, 0)
        self.stubber.assert_no_pending_responses()
        self.assertIn(f"Revoke key '{_KEY_ID}'", err)

    def test_the_prompt_names_a_branch_given_by_name(self):
        with (
            patch.dict('os.environ', {}, clear=False) as env,
            patch('builtins.input', return_value='n'),
        ):
            env.pop('CI', None)
            rc, _, err = self.run_cmd(
                id=_KEY_ID, yes=False, branch_name='feature-a'
            )
        self.assertEqual(rc, 0)
        self.assertIn(
            f"Revoke key '{_KEY_ID}' of branch 'feature-a' of environment "
            "'preview'",
            err,
        )

    def test_declined_prompt_sends_nothing(self):
        with (
            patch.dict('os.environ', {}, clear=False) as env,
            patch('builtins.input', return_value='n'),
        ):
            env.pop('CI', None)
            rc, out, _ = self.run_cmd(id=_KEY_ID, yes=False)
        self.assertEqual(rc, 0)
        self.assertIn('was not revoked', out)
        # No response was stubbed, so a revoke call would have raised.
        self.stubber.assert_no_pending_responses()

    def test_ci_without_yes_is_refused(self):
        with patch.dict('os.environ', {'CI': 'true'}):
            rc, _, err = self.run_cmd(id=_KEY_ID, yes=False)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--yes', err)
        # Refused before any wire call: no credential check, no lookup.
        self.validate_aws_credentials.assert_not_called()
        self.resolve_branch_arn.assert_not_called()

    def test_declined_prompt_json_output(self):
        with (
            patch.dict('os.environ', {}, clear=False) as env,
            patch('builtins.input', return_value='n'),
        ):
            env.pop('CI', None)
            rc, out, _ = self.run_cmd(
                parsed_globals=_globals(output='json'),
                id=_KEY_ID,
                yes=False,
            )
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload['ApiKeyId'], _KEY_ID)
        self.assertFalse(payload['revoked'])


_SECOND_ITEM = dict(_ITEM, ApiKeyId='k-' + '3' * 32, Status='INACTIVE')
_PK_MODULE = 'awscli.customizations.amplifygen3.backend.publishable_key'


class TestKeyIdPicker(_StubbedKeyCommandBase):
    """Without --id, ``get`` and ``revoke`` list the branch's keys to pick
    from, outside CI; in CI they refuse before any call."""

    COMMAND = PublishableKeyGetCommand

    def _pick(self, key_id=_KEY_ID):
        return patch(f'{_PK_MODULE}.pick_required_option', return_value=key_id)

    def test_get_picks_from_every_key_of_the_branch(self):
        self.stubber.add_response(
            'list_api_keys',
            {'ApiKeys': [_ITEM, _SECOND_ITEM]},
            {'BranchArn': _BRANCH_ARN},
        )
        self.stubber.add_response(
            'get_api_key',
            dict(_ITEM, ApiKey='eyJhbGciOi.payload.sig'),
            {'BranchArn': _BRANCH_ARN, 'ApiKeyId': _KEY_ID},
        )
        with self._pick() as pick:
            rc, out, _ = self.run_cmd(id=None)
        self.assertEqual(rc, 0)
        self.stubber.assert_no_pending_responses()
        title, rows = pick.call_args.args
        self.assertEqual(title, 'Select the key to print:')
        self.assertEqual(
            list(rows.values()), [_KEY_ID, _SECOND_ITEM['ApiKeyId']]
        )
        self.assertIn(f'{_KEY_ID} (ACTIVE, created ', list(rows)[0])
        self.assertIn('eyJhbGciOi.payload.sig', out)

    def test_get_with_no_keys_is_not_found(self):
        self.stubber.add_response(
            'list_api_keys',
            {'ApiKeys': []},
            {'BranchArn': _BRANCH_ARN},
        )
        with self._pick() as pick:
            rc, _, err = self.run_cmd(id=None)
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn(
            "No publishable keys for environment 'preview' of app 'myapp' "
            'to print.',
            err,
        )
        pick.assert_not_called()

    def test_ci_without_id_is_refused_before_any_call(self):
        for command in (PublishableKeyGetCommand, PublishableKeyRevokeCommand):
            with (
                self.subTest(command=command.NAME),
                patch.dict('os.environ', {'CI': 'true'}),
                self._pick() as pick,
            ):
                rc, _, err = _run_leaf(
                    command(MagicMock()),
                    _key_args(id=None, yes=True),
                )
                self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                self.assertIn('--id is required', err)
                pick.assert_not_called()
        self.validate_aws_credentials.assert_not_called()
        self.resolve_branch_arn.assert_not_called()

    def test_revoke_picks_an_active_key_and_resolves_the_branch_once(self):
        self.stubber.add_response(
            'list_api_keys',
            {'ApiKeys': [_ITEM]},
            {'BranchArn': _BRANCH_ARN, 'Status': 'ACTIVE'},
        )
        self.stub_no_live_deployment()
        self.stubber.add_response(
            'revoke_api_key',
            {'ApiKeyId': _KEY_ID, 'Status': 'INACTIVE'},
            {'BranchArn': _BRANCH_ARN, 'ApiKeyId': _KEY_ID},
        )
        with self._pick() as pick:
            rc, out, _ = _run_leaf(
                PublishableKeyRevokeCommand(MagicMock()),
                _key_args(id=None, yes=True),
            )
        self.assertEqual(rc, 0)
        self.stubber.assert_no_pending_responses()
        self.assertEqual(pick.call_args.args[0], 'Select the key to revoke:')
        self.assertIn(f'Revoked key {_KEY_ID}', out)
        self.resolve_branch_arn.assert_called_once()

    def test_revoke_asks_to_confirm_the_picked_key(self):
        self.stubber.add_response(
            'list_api_keys',
            {'ApiKeys': [_ITEM]},
            {'BranchArn': _BRANCH_ARN, 'Status': 'ACTIVE'},
        )
        with self._pick(), patch('builtins.input', return_value='n'):
            rc, out, err = _run_leaf(
                PublishableKeyRevokeCommand(MagicMock()),
                _key_args(id=None, yes=False),
            )
        self.assertEqual(rc, 0)
        self.assertIn(f"Revoke key '{_KEY_ID}'", err)
        self.assertIn('was not revoked', out)
        # No revoke was stubbed, so a revoke call would have raised.
        self.stubber.assert_no_pending_responses()

    def test_revoke_with_no_active_key_is_not_found(self):
        self.stubber.add_response(
            'list_api_keys',
            {'ApiKeys': []},
            {'BranchArn': _BRANCH_ARN, 'Status': 'ACTIVE'},
        )
        rc, _, err = _run_leaf(
            PublishableKeyRevokeCommand(MagicMock()),
            _key_args(id=None, yes=True),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('No active publishable keys for', err)


_OTHER_ID = 'k-' + '2' * 32
_LIVE = 'live000001'
_NEXT = 'next000001'
_THIRD = 'third00001'
_ROUTED = [{'DeploymentId': _LIVE, 'Weight': 100}]
_CONSEQUENCE = "the deployed app's requests are refused"
# A deployment value: the deployment recorded no variables at all.
_NO_VARIABLES = object()
# A branch ARN whose app and environment are not the --app/--env fallbacks.
_PROD_BRANCH_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/otherapp/environment/'
    'prod/branch/main'
)


class _LiveKeyBase(unittest.TestCase):
    """A key leaf over a mocked API whose environment has a live deployment.

    ``self.deployments`` maps a deployment id to the publishable key value
    its ``AMPLIFY_BACKEND_PUBLISHABLE_KEY`` carries (``None``: withheld,
    ``_NO_VARIABLES``: none recorded, an exception: the read raises it);
    ``self.keys`` maps a key id to its ``(value, status)``. By default the
    alias of ``self.live_env`` (``myapp``/``preview``) routes to ``_LIVE``,
    which injects ``_KEY_ID``'s value; any other environment has no alias.

    ``self.reported_ids`` maps a deployment id to the key id it reports as
    ``Branch.Backend.PublishableKeyId``. Empty by default, so the base case
    exercises the value fallback; a deployment absent from it reports no
    ``Branch``, as one whose branch does not exist does.
    """

    COMMAND = None

    def setUp(self):
        self.deployments = {_LIVE: 'value-of-key-1'}
        self.reported_ids = {}
        self.keys = {
            _KEY_ID: ('value-of-key-1', 'ACTIVE'),
            _OTHER_ID: ('value-of-key-2', 'ACTIVE'),
        }
        self.alias = {
            'AliasName': 'preview',
            'Type': 'ENVIRONMENT',
            'RoutingConfig': _ROUTED,
        }
        self.rollout = None
        self.live_env = ('myapp', 'preview')
        api = self.api = MagicMock()
        api.list_branches.return_value = [_BRANCH]
        api.list_api_keys.side_effect = lambda *a, **k: [
            dict(_ITEM, ApiKeyId=key_id, Status=status)
            for key_id, (_, status) in self.keys.items()
        ]
        api.get_environment_alias.side_effect = lambda app, env: (
            self.alias if (app, env) == self.live_env else None
        )
        api.get_alias.side_effect = self._get_alias
        api.get_deployment.side_effect = self._get_deployment
        api.get_api_key.side_effect = lambda arn, key_id: {
            'ApiKeyId': key_id,
            'ApiKey': self.keys[key_id][0],
            'Status': self.keys[key_id][1],
        }
        api.revoke_api_key.side_effect = lambda arn, key_id: {
            'ApiKeyId': key_id,
            'Status': 'INACTIVE',
        }
        _patch_key_leaf(self, api)

    def _get_alias(self, *_):
        if self.rollout is None:
            return self.alias
        return dict(self.alias, GradualRolloutState=self.rollout)

    def _get_deployment(self, app, env, deployment):
        value = self.deployments[deployment]
        if isinstance(value, Exception):
            raise value
        response = {'DeploymentId': deployment}
        if deployment in self.reported_ids:
            response['Branch'] = {
                'BranchName': 'production',
                'BranchArn': _BRANCH_ARN,
                'Backend': {
                    'Url': 'https://br-1234abcd.example',
                    'PublishableKeyId': self.reported_ids[deployment],
                },
            }
        if value is not _NO_VARIABLES:
            response['EnvironmentVariables'] = [
                {
                    'Key': 'AMPLIFY_BACKEND_URL',
                    'Value': 'https://x',
                    'Type': 'PLAINTEXT',
                },
                {
                    'Key': 'AMPLIFY_BACKEND_PUBLISHABLE_KEY',
                    'Value': value,
                    'Type': 'PLAINTEXT',
                },
            ]
        return response

    def masked(self, *deployment_ids):
        """Make each deployment withhold its key value the way
        ``GetDeployment`` does when it types the variable SENSITIVE."""
        for deployment_id in deployment_ids:
            self.deployments[deployment_id] = None

    def roll_out_with_an_unreadable_end(self, unreadable_end, unreadable):
        """An IN_PROGRESS rollout from ``_LIVE`` to ``_NEXT``: one end
        injects ``_KEY_ID``'s value, the other cannot be read."""
        self.rollout = {
            'Status': 'IN_PROGRESS',
            'SourceRoutingConfig': _ROUTED,
            'TargetRoutingConfig': [{'DeploymentId': _NEXT, 'Weight': 100}],
        }
        other = _NEXT if unreadable_end == _LIVE else _LIVE
        self.deployments = {
            unreadable_end: unreadable,
            other: 'value-of-key-1',
        }

    # Each way a live deployment's key value can be unreadable.
    UNREADABLE = (
        ('no recorded variables', _NO_VARIABLES),
        ('withheld value', None),
        ('failed read', AmplifyError('throttled')),
    )

    def run_cmd(self, parsed_globals=None, **overrides):
        return _run_leaf(
            self.COMMAND(MagicMock()),
            _key_args(**overrides),
            parsed_globals,
        )

    def _line_of(self, out, key_id):
        return next(line for line in out.splitlines() if key_id in line)


class TestListMarksTheDeployedKey(_LiveKeyBase):
    """``list`` names the key the app runs with."""

    COMMAND = PublishableKeyListCommand

    def test_list_marks_the_deployed_key(self):
        rc, out, err = self.run_cmd(status=None)
        self.assertEqual(rc, 0, err)
        self.assertIn(
            '[deployed]',
            self._line_of(out, _KEY_ID),
            'list does not mark the key the live deployment uses',
        )
        self.assertNotIn('[deployed]', self._line_of(out, _OTHER_ID))
        self.assertNotIn('value-of-key', out + err)
        self.assertEqual(
            out.splitlines()[1].split(),
            ['KEY', 'ID', 'STATUS', 'UPDATED', 'AT', 'NOTE'],
        )

    def test_updated_column_shows_the_last_change(self):
        revoked = {
            'ApiKeyId': _OTHER_ID,
            'Status': 'INACTIVE',
            'CreatedAt': '2026-09-29T00:00:00Z',
            'UpdatedAt': '2026-10-04T12:30:00Z',
        }
        never_changed = {
            'ApiKeyId': _KEY_ID,
            'Status': 'ACTIVE',
            'CreatedAt': '2026-09-29T00:00:00Z',
        }
        out = io.StringIO()
        with patch.object(
            publishable_key,
            'format_timestamp',
            side_effect=lambda v: f'<{v}>',
        ):
            publishable_key._print_keys(
                'environment preview',
                [revoked, never_changed],
                stream=out,
            )
        text = out.getvalue()
        self.assertIn('<2026-10-04T12:30:00Z>', self._line_of(text, _OTHER_ID))
        # A key with no update time shows its creation time.
        self.assertIn('<2026-09-29T00:00:00Z>', self._line_of(text, _KEY_ID))

    def test_json_says_which_key_is_deployed(self):
        rc, out, err = self.run_cmd(_globals('json'), status=None)
        self.assertEqual(rc, 0, err)
        items = json.loads(out)['ApiKeys']
        self.assertEqual(
            {item['ApiKeyId']: item.get('Deployed') for item in items},
            {_KEY_ID: True, _OTHER_ID: False},
        )
        self.assertNotIn('value-of-key', out + err)

    def test_reads_the_deployment_the_alias_serves_not_the_latest(self):
        self.run_cmd(status=None)
        self.api.get_alias.assert_called_once_with(
            'myapp',
            'preview',
            'preview',
        )
        self.api.get_deployment.assert_called_once_with(
            'myapp',
            'preview',
            _LIVE,
        )

    def test_a_gradual_rollout_marks_its_source_and_target(self):
        # The alias routes to neither end, so the source's key and the
        # target's key are each marked only through GradualRolloutState.
        third_id = 'k-' + '3' * 32
        self.deployments.update(
            {
                _NEXT: 'value-of-key-2',
                _THIRD: 'value-of-key-3',
            }
        )
        self.keys[third_id] = ('value-of-key-3', 'ACTIVE')
        self.keys['k-' + '4' * 32] = ('value-of-key-4', 'ACTIVE')
        self.alias['RoutingConfig'] = [{'DeploymentId': _THIRD, 'Weight': 100}]
        self.rollout = {
            'Status': 'IN_PROGRESS',
            'SourceRoutingConfig': _ROUTED,
            'TargetRoutingConfig': [{'DeploymentId': _NEXT, 'Weight': 100}],
        }
        rc, out, _ = self.run_cmd(_globals('json'), status=None)
        self.assertEqual(rc, 0)
        marked = {
            item['ApiKeyId']
            for item in json.loads(out)['ApiKeys']
            if item.get('Deployed')
        }
        self.assertEqual(marked, {_KEY_ID, _OTHER_ID, third_id})

    def test_a_finished_rollout_is_not_read(self):
        self.rollout = {
            'Status': 'COMPLETED',
            'SourceRoutingConfig': [{'DeploymentId': _NEXT, 'Weight': 100}],
            'TargetRoutingConfig': _ROUTED,
        }
        self.run_cmd(status=None)
        self.api.get_deployment.assert_called_once_with(
            'myapp',
            'preview',
            _LIVE,
        )

    def test_key_values_are_read_active_first_until_every_one_is_found(self):
        # The deployed key is the second ACTIVE one; the INACTIVE key
        # listed first is never read.
        self.keys = {
            'k-' + '9' * 32: ('value-of-key-9', 'INACTIVE'),
            _OTHER_ID: ('value-of-key-2', 'ACTIVE'),
            _KEY_ID: ('value-of-key-1', 'ACTIVE'),
            'k-' + '3' * 32: ('value-of-key-3', 'ACTIVE'),
        }
        rc, out, _ = self.run_cmd(_globals('json'), status=None)
        self.assertEqual(rc, 0)
        self.assertEqual(
            [c.args[1] for c in self.api.get_api_key.call_args_list],
            [_OTHER_ID, _KEY_ID],
        )
        self.assertEqual(
            [i.get('Deployed') for i in json.loads(out)['ApiKeys']],
            [False, False, True, False],
        )

    def test_a_revoked_key_the_deployment_still_uses_is_marked(self):
        self.keys[_KEY_ID] = ('value-of-key-1', 'INACTIVE')
        rc, out, _ = self.run_cmd(status=None)
        self.assertEqual(rc, 0)
        line = self._line_of(out, _KEY_ID)
        self.assertIn('INACTIVE', line)
        self.assertIn('[deployed]', line)

    def test_no_live_deployment_reads_no_key_value(self):
        self.alias = None
        rc, out, _ = self.run_cmd(_globals('json'), status=None)
        self.assertEqual(rc, 0)
        self.api.get_deployment.assert_not_called()
        self.api.get_api_key.assert_not_called()
        self.assertEqual(
            [i.get('Deployed') for i in json.loads(out)['ApiKeys']],
            [False, False],
        )

    def test_a_failed_lookup_warns_and_lists_the_keys_unmarked(self):
        self.api.get_environment_alias.side_effect = AmplifyError('denied')
        rc, out, err = self.run_cmd(status=None)
        self.assertEqual(rc, 0)
        self.assertIn('could not check', err)
        self.assertIn('denied', err)
        self.assertIn(_KEY_ID, out)
        self.assertNotIn('[deployed]', out)
        # Unknown is null in JSON, not false.
        rc, out, _ = self.run_cmd(_globals('json'), status=None)
        self.assertEqual(rc, 0)
        self.assertEqual(
            [i['Deployed'] for i in json.loads(out)['ApiKeys']],
            [None, None],
        )

    def test_a_response_the_model_rejects_only_warns(self):
        self.api.get_alias.side_effect = BotoParamValidationError(
            report='bad AliasName',
        )
        rc, out, err = self.run_cmd(status=None)
        self.assertEqual(rc, 0)
        self.assertIn('could not check', err)
        self.assertIn(_KEY_ID, out)

    def test_key_values_read_are_capped(self):
        # No listed key carries the deployed value, so only the cap stops
        # the reads; the keys past it are unknown, not "not deployed".
        cap = publishable_key.MAX_KEY_VALUES_READ
        self.keys = {
            f'k-{n:032d}': (f'value-{n}', 'INACTIVE') for n in range(cap + 2)
        }
        rc, out, err = self.run_cmd(_globals('json'), status=None)
        self.assertEqual(rc, 0)
        self.assertEqual(self.api.get_api_key.call_count, cap)
        marks = [i['Deployed'] for i in json.loads(out)['ApiKeys']]
        self.assertEqual(marks, [False] * cap + [None, None])
        self.assertIn('2 keys of ', err)
        self.assertIn('were not checked', err)

    def test_a_value_the_deployment_withholds_is_not_guessed(self):
        # A SENSITIVE variable comes back without its value.
        self.deployments[_LIVE] = None
        rc, out, err = self.run_cmd(status=None)
        self.assertEqual(rc, 0)
        self.assertIn('could not check', err)
        self.assertNotIn('[deployed]', out)
        self.api.get_api_key.assert_not_called()

    def test_a_deployment_with_no_recorded_variables_is_unknown(self):
        self.deployments[_LIVE] = _NO_VARIABLES
        rc, out, err = self.run_cmd(_globals('json'), status=None)
        self.assertEqual(rc, 0, err)
        self.assertIn('could not check', err)
        self.assertIn('no recorded variables', err)
        self.assertEqual(
            [i['Deployed'] for i in json.loads(out)['ApiKeys']],
            [None, None],
        )
        self.api.get_api_key.assert_not_called()

    def test_an_unreadable_live_deployment_does_not_hide_another(self):
        # The readable end's key is marked; a key it does not inject is
        # unknown, not "not deployed": the unreadable end may inject it.
        for end in (_LIVE, _NEXT):
            for kind, unreadable in self.UNREADABLE:
                with self.subTest(unreadable_end=end, kind=kind):
                    self.roll_out_with_an_unreadable_end(end, unreadable)
                    rc, out, err = self.run_cmd(_globals('json'), status=None)
                    self.assertEqual(rc, 0, err)
                    self.assertEqual(
                        {
                            i['ApiKeyId']: i['Deployed']
                            for i in json.loads(out)['ApiKeys']
                        },
                        {_KEY_ID: True, _OTHER_ID: None},
                    )
                    self.assertIn('could not check', err)
                    self.assertIn(f"deployment '{end}'", err)

    def test_branch_arn_marks_the_key_in_the_environment_it_names(self):
        # --branch-arn is the only way to name a branch once an
        # environment has several, so the check must not stop there. The
        # ARN's app and environment are not the --app/--env fallbacks, so
        # only the ARN can lead the check to the live deployment.
        self.live_env = ('otherapp', 'prod')
        rc, out, _ = self.run_cmd(status=None, branch_arn=_PROD_BRANCH_ARN)
        self.assertEqual(rc, 0)
        self.assertIn('[deployed]', self._line_of(out, _KEY_ID))
        self.api.get_environment_alias.assert_called_once_with(
            'otherapp',
            'prod',
        )
        self.api.get_alias.assert_called_once_with(
            'otherapp',
            'prod',
            'preview',
        )
        self.api.get_deployment.assert_called_once_with(
            'otherapp',
            'prod',
            _LIVE,
        )
        self.api.get_api_key.assert_called_once_with(
            _PROD_BRANCH_ARN,
            _KEY_ID,
        )

    def test_a_branch_arn_that_names_no_environment_is_not_marked(self):
        rc, out, _ = self.run_cmd(status=None, branch_arn='main')
        self.assertEqual(rc, 0)
        self.assertIn('not marked', out)
        self.assertIn('--app and --env', out)
        self.api.get_environment_alias.assert_not_called()
        self.api.get_api_key.assert_not_called()


class TestListMarksTheKeyADeploymentNamesById(_LiveKeyBase):
    """A deployment names its key by id
    (``Branch.Backend.PublishableKeyId``), so the mark does not depend on
    the service returning the key's value."""

    COMMAND = PublishableKeyListCommand

    def test_the_reported_id_marks_the_key_and_reads_no_value(self):
        self.reported_ids = {_LIVE: _KEY_ID}
        rc, out, err = self.run_cmd(_globals('json'), status=None)
        self.assertEqual(rc, 0, err)
        items = json.loads(out)['ApiKeys']
        self.assertEqual(
            {item['ApiKeyId']: item.get('Deployed') for item in items},
            {_KEY_ID: True, _OTHER_ID: False},
        )
        self.api.get_api_key.assert_not_called()
        self.assertEqual(err, '')

    def test_a_withheld_value_no_longer_hides_the_deployed_key(self):
        # The case the fallback is blind to: GetDeployment types the
        # variable SENSITIVE and returns no value. The id still names it.
        self.reported_ids = {_LIVE: _KEY_ID}
        self.masked(_LIVE)
        rc, out, err = self.run_cmd(status=None)
        self.assertEqual(rc, 0, err)
        self.assertIn('[deployed]', self._line_of(out, _KEY_ID))
        self.assertNotIn('[deployed]', self._line_of(out, _OTHER_ID))
        self.assertNotIn('could not check', err)

    def test_more_keys_than_the_value_read_cap_are_all_marked(self):
        # Matching by id needs no GetApiKey, so MAX_KEY_VALUES_READ does not
        # apply and no key is left unchecked.
        for n in range(publishable_key.MAX_KEY_VALUES_READ + 5):
            self.keys[f'k-{n:032d}'] = (f'value-{n}', 'ACTIVE')
        self.reported_ids = {_LIVE: _KEY_ID}
        self.masked(_LIVE)
        rc, out, err = self.run_cmd(_globals('json'), status=None)
        self.assertEqual(rc, 0, err)
        marks = {
            i['ApiKeyId']: i.get('Deployed')
            for i in json.loads(out)['ApiKeys']
        }
        self.assertEqual(marks.pop(_KEY_ID), True)
        self.assertEqual(set(marks.values()), {False})
        self.assertNotIn('not checked', err)
        self.api.get_api_key.assert_not_called()

    def test_one_end_of_a_rollout_by_id_and_the_other_by_value(self):
        # The two paths coexist: the source names its key by id, the target
        # reports none and is matched by value.
        self.rollout = {
            'Status': 'IN_PROGRESS',
            'SourceRoutingConfig': _ROUTED,
            'TargetRoutingConfig': [{'DeploymentId': _NEXT, 'Weight': 100}],
        }
        self.deployments = {_LIVE: None, _NEXT: 'value-of-key-2'}
        self.reported_ids = {_LIVE: _KEY_ID}
        rc, out, err = self.run_cmd(_globals('json'), status=None)
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            {
                i['ApiKeyId']: i.get('Deployed')
                for i in json.loads(out)['ApiKeys']
            },
            {_KEY_ID: True, _OTHER_ID: True},
        )
        self.assertEqual(err, '')


class TestRevokeFindsTheDeployedKeyById(_LiveKeyBase):
    """The guard refuses the key a deployment names by id, so a withheld
    value does not let the deployed key through."""

    COMMAND = PublishableKeyRevokeCommand

    def test_a_withheld_value_is_refused_through_the_reported_id(self):
        self.reported_ids = {_LIVE: _KEY_ID}
        self.masked(_LIVE)
        rc, _, err = self.run_cmd(id=_KEY_ID, yes=True)
        self.api.revoke_api_key.assert_not_called()
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--allow-deployed-key', err)
        self.assertIn('Nothing was revoked', err)
        self.assertNotIn('could not check', err)

    def test_another_key_is_revoked_with_no_warning_at_all(self):
        # The id settles which key is deployed, so a withheld value leaves
        # nothing unknown and the warning the fallback would print is gone.
        self.reported_ids = {_LIVE: _KEY_ID}
        self.masked(_LIVE)
        rc, out, err = self.run_cmd(id=_OTHER_ID, yes=True)
        self.assertEqual(rc, 0, err)
        self.api.revoke_api_key.assert_called_once_with(
            _BRANCH_ARN,
            _OTHER_ID,
        )
        self.assertIn(f'Revoked key {_OTHER_ID}', out)
        self.assertEqual(err, '')

    def test_an_already_revoked_key_the_id_names_is_not_refused(self):
        # RevokeApiKey is idempotent and an INACTIVE key is not what the
        # deployed app runs with, so the guard must not refuse it.
        self.reported_ids = {_LIVE: _KEY_ID}
        self.masked(_LIVE)
        self.keys[_KEY_ID] = ('value-of-key-1', 'INACTIVE')
        rc, _, err = self.run_cmd(id=_KEY_ID, yes=True)
        self.assertEqual(rc, 0, err)
        self.api.revoke_api_key.assert_called_once_with(_BRANCH_ARN, _KEY_ID)

    def test_allow_deployed_key_still_overrides_an_id_match(self):
        self.reported_ids = {_LIVE: _KEY_ID}
        self.masked(_LIVE)
        rc, out, err = self.run_cmd(
            id=_KEY_ID,
            yes=True,
            allow_deployed_key=True,
        )
        self.assertEqual(rc, 0, err)
        self.api.revoke_api_key.assert_called_once_with(_BRANCH_ARN, _KEY_ID)
        self.assertIn(f'Revoked key {_KEY_ID}', out)
        self.assertIn(_CONSEQUENCE, err)

    def test_an_unreadable_end_of_a_rollout_still_fails_open(self):
        # The id covers the end that reported it; the other end's key stays
        # unknown, so another key still warns and revokes.
        self.rollout = {
            'Status': 'IN_PROGRESS',
            'SourceRoutingConfig': _ROUTED,
            'TargetRoutingConfig': [{'DeploymentId': _NEXT, 'Weight': 100}],
        }
        self.deployments = {_LIVE: None, _NEXT: _NO_VARIABLES}
        self.reported_ids = {_LIVE: _KEY_ID}
        rc, _, err = self.run_cmd(id=_OTHER_ID, yes=True)
        self.assertEqual(rc, 0, err)
        self.api.revoke_api_key.assert_called_once_with(
            _BRANCH_ARN,
            _OTHER_ID,
        )
        self.assertIn('could not check', err)
        self.assertIn(f"deployment '{_NEXT}' has no recorded variables", err)


class TestRevokeGuardsTheDeployedKey(_LiveKeyBase):
    """Agents always pass --yes, so --yes alone
    must not revoke the key the deployed app runs with."""

    COMMAND = PublishableKeyRevokeCommand

    def test_revoke_of_the_deployed_key_is_refused_even_with_yes(self):
        rc, _, err = self.run_cmd(id=_KEY_ID, yes=True)
        self.api.revoke_api_key.assert_not_called()
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--allow-deployed-key', err)
        self.assertIn(_CONSEQUENCE, err)
        self.assertIn(
            'until the next successful deployment, which injects a new key',
            err,
        )
        self.assertIn('Nothing was revoked', err)
        self.assertNotIn('value-of-key', err)

    def test_allow_deployed_key_revokes_it_and_says_what_breaks(self):
        rc, out, err = self.run_cmd(
            id=_KEY_ID,
            yes=True,
            allow_deployed_key=True,
        )
        self.assertEqual(rc, 0, err)
        self.api.revoke_api_key.assert_called_once_with(_BRANCH_ARN, _KEY_ID)
        self.assertIn(f'Revoked key {_KEY_ID}', out)
        self.assertIn(_CONSEQUENCE, err)

    def test_revoking_another_key_is_unchanged(self):
        rc, out, err = self.run_cmd(id=_OTHER_ID, yes=True)
        self.assertEqual(rc, 0, err)
        self.api.revoke_api_key.assert_called_once_with(
            _BRANCH_ARN,
            _OTHER_ID,
        )
        self.assertIn(f'Revoked key {_OTHER_ID}', out)
        self.assertEqual(err, '')

    def test_a_deployed_key_already_revoked_is_not_refused(self):
        self.keys[_KEY_ID] = ('value-of-key-1', 'INACTIVE')
        rc, _, err = self.run_cmd(id=_KEY_ID, yes=True)
        self.assertEqual(rc, 0, err)
        self.api.revoke_api_key.assert_called_once_with(_BRANCH_ARN, _KEY_ID)

    def test_a_failed_lookup_warns_and_revokes(self):
        # Fail open: a read failure never blocks revoking a leaked key.
        self.api.get_deployment.side_effect = AmplifyError('throttled')
        rc, out, err = self.run_cmd(id=_KEY_ID, yes=True)
        self.assertEqual(rc, 0)
        self.api.revoke_api_key.assert_called_once_with(_BRANCH_ARN, _KEY_ID)
        self.assertIn('could not check', err)
        self.assertIn('throttled', err)
        self.assertIn(f'Revoked key {_KEY_ID}', out)

    def test_a_deployment_with_no_recorded_variables_warns_and_revokes(self):
        self.deployments[_LIVE] = _NO_VARIABLES
        rc, out, err = self.run_cmd(id=_KEY_ID, yes=True)
        self.assertEqual(rc, 0, err)
        self.api.revoke_api_key.assert_called_once_with(_BRANCH_ARN, _KEY_ID)
        self.assertIn('could not check', err)
        self.assertIn('no recorded variables', err)
        self.assertIn(f'Revoked key {_KEY_ID}', out)

    def test_an_unreadable_live_deployment_does_not_hide_a_deployed_key(self):
        # During a rollout, one end cannot be read and the other injects
        # the key: the key is known to be deployed, so it is refused.
        for end in (_LIVE, _NEXT):
            for kind, unreadable in self.UNREADABLE:
                with self.subTest(unreadable_end=end, kind=kind):
                    self.roll_out_with_an_unreadable_end(end, unreadable)
                    rc, _, err = self.run_cmd(id=_KEY_ID, yes=True)
                    self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC, err)
                    self.assertIn('--allow-deployed-key', err)
        self.api.revoke_api_key.assert_not_called()

    def test_an_unreadable_live_deployment_warns_for_another_key(self):
        # A key the readable end does not inject may be the unreadable
        # end's: unknown, so warn and revoke (fail open).
        self.roll_out_with_an_unreadable_end(_NEXT, _NO_VARIABLES)
        rc, _, err = self.run_cmd(id=_OTHER_ID, yes=True)
        self.assertEqual(rc, 0, err)
        self.api.revoke_api_key.assert_called_once_with(
            _BRANCH_ARN,
            _OTHER_ID,
        )
        self.assertIn('could not check', err)
        self.assertIn(f"deployment '{_NEXT}' has no recorded variables", err)

    def test_branch_arn_of_the_deployed_key_is_refused(self):
        # The ARN's app and environment are not the --app/--env
        # fallbacks: only the ARN leads the check to the live deployment.
        self.live_env = ('otherapp', 'prod')
        rc, _, err = self.run_cmd(
            id=_KEY_ID,
            yes=True,
            branch_arn=_PROD_BRANCH_ARN,
        )
        self.api.revoke_api_key.assert_not_called()
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--allow-deployed-key', err)
        self.api.get_environment_alias.assert_called_once_with(
            'otherapp',
            'prod',
        )

    def test_a_branch_arn_that_names_no_environment_warns_and_revokes(self):
        rc, _, err = self.run_cmd(id=_KEY_ID, yes=True, branch_arn='main')
        self.assertEqual(rc, 0, err)
        self.api.revoke_api_key.assert_called_once_with('main', _KEY_ID)
        self.assertIn('not checked', err)
        self.api.get_environment_alias.assert_not_called()

    def test_the_prompt_names_the_consequence(self):
        with (
            patch.dict('os.environ', {}, clear=False) as env,
            patch('builtins.input', return_value='y'),
        ):
            env.pop('CI', None)
            rc, _, err = self.run_cmd(
                id=_OTHER_ID,
                yes=False,
            )
        self.assertEqual(rc, 0, err)
        prompt = err.split('[y/N]')[0]
        self.assertIn(_CONSEQUENCE, prompt)
        self.assertIn(
            'until the next successful deployment, which injects a new key',
            prompt,
        )

    def test_a_declined_prompt_reads_nothing(self):
        with (
            patch.dict('os.environ', {}, clear=False) as env,
            patch('builtins.input', return_value='n'),
        ):
            env.pop('CI', None)
            rc, out, _ = self.run_cmd(id=_KEY_ID, yes=False)
        self.assertEqual(rc, 0)
        self.assertIn('was not revoked', out)
        self.api.list_branches.assert_not_called()
        self.api.get_environment_alias.assert_not_called()
        self.api.get_api_key.assert_not_called()


class TestDeployedKeyCheckOverTheWire(unittest.TestCase):
    """The deployed-key check's calls, over a ``Stubber`` (params checked
    against the vendored model): ListBranches, then the alias the
    environment serves, its deployment, and the key's value."""

    def setUp(self):
        self.api, self.stubber = _stubbed_api(self)
        _patch_key_leaf(self, self.api)
        self.stubber.add_response(
            'list_branches',
            {'Branches': [_BRANCH]},
            self._ENV,
        )

    _ENV = {'AppName': 'myapp', 'EnvironmentName': 'preview'}

    def stub_keys(self):
        self.stubber.add_response(
            'list_api_keys',
            {'ApiKeys': [_ITEM]},
            {'BranchArn': _BRANCH_ARN},
        )

    def stub_check(self):
        """The check's calls: the environment's alias, its deployment
        (which injects ``_KEY_ID``'s value), then that key's value."""
        created = datetime.datetime(2026, 11, 1)
        alias = {
            'AliasName': 'preview',
            'Type': 'ENVIRONMENT',
            'AliasArn': _BRANCH_ARN.split('/branch/')[0] + '/alias/preview',
            'RoutingConfig': _ROUTED,
            'CreatedAt': created,
        }
        add = self.stubber.add_response
        add('list_aliases', {'Aliases': [alias]}, self._ENV)
        add('get_alias', alias, dict(self._ENV, AliasName='preview'))
        add(
            'get_deployment',
            {
                'AppName': 'myapp',
                'EnvironmentName': 'preview',
                'DeploymentId': _LIVE,
                'DeploymentArn': 'arn:x',
                'Status': 'SUCCEEDED',
                'CreatedAt': created,
                'EnvironmentVariables': [
                    {
                        'Key': 'AMPLIFY_BACKEND_PUBLISHABLE_KEY',
                        'Value': 'value-of-key-1',
                        'Type': 'PLAINTEXT',
                    }
                ],
            },
            dict(self._ENV, DeploymentId=_LIVE),
        )
        add(
            'get_api_key',
            dict(_ITEM, ApiKey='value-of-key-1'),
            {'BranchArn': _BRANCH_ARN, 'ApiKeyId': _KEY_ID},
        )

    def test_list(self):
        self.stub_keys()
        self.stub_check()
        rc, out, err = _run_leaf(
            PublishableKeyListCommand(MagicMock()),
            _key_args(status=None),
            _globals('json'),
        )
        self.assertEqual(rc, 0, err)
        self.assertIs(json.loads(out)['ApiKeys'][0].get('Deployed'), True)
        self.stubber.assert_no_pending_responses()

    def test_revoke_of_the_deployed_key(self):
        self.stub_check()
        # No revoke_api_key response is queued: a revoke would raise.
        rc, _, err = _run_leaf(
            PublishableKeyRevokeCommand(MagicMock()),
            _key_args(id=_KEY_ID, yes=True),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC, err)
        self.assertIn('--allow-deployed-key', err)
        self.stubber.assert_no_pending_responses()


class TestKeyTargeting(unittest.TestCase):
    def test_branch_arn_skips_app_resolution(self):
        api = MagicMock()
        api.list_api_keys.return_value = []
        root = 'awscli.customizations.amplifygen3.backend'
        with (
            patch(
                f'{root}.publishable_key.AmplifyApiClient', return_value=api
            ),
            patch(f'{root}.publishable_key.validate_aws_credentials'),
            patch(f'{root}.utils._resolve_app_or_exit') as resolve_app,
        ):
            rc, out, _ = _run_leaf(
                PublishableKeyListCommand(MagicMock()),
                _key_args(branch_arn=_BRANCH_ARN, status=None),
            )
        self.assertEqual(rc, 0)
        resolve_app.assert_not_called()
        api.list_branches.assert_not_called()
        api.list_api_keys.assert_called_once_with(
            _BRANCH_ARN,
            status=None,
        )
        self.assertIn(_BRANCH_ARN, out)


class TestKeyCommandsResolveTheEnvironmentsBranch(unittest.TestCase):
    """``--env`` alone: ListBranches, then the key call on that branch.

    A real client over a ``Stubber``, so both calls' params are checked
    against the vendored model.
    """

    def setUp(self):
        self.api, self.stubber = _stubbed_api(self)
        _patch_key_leaf(self, self.api)

    def _stub_branches(self):
        self.stubber.add_response(
            'list_branches',
            {'Branches': [_BRANCH]},
            {'AppName': 'myapp', 'EnvironmentName': 'preview'},
        )

    def test_list(self):
        self._stub_branches()
        self.stubber.add_response(
            'list_api_keys',
            {'ApiKeys': [_ITEM]},
            {'BranchArn': _BRANCH_ARN},
        )
        _stub_no_live_deployment(self.stubber)
        rc, out, _ = _run_leaf(
            PublishableKeyListCommand(MagicMock()),
            _key_args(status=None),
        )
        self.assertEqual(rc, 0)
        self.stubber.assert_no_pending_responses()
        self.assertIn("environment 'preview' of app 'myapp'", out)
        self.assertIn(_KEY_ID, out)

    def test_revoke(self):
        self._stub_branches()
        _stub_no_live_deployment(self.stubber)
        self.stubber.add_response(
            'revoke_api_key',
            {'ApiKeyId': _KEY_ID, 'Status': 'INACTIVE'},
            {'BranchArn': _BRANCH_ARN, 'ApiKeyId': _KEY_ID},
        )
        rc, out, _ = _run_leaf(
            PublishableKeyRevokeCommand(MagicMock()),
            _key_args(id=_KEY_ID, yes=True),
        )
        self.assertEqual(rc, 0)
        self.stubber.assert_no_pending_responses()
        self.assertIn(f'Revoked key {_KEY_ID}', out)


class TestPublishableKeyDispatch(unittest.TestCase):
    """``publishable-key`` is a pure group: it dispatches from argv[0]."""

    def _call(self, args):
        calls = []

        def record(name):
            def _run_main(cmd, parsed_args, parsed_globals):
                calls.append((name, parsed_args))
                return 0

            return _run_main

        session = Session()
        stderr = io.StringIO()
        with (
            patch.object(
                PublishableKeyListCommand, '_run_main', record('list')
            ),
            patch.object(
                PublishableKeyRevokeCommand, '_run_main', record('revoke')
            ),
            patch('sys.stderr', stderr),
        ):
            rc = PublishableKeyCommand(session)(args, _globals())
        return rc, calls, stderr.getvalue()

    def test_list_dispatches(self):
        rc, calls, _ = self._call(['list', '-e', 'prod'])
        self.assertEqual(rc, 0)
        self.assertEqual([c[0] for c in calls], ['list'])
        self.assertEqual(calls[0][1].env, 'prod')

    def test_revoke_takes_id(self):
        rc, calls, _ = self._call(['revoke', '--id', _KEY_ID, '--yes'])
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][1].id, _KEY_ID)
        self.assertTrue(calls[0][1].yes)
        self.assertFalse(calls[0][1].allow_deployed_key)

    def test_revoke_takes_allow_deployed_key(self):
        rc, calls, err = self._call(
            ['revoke', '--id', _KEY_ID, '--yes', '--allow-deployed-key'],
        )
        self.assertEqual(rc, 0, err)
        self.assertTrue(calls[0][1].allow_deployed_key)
