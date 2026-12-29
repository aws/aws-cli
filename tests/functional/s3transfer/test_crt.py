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
import fnmatch
import gc
import io
import threading
import time
import weakref
from concurrent.futures import Future

import pytest
from botocore.context import with_current_context
from botocore.credentials import ReadOnlyCredentials
from botocore.exceptions import ClientError, NoCredentialsError
from botocore.session import Session
from botocore.useragent import register_feature_id
from s3transfer.checksums import FullObjectChecksum
from s3transfer.subscribers import BaseSubscriber

from tests import (
    HAS_CRT,
    ETagProvider,
    FileCreator,
    FileSizeProvider,
    FullObjectChecksumProvider,
    NonSeekableReader,
    NonSeekableWriter,
    mock,
    requires_crt,
    unittest,
)
from tests.functional.botocore.useragent_helpers import (
    parse_registered_feature_ids,
)

if HAS_CRT:
    import awscrt
    import s3transfer.crt

# Bound on waiting for a transfer that completes from another thread, so a
# transfer that never completes fails the test instead of hanging it.
RESULT_TIMEOUT = 20


class submitThread(threading.Thread):
    def __init__(self, transfer_manager, futures, callargs):
        threading.Thread.__init__(self)
        self._transfer_manager = transfer_manager
        self._futures = futures
        self._callargs = callargs

    def run(self):
        self._futures.append(self._transfer_manager.download(*self._callargs))


class RecordingSubscriber(BaseSubscriber):
    def __init__(self):
        self.on_queued_called = False
        self.on_done_called = False
        self.on_queued_calls = 0
        self.on_done_calls = 0
        self.bytes_transferred = 0
        self.on_queued_future = None
        self.on_done_future = None

    def on_queued(self, future, **kwargs):
        self.on_queued_called = True
        self.on_queued_calls += 1
        self.on_queued_future = future

    def on_done(self, future, **kwargs):
        self.on_done_called = True
        self.on_done_calls += 1
        self.on_done_future = future


class FullObjectChecksumUnavailableMarker(BaseSubscriber):
    def on_queued(self, future, **kwargs):
        future.meta.mark_full_object_checksum_unavailable()


