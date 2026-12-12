# Copyright 2021 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import io
import threading
from concurrent.futures import Future

import pytest
from botocore.credentials import (
    Credentials,
    ReadOnlyCredentials,
    _ResilientRefreshableCredentials,
)
from botocore.exceptions import (
    ClientError,
    InvalidConfigError,
    InvalidRegionError,
    NoCredentialsError,
)
from botocore.model import OperationNotFoundError
from botocore.session import Session
from s3transfer.checksums import FullObjectChecksum
from s3transfer.constants import GB
from s3transfer.exceptions import TransferNotDoneError
from s3transfer.utils import CallArgs, OSUtils

from tests import HAS_CRT, FileCreator, mock, requires_crt, unittest

if HAS_CRT:
    import awscrt.auth
    import awscrt.exceptions
    import awscrt.s3
    import s3transfer.crt


requires_crt_pytest = pytest.mark.skipif(
    not HAS_CRT, reason="Test requires awscrt to be installed."
)


@pytest.fixture
def mock_crt_process_lock(monkeypatch):
    # The process lock is cached at the module layer whenever the
    # cross process lock is successfully acquired. This patch ensures that
    # test cases will start off with no previously cached process lock and
    # if a cross process is instantiated/acquired it will be the mock that
    # can be used for controlling lock behavior.
    monkeypatch.setattr('s3transfer.crt.CRT_S3_PROCESS_LOCK', None)
    with mock.patch('awscrt.s3.CrossProcessLock', spec=True) as mock_lock:
        yield mock_lock


@pytest.fixture
def mock_s3_crt_client():
    with mock.patch('s3transfer.crt.S3Client', spec=True) as mock_client:
        yield mock_client


@pytest.fixture
def mock_get_recommended_throughput_target_gbps():
    with mock.patch(
        's3transfer.crt.get_recommended_throughput_target_gbps'
    ) as mock_get_target_gbps:
        yield mock_get_target_gbps


class CustomFutureException(Exception):
    pass


@requires_crt_pytest
class TestCRTProcessLock:
    def test_acquire_crt_s3_process_lock(self, mock_crt_process_lock):
        lock = s3transfer.crt.acquire_crt_s3_process_lock('app-name')
        assert lock is s3transfer.crt.CRT_S3_PROCESS_LOCK
        assert lock is mock_crt_process_lock.return_value
        mock_crt_process_lock.assert_called_once_with('app-name')
        mock_crt_process_lock.return_value.acquire.assert_called_once_with()

    def test_unable_to_acquire_lock_returns_none(self, mock_crt_process_lock):
        mock_crt_process_lock.return_value.acquire.side_effect = RuntimeError
        assert s3transfer.crt.acquire_crt_s3_process_lock('app-name') is None
        assert s3transfer.crt.CRT_S3_PROCESS_LOCK is None
        mock_crt_process_lock.assert_called_once_with('app-name')
        mock_crt_process_lock.return_value.acquire.assert_called_once_with()

    def test_multiple_acquires_return_same_lock(self, mock_crt_process_lock):
        lock = s3transfer.crt.acquire_crt_s3_process_lock('app-name')
        assert s3transfer.crt.acquire_crt_s3_process_lock('app-name') is lock
        assert lock is s3transfer.crt.CRT_S3_PROCESS_LOCK

        # The process lock should have only been instantiated and acquired once
        mock_crt_process_lock.assert_called_once_with('app-name')
        mock_crt_process_lock.return_value.acquire.assert_called_once_with()


