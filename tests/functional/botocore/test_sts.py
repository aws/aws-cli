# Copyright 2017 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
import re
from datetime import datetime

import pytest
from botocore.config import Config
from botocore.exceptions import NoRegionError
from botocore.stub import Stubber

from tests import (
    BaseSessionTest,
    ClientHTTPStubber,
    assert_url_equal,
    create_session,
    mock,
)

_V4_SIGNING_REGION_REGEX = re.compile(
    r'AWS4-HMAC-SHA256 ' r'Credential=\w+/\d+/(?P<signing_region>[a-z0-9-]+)/'
)


class TestSTSPresignedUrl(BaseSessionTest):
    def setUp(self):
        super().setUp()
        self.client = self.session.create_client('sts', 'us-west-2')
        # Makes sure that no requests will go through
        self.stubber = Stubber(self.client)
        self.stubber.activate()

    def test_presigned_url_contains_no_content_type(self):
        timestamp = datetime(2017, 3, 22, 0, 0)
        with mock.patch('botocore.auth.datetime') as _datetime:
            _datetime.datetime.utcnow.return_value = timestamp
            url = self.client.generate_presigned_url('get_caller_identity', {})

        # There should be no 'content-type' in x-amz-signedheaders
        expected_url = (
            'https://sts.us-west-2.amazonaws.com/?Action=GetCallerIdentity&'
            'Version=2011-06-15&X-Amz-Algorithm=AWS4-HMAC-SHA256&'
            'X-Amz-Credential=access_key%2F20170322%2Fus-west-2%2Fsts%2F'
            'aws4_request&X-Amz-Date=20170322T000000Z&X-Amz-Expires=3600&'
            'X-Amz-SignedHeaders=host&X-Amz-Signature=6544a55c35d587a56d10'
            '41de1abf443791f63be1f75f555ca11b609879cd2020'
        )
        assert_url_equal(url, expected_url)


class TestSTSEndpoints(BaseSessionTest):
    def create_sts_client(
        self, region, endpoint_url=None, use_ssl=True, config=None
    ):
        return self.session.create_client(
            'sts',
            region_name=region,
            endpoint_url=endpoint_url,
            use_ssl=use_ssl,
            config=config,
        )

    def set_sts_regional_for_config_file(self, fileobj, config_val):
        fileobj.write('[default]\n' f'sts_regional_endpoints={config_val}\n')
        fileobj.flush()
        self.environ['AWS_CONFIG_FILE'] = fileobj.name

    def assert_request_sent(
        self, sts, expected_url, expected_signing_region=None
    ):
        body = (
            b'<GetCallerIdentityResponse>'
            b'  <GetCallerIdentityResult>'
            b'     <Arn>arn:aws:iam::123456789012:user/myuser</Arn>'
            b'     <UserId>UserID</UserId>'
            b'     <Account>123456789012</Account>'
            b'   </GetCallerIdentityResult>'
            b'   <ResponseMetadata>'
            b'     <RequestId>some-request</RequestId>'
            b'   </ResponseMetadata>'
            b'</GetCallerIdentityResponse>'
        )
        with ClientHTTPStubber(sts) as http_stubber:
            http_stubber.add_response(body=body)
            sts.get_caller_identity()
            captured_request = http_stubber.requests[0]
            self.assertEqual(captured_request.url, expected_url)
            if expected_signing_region:
                self.assertEqual(
                    self._get_signing_region(captured_request),
                    expected_signing_region,
                )

    def _get_signing_region(self, request):
        authorization_val = request.headers['Authorization'].decode('utf-8')
        match = _V4_SIGNING_REGION_REGEX.match(authorization_val)
        return match.group('signing_region')

    def test_sts_standard_endpoint(self):
        sts = self.create_sts_client('us-west-2')
        self.assert_request_sent(
            sts,
            expected_url='https://sts.us-west-2.amazonaws.com/',
            expected_signing_region='us-west-2',
        )

    def test_fips_endpoint(self):
        sts = self.create_sts_client('us-west-2-fips')
        self.assert_request_sent(
            sts,
            expected_url='https://sts-fips.us-west-2.amazonaws.com/',
            expected_signing_region='us-west-2',
        )

    def test_dualstack_endpoint(self):
        dualstack_config = Config(use_dualstack_endpoint=True)
        sts = self.create_sts_client('us-west-2', config=dualstack_config)
        self.assert_request_sent(
            sts,
            expected_url='https://sts.us-west-2.api.aws/',
            expected_signing_region='us-west-2',
        )

    def test_nonaws_partition_region(self):
        sts = self.create_sts_client('cn-north-1')
        self.assert_request_sent(
            sts,
            expected_url='https://sts.cn-north-1.amazonaws.com.cn/',
            expected_signing_region='cn-north-1',
        )

    def test_global_region_with_regional_configured(self):
        sts = self.create_sts_client('aws-global')
        self.assert_request_sent(
            sts,
            expected_url='https://sts.amazonaws.com/',
            expected_signing_region='us-east-1',
        )

    def test_client_for_unknown_region(self):
        sts = self.create_sts_client('not-real')
        self.assert_request_sent(
            sts,
            expected_url='https://sts.not-real.amazonaws.com/',
            expected_signing_region='not-real',
        )