@requires_crt()
class TestCRTTransferManager(unittest.TestCase):
    def setUp(self):
        self.region = 'us-west-2'
        self.bucket = "test_bucket"
        self.s3express_bucket = 's3expressbucket--usw2-az5--x-s3'
        self.mrap_accesspoint = (
            'arn:aws:s3::123456789012:accesspoint/mfzwi23gnjvgw.mrap'
        )
        self.mrap_bucket = 'mfzwi23gnjvgw.mrap'
        self.key = "test_key"
        self.expected_content = b'my content'
        self.expected_download_content = b'new content'
        self.files = FileCreator()
        self.filename = self.files.create_file(
            'myfile', self.expected_content, mode='wb'
        )
        self.expected_path = "/" + self.bucket + "/" + self.key
        self.expected_host = f"s3.{self.region}.amazonaws.com"
        self.expected_s3express_host = f'{self.s3express_bucket}.s3express-usw2-az5.us-west-2.amazonaws.com'
        self.expected_s3express_path = f'/{self.key}'
        self.expected_mrap_host = (
            f'{self.mrap_bucket}.accesspoint.s3-global.amazonaws.com'
        )
        self.expected_mrap_path = f"/{self.key}"
        self.s3_request = mock.Mock(awscrt.s3.S3Request)
        self.s3_crt_client = mock.Mock(awscrt.s3.S3Client)
        self.s3_crt_client.make_request.side_effect = (
            self._simulate_make_request_side_effect
        )
        self.session = Session()
        self.session.set_config_variable('region', self.region)
        self.request_serializer = s3transfer.crt.BotocoreCRTRequestSerializer(
            self.session
        )
        self.crt_client_factory = mock.Mock(return_value=self.s3_crt_client)
        self.transfer_manager = s3transfer.crt.CRTTransferManager(
            crt_client_factory=self.crt_client_factory,
            crt_request_serializer=self.request_serializer,
        )
        self.record_subscriber = RecordingSubscriber()
        self.completion_threads = []

    def tearDown(self):
        self.files.remove_all()

    def _assert_expected_crt_http_request(
        self,
        crt_http_request,
        expected_http_method='GET',
        expected_host=None,
        expected_path=None,
        expected_body_content=None,
        expected_content_length=None,
        expected_missing_headers=None,
        expected_extra_headers=None,
    ):
        if expected_host is None:
            expected_host = self.expected_host
        if expected_path is None:
            expected_path = self.expected_path
        self.assertEqual(crt_http_request.method, expected_http_method)
        self.assertEqual(crt_http_request.headers.get("host"), expected_host)
        self.assertEqual(crt_http_request.path, expected_path)
        if expected_body_content is not None:
            # Note: The underlying CRT awscrt.io.InputStream does not expose
            # a public read method so we have to reach into the private,
            # underlying stream to determine the content. We should update
            # to use a public interface if a public interface is ever exposed.
            self.assertEqual(
                crt_http_request.body_stream._stream.read(),
                expected_body_content,
            )
        if expected_content_length is not None:
            self.assertEqual(
                crt_http_request.headers.get('Content-Length'),
                str(expected_content_length),
            )
        header_names = [
            header[0].lower() for header in crt_http_request.headers
        ]
        if expected_missing_headers is not None:
            for expected_missing_header in expected_missing_headers:
                self.assertNotIn(expected_missing_header.lower(), header_names)

    def _assert_expected_s3express_request(
        self, make_request_kwargs, expected_http_method='GET'
    ):
        self._assert_expected_crt_http_request(
            make_request_kwargs["request"],
            expected_host=self.expected_s3express_host,
            expected_path=self.expected_s3express_path,
            expected_http_method=expected_http_method,
        )
        self.assertIn('signing_config', make_request_kwargs)
        self.assertEqual(
            make_request_kwargs['signing_config'].algorithm,
            awscrt.auth.AwsSigningAlgorithm.V4_S3EXPRESS,
        )
        self.assertFalse(
            make_request_kwargs['signing_config'].use_double_uri_encode,
        )
        self.assertFalse(
            make_request_kwargs['signing_config'].should_normalize_uri_path,
        )

    def _assert_expected_mrap_request(
        self, make_request_kwargs, expected_http_method='GET'
    ):
        self._assert_expected_crt_http_request(
            make_request_kwargs["request"],
            expected_host=self.expected_mrap_host,
            expected_path=self.expected_mrap_path,
            expected_http_method=expected_http_method,
        )
        self.assertIn('signing_config', make_request_kwargs)
        self.assertEqual(
            make_request_kwargs['signing_config'].algorithm,
            awscrt.auth.AwsSigningAlgorithm.V4_ASYMMETRIC,
        )
        self.assertEqual(make_request_kwargs['signing_config'].region, "*")
        self.assertFalse(
            make_request_kwargs['signing_config'].use_double_uri_encode,
        )
        self.assertFalse(
            make_request_kwargs['signing_config'].should_normalize_uri_path,
        )

    def _assert_subscribers_called(self, expected_future=None):
        self.assertTrue(self.record_subscriber.on_queued_called)
        self.assertTrue(self.record_subscriber.on_done_called)
        if expected_future:
            self.assertIs(
                self.record_subscriber.on_queued_future, expected_future
            )
            self.assertIs(
                self.record_subscriber.on_done_future, expected_future
            )

    def _get_expected_upload_checksum_config(self, **overrides):
        checksum_config_kwargs = {
            'algorithm': awscrt.s3.S3ChecksumAlgorithm.CRC64NVME,
            'location': awscrt.s3.S3ChecksumLocation.TRAILER,
        }
        checksum_config_kwargs.update(overrides)
        return awscrt.s3.S3ChecksumConfig(**checksum_config_kwargs)

    def _get_expected_download_checksum_config(self, **overrides):
        checksum_config_kwargs = {
            'validate_response': True,
        }
        checksum_config_kwargs.update(overrides)
        return awscrt.s3.S3ChecksumConfig(**checksum_config_kwargs)

    def _set_checksum_config_variables(
        self, request_calculation=None, response_validation=None
    ):
        if request_calculation is not None:
            self.session.set_config_variable(
                'request_checksum_calculation', request_calculation
            )
        if response_validation is not None:
            self.session.set_config_variable(
                'response_checksum_validation', response_validation
            )
        # The serializer resolves these when it creates its client, so it has
        # to be rebuilt after changing them.
        self.request_serializer = s3transfer.crt.BotocoreCRTRequestSerializer(
            self.session
        )
        self.transfer_manager = s3transfer.crt.CRTTransferManager(
            crt_client_factory=self.crt_client_factory,
            crt_request_serializer=self.request_serializer,
        )

    def _get_checksum_config_from_make_request(self):
        return self.s3_crt_client.make_request.call_args[1]['checksum_config']

    def test_upload_calculates_checksum_when_supported(self):
        self._set_checksum_config_variables(
            request_calculation='when_supported'
        )
        future = self.transfer_manager.upload(
            self.filename, self.bucket, self.key, {}, []
        )
        future.result()
        self.assertEqual(
            self._get_checksum_config_from_make_request(),
            self._get_expected_upload_checksum_config(),
        )

    def test_upload_skips_checksum_when_required(self):
        self._set_checksum_config_variables(
            request_calculation='when_required'
        )
        future = self.transfer_manager.upload(
            self.filename, self.bucket, self.key, {}, []
        )
        future.result()
        self.assertIsNone(self._get_checksum_config_from_make_request())

    def test_upload_uses_requested_algorithm_when_required(self):
        self._set_checksum_config_variables(
            request_calculation='when_required'
        )
        future = self.transfer_manager.upload(
            self.filename,
            self.bucket,
            self.key,
            {'ChecksumAlgorithm': 'CRC32'},
            [],
        )
        future.result()
        self.assertEqual(
            self._get_checksum_config_from_make_request(),
            self._get_expected_upload_checksum_config(
                algorithm=awscrt.s3.S3ChecksumAlgorithm.CRC32
            ),
        )

    def test_download_validates_checksum_when_supported(self):
        self._set_checksum_config_variables(
            response_validation='when_supported'
        )
        future = self.transfer_manager.download(
            self.bucket, self.key, self.filename, {}, []
        )
        future.result()
        self.assertEqual(
            self._get_checksum_config_from_make_request(),
            self._get_expected_download_checksum_config(),
        )

    def test_download_skips_validation_when_required(self):
        self._set_checksum_config_variables(
            response_validation='when_required'
        )
        future = self.transfer_manager.download(
            self.bucket, self.key, self.filename, {}, []
        )
        future.result()
        self.assertEqual(
            self._get_checksum_config_from_make_request(),
            self._get_expected_download_checksum_config(
                validate_response=False
            ),
        )

    def test_download_validates_when_checksum_mode_requested(self):
        self._set_checksum_config_variables(
            response_validation='when_required'
        )
        future = self.transfer_manager.download(
            self.bucket,
            self.key,
            self.filename,
            {'ChecksumMode': 'ENABLED'},
            [],
        )
        future.result()
        self.assertEqual(
            self._get_checksum_config_from_make_request(),
            self._get_expected_download_checksum_config(),
        )

    def _assert_accepted_by_crt(self, checksum_config):
        # The CRT client is mocked, so check a real one accepts the config.
        client = awscrt.s3.S3Client(
            region=self.region,
            credential_provider=awscrt.auth.AwsCredentialsProvider.new_static(
                'access_key', 'secret_key'
            ),
        )
        request = awscrt.http.HttpRequest(
            'GET', '/key', awscrt.http.HttpHeaders([('host', '127.0.0.1')])
        )
        s3_request = client.make_request(
            type=awscrt.s3.S3RequestType.GET_OBJECT,
            request=request,
            checksum_config=checksum_config,
        )
        s3_request.cancel()

    def _get_if_match_from_make_request(self):
        request = self.s3_crt_client.make_request.call_args[1]['request']
        return request.headers.get('If-Match')

    def test_download_validates_against_full_object_checksum(self):
        self._set_checksum_config_variables(
            response_validation='when_supported'
        )
        for algorithm, expected_checksum, expected_algorithm in [
            ('crc32', 'AAAAAA==', awscrt.s3.S3ChecksumAlgorithm.CRC32),
            ('crc32c', 'AAAAAA==', awscrt.s3.S3ChecksumAlgorithm.CRC32C),
            (
                'crc64nvme',
                'AAAAAAAAAAA=',
                awscrt.s3.S3ChecksumAlgorithm.CRC64NVME,
            ),
        ]:
            checksum = FullObjectChecksum(algorithm, expected_checksum)
            future = self.transfer_manager.download(
                self.bucket,
                self.key,
                self.filename,
                {},
                [ETagProvider('"etag"'), FullObjectChecksumProvider(checksum)],
            )
            future.result()
            checksum_config = self._get_checksum_config_from_make_request()
            self.assertEqual(
                checksum_config,
                self._get_expected_download_checksum_config(
                    expected_checksum=expected_checksum,
                    expected_checksum_algorithm=expected_algorithm,
                ),
            )
            self.assertEqual(self._get_if_match_from_make_request(), '"etag"')
            self._assert_accepted_by_crt(checksum_config)

    def test_download_does_not_look_up_unavailable_checksum(self):
        self._set_checksum_config_variables(
            response_validation='when_supported'
        )
        future = self.transfer_manager.download(
            self.bucket,
            self.key,
            self.filename,
            {},
            [ETagProvider('"etag"'), FullObjectChecksumUnavailableMarker()],
        )
        future.result()
        checksum_config = self._get_checksum_config_from_make_request()
        self.assertEqual(
            checksum_config,
            self._get_expected_download_checksum_config(
                response_validation_mode=(
                    awscrt.s3.S3ChecksumValidationMode.REQUEST_ONLY
                )
            ),
        )
        self.assertEqual(self._get_if_match_from_make_request(), '"etag"')
        self._assert_accepted_by_crt(checksum_config)

    def test_download_looks_up_checksum_without_etag(self):
        self._set_checksum_config_variables(
            response_validation='when_supported'
        )
        for subscriber in [
            FullObjectChecksumProvider(
                FullObjectChecksum('crc32', 'AAAAAA==')
            ),
            FullObjectChecksumUnavailableMarker(),
        ]:
            future = self.transfer_manager.download(
                self.bucket, self.key, self.filename, {}, [subscriber]
            )
            future.result()
            self.assertEqual(
                self._get_checksum_config_from_make_request(),
                self._get_expected_download_checksum_config(),
            )
            self.assertIsNone(self._get_if_match_from_make_request())

    def test_download_with_etag_sends_if_match(self):
        self._set_checksum_config_variables(
            response_validation='when_supported'
        )
        future = self.transfer_manager.download(
            self.bucket, self.key, self.filename, {}, [ETagProvider('"etag"')]
        )
        future.result()
        self.assertEqual(
            self._get_checksum_config_from_make_request(),
            self._get_expected_download_checksum_config(),
        )
        self.assertEqual(self._get_if_match_from_make_request(), '"etag"')

    def test_download_ignores_full_object_checksum_when_not_validating(self):
        self._set_checksum_config_variables(
            response_validation='when_required'
        )
        future = self.transfer_manager.download(
            self.bucket,
            self.key,
            self.filename,
            {},
            [
                ETagProvider('"etag"'),
                FullObjectChecksumProvider(
                    FullObjectChecksum('crc32', 'AAAAAA==')
                ),
                FullObjectChecksumUnavailableMarker(),
            ],
        )
        future.result()
        self.assertEqual(
            self._get_checksum_config_from_make_request(),
            self._get_expected_download_checksum_config(
                validate_response=False
            ),
        )
        self.assertEqual(self._get_if_match_from_make_request(), '"etag"')

    def _invoke_done_callbacks(self, **kwargs):
        callargs = self.s3_crt_client.make_request.call_args
        callargs_kwargs = callargs[1]
        on_done = callargs_kwargs["on_done"]
        on_done(error=kwargs.get('error'))

    def _simulate_file_download(self, recv_filepath):
        self.files.create_file(
            recv_filepath, self.expected_download_content, mode='wb'
        )

    def _simulate_on_body_download(self, on_body_callback):
        on_body_callback(chunk=self.expected_download_content, offset=0)

    def _simulate_make_request_side_effect(self, **kwargs):
        if kwargs.get('recv_filepath'):
            self._simulate_file_download(kwargs['recv_filepath'])
        if kwargs.get('on_body'):
            self._simulate_on_body_download(kwargs['on_body'])
        self._invoke_done_callbacks()
        return self.s3_request

    def _create_redirect_error(self, region=None):
        headers = [] if region is None else [('x-amz-bucket-region', region)]
        return awscrt.s3.S3ResponseError(
            code=14343,
            name='AWS_ERROR_S3_INVALID_RESPONSE_STATUS',
            message='Invalid response status from request',
            status_code=301,
            headers=headers,
            body=b'<Error><Code>PermanentRedirect</Code></Error>',
            operation_name='PutObject',
        )

    def _create_redirect_transfer_manager(
        self, initial_client, client_factory
    ):
        def create_client(region=None):
            if region is None:
                return initial_client
            return client_factory(region)

        return s3transfer.crt.CRTTransferManager(
            crt_client_factory=create_client,
            crt_request_serializer=self.request_serializer,
        )

    def _create_redirecting_transfer_manager(
        self, initial_make_request, redirected_make_request=None
    ):
        """Create a manager whose initial region and redirected region differ.

        The clients for both regions and the factory that creates the
        redirected one are recorded as ``self.initial_client``,
        ``self.redirected_client``, and ``self.redirected_client_factory``.
        """
        self.initial_client = mock.Mock(awscrt.s3.S3Client)
        self.initial_client.make_request.side_effect = initial_make_request
        self.redirected_client = mock.Mock(awscrt.s3.S3Client)
        self.redirected_client.make_request.side_effect = (
            redirected_make_request or self._succeed_make_request
        )
        self.redirected_client_factory = mock.Mock(
            return_value=self.redirected_client
        )
        return self._create_redirect_transfer_manager(
            self.initial_client, self.redirected_client_factory
        )

    def _upload_and_wait(self, transfer_manager, subscribers=None):
        future = transfer_manager.upload(
            self.filename,
            self.bucket,
            self.key,
            {},
            subscribers if subscribers is not None else [],
        )
        future.result(timeout=RESULT_TIMEOUT)
        return future

    def _fail_make_request(self, error):
        def make_request(**kwargs):
            kwargs['on_done'](error=error)
            return mock.Mock(awscrt.s3.S3Request)

        return make_request

    def _fail_make_request_on_other_thread(self, error):
        """Fail a request from another thread, like a CRT completion thread.

        The thread the request completed on is recorded in
        ``self.completion_threads``.
        """

        def complete_request(on_done):
            self.completion_threads.append(threading.get_ident())
            on_done(error=error)

        def make_request(**kwargs):
            thread = threading.Thread(
                target=complete_request, args=(kwargs['on_done'],)
            )
            self.addCleanup(thread.join)
            thread.start()
            return mock.Mock(awscrt.s3.S3Request)

        return make_request

    def _succeed_make_request(self, **kwargs):
        kwargs['on_done'](error=None)
        return mock.Mock(awscrt.s3.S3Request)

    def test_upload(self):
        future = self.transfer_manager.upload(
            self.filename, self.bucket, self.key, {}, [self.record_subscriber]
        )
        future.result()

        callargs_kwargs = self.s3_crt_client.make_request.call_args[1]
        self.assertEqual(
            callargs_kwargs,
            {
                'request': mock.ANY,
                'type': awscrt.s3.S3RequestType.PUT_OBJECT,
                'send_filepath': self.filename,
                'on_progress': mock.ANY,
                'on_done': mock.ANY,
                'checksum_config': self._get_expected_upload_checksum_config(),
            },
        )
        self._assert_expected_crt_http_request(
            callargs_kwargs["request"],
            expected_http_method='PUT',
            expected_content_length=len(self.expected_content),
            expected_missing_headers=['Content-MD5'],
        )
        self._assert_subscribers_called(future)

    @with_current_context()
    def test_upload_redirects_and_reuses_cached_region(self):
        register_feature_id('S3_TRANSFER_CRT_AUTO')
        redirected_region = 'eu-central-1'
        transfer_manager = self._create_redirecting_transfer_manager(
            self._fail_make_request(
                self._create_redirect_error(redirected_region)
            )
        )

        first_subscriber = RecordingSubscriber()
        first_future = transfer_manager.upload(
            self.filename,
            self.bucket,
            self.key,
            {},
            [first_subscriber],
        )
        first_future.result()

        self.assertEqual(self.initial_client.make_request.call_count, 1)
        self.assertEqual(self.redirected_client.make_request.call_count, 1)
        self.redirected_client_factory.assert_called_once_with(
            redirected_region
        )
        initial_call = self.initial_client.make_request.call_args_list[
            0
        ].kwargs
        redirected_call = self.redirected_client.make_request.call_args_list[
            0
        ].kwargs
        self.assertEqual(
            initial_call['request'].headers.get('host'),
            f's3.{self.region}.amazonaws.com',
        )
        self.assertEqual(
            redirected_call['request'].headers.get('host'),
            f's3.{redirected_region}.amazonaws.com',
        )

        # Verify S3 redirect feature ID
        initial_features = parse_registered_feature_ids(
            initial_call['request'].headers.get('User-Agent')
        )
        redirected_features = parse_registered_feature_ids(
            redirected_call['request'].headers.get('User-Agent')
        )
        self.assertNotIn('Ah', initial_features)
        self.assertIn('Ah', redirected_features)
        for feature_id in ('Ag', 'G'):
            self.assertIn(feature_id, initial_features)
            self.assertIn(feature_id, redirected_features)

        # The redirect is internal to one logical transfer, so subscribers
        # only see it once.
        self.assertEqual(first_subscriber.on_queued_calls, 1)
        self.assertEqual(first_subscriber.on_done_calls, 1)

        second_subscriber = RecordingSubscriber()
        second_future = transfer_manager.upload(
            self.filename,
            self.bucket,
            self.key,
            {},
            [second_subscriber],
        )
        second_future.result()

        self.assertEqual(self.initial_client.make_request.call_count, 1)
        self.assertEqual(self.redirected_client.make_request.call_count, 2)
        self.redirected_client_factory.assert_called_once_with(
            redirected_region
        )

        # Verify S3 redirect feature ID
        cached_call = self.redirected_client.make_request.call_args_list[
            1
        ].kwargs
        cached_features = parse_registered_feature_ids(
            cached_call['request'].headers.get('User-Agent')
        )
        self.assertIn('Ah', cached_features)
        for feature_id in ('Ag', 'G'):
            self.assertIn(feature_id, cached_features)

        self.assertEqual(second_subscriber.on_queued_calls, 1)
        self.assertEqual(second_subscriber.on_done_calls, 1)

    def test_upload_redirect_restores_seekable_stream_position(self):
        redirected_region = 'eu-central-1'
        redirect_error = self._create_redirect_error(redirected_region)
        attempt_bodies = []

        def consume_body_and_finish(error):
            def make_request(**kwargs):
                attempt_bodies.append(
                    kwargs['request'].body_stream._stream.read()
                )
                kwargs['on_done'](error=error)
                return mock.Mock(awscrt.s3.S3Request)

            return make_request

        transfer_manager = self._create_redirecting_transfer_manager(
            consume_body_and_finish(redirect_error),
            consume_body_and_finish(None),
        )

        future = transfer_manager.upload(
            io.BytesIO(self.expected_content), self.bucket, self.key, {}, []
        )
        future.result()

        self.assertEqual(
            attempt_bodies, [self.expected_content, self.expected_content]
        )

    def test_successful_upload_does_not_consult_redirect_policy(self):
        # A transfer that did not fail is never a redirect candidate.
        with mock.patch.object(
            self.transfer_manager._region_redirect_policy,
            'is_error_redirect_candidate',
        ) as is_error_redirect_candidate:
            future = self.transfer_manager.upload(
                self.filename, self.bucket, self.key, {}, []
            )
            future.result(timeout=RESULT_TIMEOUT)

        is_error_redirect_candidate.assert_not_called()

    def test_upload_does_not_redirect_to_configured_region(self):
        # A redirect naming the region the request already used, e.g. from an
        # accelerate or dualstack endpoint, is not worth retrying.
        transfer_manager = self._create_redirecting_transfer_manager(
            self._fail_make_request(self._create_redirect_error(self.region))
        )

        with self.assertRaises(ClientError):
            self._upload_and_wait(transfer_manager)

        # No duplicate client for a region the transfer already used, and no
        # retry that would just fail again.
        self.redirected_client_factory.assert_not_called()
        self.assertEqual(self.initial_client.make_request.call_count, 1)

    def test_upload_does_not_redirect_unrelated_error(self):
        # An error that is not a redirect is ruled out on the completion
        # thread, without handing anything off to a new thread.
        access_denied = awscrt.s3.S3ResponseError(
            code=14343,
            name='AWS_ERROR_S3_INVALID_RESPONSE_STATUS',
            message='Invalid response status from request',
            status_code=403,
            headers=[],
            body=b'<Error><Code>AccessDenied</Code></Error>',
            operation_name='PutObject',
        )
        transfer_manager = self._create_redirecting_transfer_manager(
            self._fail_make_request(access_denied)
        )

        with mock.patch.object(
            transfer_manager._region_redirect_policy, 'get_retry_region'
        ) as get_retry_region:
            with self.assertRaises(ClientError):
                self._upload_and_wait(transfer_manager)

        get_retry_region.assert_not_called()
        self.redirected_client_factory.assert_not_called()

    def test_upload_does_not_redirect_nonseekable_stream(self):
        transfer_manager = self._create_redirecting_transfer_manager(
            self._fail_make_request(
                self._create_redirect_error('eu-central-1')
            )
        )

        future = transfer_manager.upload(
            NonSeekableReader(self.expected_content),
            self.bucket,
            self.key,
            {},
            [],
        )

        with self.assertRaises(ClientError):
            future.result()
        self.redirected_client_factory.assert_not_called()
        self.redirected_client.make_request.assert_not_called()

    def test_upload_does_not_redirect_after_progress(self):
        redirect_error = self._create_redirect_error('eu-central-1')

        def fail_after_progress(**kwargs):
            kwargs['on_progress'](1)
            kwargs['on_done'](error=redirect_error)
            return mock.Mock(awscrt.s3.S3Request)

        transfer_manager = self._create_redirecting_transfer_manager(
            fail_after_progress
        )

        with self.assertRaises(ClientError):
            self._upload_and_wait(transfer_manager)
        self.redirected_client_factory.assert_not_called()
        self.redirected_client.make_request.assert_not_called()

    def test_concurrent_redirects_discover_region_once(self):
        # Transfers redirected at the same time share one region lookup, and
        # each request is sent on a client for the region it was signed for.
        redirected_region = 'eu-central-1'
        redirect_error = self._create_redirect_error(redirected_region)
        release = threading.Event()

        def fail_when_released(**kwargs):
            def complete_request():
                release.wait(RESULT_TIMEOUT)
                kwargs['on_done'](error=redirect_error)

            thread = threading.Thread(target=complete_request)
            self.addCleanup(thread.join)
            thread.start()
            return mock.Mock(awscrt.s3.S3Request)

        transfer_manager = self._create_redirecting_transfer_manager(
            fail_when_released
        )

        with mock.patch.object(
            self.request_serializer,
            'get_bucket_region',
            wraps=self.request_serializer.get_bucket_region,
        ) as discover_region:
            # Both transfers are in flight before either has a region to
            # reuse, then both fail with a redirect at once.
            futures = [
                transfer_manager.upload(
                    self.filename, self.bucket, f'{self.key}-{i}', {}, []
                )
                for i in range(2)
            ]
            release.set()
            for future in futures:
                future.result(timeout=RESULT_TIMEOUT)

        # The region is discovered once and reused, rather than every
        # redirected transfer paying for its own lookup.
        self.assertEqual(discover_region.call_count, 1)
        self.assertEqual(self.redirected_client.make_request.call_count, 2)
        # Sending a request signed for one region on a client configured for
        # another fails with SignatureDoesNotMatch, so every request has to
        # agree with the client it was sent on.
        for call in self.initial_client.make_request.call_args_list:
            self.assertEqual(
                call.kwargs['request'].headers.get('host'),
                self.expected_host,
            )
        for call in self.redirected_client.make_request.call_args_list:
            self.assertEqual(
                call.kwargs['request'].headers.get('host'),
                f's3.{redirected_region}.amazonaws.com',
            )

    def test_upload_redirect_does_not_block_completion_thread(self):
        # Redirecting must not run on the CRT thread that reported the
        # failure, since it can block on the network.
        redirect_threads = []

        def succeed_and_record_thread(**kwargs):
            redirect_threads.append(threading.get_ident())
            return self._succeed_make_request(**kwargs)

        transfer_manager = self._create_redirecting_transfer_manager(
            self._fail_make_request_on_other_thread(
                self._create_redirect_error('eu-central-1')
            ),
            succeed_and_record_thread,
        )

        self._upload_and_wait(transfer_manager)

        # Discovering the region and serializing the retry can both block on
        # the network, so they must not run on the thread the CRT completed
        # the original request on.
        self.assertEqual(len(redirect_threads), 1)
        self.assertEqual(len(self.completion_threads), 1)
        self.assertNotEqual(redirect_threads[0], self.completion_threads[0])

    def test_cancel_cancels_retry_started_before_original_request_returned(
        self,
    ):
        # A redirect can start before the original request registers, so a
        # cancel has to reach the retry rather than the finished request.
        redirect_error = self._create_redirect_error('eu-central-1')
        original_request = mock.Mock(awscrt.s3.S3Request)
        retry_request = mock.Mock(awscrt.s3.S3Request)
        retry_started = threading.Event()
        retry_callbacks = {}

        def start_retry(**kwargs):
            # Leave the retry in flight so it is the request a cancel has to
            # reach.
            retry_callbacks['on_done'] = kwargs['on_done']
            retry_started.set()
            return retry_request

        def redirect_before_returning(**kwargs):
            kwargs['on_done'](error=redirect_error)
            # The redirect is handled on another thread, so wait for the retry
            # to register before this request reports its own native request.
            self.assertTrue(retry_started.wait(RESULT_TIMEOUT))
            return original_request

        transfer_manager = self._create_redirecting_transfer_manager(
            redirect_before_returning, start_retry
        )

        future = transfer_manager.upload(
            self.filename, self.bucket, self.key, {}, []
        )
        future.cancel()

        # The original request completed and was replaced by the retry, so
        # cancelling must not target the request that already finished.
        retry_request.cancel.assert_called_once_with()
        original_request.cancel.assert_not_called()

        retry_callbacks['on_done'](error=None)
        future.result(timeout=RESULT_TIMEOUT)

    def test_upload_completes_when_redirect_decision_raises(self):
        # A redirect decision that raises must still finish the transfer.
        # The CRT invokes on_done from one of its own threads, so raising
        # there strands the transfer instead of failing make_request().
        transfer_manager = self._create_redirecting_transfer_manager(
            self._fail_make_request_on_other_thread(
                self._create_redirect_error('eu-central-1')
            )
        )
        with mock.patch.object(
            transfer_manager._region_redirect_policy,
            'get_retry_region',
            side_effect=RuntimeError('Unexpected redirect failure'),
        ):
            # The transfer must still finish, and surface the error from the
            # transfer itself instead of the one from the redirect decision.
            with self.assertRaises(ClientError):
                self._upload_and_wait(transfer_manager)
            transfer_manager.shutdown()

        self.redirected_client_factory.assert_not_called()

    def test_upload_from_seekable_stream(self):
        with open(self.filename, 'rb') as f:
            future = self.transfer_manager.upload(
                f, self.bucket, self.key, {}, [self.record_subscriber]
            )
            future.result()

            callargs_kwargs = self.s3_crt_client.make_request.call_args[1]
            self.assertEqual(
                callargs_kwargs,
                {
                    'request': mock.ANY,
                    'type': awscrt.s3.S3RequestType.PUT_OBJECT,
                    'send_filepath': None,
                    'on_progress': mock.ANY,
                    'on_done': mock.ANY,
                    'checksum_config': self._get_expected_upload_checksum_config(),
                },
            )
            self._assert_expected_crt_http_request(
                callargs_kwargs["request"],
                expected_http_method='PUT',
                expected_body_content=self.expected_content,
                expected_content_length=len(self.expected_content),
                expected_missing_headers=['Content-MD5'],
            )
            self._assert_subscribers_called(future)

    def test_upload_from_nonseekable_stream(self):
        nonseekable_stream = NonSeekableReader(self.expected_content)
        future = self.transfer_manager.upload(
            nonseekable_stream,
            self.bucket,
            self.key,
            {},
            [self.record_subscriber],
        )
        future.result()

        callargs_kwargs = self.s3_crt_client.make_request.call_args[1]
        self.assertEqual(
            callargs_kwargs,
            {
                'request': mock.ANY,
                'type': awscrt.s3.S3RequestType.PUT_OBJECT,
                'send_filepath': None,
                'on_progress': mock.ANY,
                'on_done': mock.ANY,
                'checksum_config': self._get_expected_upload_checksum_config(),
            },
        )
        self._assert_expected_crt_http_request(
            callargs_kwargs["request"],
            expected_http_method='PUT',
            expected_body_content=self.expected_content,
            expected_missing_headers=[
                'Content-MD5',
                'Content-Length',
                'Transfer-Encoding',
            ],
        )
        self._assert_subscribers_called(future)

    def test_upload_override_checksum_algorithm(self):
        future = self.transfer_manager.upload(
            self.filename,
            self.bucket,
            self.key,
            {'ChecksumAlgorithm': 'CRC32C'},
            [self.record_subscriber],
        )
        future.result()

        callargs_kwargs = self.s3_crt_client.make_request.call_args[1]
        self.assertEqual(
            callargs_kwargs,
            {
                'request': mock.ANY,
                'type': awscrt.s3.S3RequestType.PUT_OBJECT,
                'send_filepath': self.filename,
                'on_progress': mock.ANY,
                'on_done': mock.ANY,
                'checksum_config': self._get_expected_upload_checksum_config(
                    algorithm=awscrt.s3.S3ChecksumAlgorithm.CRC32C
                ),
            },
        )
        self._assert_expected_crt_http_request(
            callargs_kwargs["request"],
            expected_http_method='PUT',
            expected_content_length=len(self.expected_content),
            expected_missing_headers=[
                'Content-MD5',
                'x-amz-sdk-checksum-algorithm',
                'X-Amz-Trailer',
            ],
        )
        self._assert_subscribers_called(future)

    def test_upload_override_checksum_algorithm_accepts_lowercase(self):
        future = self.transfer_manager.upload(
            self.filename,
            self.bucket,
            self.key,
            {'ChecksumAlgorithm': 'crc32c'},
            [self.record_subscriber],
        )
        future.result()

        callargs_kwargs = self.s3_crt_client.make_request.call_args[1]
        self.assertEqual(
            callargs_kwargs,
            {
                'request': mock.ANY,
                'type': awscrt.s3.S3RequestType.PUT_OBJECT,
                'send_filepath': self.filename,
                'on_progress': mock.ANY,
                'on_done': mock.ANY,
                'checksum_config': self._get_expected_upload_checksum_config(
                    algorithm=awscrt.s3.S3ChecksumAlgorithm.CRC32C
                ),
            },
        )
        self._assert_expected_crt_http_request(
            callargs_kwargs["request"],
            expected_http_method='PUT',
            expected_content_length=len(self.expected_content),
            expected_missing_headers=[
                'Content-MD5',
                'x-amz-sdk-checksum-algorithm',
                'X-Amz-Trailer',
            ],
        )
        self._assert_subscribers_called(future)

    def test_upload_throws_error_for_unsupported_checksum(self):
        with self.assertRaisesRegex(
            ValueError, 'ChecksumAlgorithm: UNSUPPORTED not supported'
        ):
            self.transfer_manager.upload(
                self.filename,
                self.bucket,
                self.key,
                {'ChecksumAlgorithm': 'UNSUPPORTED'},
                [self.record_subscriber],
            )

    def test_upload_with_s3express(self):
        future = self.transfer_manager.upload(
            self.filename,
            self.s3express_bucket,
            self.key,
            {},
            [self.record_subscriber],
        )
        future.result()
        self._assert_expected_s3express_request(
            self.s3_crt_client.make_request.call_args[1],
            expected_http_method='PUT',
        )

    def test_upload_with_mrap(self):
        future = self.transfer_manager.upload(
            self.filename,
            self.mrap_accesspoint,
            self.key,
            {},
            [self.record_subscriber],
        )
        future.result()
        self._assert_expected_mrap_request(
            self.s3_crt_client.make_request.call_args[1],
            expected_http_method='PUT',
        )

    def test_upload_with_full_checksum(self):
        future = self.transfer_manager.upload(
            self.filename,
            self.bucket,
            self.key,
            {"ChecksumCRC32": "abc123"},
            [self.record_subscriber],
        )
        future.result()

        callargs_kwargs = self.s3_crt_client.make_request.call_args[1]
        self.assertEqual(
            callargs_kwargs,
            {
                'request': mock.ANY,
                'type': awscrt.s3.S3RequestType.PUT_OBJECT,
                'send_filepath': self.filename,
                'on_progress': mock.ANY,
                'on_done': mock.ANY,
                'checksum_config': None,
            },
        )
        self._assert_expected_crt_http_request(
            callargs_kwargs["request"],
            expected_http_method='PUT',
            expected_content_length=len(self.expected_content),
            expected_missing_headers=['Content-MD5'],
            expected_extra_headers={"x-amz-checksum-crc32": "abc123"},
        )
        self._assert_subscribers_called(future)

    def test_download(self):
        future = self.transfer_manager.download(
            self.bucket, self.key, self.filename, {}, [self.record_subscriber]
        )
        future.result()

        callargs_kwargs = self.s3_crt_client.make_request.call_args[1]
        self.assertEqual(
            callargs_kwargs,
            {
                'request': mock.ANY,
                'type': awscrt.s3.S3RequestType.GET_OBJECT,
                'recv_filepath': mock.ANY,
                'on_progress': mock.ANY,
                'on_done': mock.ANY,
                'on_body': None,
                'checksum_config': self._get_expected_download_checksum_config(),
            },
        )
        # the recv_filepath will be set to a temporary file path with some
        # random suffix
        self.assertTrue(
            fnmatch.fnmatch(
                callargs_kwargs["recv_filepath"],
                f'{self.filename}.*',
            )
        )
        self._assert_expected_crt_http_request(
            callargs_kwargs["request"],
            expected_http_method='GET',
            expected_missing_headers=['Content-Length'],
        )
        self._assert_subscribers_called(future)
        with open(self.filename, 'rb') as f:
            # Check the fake response overwrites the file because of download
            self.assertEqual(f.read(), self.expected_download_content)

    def test_download_to_seekable_stream(self):
        with open(self.filename, 'wb') as f:
            future = self.transfer_manager.download(
                self.bucket, self.key, f, {}, [self.record_subscriber]
            )
            future.result()

        callargs_kwargs = self.s3_crt_client.make_request.call_args[1]
        self.assertEqual(
            callargs_kwargs,
            {
                'request': mock.ANY,
                'type': awscrt.s3.S3RequestType.GET_OBJECT,
                'recv_filepath': None,
                'on_progress': mock.ANY,
                'on_done': mock.ANY,
                'on_body': mock.ANY,
                'checksum_config': self._get_expected_download_checksum_config(),
            },
        )
        self._assert_expected_crt_http_request(
            callargs_kwargs["request"],
            expected_http_method='GET',
            expected_missing_headers=['Content-Length'],
        )
        self._assert_subscribers_called(future)
        with open(self.filename, 'rb') as f:
            # Check the fake response overwrites the file because of download
            self.assertEqual(f.read(), self.expected_download_content)

    def test_download_to_nonseekable_stream(self):
        underlying_stream = io.BytesIO()
        nonseekable_stream = NonSeekableWriter(underlying_stream)
        future = self.transfer_manager.download(
            self.bucket,
            self.key,
            nonseekable_stream,
            {},
            [self.record_subscriber],
        )
        future.result()

        callargs_kwargs = self.s3_crt_client.make_request.call_args[1]
        self.assertEqual(
            callargs_kwargs,
            {
                'request': mock.ANY,
                'type': awscrt.s3.S3RequestType.GET_OBJECT,
                'recv_filepath': None,
                'on_progress': mock.ANY,
                'on_done': mock.ANY,
                'on_body': mock.ANY,
                'checksum_config': self._get_expected_download_checksum_config(),
            },
        )
        self._assert_expected_crt_http_request(
            callargs_kwargs["request"],
            expected_http_method='GET',
            expected_missing_headers=['Content-Length'],
        )
        self._assert_subscribers_called(future)
        self.assertEqual(
            underlying_stream.getvalue(), self.expected_download_content
        )

    def test_download_with_s3express(self):
        future = self.transfer_manager.download(
            self.s3express_bucket,
            self.key,
            self.filename,
            {},
            [self.record_subscriber],
        )
        future.result()
        self._assert_expected_s3express_request(
            self.s3_crt_client.make_request.call_args[1],
            expected_http_method='GET',
        )

    def test_download_with_mrap(self):
        future = self.transfer_manager.download(
            self.mrap_accesspoint,
            self.key,
            self.filename,
            {},
            [self.record_subscriber],
        )
        future.result()
        self._assert_expected_mrap_request(
            self.s3_crt_client.make_request.call_args[1],
            expected_http_method='GET',
        )

    def test_delete(self):
        future = self.transfer_manager.delete(
            self.bucket, self.key, {}, [self.record_subscriber]
        )
        future.result()

        callargs_kwargs = self.s3_crt_client.make_request.call_args[1]
        self.assertEqual(
            callargs_kwargs,
            {
                'request': mock.ANY,
                'type': awscrt.s3.S3RequestType.DEFAULT,
                'operation_name': "DeleteObject",
                'on_progress': mock.ANY,
                'on_done': mock.ANY,
            },
        )
        self._assert_expected_crt_http_request(
            callargs_kwargs["request"],
            expected_http_method='DELETE',
            expected_content_length=0,
        )
        self._assert_subscribers_called(future)

    def test_delete_with_s3express(self):
        future = self.transfer_manager.delete(
            self.s3express_bucket, self.key, {}, [self.record_subscriber]
        )
        future.result()
        self._assert_expected_s3express_request(
            self.s3_crt_client.make_request.call_args[1],
            expected_http_method='DELETE',
        )

    def test_blocks_when_max_requests_processes_reached(self):
        # MagicMock's call_count is not safe to read while child threads are
        # still recording calls, so count them under a lock instead.
        call_lock = threading.Lock()
        callkwargs = []

        def record_request(*args, **kwargs):
            with call_lock:
                callkwargs.append(kwargs)
            return self.s3_request

        # We simulate blocking by not invoking the on_done callbacks for
        # all of the requests we send. The default side effect invokes all
        # callbacks so we need to replace it to avoid on_done from being
        # called in the child threads.
        self.s3_crt_client.make_request.side_effect = record_request
        futures = []
        callargs = (self.bucket, self.key, self.filename, {}, [])
        max_request_processes = 128  # the hard coded max processes
        all_concurrent = max_request_processes + 1
        threads = []
        for _i in range(0, all_concurrent):
            thread = submitThread(self.transfer_manager, futures, callargs)
            thread.start()
            threads.append(thread)
        # Sleep until the expected max requests has been reached
        while len(futures) < max_request_processes:
            time.sleep(0.05)
        with call_lock:
            self.assertLessEqual(len(callkwargs), max_request_processes)
        # Release lock
        with call_lock:
            on_done = callkwargs[-1]["on_done"]
        on_done(error=None)
        for thread in threads:
            thread.join()
        with call_lock:
            self.assertEqual(len(callkwargs), all_concurrent)

    def _cancel_function(self):
        self.cancel_called = True
        error = awscrt.exceptions.from_code(0)
        self.s3_request.finished_future.set_exception(error)
        self._invoke_done_callbacks(error=error)

    def _create_credentials_wrapper(self, side_effect=None):
        credentials = mock.Mock()
        credentials.get_frozen_credentials.return_value = ReadOnlyCredentials(
            'access_key', 'secret_key', 'token'
        )
        if side_effect is not None:
            credentials.get_frozen_credentials.side_effect = side_effect
        return credentials, s3transfer.crt.BotocoreCRTCredentialsWrapper(
            credentials
        )

    def _create_manager_with_wrapper(self, wrapper):
        return s3transfer.crt.CRTTransferManager(
            crt_client_factory=self.crt_client_factory,
            crt_request_serializer=self.request_serializer,
            crt_credentials_wrapper=wrapper,
        )

    def _fail_transfer(self, wrapper, crt_error):
        # The CRT gets credentials from the wrapper, then fails the request.
        def make_request(**kwargs):
            try:
                wrapper()
            except Exception:
                pass
            self._invoke_done_callbacks(error=crt_error)
            return self.s3_request

        self.s3_crt_client.make_request.side_effect = make_request

    def _expired_token_response_error(self, operation_name='GetObject'):
        return awscrt.s3.S3ResponseError(
            code=14343,
            name='AWS_ERROR_S3_INVALID_RESPONSE_STATUS',
            message='Invalid response status from request',
            status_code=400,
            headers=[('Content-Type', 'application/xml')],
            body=(
                b'<?xml version="1.0" encoding="UTF-8"?><Error>'
                b'<Code>ExpiredToken</Code>'
                b'<Message>The provided token has expired.</Message>'
                b'</Error>'
            ),
            operation_name=operation_name,
        )

    def test_credentials_error_raised_instead_of_delegate_failure(self):
        error = NoCredentialsError()
        _, wrapper = self._create_credentials_wrapper(side_effect=error)
        transfer_manager = self._create_manager_with_wrapper(wrapper)
        crt_error = awscrt.exceptions.AwsCrtError(
            code=6153,
            name='AWS_AUTH_CREDENTIALS_PROVIDER_DELEGATE_FAILURE',
            message='Valid credentials could not be sourced',
        )
        self._fail_transfer(wrapper, crt_error)

        future = transfer_manager.download(
            self.bucket, self.key, io.BytesIO(), {}, []
        )

        with self.assertRaises(NoCredentialsError) as context:
            future.result()
        self.assertEqual(str(context.exception), str(error))
        self.assertIs(context.exception.__cause__, crt_error)

    def test_credentials_rejected_by_s3_are_invalidated(self):
        credentials, wrapper = self._create_credentials_wrapper()
        transfer_manager = self._create_manager_with_wrapper(wrapper)
        self._fail_transfer(wrapper, self._expired_token_response_error())

        future = transfer_manager.download(
            self.bucket, self.key, io.BytesIO(), {}, []
        )

        with mock.patch(
            's3transfer.crt.invalidate_rejected_credentials'
        ) as invalidate:
            with self.assertRaises(ClientError):
                future.result()
        invalidate.assert_called_once_with(
            credentials, 'ExpiredToken', mock.ANY, 'access_key'
        )
        operation_model = invalidate.call_args[0][2]
        self.assertEqual(operation_model.name, 'GetObject')

    def test_rejection_without_operation_name_is_invalidated(self):
        credentials, wrapper = self._create_credentials_wrapper()
        transfer_manager = self._create_manager_with_wrapper(wrapper)
        self._fail_transfer(
            wrapper, self._expired_token_response_error(operation_name=None)
        )

        future = transfer_manager.download(
            self.bucket, self.key, io.BytesIO(), {}, []
        )

        with mock.patch(
            's3transfer.crt.invalidate_rejected_credentials'
        ) as invalidate:
            with self.assertRaises(ClientError):
                future.result()
        # S3 doesn't model ExpiredToken for any operation, so checking the
        # service model allows invalidation.
        invalidate.assert_called_once_with(
            credentials,
            'ExpiredToken',
            self.request_serializer.service_model,
            'access_key',
        )
        self.assertIsNone(
            self.request_serializer.service_model.shape_for_error_code(
                'ExpiredToken'
            )
        )

    def test_s3express_rejection_does_not_invalidate(self):
        _, wrapper = self._create_credentials_wrapper()
        transfer_manager = self._create_manager_with_wrapper(wrapper)
        self._fail_transfer(wrapper, self._expired_token_response_error())

        future = transfer_manager.download(
            self.s3express_bucket, self.key, io.BytesIO(), {}, []
        )

        with mock.patch(
            's3transfer.crt.invalidate_rejected_credentials'
        ) as invalidate:
            with self.assertRaises(ClientError):
                future.result()
        invalidate.assert_not_called()

    def test_cancel(self):
        self.s3_request.finished_future = Future()
        self.s3_crt_client.make_request.side_effect = None
        self.s3_crt_client.make_request.return_value = self.s3_request
        self.cancel_called = False
        self.s3_request.cancel = self._cancel_function
        try:
            with self.transfer_manager:
                future = self.transfer_manager.upload(
                    self.filename, self.bucket, self.key, {}, []
                )
                raise KeyboardInterrupt()
        except KeyboardInterrupt:
            pass

        with self.assertRaises(awscrt.exceptions.AwsCrtError):
            future.result()
        self.assertTrue(self.cancel_called)

    def _assert_shutdown_returns(self, cancel=False):
        shutdown = threading.Thread(
            target=self.transfer_manager.shutdown,
            kwargs={'cancel': cancel},
            daemon=True,
        )
        shutdown.start()
        shutdown.join(5)
        self.assertFalse(shutdown.is_alive())

    def _assert_coordinator_released(self, coordinator, *clients):
        # The mocks keep the requests' callbacks, which reference the
        # coordinator.
        for client in clients or (self.s3_crt_client,):
            client.reset_mock()
            client.make_request.side_effect = None
        # A redirected transfer finishes on its own thread.
        deadline = time.time() + RESULT_TIMEOUT
        while coordinator() is not None and time.time() < deadline:
            gc.collect()
            time.sleep(0.01)
        self.assertIsNone(coordinator())

    def _assert_result_raises(self, future):
        # Not assertRaises, which keeps the traceback and so the coordinator.
        raised = False
        try:
            future.result()
        except Exception:
            raised = True
        self.assertTrue(raised)

    def test_finished_transfer_is_released(self):
        future = self.transfer_manager.upload(
            self.filename, self.bucket, self.key, {}, []
        )
        future.result()
        coordinator = weakref.ref(future._coordinator)
        del future
        self._assert_coordinator_released(coordinator)

    def test_shutdown_waits_for_in_flight_transfer(self):
        self.s3_crt_client.make_request.side_effect = None
        self.s3_crt_client.make_request.return_value = self.s3_request
        finished = self.transfer_manager.upload(
            self.filename, self.bucket, self.key, {}, []
        )
        in_flight = self.transfer_manager.upload(
            self.filename, self.bucket, self.key, {}, []
        )
        first_on_done = self.s3_crt_client.make_request.call_args_list[0][1][
            'on_done'
        ]
        first_on_done(error=None)
        self.assertTrue(finished.done())

        shutdown = threading.Thread(
            target=self.transfer_manager.shutdown, daemon=True
        )
        shutdown.start()
        shutdown.join(0.2)
        self.assertTrue(shutdown.is_alive())

        self._invoke_done_callbacks()
        shutdown.join(5)
        self.assertFalse(shutdown.is_alive())
        self.assertTrue(in_flight.done())

    def test_shutdown_after_interrupted_submit_does_not_hang(self):
        # Ctrl-C usually lands while a submit waits for a free request slot.
        self.transfer_manager._semaphore = mock.Mock()
        self.transfer_manager._semaphore.acquire.side_effect = (
            KeyboardInterrupt()
        )
        with self.assertRaises(KeyboardInterrupt):
            self.transfer_manager.upload(
                self.filename, self.bucket, self.key, {}, []
            )

        self._assert_shutdown_returns(cancel=True)

    def test_failed_submit_is_released(self):
        self.s3_crt_client.make_request.side_effect = (
            awscrt.exceptions.from_code(0)
        )
        future = self.transfer_manager.upload(
            self.filename, self.bucket, self.key, {}, []
        )
        self._assert_result_raises(future)
        coordinator = weakref.ref(future._coordinator)
        del future
        self._assert_coordinator_released(coordinator)

    def test_transfer_that_fails_in_crt_is_released(self):
        self.s3_crt_client.make_request.side_effect = None
        self.s3_crt_client.make_request.return_value = self.s3_request
        future = self.transfer_manager.upload(
            self.filename, self.bucket, self.key, {}, []
        )
        self._invoke_done_callbacks(error=awscrt.exceptions.from_code(0))
        self._assert_result_raises(future)
        coordinator = weakref.ref(future._coordinator)
        del future
        self._assert_coordinator_released(coordinator)

    def test_redirected_transfer_is_released(self):
        self.transfer_manager = self._create_redirecting_transfer_manager(
            self._fail_make_request(
                self._create_redirect_error('eu-central-1')
            )
        )
        future = self._upload_and_wait(self.transfer_manager)
        coordinator = weakref.ref(future._coordinator)
        del future
        self._assert_coordinator_released(
            coordinator, self.initial_client, self.redirected_client
        )

    def test_shutdown_after_interrupted_seekable_check(self):
        with open(self.filename, 'rb') as fileobj:
            with mock.patch(
                's3transfer.crt.seekable', side_effect=KeyboardInterrupt()
            ):
                with self.assertRaises(KeyboardInterrupt):
                    self.transfer_manager.upload(
                        fileobj, self.bucket, self.key, {}, []
                    )
        self._assert_shutdown_returns(cancel=True)

    def test_shutdown_after_failed_submit_interrupted_in_on_done(self):
        # Ctrl-C can land while a failed submit runs its done callbacks.
        class InterruptingSubscriber(BaseSubscriber):
            def on_done(self, future, **kwargs):
                raise KeyboardInterrupt()

        self.s3_crt_client.make_request.side_effect = RuntimeError()
        with self.assertRaises(KeyboardInterrupt):
            self.transfer_manager.upload(
                self.filename,
                self.bucket,
                self.key,
                {},
                [InterruptingSubscriber()],
            )
        self._assert_shutdown_returns(cancel=True)

    def test_shutdown_after_failed_submit_with_raising_on_done(self):
        class RaisingSubscriber(BaseSubscriber):
            def on_done(self, future, **kwargs):
                raise ValueError()

        self.s3_crt_client.make_request.side_effect = RuntimeError()
        with self.assertRaises(ValueError):
            self.transfer_manager.upload(
                self.filename,
                self.bucket,
                self.key,
                {},
                [RaisingSubscriber()],
            )
        self._assert_shutdown_returns(cancel=True)

    def _upload_in_flight(self, count):
        # As in the CRT, cancelling a request finishes it with an error.
        on_dones = []

        def make_request(**kwargs):
            on_done = kwargs['on_done']
            on_dones.append(on_done)
            request = mock.Mock(awscrt.s3.S3Request)
            request.cancel.side_effect = lambda: on_done(
                error=awscrt.exceptions.from_code(0)
            )
            return request

        self.s3_crt_client.make_request.side_effect = make_request
        futures = [
            self.transfer_manager.upload(
                self.filename, self.bucket, self.key, {}, []
            )
            for _ in range(count)
        ]
        return futures, on_dones

    def test_shutdown_while_transfers_finish_their_done_callbacks(self):
        futures, on_dones = self._upload_in_flight(2)
        # Both transfers have a result, but their done callbacks are still
        # running on CRT threads.
        for future in futures:
            future._coordinator.complete()
        coordinator_class = s3transfer.crt.CRTTransferCoordinator
        wait = coordinator_class.wait_until_on_done_callbacks_complete

        def finish_done_callbacks_then_wait(coordinator, timeout=None):
            while on_dones:
                on_dones.pop()(error=None)
            wait(coordinator, timeout)

        with mock.patch.object(
            coordinator_class,
            'wait_until_on_done_callbacks_complete',
            autospec=True,
            side_effect=finish_done_callbacks_then_wait,
        ):
            self.transfer_manager.shutdown()

    def test_interrupted_shutdown_cancels_transfers_after_others_finish(self):
        futures, on_dones = self._upload_in_flight(2)
        on_done_by_coordinator = {
            future._coordinator: on_done
            for future, on_done in zip(futures, on_dones)
        }
        result = s3transfer.crt.CRTTransferCoordinator.result
        result_calls = []

        def finish_first_then_interrupt(coordinator, timeout=None):
            result_calls.append(coordinator)
            if len(result_calls) == 1:
                # The transfer shutdown waits on finishes first.
                on_done_by_coordinator[coordinator](error=None)
                return result(coordinator, timeout)
            # Ctrl-C while shutdown waits on the next transfer.
            raise KeyboardInterrupt()

        def finish_stranded_transfers():
            for coordinator, on_done in on_done_by_coordinator.items():
                if not coordinator.done():
                    on_done(error=None)

        self.addCleanup(finish_stranded_transfers)
        shutdown = threading.Thread(
            target=self.transfer_manager.shutdown, daemon=True
        )
        with mock.patch.object(
            s3transfer.crt.CRTTransferCoordinator,
            'result',
            autospec=True,
            side_effect=finish_first_then_interrupt,
        ):
            shutdown.start()
            shutdown.join(5)
        self.assertFalse(shutdown.is_alive())
        self.assertTrue(all(future.done() for future in futures))

    def test_shutdown_waits_for_subscriber_done_callbacks(self):
        self.s3_crt_client.make_request.side_effect = None
        self.s3_crt_client.make_request.return_value = self.s3_request
        on_done_started = threading.Event()
        release_on_done = threading.Event()

        class BlockingSubscriber(BaseSubscriber):
            def on_done(self, future, **kwargs):
                on_done_started.set()
                release_on_done.wait(RESULT_TIMEOUT)

        self.addCleanup(release_on_done.set)
        self.transfer_manager.upload(
            self.filename, self.bucket, self.key, {}, [BlockingSubscriber()]
        )
        on_done = threading.Thread(
            target=self._invoke_done_callbacks, daemon=True
        )
        on_done.start()
        self.addCleanup(on_done.join, RESULT_TIMEOUT)
        self.assertTrue(on_done_started.wait(RESULT_TIMEOUT))

        shutdown = threading.Thread(
            target=self.transfer_manager.shutdown, daemon=True
        )
        shutdown.start()
        shutdown.join(0.2)
        self.assertTrue(shutdown.is_alive())

        release_on_done.set()
        shutdown.join(RESULT_TIMEOUT)
        self.assertFalse(shutdown.is_alive())

    def test_serializer_error_handling(self):
        class SerializationException(Exception):
            pass

        class ExceptionRaisingSerializer(
            s3transfer.crt.BaseCRTRequestSerializer
        ):
            def serialize_http_request(self, transfer_type, future):
                raise SerializationException()

        not_impl_serializer = ExceptionRaisingSerializer()
        transfer_manager = s3transfer.crt.CRTTransferManager(
            crt_client_factory=self.crt_client_factory,
            crt_request_serializer=not_impl_serializer,
        )
        future = transfer_manager.upload(
            self.filename, self.bucket, self.key, {}, []
        )

        with self.assertRaises(SerializationException):
            future.result()

    def test_crt_s3_client_error_handling(self):
        self.s3_crt_client.make_request.side_effect = (
            awscrt.exceptions.from_code(0)
        )
        future = self.transfer_manager.upload(
            self.filename, self.bucket, self.key, {}, []
        )
        with self.assertRaises(awscrt.exceptions.AwsCrtError):
            future.result()