@requires_crt()
class TestBotocoreCRTRequestSerializer(unittest.TestCase):
    def setUp(self):
        self.region = 'us-west-2'
        self.session = Session()
        self.session.set_config_variable('region', self.region)
        self.request_serializer = s3transfer.crt.BotocoreCRTRequestSerializer(
            self.session
        )
        self.bucket = "test_bucket"
        self.key = "test_key"
        self.files = FileCreator()
        self.filename = self.files.create_file('myfile', 'my content')
        self.expected_path = "/" + self.bucket + "/" + self.key
        self.expected_host = f"s3.{self.region}.amazonaws.com"

    def tearDown(self):
        self.files.remove_all()

    def test_upload_request(self):
        callargs = CallArgs(
            bucket=self.bucket,
            key=self.key,
            fileobj=self.filename,
            extra_args={},
            subscribers=[],
        )
        coordinator = s3transfer.crt.CRTTransferCoordinator()
        future = s3transfer.crt.CRTTransferFuture(
            s3transfer.crt.CRTTransferMeta(call_args=callargs), coordinator
        )
        crt_request = self.request_serializer.serialize_http_request(
            "put_object", future
        )
        self.assertEqual("PUT", crt_request.method)
        self.assertEqual(self.expected_path, crt_request.path)
        self.assertEqual(self.expected_host, crt_request.headers.get("host"))
        self.assertIsNone(crt_request.headers.get("Authorization"))

    def test_download_request(self):
        callargs = CallArgs(
            bucket=self.bucket,
            key=self.key,
            fileobj=self.filename,
            extra_args={},
            subscribers=[],
        )
        coordinator = s3transfer.crt.CRTTransferCoordinator()
        future = s3transfer.crt.CRTTransferFuture(
            s3transfer.crt.CRTTransferMeta(call_args=callargs), coordinator
        )
        crt_request = self.request_serializer.serialize_http_request(
            "get_object", future
        )
        self.assertEqual("GET", crt_request.method)
        self.assertEqual(self.expected_path, crt_request.path)
        self.assertEqual(self.expected_host, crt_request.headers.get("host"))
        self.assertIsNone(crt_request.headers.get("Authorization"))
        # A GET has no body, so it is sent without a Content-Length header,
        # just as botocore sends it.
        self.assertIsNone(crt_request.headers.get("Content-Length"))
        self.assertIsNone(crt_request.body_stream)

    def test_delete_request(self):
        callargs = CallArgs(
            bucket=self.bucket, key=self.key, extra_args={}, subscribers=[]
        )
        coordinator = s3transfer.crt.CRTTransferCoordinator()
        future = s3transfer.crt.CRTTransferFuture(
            s3transfer.crt.CRTTransferMeta(call_args=callargs), coordinator
        )
        crt_request = self.request_serializer.serialize_http_request(
            "delete_object", future
        )
        self.assertEqual("DELETE", crt_request.method)
        self.assertEqual(self.expected_path, crt_request.path)
        self.assertEqual(self.expected_host, crt_request.headers.get("host"))
        self.assertIsNone(crt_request.headers.get("Authorization"))
        # Botocore sets a zero Content-Length on bodyless non-GET requests.
        self.assertEqual("0", crt_request.headers.get("Content-Length"))
        self.assertIsNone(crt_request.body_stream)

    def _create_crt_response_error(
        self, status_code, body, operation_name=None, headers=None
    ):
        if headers is None:
            headers = [
                ('x-amz-request-id', 'QSJHJJZR2EDYD4GQ'),
                (
                    'x-amz-id-2',
                    'xDbgdKdvYZTjgpOTzm7yNP2JPrOQl+eaQvUkFdOjdJoWkIC643fgHxdsHpUKvVAfjKf5F6otEYA=',
                ),
                ('Content-Type', 'application/xml'),
                ('Transfer-Encoding', 'chunked'),
                ('Date', 'Fri, 10 Nov 2023 23:22:47 GMT'),
                ('Server', 'AmazonS3'),
            ]
        return awscrt.s3.S3ResponseError(
            code=14343,
            name='AWS_ERROR_S3_INVALID_RESPONSE_STATUS',
            message='Invalid response status from request',
            status_code=status_code,
            headers=headers,
            body=body,
            operation_name=operation_name,
        )

    def _create_serializer_with_redirect_client(self):
        redirect_client = mock.Mock()
        client_factory = mock.Mock(return_value=redirect_client)
        serializer = s3transfer.crt.BotocoreCRTRequestSerializer(
            self.session,
            region_redirect_client_factory=client_factory,
        )
        return serializer, redirect_client, client_factory

    def test_translate_get_object_404(self):
        body = (
            b'<?xml version="1.0" encoding="UTF-8"?>\n<Error>'
            b'<Code>NoSuchKey</Code>'
            b'<Message>The specified key does not exist.</Message>'
            b'<Key>obviously-no-such-key.txt</Key>'
            b'<RequestId>SBJ7ZQY03N1WDW9T</RequestId>'
            b'<HostId>SomeHostId</HostId></Error>'
        )
        crt_exc = self._create_crt_response_error(404, body, 'GetObject')
        boto_err = self.request_serializer.translate_crt_exception(crt_exc)
        self.assertIsInstance(
            boto_err, self.session.create_client('s3').exceptions.NoSuchKey
        )

    def test_translate_head_object_404(self):
        # There's no body in a HEAD response, so we can't map it to a modeled S3 exception.
        # But it should still map to a botocore ClientError
        body = None
        crt_exc = self._create_crt_response_error(
            404, body, operation_name='HeadObject'
        )
        boto_err = self.request_serializer.translate_crt_exception(crt_exc)
        self.assertIsInstance(boto_err, ClientError)

    def test_translate_unknown_operation_404(self):
        body = None
        crt_exc = self._create_crt_response_error(404, body)
        boto_err = self.request_serializer.translate_crt_exception(crt_exc)
        self.assertIsInstance(boto_err, ClientError)

    def _serialize_get_object(self):
        callargs = CallArgs(
            bucket=self.bucket,
            key=self.key,
            fileobj=self.filename,
            extra_args={},
            subscribers=[],
        )
        coordinator = s3transfer.crt.CRTTransferCoordinator()
        future = s3transfer.crt.CRTTransferFuture(
            s3transfer.crt.CRTTransferMeta(call_args=callargs), coordinator
        )
        return self.request_serializer.serialize_http_request(
            "get_object", future
        )

    def test_cached_bucket_region_changes_serialized_endpoint(self):
        self.request_serializer.cache_bucket_region(
            self.bucket, 'eu-central-1'
        )
        with self.request_serializer.locked_bucket_region(
            self.bucket
        ) as region:
            self.assertEqual(region, 'eu-central-1')
            crt_request = self._serialize_get_object()

        self.assertEqual(
            crt_request.headers.get("host"),
            "s3.eu-central-1.amazonaws.com",
        )

    def test_is_redirect_error_for_permanent_redirect(self):
        error = self._create_crt_response_error(
            301,
            b'<Error><Code>PermanentRedirect</Code></Error>',
            operation_name='PutObject',
        )

        self.assertTrue(
            self.request_serializer.is_redirect_error('put_object', error)
        )

    def test_is_not_redirect_error_for_access_denied(self):
        error = self._create_crt_response_error(
            403,
            b'<Error><Code>AccessDenied</Code></Error>',
            operation_name='PutObject',
        )

        self.assertFalse(
            self.request_serializer.is_redirect_error('put_object', error)
        )

    def test_is_redirect_error_does_not_look_up_region(self):
        # This is decided on a CRT completion thread, so it must not make the
        # HeadBucket request that finding the region can fall back to.
        serializer, redirect_client, client_factory = (
            self._create_serializer_with_redirect_client()
        )
        # The fallback would work if it were used, so the assertions below
        # show that it is not reached rather than that it failed.
        redirect_client.head_bucket.return_value = {
            'ResponseMetadata': {
                'HTTPHeaders': {'x-amz-bucket-region': 'eu-central-1'}
            }
        }
        error = self._create_crt_response_error(
            301,
            b'<Error><Code>PermanentRedirect</Code></Error>',
            operation_name='PutObject',
        )

        self.assertTrue(serializer.is_redirect_error('put_object', error))
        client_factory.assert_not_called()
        redirect_client.head_bucket.assert_not_called()

    def test_locked_bucket_region_blocks_cache_updates(self):
        # Endpoint resolution reads the cache again while a request is being
        # serialized. If a region could be cached in between, the request
        # would be signed for one region and sent on a client for another.
        caching = threading.Event()
        cached = threading.Event()

        def cache_region():
            caching.set()
            self.request_serializer.cache_bucket_region(
                self.bucket, 'eu-central-1'
            )
            cached.set()

        writer = threading.Thread(target=cache_region, daemon=True)
        self.addCleanup(writer.join)
        with self.request_serializer.locked_bucket_region(self.bucket):
            writer.start()
            self.assertTrue(caching.wait(5))
            self.assertFalse(cached.wait(0.1))

        writer.join(5)
        self.assertEqual(
            self.request_serializer.get_cached_bucket_region(self.bucket),
            'eu-central-1',
        )

    def test_region_lookup_does_not_block_building_a_request(self):
        # A lookup can make a HeadBucket request, which may be slow or
        # retried, so it must not hold up requests being built.
        policy = s3transfer.crt.CRTS3RegionRedirectPolicy(
            self.request_serializer
        )
        lookup_started = threading.Event()
        release_lookup = threading.Event()
        built = threading.Event()

        def blocking_get_bucket_region(*args, **kwargs):
            lookup_started.set()
            release_lookup.wait(5)
            return 'eu-central-1'

        def build_request():
            with self.request_serializer.locked_bucket_region(self.bucket):
                pass
            built.set()

        with mock.patch.object(
            self.request_serializer,
            'get_bucket_region',
            blocking_get_bucket_region,
        ):
            # Daemons so that a regression leaving either thread blocked
            # fails this test rather than wedging the interpreter on exit.
            lookup = threading.Thread(
                target=policy.get_retry_region,
                args=(self.bucket, 'put_object', None),
                daemon=True,
            )
            lookup.start()
            builder = None
            try:
                self.assertTrue(lookup_started.wait(5))
                # Building runs on its own thread so that sharing a lock with
                # the lookup fails this test instead of hanging it.
                builder = threading.Thread(target=build_request, daemon=True)
                builder.start()
                self.assertTrue(built.wait(1))
            finally:
                # Released before joining, so a failure does not leave the
                # lookup and the builder blocked on each other.
                release_lookup.set()
                if builder is not None:
                    builder.join(5)
                lookup.join(5)

    def test_redirect_region_does_not_create_fallback_client(self):
        serializer, redirect_client, client_factory = (
            self._create_serializer_with_redirect_client()
        )
        error = self._create_crt_response_error(
            301,
            None,
            operation_name='GetObject',
            headers=[('x-amz-bucket-region', 'eu-central-1')],
        )

        region = serializer.get_bucket_region(self.bucket, 'get_object', error)

        self.assertEqual(region, 'eu-central-1')
        client_factory.assert_not_called()
        redirect_client.head_bucket.assert_not_called()

    def test_redirect_region_creates_fallback_client(self):
        serializer, redirect_client, client_factory = (
            self._create_serializer_with_redirect_client()
        )
        redirect_client.head_bucket.return_value = {
            'ResponseMetadata': {
                'HTTPHeaders': {'x-amz-bucket-region': 'eu-central-1'}
            }
        }
        error = self._create_crt_response_error(
            301,
            b'<Error><Code>PermanentRedirect</Code></Error>',
            operation_name='DeleteObject',
        )

        region = serializer.get_bucket_region(
            self.bucket, 'delete_object', error
        )

        self.assertEqual(region, 'eu-central-1')
        client_factory.assert_called_once_with()
        redirect_client.head_bucket.assert_called_once_with(Bucket=self.bucket)

    def test_redirect_region_rejects_invalid_region(self):
        error = self._create_crt_response_error(
            301,
            b'<Error><Code>PermanentRedirect</Code></Error>',
            operation_name='GetObject',
            headers=[('x-amz-bucket-region', 'invalid region!')],
        )
        with self.assertRaises(InvalidRegionError):
            self.request_serializer.get_bucket_region(
                self.bucket, 'get_object', error
            )

    def test_redirect_region_ignores_arn_bucket(self):
        error = self._create_crt_response_error(
            301,
            b'<Error><Code>PermanentRedirect</Code></Error>',
            operation_name='GetObject',
            headers=[('x-amz-bucket-region', 'eu-central-1')],
        )
        bucket = 'arn:aws:s3:us-west-2:123456789012:accesspoint/myendpoint'

        region = self.request_serializer.get_bucket_region(
            bucket, 'get_object', error
        )

        self.assertIsNone(region)


