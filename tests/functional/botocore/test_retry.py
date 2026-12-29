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
import contextlib
import datetime
import io
import json

import botocore.endpoint
import pytest
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from botocore.credentials import _ResilientRefreshableCredentials
from botocore.exceptions import ClientError
from botocore.retries import standard
from urllib3.response import HTTPResponse

from tests import BaseSessionTest, ClientHTTPStubber, mock
from tests.functional.botocore import create_session
from tests.functional.botocore.useragent_helpers import (
    get_captured_ua_strings,
    parse_registered_feature_ids,
)

RETRY_MODES = ('standard', 'adaptive')


class BaseRetryTest(BaseSessionTest):
    def setUp(self):
        super().setUp()
        self.region = 'us-west-2'
        self.sleep_patch = mock.patch('time.sleep')
        self.sleep_patch.start()

    def tearDown(self):
        super().tearDown()
        self.sleep_patch.stop()

    @contextlib.contextmanager
    def assert_will_retry_n_times(
        self, client, num_retries, status=500, body=b'{}'
    ):
        num_responses = num_retries + 1
        if not isinstance(body, bytes):
            body = json.dumps(body).encode('utf-8')
        with ClientHTTPStubber(client) as http_stubber:
            for _ in range(num_responses):
                http_stubber.add_response(status=status, body=body)
            with self.assertRaisesRegex(
                ClientError, f'reached max retries: {num_retries}'
            ):
                yield
            self.assertEqual(len(http_stubber.requests), num_responses)

    def _get_feature_id_lists_from_retries(self, client):
        with ClientHTTPStubber(client) as http_stubber:
            # Add two failed responses followed by a success
            http_stubber.add_response(status=502, body=b'{}')
            http_stubber.add_response(status=502, body=b'{}')
            http_stubber.add_response(status=200, body=b'{}')
            client.list_tables()
        ua_strings = get_captured_ua_strings(http_stubber)
        return [
            parse_registered_feature_ids(ua_string) for ua_string in ua_strings
        ]

    def create_client_with_retry_config(
        self, service, retry_mode='standard', max_attempts=None
    ):
        retries = {'mode': retry_mode}
        if max_attempts is not None:
            retries['max_attempts'] = max_attempts
        client = self.session.create_client(
            service, self.region, config=Config(retries=retries)
        )
        return client

    def test_can_override_only_max_attempts(self):
        client = self.session.create_client(
            'dynamodb', self.region, config=Config(retries={'max_attempts': 2})
        )
        with self.assert_will_retry_n_times(client, 1):
            client.list_tables()

    def test_do_not_attempt_retries(self):
        client = self.create_client_with_retry_config(
            'dynamodb', max_attempts=1
        )
        with self.assert_will_retry_n_times(client, 0):
            client.list_tables()

    def test_setting_max_attempts_does_not_set_for_other_clients(self):
        # Make one client with max attempts configured.
        self.create_client_with_retry_config('dynamodb', max_attempts=1)

        # Make another client that has no custom retry configured.
        client = self.session.create_client('codecommit', self.region)
        # It should use the default max retries, which should be two retries
        # for this service.
        with self.assert_will_retry_n_times(client, 2):
            client.list_repositories()

    def test_set_max_attempts_on_session(self):
        self.session.set_default_client_config(
            Config(retries={'max_attempts': 2})
        )
        # Max attempts should be inherited from the session.
        client = self.session.create_client('codecommit', self.region)
        with self.assert_will_retry_n_times(client, 1):
            client.list_repositories()

    def test_can_clobber_max_attempts_on_session(self):
        self.session.set_default_client_config(
            Config(retries={'max_attempts': 5})
        )
        # Max attempts should override the session's configured max attempts.
        client = self.session.create_client(
            'codecommit',
            self.region,
            config=Config(retries={'max_attempts': 3}),
        )
        with self.assert_will_retry_n_times(client, 2):
            client.list_repositories()

    def test_standard_mode_has_default_3_attempts(self):
        client = self.create_client_with_retry_config(
            'codecommit', retry_mode='standard'
        )
        with self.assert_will_retry_n_times(client, 2):
            client.list_repositories()

    def test_standard_mode_dynamodb_has_default_4_attempts(self):
        client = self.create_client_with_retry_config(
            'dynamodb', retry_mode='standard'
        )
        with self.assert_will_retry_n_times(client, 3):
            client.list_tables()

    def test_standard_mode_can_configure_max_attempts(self):
        client = self.create_client_with_retry_config(
            'dynamodb', retry_mode='standard', max_attempts=5
        )
        with self.assert_will_retry_n_times(client, 4):
            client.list_tables()

    def test_no_retry_needed_standard_mode(self):
        client = self.create_client_with_retry_config(
            'dynamodb', retry_mode='standard'
        )
        with ClientHTTPStubber(client) as http_stubber:
            http_stubber.add_response(status=200, body=b'{}')
            client.list_tables()

    def test_standard_mode_retry_throttling_error(self):
        client = self.create_client_with_retry_config(
            'dynamodb', retry_mode='standard'
        )
        error_body = {"__type": "ThrottlingException", "message": "Error"}
        with self.assert_will_retry_n_times(
            client, 3, status=400, body=error_body
        ):
            client.list_tables()

    def test_standard_mode_retry_transient_error(self):
        client = self.create_client_with_retry_config(
            'dynamodb', retry_mode='standard'
        )
        with self.assert_will_retry_n_times(client, 3, status=502):
            client.list_tables()

    def test_default_mode_retries_429_with_empty_body(self):
        # A 429 with an empty body gets the error code "429", which
        # matches neither the throttling list nor the model, so the
        # status code is used.
        client = self.session.create_client('codecommit', self.region)
        with self.assert_will_retry_n_times(client, 2, status=429, body=b''):
            client.list_repositories()

    def test_standard_mode_retries_429_with_unknown_error_code(self):
        client = self.create_client_with_retry_config(
            'codecommit', retry_mode='standard'
        )
        error_body = {"__type": "NotAThrottlingError", "message": "Error"}
        with self.assert_will_retry_n_times(
            client, 2, status=429, body=error_body
        ):
            client.list_repositories()

    def test_adaptive_mode_retries_429_with_empty_body(self):
        client = self.create_client_with_retry_config(
            'codecommit', retry_mode='adaptive'
        )
        with self.assert_will_retry_n_times(client, 2, status=429, body=b''):
            client.list_repositories()

    def test_standard_mode_does_not_retry_modeled_error_on_429(self):
        # InvalidOrderException is modeled on ListRepositories without a
        # retryable trait, so the model wins over the 429 status code.
        client = self.create_client_with_retry_config(
            'codecommit', retry_mode='standard'
        )
        error_body = {"__type": "InvalidOrderException", "message": "Error"}
        with ClientHTTPStubber(client) as http_stubber:
            http_stubber.add_response(
                status=429, body=json.dumps(error_body).encode()
            )
            with self.assertRaises(ClientError):
                client.list_repositories()
            self.assertEqual(len(http_stubber.requests), 1)

    def test_can_exhaust_default_retry_quota(self):
        # Quota of 500 / 14 retry cost == 35 retry attempts (with 10 left).
        # 35 retry attempts / 3 retries per API call == 11 client calls,
        # which consumes 462 and leaves 38 in the quota.
        client = self.create_client_with_retry_config(
            'dynamodb', retry_mode='standard'
        )
        for _i in range(11):
            with self.assert_will_retry_n_times(client, 3, status=502):
                client.list_tables()
        # On the 12th call, the first two retries consume 28 of the
        # remaining 38. The third retry needs 14 but only 10 is left, so
        # we should see quota errors, which we can verify by looking at
        # the request metadata.
        with ClientHTTPStubber(client) as http_stubber:
            for _ in range(3):
                http_stubber.add_response(status=502, body=b'{}')
            with self.assertRaises(ClientError) as e:
                client.list_tables()
        self.assertTrue(
            e.exception.response['ResponseMetadata'].get('RetryQuotaReached')
        )

    def test_user_agent_has_standard_mode_feature_id_by_default(self):
        client = self.session.create_client('dynamodb', self.region)
        feature_lists = self._get_feature_id_lists_from_retries(client)
        # Confirm all requests register `'RETRY_MODE_STANDARD': 'E'`
        assert all('E' in feature_list for feature_list in feature_lists)

    def test_user_agent_has_standard_mode_feature_id(self):
        client = self.create_client_with_retry_config(
            'dynamodb', retry_mode='standard'
        )
        feature_lists = self._get_feature_id_lists_from_retries(client)
        # Confirm all requests register `'RETRY_MODE_STANDARD': 'E'`
        assert all('E' in feature_list for feature_list in feature_lists)

    def test_user_agent_has_adaptive_mode_feature_id(self):
        client = self.create_client_with_retry_config(
            'dynamodb', retry_mode='adaptive'
        )
        feature_lists = self._get_feature_id_lists_from_retries(client)
        # Confirm all requests register `'RETRY_MODE_ADAPTIVE': 'F'`
        assert all('F' in feature_list for feature_list in feature_lists)