class FakeNativeS3Request:
    def __init__(self, native_callbacks, key):
        weakref.finalize(self, native_callbacks.pop, key, None)

    def cancel(self):
        pass


class NativeLikeS3Client:
    """Like awscrt, keeps each request's callbacks until the request is freed
    and finishes requests on another thread.
    """

    def __init__(self):
        self.native_callbacks = {}
        self.threads = []
        self.release = threading.Event()
        self._next_key = 0
        self._lock = threading.Lock()

    def make_request(self, **kwargs):
        with self._lock:
            key = self._next_key
            self._next_key += 1
        self.native_callbacks[key] = kwargs['on_done']
        request = FakeNativeS3Request(self.native_callbacks, key)
        thread = threading.Thread(target=self._finish, args=(key,))
        self.threads.append(thread)
        thread.start()
        return request

    def _finish(self, key):
        self.release.wait(RESULT_TIMEOUT)
        self.native_callbacks[key](error=None)


@requires_crt()
class TestCRTTransferLifetime(unittest.TestCase):
    def setUp(self):
        self.files = FileCreator()
        self.addCleanup(self.files.remove_all)
        self.filename = self.files.create_file('myfile', 'content')
        session = Session()
        session.set_config_variable('region', 'us-west-2')
        self.client = NativeLikeS3Client()
        self.transfer_manager = s3transfer.crt.CRTTransferManager(
            crt_client_factory=lambda region=None: self.client,
            crt_request_serializer=(
                s3transfer.crt.BotocoreCRTRequestSerializer(session)
            ),
        )

    def test_finished_transfers_release_coordinator_and_request(self):
        coordinators = []
        for i in range(50):
            future = self.transfer_manager.upload(
                self.filename, 'bucket', f'key{i}', {}, []
            )
            coordinators.append(weakref.ref(future._coordinator))
            del future
        self.client.release.set()
        for thread in self.client.threads:
            thread.join(RESULT_TIMEOUT)
        gc.collect()
        self.assertEqual([c for c in coordinators if c() is not None], [])
        self.assertEqual(self.client.native_callbacks, {})
        self.transfer_manager.shutdown()