def test_assume_role_with_saml_no_region_custom_endpoint(patched_session):
    # When an endpoint_url and no region are given, AssumeRoleWithSAML should
    # resolve to the endpoint_url and succeed, not fail in endpoint resolution:
    # https://github.com/aws/aws-cli/issues/7455

    client = patched_session.create_client(
        'sts', region_name=None, endpoint_url="https://custom.endpoint.aws"
    )
    assert client.meta.region_name is None

    mock_response_body = b"""\
<AssumeRoleWithSAMLResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">
    <AssumeRoleWithSAMLResult></AssumeRoleWithSAMLResult>
</AssumeRoleWithSAMLResponse>
"""
    with ClientHTTPStubber(client) as http_stubber:
        http_stubber.add_response(body=mock_response_body)
        client.assume_role_with_saml(
            RoleArn='arn:aws:iam::123456789:role/RoleA',
            PrincipalArn='arn:aws:iam::123456789:role/RoleB',
            SAMLAssertion='xxxx',
        )
    captured_request = http_stubber.requests[0]
    assert captured_request.url == "https://custom.endpoint.aws/"


_GET_CALLER_IDENTITY_RESPONSE = (
    b'<GetCallerIdentityResponse>'
    b'  <GetCallerIdentityResult>'
    b'     <Arn>arn:aws:iam::123456789012:user/myuser</Arn>'
    b'     <UserId>UserID</UserId>'
    b'     <Account>123456789012</Account>'
    b'   </GetCallerIdentityResult>'
    b'</GetCallerIdentityResponse>'
)