@requires_crt_pytest
class TestBotocoreCRTCredentialsWrapper:
    @pytest.fixture
    def botocore_credentials(self):
        return Credentials(
            access_key='access_key', secret_key='secret_key', token='token'
        )

    def assert_crt_credentials(
        self,
        crt_credentials,
        expected_access_key='access_key',
        expected_secret_key='secret_key',
        expected_token='token',
    ):
        assert crt_credentials.access_key_id == expected_access_key
        assert crt_credentials.secret_access_key == expected_secret_key
        assert crt_credentials.session_token == expected_token

    def test_fetch_crt_credentials_successfully(self, botocore_credentials):
        wrapper = s3transfer.crt.BotocoreCRTCredentialsWrapper(
            botocore_credentials
        )
        crt_credentials = wrapper()
        self.assert_crt_credentials(crt_credentials)

    def test_wrapper_does_not_cache_frozen_credentials(self):
        mock_credentials = mock.Mock(Credentials)
        mock_credentials.get_frozen_credentials.side_effect = [
            ReadOnlyCredentials('access_key_1', 'secret_key_1', 'token_1'),
            ReadOnlyCredentials('access_key_2', 'secret_key_2', 'token_2'),
        ]
        wrapper = s3transfer.crt.BotocoreCRTCredentialsWrapper(
            mock_credentials
        )

        crt_credentials_1 = wrapper()
        self.assert_crt_credentials(
            crt_credentials_1,
            expected_access_key='access_key_1',
            expected_secret_key='secret_key_1',
            expected_token='token_1',
        )

        crt_credentials_2 = wrapper()
        self.assert_crt_credentials(
            crt_credentials_2,
            expected_access_key='access_key_2',
            expected_secret_key='secret_key_2',
            expected_token='token_2',
        )

        assert mock_credentials.get_frozen_credentials.call_count == 2

    def test_raises_error_when_resolved_credentials_is_none(self):
        wrapper = s3transfer.crt.BotocoreCRTCredentialsWrapper(None)
        with pytest.raises(NoCredentialsError):
            wrapper()

    def test_to_crt_credentials_provider(self, botocore_credentials):
        wrapper = s3transfer.crt.BotocoreCRTCredentialsWrapper(
            botocore_credentials
        )
        crt_credentials_provider = wrapper.to_crt_credentials_provider()
        assert isinstance(
            crt_credentials_provider, awscrt.auth.AwsCredentialsProvider
        )
        get_credentials_future = crt_credentials_provider.get_credentials()
        crt_credentials = get_credentials_future.result()
        self.assert_crt_credentials(crt_credentials)

    def test_records_error_raised_after_sequence(self):
        error = NoCredentialsError()
        mock_credentials = mock.Mock(Credentials)
        mock_credentials.get_frozen_credentials.side_effect = error
        wrapper = s3transfer.crt.BotocoreCRTCredentialsWrapper(
            mock_credentials
        )
        sequence = wrapper.current_sequence()

        with pytest.raises(NoCredentialsError):
            wrapper()

        saved = wrapper.error_since(sequence)
        assert isinstance(saved, NoCredentialsError)
        assert str(saved) == str(error)

    def test_saved_error_keeps_error_details(self):
        error = ClientError(
            {'Error': {'Code': 'AccessDenied', 'Message': 'denied'}},
            'AssumeRole',
        )
        mock_credentials = mock.Mock(Credentials)
        mock_credentials.get_frozen_credentials.side_effect = error
        wrapper = s3transfer.crt.BotocoreCRTCredentialsWrapper(
            mock_credentials
        )
        sequence = wrapper.current_sequence()

        with pytest.raises(ClientError):
            wrapper()

        saved = wrapper.error_since(sequence)
        assert type(saved) is ClientError
        assert saved.response == error.response
        assert saved.operation_name == 'AssumeRole'

    def test_saved_error_does_not_keep_traceback(self):
        error = NoCredentialsError()
        mock_credentials = mock.Mock(Credentials)
        mock_credentials.get_frozen_credentials.side_effect = error
        wrapper = s3transfer.crt.BotocoreCRTCredentialsWrapper(
            mock_credentials
        )
        sequence = wrapper.current_sequence()

        with pytest.raises(NoCredentialsError) as excinfo:
            wrapper()

        # The original error is raised unchanged to the CRT.
        assert excinfo.value is error
        assert error.__traceback__ is not None
        saved = wrapper.error_since(sequence)
        assert saved is not error
        assert saved.__traceback__ is None

    def test_ignores_error_raised_before_sequence(self):
        mock_credentials = mock.Mock(Credentials)
        mock_credentials.get_frozen_credentials.side_effect = [
            NoCredentialsError(),
            ReadOnlyCredentials('access_key', 'secret_key', 'token'),
        ]
        wrapper = s3transfer.crt.BotocoreCRTCredentialsWrapper(
            mock_credentials
        )
        with pytest.raises(NoCredentialsError):
            wrapper()
        sequence = wrapper.current_sequence()

        wrapper()

        assert wrapper.error_since(sequence) is None

    def test_access_key_since_returns_unchanged_key(self):
        mock_credentials = mock.Mock(Credentials)
        mock_credentials.get_frozen_credentials.return_value = (
            ReadOnlyCredentials('access_key', 'secret_key', 'token')
        )
        wrapper = s3transfer.crt.BotocoreCRTCredentialsWrapper(
            mock_credentials
        )
        wrapper()
        sequence = wrapper.current_sequence()

        wrapper()

        assert wrapper.access_key_since(sequence) == 'access_key'

    def test_access_key_since_returns_first_key(self):
        wrapper = s3transfer.crt.BotocoreCRTCredentialsWrapper(
            Credentials('access_key', 'secret_key', 'token')
        )
        sequence = wrapper.current_sequence()

        wrapper()

        assert wrapper.access_key_since(sequence) == 'access_key'

    def test_access_key_since_is_unknown_when_key_changed(self):
        mock_credentials = mock.Mock(Credentials)
        mock_credentials.get_frozen_credentials.side_effect = [
            ReadOnlyCredentials('access_key_1', 'secret_key', 'token'),
            ReadOnlyCredentials('access_key_2', 'secret_key', 'token'),
        ]
        wrapper = s3transfer.crt.BotocoreCRTCredentialsWrapper(
            mock_credentials
        )
        wrapper()
        sequence = wrapper.current_sequence()

        wrapper()

        assert wrapper.access_key_since(sequence) is None

    def test_access_key_since_counts_calls_that_finish_after_sequence(self):
        # A call that started before the sequence but finishes after it,
        # with a new key, means the key changed after the sequence.
        refreshing = threading.Event()
        finish_refresh = threading.Event()

        def get_frozen_credentials():
            if threading.current_thread().name == 'refresh':
                refreshing.set()
                finish_refresh.wait()
                return ReadOnlyCredentials('new_key', 'secret_key', 'token')
            return ReadOnlyCredentials('old_key', 'secret_key', 'token')

        mock_credentials = mock.Mock(Credentials)
        mock_credentials.get_frozen_credentials.side_effect = (
            get_frozen_credentials
        )
        wrapper = s3transfer.crt.BotocoreCRTCredentialsWrapper(
            mock_credentials
        )
        refresh = threading.Thread(target=wrapper, name='refresh')
        refresh.start()
        refreshing.wait()
        sequence = wrapper.current_sequence()

        wrapper()
        finish_refresh.set()
        refresh.join()

        assert wrapper.access_key_since(sequence) is None

    def test_access_key_since_is_unknown_before_any_call(self):
        wrapper = s3transfer.crt.BotocoreCRTCredentialsWrapper(
            Credentials('access_key', 'secret_key', 'token')
        )

        assert wrapper.access_key_since(wrapper.current_sequence()) is None