MULTIPART_THRESHOLD = 8 * 1024 * 1024
DOWNLOADED_CONTENT = 'content'


@pytest.fixture
def files():
    file_creator = FileCreator()
    yield file_creator
    file_creator.remove_all()


@pytest.fixture
def filename(files):
    return files.full_path('myfile')


@pytest.fixture
def crt_client(files):
    client = mock.Mock(awscrt.s3.S3Client)

    def simulate_make_request(**kwargs):
        files.create_file(
            kwargs['recv_filepath'], DOWNLOADED_CONTENT, mode='w'
        )
        kwargs['on_done'](error=None)
        return mock.Mock(awscrt.s3.S3Request)

    client.make_request.side_effect = simulate_make_request
    return client


@pytest.fixture
def request_serializer():
    session = Session()
    session.set_config_variable('region', 'us-west-2')
    return s3transfer.crt.BotocoreCRTRequestSerializer(session)


@pytest.fixture
def download(crt_client, request_serializer, filename):
    """Downloads an object of a given size and returns the crt request args"""

    def _download(size, multipart_threshold, subscribers=None):
        transfer_manager = s3transfer.crt.CRTTransferManager(
            crt_client_factory=lambda region=None: crt_client,
            crt_request_serializer=request_serializer,
            transfer_config=s3transfer.crt.CRTTransferConfig(
                multipart_threshold=multipart_threshold
            ),
        )
        subscribers = [FileSizeProvider(size), ETagProvider('"etag"')] + (
            subscribers or []
        )
        transfer_manager.download(
            'test_bucket', 'test_key', filename, {}, subscribers
        ).result()
        return crt_client.make_request.call_args[1]

    return _download