class TestSTSGlobalEndpointFallback:
    FALLBACK_EVENT = 'global-endpoint-fallback.sts'

    @pytest.fixture(autouse=True)
    def clean_env(self, monkeypatch):
        # Settings exported in the developer's shell would change which
        # endpoint is resolved, so start every test without them.
        for name in (
            'AWS_STS_DISALLOW_GLOBAL_ENDPOINT',
            'AWS_ENDPOINT_URL',
            'AWS_ENDPOINT_URL_STS',
            'AWS_USE_FIPS_ENDPOINT',
            'AWS_USE_DUALSTACK_ENDPOINT',
            'AWS_IGNORE_CONFIGURED_ENDPOINT_URLS',
        ):
            monkeypatch.delenv(name, raising=False)

    def record_fallbacks(self, session):
        hostnames = []

        def record(hostname, **kwargs):
            hostnames.append(hostname)

        session.register(self.FALLBACK_EVENT, record)
        return hostnames

    def send_get_caller_identity(self, sts):
        with ClientHTTPStubber(sts) as http_stubber:
            http_stubber.add_response(body=_GET_CALLER_IDENTITY_RESPONSE)
            sts.get_caller_identity()
        return http_stubber.requests[0]

    def test_no_region_falls_back_to_global_endpoint(self, patched_session):
        fallbacks = self.record_fallbacks(patched_session)
        sts = patched_session.create_client('sts')
        request = self.send_get_caller_identity(sts)
        assert request.url == 'https://sts.amazonaws.com/'
        assert fallbacks == ['sts.amazonaws.com']

    @pytest.mark.parametrize(
        'env_var, expected_hostname',
        [
            ('AWS_USE_FIPS_ENDPOINT', 'sts-fips.aws-global.amazonaws.com'),
            ('AWS_USE_DUALSTACK_ENDPOINT', 'sts.aws-global.api.aws'),
        ],
    )
    def test_event_names_resolved_global_hostname(
        self, patched_session, monkeypatch, env_var, expected_hostname
    ):
        monkeypatch.setenv(env_var, 'true')
        fallbacks = self.record_fallbacks(patched_session)
        sts = patched_session.create_client('sts')
        assert sts.meta.endpoint_url == f'https://{expected_hostname}'
        assert fallbacks == [expected_hostname]

    @pytest.mark.parametrize('env_value', ['true', 'TRUE'])
    def test_env_var_disallows_global_endpoint(
        self, patched_session, monkeypatch, env_value
    ):
        monkeypatch.setenv('AWS_STS_DISALLOW_GLOBAL_ENDPOINT', env_value)
        fallbacks = self.record_fallbacks(patched_session)
        with pytest.raises(NoRegionError):
            patched_session.create_client('sts')
        assert fallbacks == []

    def test_config_file_disallows_global_endpoint(
        self, monkeypatch, tmp_path
    ):
        config_file = tmp_path / 'config'
        config_file.write_text(
            '[default]\nsts_disallow_global_endpoint = true\n'
        )
        monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'access_key')
        monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'secret_key')
        monkeypatch.setenv('AWS_CONFIG_FILE', str(config_file))
        monkeypatch.delenv('AWS_PROFILE', raising=False)
        monkeypatch.delenv('AWS_DEFAULT_REGION', raising=False)
        monkeypatch.delenv('AWS_REGION', raising=False)
        session = create_session()
        with pytest.raises(NoRegionError):
            session.create_client('sts')

    @pytest.mark.parametrize('disallow_global_endpoint', ['true', 'false'])
    def test_region_set_uses_regional_endpoint(
        self, patched_session, monkeypatch, disallow_global_endpoint
    ):
        monkeypatch.setenv(
            'AWS_STS_DISALLOW_GLOBAL_ENDPOINT', disallow_global_endpoint
        )
        fallbacks = self.record_fallbacks(patched_session)
        sts = patched_session.create_client('sts', region_name='us-west-2')
        request = self.send_get_caller_identity(sts)
        assert request.url == 'https://sts.us-west-2.amazonaws.com/'
        assert fallbacks == []

    @pytest.mark.parametrize('disallow_global_endpoint', ['true', 'false'])
    def test_explicit_global_region_is_allowed(
        self, patched_session, monkeypatch, disallow_global_endpoint
    ):
        monkeypatch.setenv(
            'AWS_STS_DISALLOW_GLOBAL_ENDPOINT', disallow_global_endpoint
        )
        fallbacks = self.record_fallbacks(patched_session)
        sts = patched_session.create_client('sts', region_name='aws-global')
        request = self.send_get_caller_identity(sts)
        assert request.url == 'https://sts.amazonaws.com/'
        assert fallbacks == []

    @pytest.mark.parametrize('disallow_global_endpoint', ['true', 'false'])
    def test_explicit_endpoint_url_is_allowed(
        self, patched_session, monkeypatch, disallow_global_endpoint
    ):
        monkeypatch.setenv(
            'AWS_STS_DISALLOW_GLOBAL_ENDPOINT', disallow_global_endpoint
        )
        fallbacks = self.record_fallbacks(patched_session)
        sts = patched_session.create_client(
            'sts', endpoint_url='https://custom.endpoint.aws'
        )
        assert sts.meta.endpoint_url == 'https://custom.endpoint.aws'
        assert fallbacks == []

    @pytest.mark.parametrize('disallow_global_endpoint', ['true', 'false'])
    def test_configured_endpoint_url_is_allowed(
        self, patched_session, monkeypatch, disallow_global_endpoint
    ):
        monkeypatch.setenv(
            'AWS_STS_DISALLOW_GLOBAL_ENDPOINT', disallow_global_endpoint
        )
        monkeypatch.setenv('AWS_ENDPOINT_URL_STS', 'https://custom.sts.aws')
        fallbacks = self.record_fallbacks(patched_session)
        sts = patched_session.create_client('sts')
        assert sts.meta.endpoint_url == 'https://custom.sts.aws'
        assert fallbacks == []

    def test_assume_role_credentials_disallow_global_endpoint(
        self, monkeypatch, tmp_path
    ):
        config_file = tmp_path / 'config'
        config_file.write_text(
            '[profile assume]\n'
            'role_arn = arn:aws:iam::123456789012:role/RoleA\n'
            'source_profile = source\n'
            '[profile source]\n'
            'aws_access_key_id = access_key\n'
            'aws_secret_access_key = secret_key\n'
        )
        monkeypatch.setenv('AWS_CONFIG_FILE', str(config_file))
        monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', 'no-exist-foo')
        monkeypatch.setenv('AWS_PROFILE', 'assume')
        monkeypatch.setenv('AWS_STS_DISALLOW_GLOBAL_ENDPOINT', 'true')
        for name in (
            'AWS_ACCESS_KEY_ID',
            'AWS_SECRET_ACCESS_KEY',
            'AWS_SESSION_TOKEN',
            'AWS_DEFAULT_REGION',
            'AWS_REGION',
        ):
            monkeypatch.delenv(name, raising=False)
        session = create_session()
        # Like the CLI, resolve credentials before any client is created
        # so the assume role STS client has no region.
        credentials = session.get_credentials()
        with pytest.raises(NoRegionError):
            credentials.get_frozen_credentials()
