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
"""``deployment promote`` and ``rollback`` while a gradual rollout is in progress.

The service refuses the routing switch and names its own operation
(``CancelGradualRollout``); the CLI names ``aws amplifygen3 deployment abort``
instead. The service is faked at the HTTP layer, so the real client builds and
parses every request, the 400 included.
"""

import io
import json
import re
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.deploy import promote as promote_module
from awscli.customizations.amplifygen3.deploy import (
    rollback as rollback_module,
)
from awscli.customizations.amplifygen3.deploy.promote import (
    DeploymentPromoteCommand,
)
from awscli.customizations.amplifygen3.deploy.rollback import (
    DeploymentRollbackCommand,
)
from awscli.customizations.amplifygen3.exit_codes import SERVICE_VALIDATION_RC

_SERVICE_REFUSAL = (
    'Cannot update alias routing while a gradual rollout is in progress. '
    'Use CancelGradualRollout to stop the rollout first.'
)


class _Raw:
    def __init__(self, body):
        self.body = body

    def stream(self, *args, **kwargs):
        yield self.body


class _FakeService:
    """The amplifygen3 endpoints promote and rollback call, for env production.

    ``rollout`` is the alias's ``GradualRolloutState.Status`` on each
    ``GetAlias``, in turn (the last one repeats). ``refuse`` makes the
    routing write answer the service's 400.
    """

    def __init__(
        self,
        rollout=('IN_PROGRESS',),
        refuse=False,
        other_refusal=None,
        stage=None,
    ):
        self.rollout = list(rollout)
        # (CurrentStageIndex, [Weight, ...]) of the rollout, when it has one.
        self.stage = stage
        self.refuse = refuse
        self.other_refusal = other_refusal
        self.calls = []

    def _status(self):
        return (
            self.rollout.pop(0) if len(self.rollout) > 1 else self.rollout[0]
        )

    def __call__(self, request, **kwargs):
        from awscli.botocore.awsrequest import AWSResponse

        path = request.url.split('?')[0].split('.api.aws', 1)[1]
        self.calls.append((request.method, path))
        alias = {
            'AliasName': 'production',
            'Type': 'ENVIRONMENT',
            'Url': 'https://production-x--my-app.amplify.app',
            'RoutingConfig': [{'DeploymentId': 'dleader001', 'Weight': 100}],
        }
        status, headers, data = 200, {}, {}
        if request.method == 'PATCH':
            if self.refuse or self.other_refusal:
                status = 400
                headers = {
                    'x-amzn-errortype': 'ValidationException',
                    'x-amzn-requestid': 'req-refused',
                }
                data = {'message': self.other_refusal or _SERVICE_REFUSAL}
            else:
                data = {'GradualRolloutState': {}}
        elif re.fullmatch(
            r'/apps/my-app/environments/production/aliases', path
        ):
            data = {'Aliases': [alias]}
        elif re.fullmatch(
            r'/apps/my-app/environments/production/aliases/production', path
        ):
            state = self._status()
            rollout = {'Status': state} if state else None
            if rollout and self.stage:
                index, weights = self.stage
                rollout.update(
                    CurrentStageIndex=index,
                    Schedule=[
                        {'Weight': w, 'EffectiveAt': '2026-11-20T12:00:00Z'}
                        for w in weights
                    ],
                )
            data = dict(alias, GradualRolloutState=rollout)
            data = {k: v for k, v in data.items() if v is not None}
        elif re.fullmatch(
            r'/apps/my-app/environments/production/deployments/d\w+', path
        ):
            data = {
                'DeploymentId': path.rsplit('/', 1)[1],
                'EnvironmentName': 'production',
                'Status': 'SUCCEEDED',
            }
        elif re.fullmatch(
            r'/apps/my-app/environments/production/deployments', path
        ):
            data = {
                'Deployments': [
                    {
                        'DeploymentId': 'dleader001',
                        'Status': 'SUCCEEDED',
                        'CreatedAt': '2026-04-27T12:00:00Z',
                    },
                    {
                        'DeploymentId': 'dold000001',
                        'Status': 'SUCCEEDED',
                        'CreatedAt': '2026-04-25T12:00:00Z',
                    },
                ]
            }
        else:
            raise AssertionError(f'unexpected call {request.method} {path}')
        return AWSResponse(
            request.url,
            status,
            {'content-type': 'application/json', **headers},
            _Raw(json.dumps(data).encode()),
        )

    @property
    def routing_writes(self):
        return [c for c in self.calls if c[0] == 'PATCH']

    @property
    def alias_reads(self):
        return [
            c
            for c in self.calls
            if c[1].endswith('/aliases/production') and c[0] == 'GET'
        ]