@requires_crt_pytest
class TestCRTTransferCoordinatorCredentials:
    @pytest.fixture
    def mock_credentials(self):
        mock_credentials = mock.Mock(Credentials)
        mock_credentials.get_frozen_credentials.return_value = (
            ReadOnlyCredentials('access_key', 'secret_key', 'token')
        )
        return mock_credentials

    @pytest.fixture
    def wrapper(self, mock_credentials):
        return s3transfer.crt.BotocoreCRTCredentialsWrapper(mock_credentials)

    def _delegate_failure(self):
        return awscrt.exceptions.AwsCrtError(
            code=6153,
            name='AWS_AUTH_CREDENTIALS_PROVIDER_DELEGATE_FAILURE',
            message='Valid credentials could not be sourced',
        )

    def _expired_token_error(self):
        return ClientError(
            {'Error': {'Code': 'ExpiredToken', 'Message': 'expired'}},
            'GetObject',
        )

    def test_raises_credentials_error_for_delegate_failure(
        self, wrapper, mock_credentials
    ):
        coordinator = s3transfer.crt.CRTTransferCoordinator(
            credentials_wrapper=wrapper
        )
        error = NoCredentialsError()
        mock_credentials.get_frozen_credentials.side_effect = error
        with pytest.raises(NoCredentialsError):
            wrapper()
        crt_error = self._delegate_failure()

        with pytest.raises(NoCredentialsError) as excinfo:
            coordinator.handle_exception(crt_error)

        assert str(excinfo.value) == str(error)
        assert excinfo.value.__cause__ is crt_error

    def test_each_transfer_raises_its_own_credentials_error(
        self, wrapper, mock_credentials
    ):
        first = s3transfer.crt.CRTTransferCoordinator(
            credentials_wrapper=wrapper
        )
        second = s3transfer.crt.CRTTransferCoordinator(
            credentials_wrapper=wrapper
        )
        mock_credentials.get_frozen_credentials.side_effect = (
            NoCredentialsError()
        )
        sequence = wrapper.current_sequence()
        with pytest.raises(NoCredentialsError):
            wrapper()
        first_crt_error = self._delegate_failure()
        second_crt_error = self._delegate_failure()

        with pytest.raises(NoCredentialsError) as first_excinfo:
            first.handle_exception(first_crt_error)
        with pytest.raises(NoCredentialsError) as second_excinfo:
            second.handle_exception(second_crt_error)

        assert first_excinfo.value is not second_excinfo.value
        assert first_excinfo.value.__cause__ is first_crt_error
        assert second_excinfo.value.__cause__ is second_crt_error
        # Raising the copies doesn't modify the saved exception.
        saved = wrapper.error_since(sequence)
        assert saved.__traceback__ is None
        assert saved.__cause__ is None

    def test_raises_credentials_error_that_cannot_be_copied(
        self, wrapper, mock_credentials
    ):
        class UncopyableError(Exception):
            def __init__(self, message, detail):
                super().__init__(message)
                self.detail = detail

        coordinator = s3transfer.crt.CRTTransferCoordinator(
            credentials_wrapper=wrapper
        )
        error = UncopyableError('message', 'detail')
        mock_credentials.get_frozen_credentials.side_effect = error
        with pytest.raises(UncopyableError):
            wrapper()
        crt_error = self._delegate_failure()

        with pytest.raises(UncopyableError) as excinfo:
            coordinator.handle_exception(crt_error)

        assert excinfo.value is error
        assert excinfo.value.__cause__ is crt_error

    def test_ignores_credentials_error_from_before_transfer(
        self, wrapper, mock_credentials
    ):
        mock_credentials.get_frozen_credentials.side_effect = (
            NoCredentialsError()
        )
        with pytest.raises(NoCredentialsError):
            wrapper()
        coordinator = s3transfer.crt.CRTTransferCoordinator(
            credentials_wrapper=wrapper
        )
        crt_error = self._delegate_failure()

        with pytest.raises(awscrt.exceptions.AwsCrtError) as excinfo:
            coordinator.handle_exception(crt_error)

        assert excinfo.value is crt_error

    def test_other_crt_errors_are_unchanged(self, wrapper, mock_credentials):
        coordinator = s3transfer.crt.CRTTransferCoordinator(
            credentials_wrapper=wrapper
        )
        mock_credentials.get_frozen_credentials.side_effect = (
            NoCredentialsError()
        )
        with pytest.raises(NoCredentialsError):
            wrapper()
        crt_error = awscrt.exceptions.from_code(0)

        with pytest.raises(awscrt.exceptions.AwsCrtError) as excinfo:
            coordinator.handle_exception(crt_error)

        assert excinfo.value is crt_error

    def test_delegate_failure_unchanged_without_wrapper(self):
        coordinator = s3transfer.crt.CRTTransferCoordinator()
        crt_error = self._delegate_failure()

        with pytest.raises(awscrt.exceptions.AwsCrtError) as excinfo:
            coordinator.handle_exception(crt_error)

        assert excinfo.value is crt_error

    def test_invalidates_credentials_rejected_by_s3(
        self, wrapper, mock_credentials
    ):
        coordinator = s3transfer.crt.CRTTransferCoordinator(
            exception_translator=lambda e: self._expired_token_error(),
            credentials_wrapper=wrapper,
        )
        wrapper()

        with mock.patch(
            's3transfer.crt.invalidate_rejected_credentials'
        ) as invalidate:
            with pytest.raises(ClientError):
                coordinator.handle_exception(Exception())

        invalidate.assert_called_once_with(
            mock_credentials, 'ExpiredToken', None, 'access_key'
        )

    def test_passes_operation_model(self, wrapper, mock_credentials):
        service_model = mock.Mock()
        coordinator = s3transfer.crt.CRTTransferCoordinator(
            exception_translator=lambda e: self._expired_token_error(),
            credentials_wrapper=wrapper,
            service_model=service_model,
        )
        wrapper()

        with mock.patch(
            's3transfer.crt.invalidate_rejected_credentials'
        ) as invalidate:
            with pytest.raises(ClientError):
                coordinator.handle_exception(Exception())

        service_model.operation_model.assert_called_once_with('GetObject')
        invalidate.assert_called_once_with(
            mock_credentials,
            'ExpiredToken',
            service_model.operation_model.return_value,
            'access_key',
        )

    def test_uses_service_model_without_operation_name(
        self, wrapper, mock_credentials
    ):
        service_model = mock.Mock()
        error = ClientError(
            {'Error': {'Code': 'ExpiredToken', 'Message': 'expired'}}, None
        )
        coordinator = s3transfer.crt.CRTTransferCoordinator(
            exception_translator=lambda e: error,
            credentials_wrapper=wrapper,
            service_model=service_model,
        )
        wrapper()

        with mock.patch(
            's3transfer.crt.invalidate_rejected_credentials'
        ) as invalidate:
            with pytest.raises(ClientError):
                coordinator.handle_exception(Exception())

        service_model.operation_model.assert_not_called()
        # Without the operation, the error counts as modeled if the service
        # models it for any operation.
        invalidate.assert_called_once_with(
            mock_credentials, 'ExpiredToken', service_model, 'access_key'
        )

    def test_uses_service_model_for_unknown_operation(
        self, wrapper, mock_credentials
    ):
        service_model = mock.Mock()
        service_model.operation_model.side_effect = OperationNotFoundError(
            'GetObject'
        )
        coordinator = s3transfer.crt.CRTTransferCoordinator(
            exception_translator=lambda e: self._expired_token_error(),
            credentials_wrapper=wrapper,
            service_model=service_model,
        )
        wrapper()

        with mock.patch(
            's3transfer.crt.invalidate_rejected_credentials'
        ) as invalidate:
            with pytest.raises(ClientError):
                coordinator.handle_exception(Exception())

        invalidate.assert_called_once_with(
            mock_credentials, 'ExpiredToken', service_model, 'access_key'
        )

    @pytest.mark.parametrize('operation_name', ['GetObject', None])
    def test_does_not_invalidate_modeled_error(self, operation_name):
        resilient_credentials = mock.Mock(_ResilientRefreshableCredentials)
        resilient_credentials.get_frozen_credentials.return_value = (
            ReadOnlyCredentials('access_key', 'secret_key', 'token')
        )
        wrapper = s3transfer.crt.BotocoreCRTCredentialsWrapper(
            resilient_credentials
        )
        service_model = mock.Mock()
        # The service models the error, for this or another operation.
        service_model.shape_for_error_code.return_value = mock.Mock()
        service_model.operation_model.return_value.shape_for_error_code.return_value = mock.Mock()
        error = ClientError(
            {'Error': {'Code': 'ExpiredToken', 'Message': 'expired'}},
            operation_name,
        )
        coordinator = s3transfer.crt.CRTTransferCoordinator(
            exception_translator=lambda e: error,
            credentials_wrapper=wrapper,
            service_model=service_model,
        )
        wrapper()

        with pytest.raises(ClientError):
            coordinator.handle_exception(Exception())

        resilient_credentials._invalidate.assert_not_called()

    def test_lookup_failure_raises_original_error(self, wrapper):
        service_model = mock.Mock()
        service_model.operation_model.side_effect = Exception('boom')
        coordinator = s3transfer.crt.CRTTransferCoordinator(
            exception_translator=lambda e: self._expired_token_error(),
            credentials_wrapper=wrapper,
            service_model=service_model,
        )
        wrapper()

        with mock.patch(
            's3transfer.crt.invalidate_rejected_credentials'
        ) as invalidate:
            with pytest.raises(ClientError) as excinfo:
                coordinator.handle_exception(Exception())

        assert excinfo.value.response['Error']['Code'] == 'ExpiredToken'
        invalidate.assert_not_called()

    def test_does_not_invalidate_when_not_allowed(self, wrapper):
        coordinator = s3transfer.crt.CRTTransferCoordinator(
            exception_translator=lambda e: self._expired_token_error(),
            credentials_wrapper=wrapper,
            allow_invalidation=False,
        )
        wrapper()

        with mock.patch(
            's3transfer.crt.invalidate_rejected_credentials'
        ) as invalidate:
            with pytest.raises(ClientError):
                coordinator.handle_exception(Exception())

        invalidate.assert_not_called()

    def test_invalidation_failure_raises_original_error(self, wrapper):
        coordinator = s3transfer.crt.CRTTransferCoordinator(
            exception_translator=lambda e: self._expired_token_error(),
            credentials_wrapper=wrapper,
        )
        wrapper()

        with mock.patch(
            's3transfer.crt.invalidate_rejected_credentials',
            side_effect=Exception('boom'),
        ):
            with pytest.raises(ClientError) as excinfo:
                coordinator.handle_exception(Exception())

        assert excinfo.value.response['Error']['Code'] == 'ExpiredToken'