class TestDownloadMultipartThreshold:
    @pytest.mark.parametrize(
        'size', [MULTIPART_THRESHOLD - 1, MULTIPART_THRESHOLD]
    )
    def test_within_threshold_downloads_in_single_request(
        self, download, size
    ):
        request_args = download(size, MULTIPART_THRESHOLD)
        assert request_args['type'] == awscrt.s3.S3RequestType.DEFAULT
        assert request_args['operation_name'] == 'GetObject'
        assert request_args['request'].headers.get('Content-Length') is None
        assert request_args['request'].body_stream is None

    def test_above_threshold_splits_download(self, download):
        request_args = download(MULTIPART_THRESHOLD + 1, MULTIPART_THRESHOLD)
        assert request_args['type'] == awscrt.s3.S3RequestType.GET_OBJECT
        assert 'operation_name' not in request_args

    def test_unset_threshold_splits_download(self, download):
        request_args = download(1, None)
        assert request_args['type'] == awscrt.s3.S3RequestType.GET_OBJECT

    @pytest.mark.parametrize(
        'subscriber',
        [
            FullObjectChecksumProvider(
                FullObjectChecksum('crc32', 'AAAAAA==')
            ),
            FullObjectChecksumUnavailableMarker(),
        ],
    )
    def test_single_request_download_ignores_full_object_checksum(
        self, download, subscriber
    ):
        request_args = download(
            MULTIPART_THRESHOLD, MULTIPART_THRESHOLD, [subscriber]
        )
        assert request_args['type'] == awscrt.s3.S3RequestType.DEFAULT
        assert request_args['checksum_config'] == awscrt.s3.S3ChecksumConfig(
            validate_response=True
        )
        assert request_args['request'].headers.get('If-Match') is None

    def test_above_threshold_validates_against_full_object_checksum(
        self, download
    ):
        checksum = FullObjectChecksum('crc32', 'AAAAAA==')
        request_args = download(
            MULTIPART_THRESHOLD + 1,
            MULTIPART_THRESHOLD,
            [FullObjectChecksumProvider(checksum)],
        )
        assert request_args['type'] == awscrt.s3.S3RequestType.GET_OBJECT
        assert request_args['checksum_config'] == awscrt.s3.S3ChecksumConfig(
            validate_response=True,
            expected_checksum='AAAAAA==',
            expected_checksum_algorithm=awscrt.s3.S3ChecksumAlgorithm.CRC32,
        )
        assert request_args['request'].headers.get('If-Match') == '"etag"'

    def test_single_request_download_writes_file(self, download, filename):
        download(MULTIPART_THRESHOLD - 1, MULTIPART_THRESHOLD)
        with open(filename) as f:
            assert f.read() == DOWNLOADED_CONTENT