class TestRetryHeader(BaseRetryTest):
    def _retry_headers_test_cases(self):
        responses = [
            [
                (500, {'Date': 'Sat, 01 Jun 2019 00:00:00 GMT'}),
                (500, {'Date': 'Sat, 01 Jun 2019 00:00:01 GMT'}),
                (200, {'Date': 'Sat, 01 Jun 2019 00:00:02 GMT'}),
            ],
            [
                (500, {'Date': 'Sat, 01 Jun 2019 00:10:03 GMT'}),
                (500, {'Date': 'Sat, 01 Jun 2019 00:10:09 GMT'}),
                (200, {'Date': 'Sat, 01 Jun 2019 00:10:15 GMT'}),
            ],
        ]

        # The first, third and seventh datetime values of each
        # utcnow_side_effects list are side_effect values for when
        # utcnow is called in SigV4 signing.
        utcnow_side_effects = [
            [
                datetime.datetime(2019, 6, 1, 0, 0, 0, 0),
                datetime.datetime(2019, 6, 1, 0, 0, 0, 0),
                datetime.datetime(2019, 6, 1, 0, 0, 1, 0),
                datetime.datetime(2019, 6, 1, 0, 0, 0, 0),
                datetime.datetime(2019, 6, 1, 0, 0, 1, 0),
                datetime.datetime(2019, 6, 1, 0, 0, 2, 0),
                datetime.datetime(2019, 6, 1, 0, 0, 0, 0),
            ],
            [
                datetime.datetime(2020, 6, 1, 0, 0, 0, 0),
                datetime.datetime(2019, 6, 1, 0, 0, 5, 0),
                datetime.datetime(2019, 6, 1, 0, 0, 6, 0),
                datetime.datetime(2019, 6, 1, 0, 0, 0, 0),
                datetime.datetime(2019, 6, 1, 0, 0, 11, 0),
                datetime.datetime(2019, 6, 1, 0, 0, 12, 0),
                datetime.datetime(2019, 6, 1, 0, 0, 0, 0),
            ],
        ]
        expected_headers = [
            [
                b'attempt=1; max=3',
                b'ttl=20190601T000011Z; attempt=2; max=3',
                b'ttl=20190601T000012Z; attempt=3; max=3',
            ],
            [
                b'attempt=1; max=3',
                b'ttl=20190601T001014Z; attempt=2; max=3',
                b'ttl=20190601T001020Z; attempt=3; max=3',
            ],
        ]
        test_cases = list(
            zip(responses, utcnow_side_effects, expected_headers)
        )
        return test_cases

    def _test_amz_sdk_request_header_with_test_case(
        self, responses, utcnow_side_effects, expected_headers, client_config
    ):
        datetime_patcher = mock.patch.object(
            botocore.endpoint.datetime,
            'datetime',
            mock.Mock(wraps=datetime.datetime),
        )
        mocked_datetime = datetime_patcher.start()
        mocked_datetime.utcnow.side_effect = utcnow_side_effects

        client = self.session.create_client(
            'dynamodb', self.region, config=client_config
        )
        with ClientHTTPStubber(client) as http_stubber:
            for response in responses:
                http_stubber.add_response(
                    headers=response[1], status=response[0], body=b'{}'
                )
            client.list_tables()
            amz_sdk_request_headers = [
                request.headers['amz-sdk-request']
                for request in http_stubber.requests
            ]
            self.assertListEqual(amz_sdk_request_headers, expected_headers)
        datetime_patcher.stop()

    def test_amz_sdk_request_header(self):
        test_cases = self._retry_headers_test_cases()
        for retry_mode in RETRY_MODES:
            retries_config = {'mode': retry_mode, 'max_attempts': 3}
            client_config = Config(read_timeout=10, retries=retries_config)
            for test_case in test_cases:
                self._test_amz_sdk_request_header_with_test_case(
                    *test_case, client_config=client_config
                )

    def test_amz_sdk_invocation_id_header_persists(self):
        for retry_mode in RETRY_MODES:
            client_config = Config(retries={'mode': retry_mode})
            client = self.session.create_client(
                'dynamodb', self.region, config=client_config
            )
            num_retries = 2
            with ClientHTTPStubber(client) as http_stubber:
                for _ in range(num_retries):
                    http_stubber.add_response(status=500)
                http_stubber.add_response(status=200)
                client.list_tables()
                amz_sdk_invocation_id_headers = [
                    request.headers['amz-sdk-invocation-id']
                    for request in http_stubber.requests
                ]
                self.assertEqual(
                    amz_sdk_invocation_id_headers[0],
                    amz_sdk_invocation_id_headers[1],
                )
                self.assertEqual(
                    amz_sdk_invocation_id_headers[1],
                    amz_sdk_invocation_id_headers[2],
                )

    def test_amz_sdk_invocation_id_header_unique_per_invocation(self):
        client = self.session.create_client('dynamodb', self.region)
        num_of_invocations = 2
        with ClientHTTPStubber(client) as http_stubber:
            for _ in range(num_of_invocations):
                http_stubber.add_response(status=500)
                http_stubber.add_response(status=200)
                client.list_tables()
            amz_sdk_invocation_id_headers = [
                request.headers['amz-sdk-invocation-id']
                for request in http_stubber.requests
            ]
            self.assertEqual(
                amz_sdk_invocation_id_headers[0],
                amz_sdk_invocation_id_headers[1],
            )
            self.assertEqual(
                amz_sdk_invocation_id_headers[2],
                amz_sdk_invocation_id_headers[3],
            )
            self.assertNotEqual(
                amz_sdk_invocation_id_headers[0],
                amz_sdk_invocation_id_headers[2],
            )


