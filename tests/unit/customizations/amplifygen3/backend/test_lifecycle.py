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
"""Unit tests for ``aws amplifygen3 backend resume``."""

import io
import json
import unittest
from unittest.mock import MagicMock, patch

import jmespath

from awscli.customizations.amplifygen3.backend import (
    lifecycle as lifecycle_mod,
)
from awscli.customizations.amplifygen3.backend.lifecycle import (
    BackendResumeCommand,
)

_APP = 'my-app'


def _args(app=_APP, config=None):
    args = MagicMock()
    args.app = app
    args.config = config
    return args


def _globals(output=None, query=None):
    pg = MagicMock()
    pg.region = 'us-east-1'
    pg.endpoint_url = None
    pg.output = output
    pg.query = query
    pg.color = 'off'
    return pg


def _api(status='RESUMING'):
    api = MagicMock()
    response = {'ResponseMetadata': {'RequestId': 'r1'}}
    if status is not None:
        response['Status'] = status
    api.resume_backend.return_value = response
    return api


def _session():
    """A session mock whose ``output`` config resolves to a real format.

    The AWS CLI defaults ``output`` to ``json`` when nothing is
    configured. Left as a bare ``MagicMock`` the formatter lookup gets a
    mock for the format name and raises, which only bites the paths that
    reach ``write_structured`` without an explicit ``--output``.
    """
    session = MagicMock()
    session.get_config_variable.return_value = 'json'
    return session


def _run(api, args=None, globals_=None):
    """Run ``backend resume``; return ``(rc, stdout)``."""
    cmd = BackendResumeCommand(_session())
    out = io.StringIO()
    with (
        patch.object(lifecycle_mod, 'AmplifyApiClient', return_value=api),
        patch.object(lifecycle_mod, 'validate_aws_credentials'),
        patch('sys.stdout', out),
        patch('awscli.customizations.amplifygen3.base.TelemetryRecorder'),
    ):
        rc = cmd._run_main(args or _args(), globals_ or _globals())
    return rc, out.getvalue()


class TestResumeCall(unittest.TestCase):
    def test_calls_resume_backend_with_the_app_name(self):
        api = _api()
        rc, _ = _run(api)
        self.assertEqual(rc, 0)
        api.resume_backend.assert_called_once_with(_APP)

    def test_resolved_app_name_is_what_gets_sent(self):
        api = _api()
        _run(api, args=_args(app='other-app'))
        api.resume_backend.assert_called_once_with('other-app')


class TestResumeHumanOutput(unittest.TestCase):
    def test_resuming_status_is_reported(self):
        _, out = _run(_api('RESUMING'))
        self.assertIn(f"Resuming the backend of app '{_APP}'", out)
        self.assertIn('status: RESUMING', out)

    def test_resuming_points_at_app_get_for_ready(self):
        _, out = _run(_api('RESUMING'))
        self.assertIn(f'aws amplifygen3 app get --app {_APP}', out)
        self.assertIn('READY', out)

    def test_pausing_status_explains_the_queued_resume(self):
        """PAUSING reads like the wrong direction, so it is spelled out."""
        _, out = _run(_api('PAUSING'))
        self.assertIn('status: PAUSING', out)
        self.assertIn('A pause is still finishing', out)
        self.assertIn('the resume starts once it completes', out)

    def test_resuming_does_not_claim_a_pause_is_finishing(self):
        _, out = _run(_api('RESUMING'))
        self.assertNotIn('pause is still finishing', out)

    def test_missing_status_falls_back_to_resuming(self):
        """A response with no Status still reports the resume, not a blank."""
        _, out = _run(_api(status=None))
        self.assertIn('status: RESUMING', out)

    def test_output_never_claims_the_backend_is_back(self):
        # The call is asynchronous: saying READY here would be a lie.
        _, out = _run(_api('RESUMING'))
        self.assertNotIn('is ready', out.lower())
        self.assertNotIn('backend is back', out.lower())


class TestResumeStructuredOutput(unittest.TestCase):
    def test_json_output_carries_the_status(self):
        rc, out = _run(_api('RESUMING'), globals_=_globals(output='json'))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)['Status'], 'RESUMING')

    def test_json_output_strips_response_metadata(self):
        _, out = _run(_api(), globals_=_globals(output='json'))
        self.assertNotIn('ResponseMetadata', json.loads(out))

    def test_json_output_omits_the_human_banner(self):
        _, out = _run(_api(), globals_=_globals(output='json'))
        self.assertNotIn('Resuming the backend', out)

    def test_query_alone_selects_structured_output(self):
        # --query has meaning only against the payload, so it counts as a
        # structured read even with no --output.
        _, out = _run(
            _api(),
            globals_=_globals(query=jmespath.compile('Status')),
        )
        self.assertNotIn('Resuming the backend', out)
        self.assertIn('RESUMING', out)


class TestResumeErrors(unittest.TestCase):
    def test_service_error_propagates(self):
        """A non-PAUSED backend is the service's refusal, not ours.

        The leaf deliberately does not pre-check the status: it would
        duplicate a rule the service owns and go stale.
        """
        api = MagicMock()
        api.resume_backend.side_effect = RuntimeError('boom')
        with self.assertRaises(RuntimeError):
            _run(api)

    def test_credentials_are_validated_before_the_call(self):
        api = _api()
        cmd = BackendResumeCommand(_session())
        with (
            patch.object(lifecycle_mod, 'AmplifyApiClient', return_value=api),
            patch.object(
                lifecycle_mod, 'validate_aws_credentials'
            ) as validate,
            patch('sys.stdout', io.StringIO()),
            patch('awscli.customizations.amplifygen3.base.TelemetryRecorder'),
        ):
            cmd._run_main(_args(), _globals())
        validate.assert_called_once()


class TestResumeArgTable(unittest.TestCase):
    def test_takes_app_and_config_only(self):
        """No --env: the backend is an app-level resource."""
        table = BackendResumeCommand(MagicMock())._build_arg_table()
        self.assertIn('app', table)
        self.assertIn('config', table)
        self.assertNotIn('env', table)

    def test_description_says_there_is_no_pause(self):
        self.assertIn(
            'there is no pause command', BackendResumeCommand.DESCRIPTION
        )

    def test_description_does_not_say_a_storage_paused_backend_is_stuck(self):
        self.assertNotIn(
            'cannot be resumed at all', BackendResumeCommand.DESCRIPTION
        )

    def test_description_says_what_a_storage_paused_resume_depends_on(self):
        desc = ' '.join(BackendResumeCommand.DESCRIPTION.split())
        self.assertIn('can be resumed on a paid plan', desc)
        self.assertIn('Basic plan', desc)
        self.assertIn('``STORAGE_LIMIT_EXCEEDED``', desc)