@requires_crt()
class TestCRTTransferMeta(unittest.TestCase):
    def setUp(self):
        self.transfer_meta = s3transfer.crt.CRTTransferMeta()

    def test_etag(self):
        self.assertIsNone(self.transfer_meta.etag)
        self.transfer_meta.provide_object_etag('"etag"')
        self.assertEqual(self.transfer_meta.etag, '"etag"')

    def test_full_object_checksum(self):
        self.assertIsNone(self.transfer_meta.full_object_checksum)
        checksum = FullObjectChecksum('crc32', 'abc123==')
        self.transfer_meta.provide_full_object_checksum(checksum)
        self.assertIs(self.transfer_meta.full_object_checksum, checksum)

    def test_full_object_checksum_unavailable(self):
        self.assertFalse(self.transfer_meta.full_object_checksum_unavailable)
        self.transfer_meta.mark_full_object_checksum_unavailable()
        self.assertTrue(self.transfer_meta.full_object_checksum_unavailable)


@requires_crt()
class TestCRTTransferFuture(unittest.TestCase):
    def setUp(self):
        self.mock_s3_request = mock.Mock(awscrt.s3.S3RequestType)
        self.mock_crt_future = mock.Mock(awscrt.s3.Future)
        self.mock_s3_request.finished_future = self.mock_crt_future
        self.coordinator = s3transfer.crt.CRTTransferCoordinator(
            completion_future=self.mock_crt_future
        )
        self.coordinator.set_s3_request(self.mock_s3_request)
        self.future = s3transfer.crt.CRTTransferFuture(
            coordinator=self.coordinator
        )

    def test_set_exception(self):
        self.future.set_exception(CustomFutureException())
        with self.assertRaises(CustomFutureException):
            self.future.result()

    def test_set_exception_raises_error_when_not_done(self):
        self.mock_crt_future.done.return_value = False
        with self.assertRaises(TransferNotDoneError):
            self.future.set_exception(CustomFutureException())

    def test_set_exception_can_override_previous_exception(self):
        self.future.set_exception(Exception())
        self.future.set_exception(CustomFutureException())
        with self.assertRaises(CustomFutureException):
            self.future.result()