class TestMaxAttemptsInRequestHeader(BaseSessionTest):
    """The resolved max attempts must appear on the initial attempt.

    ``max`` is seeded into the request context at creation time, so the
    very first ``amz-sdk-request`` header carries it. Previously it only
    showed up from the second attempt onward.
    """

    def setUp(self):
        super().setUp()
        self.region = 'us-west-2'
        self.sleep_patch = mock.patch('time.sleep')
        self.sleep_patch.start()

    def tearDown(self):
        super().tearDown()
        self.sleep_patch.stop()

    def _sdk_request_headers(self, client_config, responses):
        client = self.session.create_client(
            'dynamodb', self.region, config=client_config
        )
        with ClientHTTPStubber(client) as http_stubber:
            for status in responses:
                http_stubber.add_response(status=status, body=b'{}')
            client.list_tables()
            return [
                r.headers['amz-sdk-request'] for r in http_stubber.requests
            ]

    def test_max_present_on_initial_attempt(self):
        for retry_mode in RETRY_MODES:
            config = Config(retries={'mode': retry_mode, 'max_attempts': 3})
            headers = self._sdk_request_headers(config, [200])
            self.assertEqual(headers, [b'attempt=1; max=3'])

    def test_max_consistent_across_retries(self):
        for retry_mode in RETRY_MODES:
            config = Config(retries={'mode': retry_mode, 'max_attempts': 3})
            headers = self._sdk_request_headers(config, [500, 500, 200])
            self.assertEqual(len(headers), 3)
            for header in headers:
                self.assertIn(b'max=3', header)

    def test_service_specific_max_attempts(self):
        # DynamoDB overrides the default of 3.
        config = Config(retries={'mode': 'standard'})
        headers = self._sdk_request_headers(config, [200])
        self.assertEqual(headers, [b'attempt=1; max=4'])

    def test_seeder_adds_max_to_existing_context(self):
        request = AWSRequest()
        request.context['retries'] = {'invocation-id': 'abc-123'}
        standard.MaxAttemptsSeeder(3).seed_max_attempts(request)
        self.assertEqual(
            request.context['retries'], {'invocation-id': 'abc-123', 'max': 3}
        )

    def test_seeder_skips_request_without_retries_context(self):
        # The endpoint creates the context before ``request-created``; a
        # request without one did not come from the endpoint.
        request = AWSRequest()
        standard.MaxAttemptsSeeder(3).seed_max_attempts(request)
        self.assertNotIn('retries', request.context)