def _args(**values):
    args = MagicMock()
    args.app = None
    args.config = 'amplify.jsonc'
    args.env = 'production'
    args.id = None
    for name, value in values.items():
        setattr(args, name, value)
    return args


def _globals(output=None):
    pg = MagicMock()
    pg.region = 'us-east-2'
    pg.endpoint_url = None
    pg.output = output
    pg.query = None
    pg.color = 'off'
    pg.cli_error_format = None
    return pg


def _run(command_cls, module, service, output=None, **args):
    from awscli.botocore.session import Session

    session = Session()
    session.set_credentials('AKIATEST', 'secret')
    api = AmplifyApiClient(session, region_name='us-east-2')
    api._client.meta.events.register('before-send.*.*', service)
    out, err = io.StringIO(), io.StringIO()
    with (
        patch.object(module, 'AmplifyApiClient', return_value=api),
        patch.object(module, 'validate_aws_credentials'),
        patch.object(module, 'resolve_app_name', return_value='my-app'),
        patch('sys.stdout', out),
        patch('sys.stderr', err),
    ):
        rc = command_cls(MagicMock())._run_main(
            _args(**args), _globals(output)
        )
    return rc, out.getvalue(), err.getvalue()


def _rollback(service, **kwargs):
    return _run(DeploymentRollbackCommand, rollback_module, service, **kwargs)


def _promote(service, **kwargs):
    kwargs.setdefault('id', 'dold000001')
    return _run(DeploymentPromoteCommand, promote_module, service, **kwargs)


class TestDuringARollout(unittest.TestCase):
    """Seen before the write: no routing change is attempted."""

    def _check(self, rc, err, service, action_words):
        self.assertEqual(rc, SERVICE_VALIDATION_RC)
        self.assertIn(
            "A gradual rollout is in progress in environment 'production'", err
        )
        self.assertIn("aws amplifygen3 deployment abort --env production", err)
        self.assertIn(action_words, err)
        self.assertNotIn('CancelGradualRollout', err)
        self.assertEqual(service.routing_writes, [])

    def test_rollback_points_to_deployment_abort(self):
        service = _FakeService(rollout=('IN_PROGRESS',))
        rc, _, err = _rollback(service)
        self._check(rc, err, service, 'To roll back now')

    def test_promote_points_to_deployment_abort(self):
        service = _FakeService(rollout=('IN_PROGRESS',))
        rc, _, err = _promote(service)
        self._check(rc, err, service, 'To promote now, first stop the rollout')

    def test_at_full_weight_abort_is_no_longer_offered(self):
        # The service refuses `abort` once the last stage (100%) has begun,
        # though the rollout is still in progress until it ends.
        for run, action in ((_rollback, 'roll back'), (_promote, 'promote')):
            with self.subTest(action=action):
                service = _FakeService(
                    rollout=('IN_PROGRESS',), stage=(1, [10, 100])
                )
                rc, _, err = run(service)
                self.assertEqual(rc, SERVICE_VALIDATION_RC)
                self.assertIn('can no longer be stopped', err)
                self.assertIn(f'then {action}', err)
                self.assertIn(
                    'aws amplifygen3 deployment get --env production', err
                )
                self.assertNotIn('deployment abort', err)

    def test_an_early_stage_still_offers_abort(self):
        service = _FakeService(rollout=('IN_PROGRESS',), stage=(0, [10, 100]))
        _, _, err = _rollback(service)
        self.assertIn('aws amplifygen3 deployment abort --env production', err)

    def test_rollback_reads_the_alias_once(self):
        service = _FakeService(rollout=('IN_PROGRESS',))
        _rollback(service)
        self.assertEqual(len(service.alias_reads), 1)

    def test_the_structured_error_names_the_case(self):
        service = _FakeService(rollout=('IN_PROGRESS',))
        cmd = DeploymentRollbackCommand(MagicMock())
        from awscli.botocore.session import Session

        session = Session()
        session.set_credentials('AKIATEST', 'secret')
        api = AmplifyApiClient(session, region_name='us-east-2')
        api._client.meta.events.register('before-send.*.*', service)
        err = io.StringIO()
        pg = _globals()
        pg.cli_error_format = 'json'
        with (
            patch.object(
                rollback_module, 'AmplifyApiClient', return_value=api
            ),
            patch.object(rollback_module, 'validate_aws_credentials'),
            patch.object(
                rollback_module, 'resolve_app_name', return_value='my-app'
            ),
            patch('sys.stdout', io.StringIO()),
            patch('sys.stderr', err),
        ):
            rc = cmd._run_main(_args(), pg)
        self.assertEqual(rc, SERVICE_VALIDATION_RC)
        error = json.loads(err.getvalue())
        payload = error.get('Error', error)
        self.assertEqual(payload['Code'], 'ROLLOUT_IN_PROGRESS')
        self.assertIn('deployment abort --env production', payload['Hint'])