@requires_crt_pytest
class TestCRTTransferCoordinator:
    def setup_method(self):
        self.completion_future = Future()
        self.coordinator = s3transfer.crt.CRTTransferCoordinator(
            completion_future=self.completion_future
        )

    def create_s3_request(self):
        s3_request = mock.Mock(awscrt.s3.S3Request)
        s3_request.finished_future = Future()
        return s3_request

    def test_set_s3_request(self):
        s3_request = self.create_s3_request()
        self.coordinator.set_s3_request(s3_request)
        assert self.coordinator.s3_request is s3_request

    def test_original_request_cannot_replace_redirect(self):
        first_request = self.create_s3_request()
        second_request = self.create_s3_request()
        # The redirect started before the original request registered its
        # native request, so the original request must not become active.
        self.coordinator.set_s3_request(
            second_request, is_region_redirect=True
        )
        self.coordinator.set_s3_request(first_request)

        assert self.coordinator.s3_request is second_request

    def test_cancel_cancels_redirected_request(self):
        first_request = self.create_s3_request()
        second_request = self.create_s3_request()
        self.coordinator.set_s3_request(first_request)
        self.coordinator.set_s3_request(
            second_request, is_region_redirect=True
        )

        self.coordinator.cancel()

        second_request.cancel.assert_called_once_with()
        first_request.cancel.assert_not_called()

    def test_cancel_before_request_cancels_request(self):
        self.coordinator.cancel()
        s3_request = self.create_s3_request()

        self.coordinator.set_s3_request(s3_request)

        assert self.coordinator.cancelled
        s3_request.cancel.assert_called_once_with()

    def test_default_completion_future_can_complete_without_request(self):
        coordinator = s3transfer.crt.CRTTransferCoordinator()

        coordinator.complete()

        assert coordinator.done()
        assert coordinator.result() is None

    def test_complete_resolves_completion_future(self):
        self.coordinator.complete()
        assert self.completion_future.done()
        assert self.coordinator.result() is None

    def test_complete_with_error(self):
        self.coordinator.complete(CustomFutureException())
        with pytest.raises(CustomFutureException):
            self.coordinator.result()

    def test_complete_is_idempotent(self):
        self.coordinator.complete()
        self.coordinator.complete(CustomFutureException())
        assert self.coordinator.result() is None

    def test_complete_releases_s3_request(self):
        self.coordinator.set_s3_request(self.create_s3_request())
        self.coordinator.complete()
        assert self.coordinator.s3_request is None

    def test_request_finished_before_set_is_not_kept(self):
        # A request can finish before make_request() returns it.
        self.coordinator.complete()
        self.coordinator.set_s3_request(self.create_s3_request())
        assert self.coordinator.s3_request is None

    def test_not_done_until_completed(self):
        s3_request = self.create_s3_request()
        self.coordinator.set_s3_request(s3_request)
        # A native CRT request failing does not complete the transfer,
        # since it may still be redirected to another region.
        s3_request.finished_future.set_exception(CustomFutureException())

        assert not self.coordinator.done()

        self.coordinator.complete()
        assert self.coordinator.done()