class TestInvalidCredentialRetry(BaseRetryTest):
    def create_client_with_resilient_credentials(
        self, retry_mode, total_max_attempts, service_name='dynamodb'
    ):
        now = datetime.datetime.now(datetime.timezone.utc)
        refresh_using = mock.Mock(
            return_value={
                'access_key': 'NEW-ACCESS',
                'secret_key': 'NEW-SECRET',
                'token': 'NEW-TOKEN',
                'expiry_time': (now + datetime.timedelta(hours=1)).isoformat(),
            }
        )
        credentials = _ResilientRefreshableCredentials(
            'OLD-ACCESS',
            'OLD-SECRET',
            'OLD-TOKEN',
            now + datetime.timedelta(hours=1),
            refresh_using,
            'iam-role',
        )
        credential_provider = mock.Mock()
        credential_provider.load_credentials.return_value = credentials
        session = create_session()
        session.register_component('credential_provider', credential_provider)
        client = session.create_client(
            service_name,
            self.region,
            config=Config(
                retries={
                    'mode': retry_mode,
                    'max_attempts': total_max_attempts,
                }
            ),
        )
        return client, credentials, refresh_using

    def assert_invalid_credential_error_refreshes_retry(
        self,
        error_code,
        status=400,
        service_name='dynamodb',
        operation_name='list_tables',
        operation_kwargs=None,
    ):
        for retry_mode in RETRY_MODES:
            client, _, refresh_using = (
                self.create_client_with_resilient_credentials(
                    retry_mode,
                    total_max_attempts=2,
                    service_name=service_name,
                )
            )
            if service_name == 'sts':
                error_body = (
                    f'<ErrorResponse><Error><Code>{error_code}</Code>'
                    '</Error></ErrorResponse>'
                ).encode()
                api_name = client.meta.method_to_api_mapping[operation_name]
                success_body = (
                    f'<{api_name}Response><{api_name}Result/>'
                    f'</{api_name}Response>'
                ).encode()
            else:
                error_body = json.dumps(
                    {'__type': error_code, 'message': 'invalid credentials'}
                ).encode()
                success_body = b'{"TableNames":[]}'
            with ClientHTTPStubber(client) as http_stubber:
                http_stubber.add_response(status=status, body=error_body)
                http_stubber.add_response(status=200, body=success_body)
                operation = getattr(client, operation_name)
                response = operation(**(operation_kwargs or {}))

            self.assertEqual(response['ResponseMetadata']['RetryAttempts'], 1)
            self.assertEqual(refresh_using.call_count, 1)
            self.assertEqual(len(http_stubber.requests), 2)
            first_auth = http_stubber.requests[0].headers['Authorization']
            second_auth = http_stubber.requests[1].headers['Authorization']
            self.assertIn(b'Credential=OLD-ACCESS/', first_auth)
            self.assertIn(b'Credential=NEW-ACCESS/', second_auth)

    def test_expired_token_refreshes_and_resigns_retry(self):
        self.assert_invalid_credential_error_refreshes_retry('ExpiredToken')

    def test_expired_token_refreshes_and_resigns_retry_on_403(self):
        self.assert_invalid_credential_error_refreshes_retry(
            'ExpiredToken', status=403
        )

    def test_expired_token_exception_refreshes_and_resigns_retry(self):
        self.assert_invalid_credential_error_refreshes_retry(
            'ExpiredTokenException'
        )

    def test_expired_token_exception_refreshes_and_resigns_retry_on_403(self):
        self.assert_invalid_credential_error_refreshes_retry(
            'ExpiredTokenException', status=403
        )

    def test_modeled_expired_token_exception_does_not_retry_or_invalidate(
        self,
    ):
        for retry_mode in RETRY_MODES:
            client, credentials, refresh_using = (
                self.create_client_with_resilient_credentials(
                    retry_mode, total_max_attempts=2, service_name='sts'
                )
            )
            with ClientHTTPStubber(client) as http_stubber:
                http_stubber.add_response(
                    status=403,
                    body=(
                        b'<ErrorResponse><Error><Code>ExpiredTokenException'
                        b'</Code></Error></ErrorResponse>'
                    ),
                )
                with self.assertRaisesRegex(
                    ClientError, 'ExpiredTokenException'
                ):
                    client.assume_role(
                        RoleArn='arn:aws:iam::123456789012:role/test',
                        RoleSessionName='test-session',
                    )

            self.assertEqual(len(http_stubber.requests), 1)
            refresh_using.assert_not_called()
            self.assertFalse(credentials.refresh_needed())

    def test_unmodeled_operation_in_same_service_refreshes_and_resigns_retry(
        self,
    ):
        self.assert_invalid_credential_error_refreshes_retry(
            'ExpiredTokenException',
            status=403,
            service_name='sts',
            operation_name='get_caller_identity',
        )

    def test_expired_token_on_modeled_operation_refreshes_and_resigns_retry(
        self,
    ):
        self.assert_invalid_credential_error_refreshes_retry(
            'ExpiredToken',
            status=403,
            service_name='sts',
            operation_name='assume_role',
            operation_kwargs={
                'RoleArn': 'arn:aws:iam::123456789012:role/test',
                'RoleSessionName': 'test-session',
            },
        )

    def test_invalid_token_does_not_retry_or_invalidate(self):
        for retry_mode in RETRY_MODES:
            client, credentials, refresh_using = (
                self.create_client_with_resilient_credentials(
                    retry_mode, total_max_attempts=2
                )
            )
            with ClientHTTPStubber(client) as http_stubber:
                http_stubber.add_response(
                    status=400,
                    body=b'{"__type":"InvalidToken","message":"invalid"}',
                )
                with self.assertRaises(ClientError):
                    client.list_tables()

            self.assertEqual(len(http_stubber.requests), 1)
            refresh_using.assert_not_called()
            self.assertFalse(credentials.refresh_needed())

    def test_max_attempts_prevents_retry_but_not_invalidation(self):
        for retry_mode in RETRY_MODES:
            client, credentials, refresh_using = (
                self.create_client_with_resilient_credentials(
                    retry_mode, total_max_attempts=1
                )
            )
            with ClientHTTPStubber(client) as http_stubber:
                http_stubber.add_response(
                    status=403,
                    body=b'{"__type":"ExpiredTokenException","message":"expired"}',
                )
                with self.assertRaises(ClientError):
                    client.list_tables()

            self.assertEqual(len(http_stubber.requests), 1)
            refresh_using.assert_not_called()
            self.assertTrue(credentials.refresh_needed())

    def test_modeled_string_error_member_is_returned(self):
        # redshift-data DescribeStatement models a top-level "Error" string
        # member that isn't the error structure.
        for retry_mode in RETRY_MODES:
            client, credentials, refresh_using = (
                self.create_client_with_resilient_credentials(
                    retry_mode,
                    total_max_attempts=2,
                    service_name='redshift-data',
                )
            )
            body = {
                'Id': 'statement-1',
                'Status': 'FAILED',
                'Error': 'ERROR: column "nme" does not exist',
            }
            with ClientHTTPStubber(client) as http_stubber:
                http_stubber.add_response(
                    status=200, body=json.dumps(body).encode()
                )
                response = client.describe_statement(Id='statement-1')

            self.assertEqual(response['Status'], 'FAILED')
            self.assertEqual(response['Error'], body['Error'])
            self.assertEqual(len(http_stubber.requests), 1)
            refresh_using.assert_not_called()
            self.assertFalse(credentials.refresh_needed())


