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
"""The endpoint a request goes to, with or without an endpoint override.

These tests run the real botocore client and read the request it would send,
before it is sent.
"""

import argparse
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from awscli.botocore.session import Session
from awscli.customizations.amplifygen3.api import AmplifyApiClient


class _Stop(Exception):
    """Raised from before-send, so no request leaves the process."""


def _sent_by(api):
    """(URL, signing region) of the request ``list_apps`` would send."""
    seen = {}

    def before_send(request, **_):
        authorization = request.headers.get('Authorization', b'')
        if isinstance(authorization, bytes):
            authorization = authorization.decode()
        scope = authorization.split('Credential=')[1].split(',')[0].split('/')
        seen['url'] = request.url
        seen['region'] = scope[2]
        seen['service'] = scope[3]
        raise _Stop()

    api._client.meta.events.register('before-send.*.*', before_send)
    try:
        api.list_apps()
    except _Stop:
        pass
    return seen


class _CleanEnvironment(unittest.TestCase):
    """No region, endpoint override or credentials from the machine running
    the tests: only what a test sets."""

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = {
            'HOME': home.name,
            'PATH': os.environ.get('PATH', ''),
            'AWS_ACCESS_KEY_ID': 'AKIATESTTESTTESTTEST',
            'AWS_SECRET_ACCESS_KEY': 'secret',
            'AWS_CONFIG_FILE': os.devnull,
            'AWS_SHARED_CREDENTIALS_FILE': os.devnull,
            'AWS_AMPLIFY_TELEMETRY': '0',
        }
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _api(self, region=None, endpoint_url=None, **env):
        os.environ.update(env)
        session = Session()
        # What the command line does for --region: it sets it on the session.
        if region:
            session.set_config_variable('region', region)
        return AmplifyApiClient(
            session,
            region_name=region,
            endpoint_url=endpoint_url,
            parsed_globals=argparse.Namespace(
                region=region,
                endpoint_url=endpoint_url,
            ),
        )


class TestEndpointOverrides(_CleanEnvironment):
    """An endpoint the user names wins over the standard one."""

    def test_endpoint_url_wins(self):
        sent = _sent_by(
            self._api(
                region='us-east-2',
                endpoint_url='https://flag.example.test/x',
            )
        )
        self.assertEqual(sent['url'], 'https://flag.example.test/x/apps')
        self.assertEqual(sent['region'], 'us-east-2')

    def test_the_service_environment_variable_names_the_endpoint(self):
        sent = _sent_by(
            self._api(
                region='eu-west-1',
                AWS_ENDPOINT_URL_AMPLIFYGEN3='https://env.example.test/stage',
            )
        )
        self.assertEqual(sent['url'], 'https://env.example.test/stage/apps')


class TestStandardEndpoint(_CleanEnvironment):
    """With no endpoint named, the request goes to the standard endpoint for
    the region in use."""

    def test_the_standard_endpoint_follows_the_region(self):
        sent = _sent_by(self._api(region='us-east-1'))
        self.assertEqual(
            sent['url'], 'https://amplifygen3.us-east-1.api.aws/apps'
        )

    def test_the_profile_services_section_names_the_endpoint(self):
        config = pathlib.Path(os.environ['HOME']) / 'config'
        config.write_text(
            '[default]\nservices = mine\n'
            '[services mine]\namplifygen3 =\n  endpoint_url = https://profile.example.test/x\n'
        )
        sent = _sent_by(
            self._api(region='us-east-1', AWS_CONFIG_FILE=str(config))
        )
        self.assertEqual(sent['url'], 'https://profile.example.test/x/apps')


if __name__ == '__main__':
    unittest.main()