@requires_crt_pytest
class TestS3RegionRedirectPolicy:
    def setup_method(self):
        self.bucket = 'mybucket'
        self.error = Exception('wrong region')
        self.serializer = mock.Mock(
            s3transfer.crt.BotocoreCRTRequestSerializer
        )
        self.serializer.get_cached_bucket_region.return_value = None
        self.serializer.is_redirect_error.return_value = True
        self.serializer.get_bucket_region.return_value = 'eu-central-1'
        self.serializer.get_configured_region.return_value = 'us-west-2'
        self.policy = s3transfer.crt.CRTS3RegionRedirectPolicy(self.serializer)

    def is_error_redirect_candidate(self, **overrides):
        kwargs = {
            'bucket': self.bucket,
            'transfer_type': 'put_object',
            'error': self.error,
            'is_region_redirect': False,
            'bytes_transferred': 0,
            'cancelled': False,
            'is_replayable': True,
        }
        kwargs.update(overrides)
        return self.policy.is_error_redirect_candidate(**kwargs)

    def get_retry_region(self, request_region=None):
        return self.policy.get_retry_region(
            self.bucket, 'put_object', self.error, request_region
        )

    def test_returns_and_caches_discovered_region(self):
        assert self.get_retry_region() == 'eu-central-1'
        self.serializer.cache_bucket_region.assert_called_once_with(
            self.bucket, 'eu-central-1'
        )

    def test_returns_none_when_region_not_discovered(self):
        self.serializer.get_bucket_region.return_value = None
        assert self.get_retry_region() is None
        self.serializer.cache_bucket_region.assert_not_called()

    def test_returns_none_when_discovery_raises(self):
        self.serializer.get_bucket_region.side_effect = InvalidRegionError(
            region_name='not a region!'
        )
        assert self.get_retry_region() is None
        self.serializer.cache_bucket_region.assert_not_called()

    def test_returns_none_when_discovered_region_is_configured_region(self):
        # Retrying in the region the request already used would fail the same
        # way, and caching it would build a duplicate client for that region.
        self.serializer.get_bucket_region.return_value = 'us-west-2'
        assert self.get_retry_region() is None
        self.serializer.cache_bucket_region.assert_not_called()

    def test_returns_none_when_discovered_region_is_request_region(self):
        self.serializer.get_bucket_region.return_value = 'eu-west-1'
        assert self.get_retry_region(request_region='eu-west-1') is None
        self.serializer.cache_bucket_region.assert_not_called()

    def test_reuses_region_discovered_by_another_transfer(self):
        # A transfer that failed in the configured region does not need to
        # rediscover a region another transfer already cached.
        self.serializer.get_cached_bucket_region.return_value = 'eu-west-1'
        assert self.get_retry_region() == 'eu-west-1'
        self.serializer.get_bucket_region.assert_not_called()

    def test_rediscovers_region_when_cached_region_failed(self):
        # The failed request already used the cached region, so the cache is
        # stale and retrying there again would just fail the same way.
        self.serializer.get_cached_bucket_region.return_value = 'eu-west-1'
        assert self.get_retry_region(request_region='eu-west-1') == (
            'eu-central-1'
        )
        self.serializer.get_bucket_region.assert_called_once_with(
            self.bucket, 'put_object', self.error
        )

    def test_is_candidate_for_failed_replayable_transfer(self):
        assert self.is_error_redirect_candidate()

    def test_not_candidate_after_redirect(self):
        assert not self.is_error_redirect_candidate(is_region_redirect=True)

    def test_not_candidate_after_bytes_transferred(self):
        assert not self.is_error_redirect_candidate(bytes_transferred=1)

    def test_not_candidate_when_cancelled(self):
        assert not self.is_error_redirect_candidate(cancelled=True)

    def test_not_candidate_when_stream_is_not_replayable(self):
        assert not self.is_error_redirect_candidate(is_replayable=False)

    def test_not_candidate_for_s3express_bucket(self):
        assert not self.is_error_redirect_candidate(
            bucket='mybucket--usw2-az5--x-s3'
        )

    def test_candidate_checks_do_not_discover_region(self):
        self.is_error_redirect_candidate()
        self.serializer.get_bucket_region.assert_not_called()

    def test_not_candidate_when_error_is_not_a_redirect(self):
        self.serializer.is_redirect_error.return_value = False
        assert not self.is_error_redirect_candidate()

    def test_error_is_classified_only_when_transfer_is_eligible(self):
        # Classifying the error parses its response, so it is the last check
        # rather than one every failed transfer pays for.
        assert not self.is_error_redirect_candidate(cancelled=True)
        self.serializer.is_redirect_error.assert_not_called()