LIST_TABLES_BODY = b'{"TableNames": ["foo"]}'


@pytest.mark.parametrize(
    'truncated_body',
    [
        pytest.param(b'', id='connection-dropped-before-body'),
        pytest.param(LIST_TABLES_BODY[:10], id='connection-dropped-mid-body'),
    ],
)
def test_retries_truncated_non_streaming_body(truncated_body):
    bodies = [truncated_body, LIST_TABLES_BODY]
    urlopen_calls = []

    def urlopen(**kwargs):
        urlopen_calls.append(kwargs)
        # Both responses advertise the full length, so the first one is
        # short. The real urllib3 response decides whether that is an error.
        return HTTPResponse(
            body=io.BytesIO(bodies.pop(0)),
            headers={'Content-Length': str(len(LIST_TABLES_BODY))},
            status=200,
            preload_content=False,
            decode_content=False,
            enforce_content_length=kwargs['enforce_content_length'],
        )

    with mock.patch('botocore.httpsession.PoolManager') as pool_manager:
        connection = pool_manager.return_value.connection_from_url.return_value
        connection.urlopen.side_effect = urlopen
        # The client creates its pool manager on construction, so it has to
        # be created inside the patch.
        client = create_session().create_client(
            'dynamodb',
            'us-west-2',
            aws_access_key_id='foo',
            aws_secret_access_key='bar',
            config=Config(retries={'mode': 'standard'}),
        )
        with mock.patch('time.sleep'):
            response = client.list_tables()

    assert response['TableNames'] == ['foo']
    assert response['ResponseMetadata']['RetryAttempts'] == 1
    assert len(urlopen_calls) == 2