class TestARolloutThatStartsJustBeforeTheWrite(unittest.TestCase):
    """The race: the alias read sees no rollout, and the service then refuses."""

    def test_rollback_rewords_the_services_refusal(self):
        service = _FakeService(rollout=(None, 'IN_PROGRESS'), refuse=True)
        rc, _, err = _rollback(service)
        self.assertEqual(rc, SERVICE_VALIDATION_RC)
        self.assertIn('aws amplifygen3 deployment abort --env production', err)
        self.assertNotIn('CancelGradualRollout', err)
        self.assertEqual(len(service.routing_writes), 1)

    def test_promote_rewords_the_services_refusal(self):
        service = _FakeService(rollout=(None, 'IN_PROGRESS'), refuse=True)
        rc, _, err = _promote(service)
        self.assertEqual(rc, SERVICE_VALIDATION_RC)
        self.assertIn('aws amplifygen3 deployment abort --env production', err)
        self.assertNotIn('CancelGradualRollout', err)

    def test_another_refusal_is_left_as_the_service_said_it(self):
        # With no rollout in progress on the second read, the refusal is
        # something else, and its own words are the ones that help.
        service = _FakeService(
            rollout=(None, None),
            other_refusal='Deployment dold000001 is not SUCCEEDED.',
        )
        rc, _, err = _promote(service)
        self.assertEqual(rc, SERVICE_VALIDATION_RC)
        self.assertIn('Deployment dold000001 is not SUCCEEDED.', err)
        self.assertNotIn('deployment abort', err)


class TestNoRolloutInProgress(unittest.TestCase):
    """A finished or stopped rollout, or none, does not get in the way."""

    def test_rollback_and_promote_go_through(self):
        for state in (None, 'COMPLETED', 'CANCELLED'):
            with self.subTest(state=state):
                service = _FakeService(rollout=(state,))
                rc, out, err = _rollback(service)
                self.assertEqual(rc, 0, err)
                self.assertEqual(len(service.routing_writes), 1)
                service = _FakeService(rollout=(state,))
                rc, out, err = _promote(service)
                self.assertEqual(rc, 0, err)
                self.assertEqual(len(service.routing_writes), 1)

    def test_an_alias_that_cannot_be_read_leaves_the_decision_to_the_service(
        self,
    ):
        service = _FakeService(rollout=(None,))
        with patch.object(
            AmplifyApiClient,
            'get_alias',
            side_effect=promote_module.AmplifyResourceNotFoundError('x'),
        ):
            rc, _, err = _promote(service)
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(service.routing_writes), 1)


if __name__ == '__main__':
    unittest.main()