@requires_crt()
class TestOnBodyFileObjWriter(unittest.TestCase):
    def test_call(self):
        fileobj = io.BytesIO()
        writer = s3transfer.crt.OnBodyFileObjWriter(fileobj)
        writer(chunk=b'content')
        self.assertEqual(fileobj.getvalue(), b'content')


@requires_crt_pytest
class TestCreateS3CRTClient:
    @pytest.mark.parametrize(
        'provided_bytes_per_sec,recommended_gbps,expected_gbps',
        [
            (None, 100.0, 100.0),
            (None, None, 10.0),
            # NOTE: create_s3_crt_client() accepts target throughput as bytes
            # per second and it is converted to gigabits per second for the
            # CRT client instantiation.
            (1_000_000_000, None, 8.0),
            (1_000_000_000, 100.0, 8.0),
        ],
    )
    def test_target_throughput(
        self,
        provided_bytes_per_sec,
        recommended_gbps,
        expected_gbps,
        mock_s3_crt_client,
        mock_get_recommended_throughput_target_gbps,
    ):
        mock_get_recommended_throughput_target_gbps.return_value = (
            recommended_gbps
        )
        s3transfer.crt.create_s3_crt_client(
            'us-west-2',
            target_throughput=provided_bytes_per_sec,
        )
        assert (
            mock_s3_crt_client.call_args[1]['throughput_target_gbps']
            == expected_gbps
        )

    def test_always_enables_s3express(self, mock_s3_crt_client):
        s3transfer.crt.create_s3_crt_client('us-west-2')
        assert mock_s3_crt_client.call_args[1]['enable_s3express'] is True

    def test_connect_timeout_defaults_to_crt_default(self, mock_s3_crt_client):
        s3transfer.crt.create_s3_crt_client('us-west-2')
        assert mock_s3_crt_client.call_args[1]['connect_timeout_ms'] is None

    def test_connect_timeout(self, mock_s3_crt_client):
        s3transfer.crt.create_s3_crt_client(
            'us-west-2', connect_timeout_ms=5_000
        )
        assert mock_s3_crt_client.call_args[1]['connect_timeout_ms'] == 5_000

    def test_empty_verify_value_raises(self, mock_s3_crt_client):
        with pytest.raises(InvalidConfigError):
            s3transfer.crt.create_s3_crt_client('us-west-2', verify='')

    def test_whitespace_verify_value_raises(self, mock_s3_crt_client):
        with pytest.raises(InvalidConfigError):
            s3transfer.crt.create_s3_crt_client('us-west-2', verify='   ')

    def test_verify_false_disables_verification(self, mock_s3_crt_client):
        with (
            mock.patch('s3transfer.crt.TlsContextOptions') as mock_tls_options,
            mock.patch('s3transfer.crt.ClientTlsContext'),
        ):
            s3transfer.crt.create_s3_crt_client('us-west-2', verify=False)
        assert mock_tls_options.return_value.verify_peer is False

    @pytest.mark.parametrize(
        'fio_options,should_stream,disk_throughput,direct_io',
        [
            ({'should_stream': True}, True, 0.0, False),
            ({'disk_throughput_gbps': 8}, False, 8, False),
            ({'direct_io': True}, False, 0.0, True),
            (
                {'should_stream': True, 'disk_throughput_gbps': 8},
                True,
                8,
                False,
            ),
            ({'should_stream': True, 'direct_io': True}, True, 0.0, True),
            ({'disk_throughput_gbps': 8, 'direct_io': True}, False, 8, True),
            (
                {
                    'should_stream': True,
                    'disk_throughput_gbps': 8,
                    'direct_io': True,
                },
                True,
                8,
                True,
            ),
        ],
    )
    def test_fio_options(
        self,
        fio_options,
        should_stream,
        disk_throughput,
        direct_io,
        mock_s3_crt_client,
    ):
        params = {'fio_options': fio_options}
        s3transfer.crt.create_s3_crt_client(
            'us-west-2',
            **params,
        )
        assert (
            mock_s3_crt_client.call_args[1]['fio_options'].should_stream
            is should_stream
        )
        assert (
            mock_s3_crt_client.call_args[1]['fio_options'].disk_throughput_gbps
            == disk_throughput
        )
        assert (
            mock_s3_crt_client.call_args[1]['fio_options'].direct_io
            is direct_io
        )


@requires_crt_pytest
class TestRenameTempFileHandler:
    @pytest.fixture
    def coordinator(self):
        return s3transfer.crt.CRTTransferCoordinator()

    @pytest.fixture
    def osutil(self):
        return mock.Mock(spec=OSUtils)

    @pytest.fixture
    def handler(self, coordinator, osutil):
        return s3transfer.crt.RenameTempFileHandler(
            coordinator, 'final', 'temp', osutil
        )

    def test_renames_temp_file(self, handler, osutil):
        handler(error=None)
        osutil.rename_file.assert_called_once_with('temp', 'final')

    def test_removes_temp_file_on_transfer_error(self, handler, osutil):
        handler(error=Exception('transfer failed'))
        osutil.remove_file.assert_called_once_with('temp')
        assert not osutil.rename_file.called

    def test_surfaces_rename_error(self, coordinator, handler, osutil):
        osutil.rename_file.side_effect = OSError('Is a directory')
        # The handler runs as an on done callback, so the transfer is already
        # complete by the time the rename fails.
        coordinator.complete()
        assert coordinator.done()

        handler(error=None)

        osutil.remove_file.assert_called_once_with('temp')
        with pytest.raises(OSError):
            coordinator.result()
