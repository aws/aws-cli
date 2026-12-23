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
import socket
import unittest

import urllib3.exceptions
from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
)

from awscli.customizations.amplifygen3.exceptions import (
    AuthError,
    ConfigError,
    GitConnectionError,
    GitLabConnectionError,
    NetworkError,
    AmplifyError,
    AmplifyQuotaExceededError,
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
    AmplifyServiceError,
    AmplifyThrottledError,
    ValidationError,
    _infer_retryable,
    _no_message_fallback,
    translate_client_error,
    translate_connection_error,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    UNREACHABLE_RC,
)


def _client_error(
    code='BadRequestException',
    message='bad input',
    status=400,
    request_id='req-123',
    error_type=None,
):
    error_body = {'Code': code, 'Message': message}
    if error_type is not None:
        error_body['Type'] = error_type
    return ClientError(
        {
            'Error': error_body,
            'ResponseMetadata': {
                'HTTPStatusCode': status,
                'RequestId': request_id,
            },
        },
        'SomeOperation',
    )


class TestAmplifyErrorEnvelope(unittest.TestCase):
    def test_message_only_construction_unchanged(self):
        err = AmplifyError('something broke')
        self.assertEqual(str(err), 'something broke')
        self.assertEqual(err.exit_code, GENERAL_ERROR_RC)
        self.assertIsNone(err.hint)
        self.assertIsNone(err.retryable)
        self.assertIsNone(err.code)
        self.assertIsNone(err.request_id)

    def test_envelope_fields_are_keyword_only(self):
        with self.assertRaises(TypeError):
            AmplifyError('msg', 'hint-as-positional')

    def test_envelope_fields_stored(self):
        err = AmplifyError(
            'msg',
            hint='do the thing',
            retryable=True,
            code='APP_NOT_FOUND',
            request_id='abc',
        )
        self.assertEqual(err.hint, 'do the thing')
        self.assertTrue(err.retryable)
        self.assertEqual(err.code, 'APP_NOT_FOUND')
        self.assertEqual(err.request_id, 'abc')
        # str() stays just the message.
        self.assertEqual(str(err), 'msg')

    def test_instance_retryable_overrides_class_default(self):
        err = ValidationError('bad', retryable=True)
        self.assertTrue(err.retryable)

    def test_subclass_retryable_defaults(self):
        self.assertFalse(ValidationError('x').retryable)
        self.assertFalse(AuthError('x').retryable)
        self.assertFalse(ConfigError('x').retryable)
        self.assertFalse(GitConnectionError('x').retryable)
        self.assertFalse(GitLabConnectionError('x').retryable)
        self.assertFalse(AmplifyResourceNotFoundError('x').retryable)
        self.assertFalse(AmplifyResourceConflictError('x').retryable)
        self.assertTrue(NetworkError('x').retryable)
        self.assertTrue(AmplifyThrottledError('x').retryable)
        self.assertTrue(AmplifyServiceError('x').retryable)

    def test_throttled_error_has_default_hint(self):
        err = AmplifyThrottledError('Throttled.')
        self.assertEqual(err.hint, 'Wait a moment and retry the command.')
        # Explicit hint wins.
        err = AmplifyThrottledError('Throttled.', hint='custom')
        self.assertEqual(err.hint, 'custom')

    def test_existing_except_amplify_error_still_catches_subclasses(self):
        for exc_cls in (
            AmplifyThrottledError,
            AmplifyServiceError,
            AmplifyResourceNotFoundError,
        ):
            with self.assertRaises(AmplifyError):
                raise exc_cls('x')


class TestFromClientError(unittest.TestCase):
    def test_extracts_request_id_and_service_message(self):
        wire = _client_error(message='App does not exist', status=404)
        err = AmplifyResourceNotFoundError.from_client_error(wire)
        self.assertEqual(str(err), 'App does not exist')
        self.assertEqual(err.request_id, 'req-123')
        self.assertFalse(err.retryable)

    def test_explicit_message_overrides_wire_message(self):
        wire = _client_error(message='wire text')
        err = AmplifyError.from_client_error(
            wire, "App 'x' not found.", hint='Run list.'
        )
        self.assertEqual(str(err), "App 'x' not found.")
        self.assertEqual(err.hint, 'Run list.')
        # The wire detail is still preserved via request_id.
        self.assertEqual(err.request_id, 'req-123')

    def test_500_is_retryable(self):
        wire = _client_error(code='InternalFailureException', status=500)
        err = AmplifyError.from_client_error(wire)
        self.assertTrue(err.retryable)

    def test_429_is_retryable(self):
        wire = _client_error(code='SomethingElse', status=429)
        err = AmplifyError.from_client_error(wire)
        self.assertTrue(err.retryable)

    def test_400_is_not_retryable(self):
        wire = _client_error(status=400)
        err = AmplifyError.from_client_error(wire)
        self.assertFalse(err.retryable)

    def test_explicit_retryable_wins_over_inference(self):
        wire = _client_error(status=500)
        err = AmplifyError.from_client_error(wire, retryable=False)
        self.assertFalse(err.retryable)

    def test_missing_response_fields_tolerated(self):
        wire = ClientError({}, 'SomeOperation')
        err = AmplifyError.from_client_error(wire)
        self.assertIsNone(err.request_id)
        self.assertIsNone(err.retryable)
        # Never botocore's 'An error occurred (X) when calling the Y
        # operation' prose - that is what this layer exists to avoid.
        self.assertNotIn('SomeOperation', str(err))
        self.assertNotIn('An error occurred', str(err))
        self.assertIn('did not return details', str(err))

    def test_code_passthrough(self):
        wire = _client_error()
        err = AmplifyError.from_client_error(wire, code='ENV_VAR_KEY_RESERVED')
        self.assertEqual(err.code, 'ENV_VAR_KEY_RESERVED')


class TestWithMessage(unittest.TestCase):
    def test_preserves_envelope_and_class(self):
        err = AmplifyResourceConflictError(
            'service wording',
            hint='original hint',
            code='SOME_CODE',
            request_id='req-7',
            wire_code='ResourceConflictException',
            status=409,
        )
        replaced = err.with_message("Integration 'foo' already exists.")

        self.assertIsInstance(replaced, AmplifyResourceConflictError)
        self.assertEqual(str(replaced), "Integration 'foo' already exists.")
        self.assertEqual(replaced.hint, 'original hint')
        self.assertEqual(replaced.code, 'SOME_CODE')
        self.assertEqual(replaced.request_id, 'req-7')
        self.assertEqual(replaced.wire_code, 'ResourceConflictException')
        self.assertEqual(replaced.status, 409)
        self.assertFalse(replaced.retryable)

    def test_preserves_deployment_id_and_show_ids(self):
        err = AmplifyError('m', deployment_id='d-1', show_ids=True)
        replaced = err.with_message('n')
        self.assertEqual(replaced.deployment_id, 'd-1')
        self.assertTrue(replaced.show_ids)

    def test_can_override_hint_and_retryable(self):
        err = AmplifyError('m', hint='old', retryable=False)
        replaced = err.with_message('n', hint='new', retryable=True)
        self.assertEqual(replaced.hint, 'new')
        self.assertTrue(replaced.retryable)

    def test_leaves_original_untouched(self):
        err = AmplifyError('original')
        err.with_message('replaced')
        self.assertEqual(str(err), 'original')

    def _reworded_from_wire(self):
        """Reproduce the real path: proxy translates, handler rewords."""
        wire = ClientError(
            {
                'Error': {
                    'Code': 'ResourceConflictException',
                    'Message': 'raw service wording',
                }
            },
            'DeleteNetworkConnector',
        )
        try:
            try:
                raise wire
            except ClientError as e:
                raise translate_client_error(e) from e
        except AmplifyError as e:
            return wire, e.with_message('friendly wording')

    def test_inherits_cause_rather_than_chaining_to_the_original(self):
        wire, reworded = self._reworded_from_wire()
        self.assertIs(reworded.__cause__, wire)
        self.assertTrue(reworded.__suppress_context__)

    def test_rewording_adds_no_link_to_the_exception_chain(self):
        """The chain is the wire failure then what the user sees.

        Without this, rewording inserts an identical error of the same
        class in between, so a traceback reads
        ``ClientError -> AmplifyError -> AmplifyError``.
        """
        wire = ClientError(
            {'Error': {'Code': 'ResourceConflictException', 'Message': 'raw'}},
            'DeleteNetworkConnector',
        )
        with self.assertRaises(AmplifyError) as ctx:
            try:
                try:
                    raise wire
                except ClientError as e:
                    raise translate_client_error(e) from e
            except AmplifyError as e:
                raise e.with_message('friendly wording')

        chain = []
        current = ctx.exception
        while current is not None:
            chain.append(type(current))
            current = current.__cause__
        self.assertEqual(chain, [AmplifyResourceConflictError, ClientError])

    def test_cause_is_none_when_the_error_never_came_off_the_wire(self):
        """A locally built error has no cause, and that stays true."""
        reworded = AmplifyError('local').with_message('reworded')
        self.assertIsNone(reworded.__cause__)


class TestTranslateClientError(unittest.TestCase):
    """The wire code / status to error class mapping.

    Statuses are the ones modeled in
    ``botocore/data/amplifygen3/2025-09-18/service-2.json``.
    """

    def _translate(self, code, status):
        return translate_client_error(_client_error(code=code, status=status))

    #: The names the shipped model throws. Dropping one of them from
    #: ``_ERROR_CLASS_BY_WIRE_CODE`` degrades silently (the status-class
    #: fallback still reaches the right class for a 409/429/500, but
    #: only when the response carries a status), which is exactly why
    #: they are asserted by name here.
    _CANONICAL_CASES = [
        ('ValidationException', 400, ValidationError),
        ('ServiceQuotaExceededException', 402, AmplifyQuotaExceededError),
        ('AccessDeniedException', 403, AuthError),
        ('ResourceNotFoundException', 404, AmplifyResourceNotFoundError),
        ('ConflictException', 409, AmplifyResourceConflictError),
        ('ThrottlingException', 429, AmplifyThrottledError),
        ('InternalServerException', 500, AmplifyServiceError),
    ]

    #: Earlier error names, still mapped for the stages whose model
    #: throws them. Tested so that dropping one is a deliberate act.
    _LEGACY_CASES = [
        ('BadRequestException', 400, ValidationError),
        ('LimitExceededException', 400, AmplifyQuotaExceededError),
        ('ResourceConflictException', 409, AmplifyResourceConflictError),
        ('DomainAlreadyExistsException', 409, AmplifyResourceConflictError),
        ('DomainConflictException', 409, AmplifyResourceConflictError),
        ('TooManyRequestsException', 429, AmplifyThrottledError),
        ('InternalFailureException', 500, AmplifyServiceError),
    ]

    def test_modeled_shapes_map_to_expected_classes(self):
        for code, status, expected in self._CANONICAL_CASES:
            with self.subTest(code=code):
                self.assertIsInstance(self._translate(code, status), expected)

    def test_legacy_shapes_still_map_to_expected_classes(self):
        for code, status, expected in self._LEGACY_CASES:
            with self.subTest(code=code):
                self.assertIsInstance(self._translate(code, status), expected)

    def test_canonical_names_are_mapped_by_name_not_by_status(self):
        """The status-class fallback must not be what makes these pass.

        A response with no status is the sharp case: it forces the name
        lookup, so a canonical name missing from
        ``_ERROR_CLASS_BY_WIRE_CODE`` collapses to the ``AmplifyError``
        base class instead of quietly landing on the right class via
        its HTTP status.
        """
        for code, _, expected in self._CANONICAL_CASES:
            with self.subTest(code=code):
                self.assertIsInstance(self._translate(code, None), expected)

    def test_pending_fork_pr_not_found_is_422_not_404(self):
        """The only 422 in the API; a status-based rule would misfile it."""
        err = self._translate('PendingForkPullRequestNotFoundException', 422)
        self.assertIsInstance(err, AmplifyResourceNotFoundError)

    def test_role_not_assumable_is_validation_despite_409(self):
        """A 409 by status, but a customer IAM misconfiguration."""
        err = self._translate('RoleNotAssumableException', 409)
        self.assertIsInstance(err, ValidationError)
        self.assertNotIsInstance(err, AmplifyResourceConflictError)

    def test_validation_exception_has_no_status_in_the_model(self):
        """Reachable by name only, so the name lookup must come first."""
        err = self._translate('ValidationException', None)
        self.assertIsInstance(err, ValidationError)

    def test_unmodeled_failure_arrives_as_stringified_status(self):
        """botocore sets Error.Code to str(status) with no errortype header.

        There is no name to key off in that case, so the status class is
        the only signal available.
        """
        err = self._translate('500', 500)
        self.assertIsInstance(err, AmplifyServiceError)
        self.assertTrue(err.retryable)

    def test_unknown_code_falls_back_to_status_class(self):
        self.assertIsInstance(
            self._translate('BrandNewException', 503), AmplifyServiceError
        )
        self.assertIsInstance(
            self._translate('BrandNewException', 404),
            AmplifyResourceNotFoundError,
        )

    def test_unknown_code_and_no_status_stays_base_class(self):
        err = self._translate('BrandNewException', None)
        self.assertIs(type(err), AmplifyError)
        self.assertIsNone(err.retryable)

    def test_carries_wire_metadata_and_request_id(self):
        err = self._translate('ResourceNotFoundException', 404)
        self.assertEqual(err.wire_code, 'ResourceNotFoundException')
        self.assertEqual(err.status, 404)
        self.assertEqual(err.request_id, 'req-123')

    def test_explicit_message_and_hint_are_applied(self):
        err = translate_client_error(
            _client_error(status=404, code='ResourceNotFoundException'),
            "App 'x' not found.",
            hint='Run list.',
        )
        self.assertEqual(str(err), "App 'x' not found.")
        self.assertEqual(err.hint, 'Run list.')

    def test_throttle_code_from_another_client_maps_to_throttled(self):
        """logs / route53 throttling reaching us through a 400."""
        self.assertIsInstance(
            self._translate('ThrottlingException', 400), AmplifyThrottledError
        )

    def test_domain_conflicts_map_to_the_generic_conflict_class(self):
        """No caller distinguishes them, so no subclasses are warranted.

        The service already words the two cases differently - "already
        associated with app 'p'" versus "associated with another
        app in this region" - and its wording passes through.
        """
        for code in (
            'DomainAlreadyExistsException',
            'DomainConflictException',
        ):
            with self.subTest(code=code):
                err = self._translate(code, 409)
                self.assertIs(type(err), AmplifyResourceConflictError)

    def test_no_message_never_leaks_botocore_prose(self):
        """A response with no Message must not fall back to str(error)."""
        wire = ClientError(
            {
                'Error': {'Code': 'InternalFailureException'},
                'ResponseMetadata': {'HTTPStatusCode': 500},
            },
            'GetApp',
        )
        err = translate_client_error(wire)
        self.assertNotIn('An error occurred', str(err))
        self.assertNotIn('GetApp', str(err))
        self.assertIn('did not return details', str(err))

    def test_no_message_fallback_distinguishes_fault_side(self):
        self.assertIn('encountered an error', _no_message_fallback(500))
        self.assertIn('rejected the request', _no_message_fallback(400))
        self.assertIn('rejected the request', _no_message_fallback(None))


class TestInferRetryable(unittest.TestCase):
    def test_amplify_model_retryable_codes(self):
        """Codes that exist in the Amplify service model."""
        self.assertTrue(
            _infer_retryable(None, 'TooManyRequestsException', None)
        )
        self.assertTrue(
            _infer_retryable(None, 'InternalFailureException', None)
        )

    def test_throttle_codes_from_other_clients_the_cli_creates(self):
        """logs / route53 / iam / sts / secretsmanager throttle codes."""
        for code in (
            'Throttling',
            'ThrottlingException',
            'RequestLimitExceeded',
            'ServiceUnavailableException',
            'PriorRequestNotComplete',
            'SlowDown',
        ):
            self.assertTrue(_infer_retryable(None, code, None), code)

    def test_quota_codes_are_not_retryable(self):
        """Quota exhaustion needs a limit increase, not a retry.

        botocore's own throttle list lumps ``LimitExceededException`` in
        with throttling; Amplify models it as a 400 quota error, so the
        quota check must win.
        """
        self.assertFalse(
            _infer_retryable(None, 'LimitExceededException', None)
        )
        self.assertFalse(
            _infer_retryable(None, 'ServiceQuotaExceededException', None)
        )

    def test_quota_code_precedes_5xx_status(self):
        self.assertFalse(_infer_retryable(None, 'LimitExceededException', 500))

    def test_http_status_classes(self):
        self.assertTrue(_infer_retryable(None, '', 500))
        self.assertTrue(_infer_retryable(None, '', 503))
        self.assertTrue(_infer_retryable(None, '', 429))
        self.assertFalse(_infer_retryable(None, '', 400))
        self.assertFalse(_infer_retryable(None, '', 404))
        self.assertFalse(_infer_retryable(None, '', 409))

    def test_error_type_fallback(self):
        self.assertTrue(_infer_retryable('Receiver', '', None))
        self.assertFalse(_infer_retryable('Sender', '', None))

    def test_unknown_returns_none(self):
        self.assertIsNone(_infer_retryable(None, '', None))

    def test_wire_code_precedes_status(self):
        # A throttle code with an odd status is still retryable.
        self.assertTrue(
            _infer_retryable(None, 'TooManyRequestsException', 400)
        )

    def test_every_retryable_code_is_reachable_from_a_real_client(self):
        """Guard against re-adding codes no Amplify CLI call path can emit.

        Each entry must be either an Amplify model error or a throttle
        code from a service the CLI creates a client for. 5xx codes are
        covered by the status-class check and must not be listed.
        """
        from awscli.customizations.amplifygen3.exceptions import (
            _RETRYABLE_WIRE_CODES,
        )

        unreachable = {'InternalServerError', 'RequestTimeout'}
        self.assertEqual(_RETRYABLE_WIRE_CODES & unreachable, set())


def _name_resolution_error(host, resolver):
    """urllib3's error for a host name that did not resolve.

    urllib3 2 raises ``NameResolutionError``. urllib3 1.26, which the CLI
    also supports, has no such class and raises ``NewConnectionError``.
    """
    name_error = getattr(urllib3.exceptions, 'NameResolutionError', None)
    if name_error is not None:
        return name_error(host, None, resolver)
    return urllib3.exceptions.NewConnectionError(
        None, f'Failed to establish a new connection: {resolver}'
    )


def _resolver_failure(code=socket.EAI_NONAME, url=None):
    """An ``EndpointConnectionError`` as botocore raises it when DNS fails.

    The chain matches the real one: ``EndpointConnectionError`` holding
    urllib3's error (see :func:`_name_resolution_error`), which was raised
    from the resolver's own ``gaierror``.
    """
    url = url or 'https://amplifygen3.us-west-1.api.aws/apps'
    try:
        try:
            raise socket.gaierror(code, 'name resolution failed')
        except socket.gaierror as resolver:
            raise _name_resolution_error(
                'amplifygen3.us-west-1.api.aws', resolver
            ) from resolver
    except urllib3.exceptions.HTTPError as dns:
        return EndpointConnectionError(endpoint_url=url, error=dns)


class TestTranslateConnectionErrorRegion(unittest.TestCase):
    """A hostname that does not exist means Amplify is not in the Region.

    Nothing is sent, so the service says nothing. The error names the
    Region and gives no retry advice. Any other connection failure keeps
    the generic message.
    """

    def test_missing_amplify_hostname_names_the_region(self):
        err = translate_connection_error(_resolver_failure())
        self.assertIsInstance(err, NetworkError)
        self.assertEqual(
            str(err), 'Amplify is not available in the us-west-1 Region.'
        )
        self.assertIn('--region', err.hint)

    def test_it_is_not_retryable_and_says_so_in_the_output(self):
        err = translate_connection_error(_resolver_failure())
        self.assertIs(err.retryable, False)

    def test_exit_code_is_still_unreachable(self):
        err = translate_connection_error(_resolver_failure())
        self.assertEqual(err.exit_code, UNREACHABLE_RC)

    def test_hostname_is_not_shown(self):
        err = translate_connection_error(_resolver_failure())
        self.assertNotIn('api.aws', str(err) + err.hint)

    def test_no_data_answer_counts_as_a_missing_name(self):
        code = getattr(socket, 'EAI_NODATA', None)
        if code is None:
            self.skipTest('EAI_NODATA does not exist on this platform')
        err = translate_connection_error(_resolver_failure(code=code))
        self.assertIn('not available in the us-west-1 Region', str(err))

    def test_temporary_resolver_failure_keeps_the_generic_message(self):
        # EAI_AGAIN: the resolver could not be asked, which says nothing
        # about whether the name exists.
        err = translate_connection_error(
            _resolver_failure(code=socket.EAI_AGAIN)
        )
        self.assertEqual(str(err), 'Could not reach Amplify.')
        self.assertTrue(err.retryable)

    def test_custom_endpoint_is_never_blamed_on_the_region(self):
        err = translate_connection_error(
            _resolver_failure(url='https://nope.invalid/apps')
        )
        self.assertEqual(str(err), 'Could not reach Amplify.')
        self.assertTrue(err.retryable)

    def test_refused_connection_on_the_amplify_host_stays_generic(self):
        # The name resolved, so the Region has an endpoint.
        try:
            try:
                raise ConnectionRefusedError(61, 'refused')
            except ConnectionRefusedError as refused:
                raise urllib3.exceptions.NewConnectionError(
                    None, 'refused'
                ) from refused
        except urllib3.exceptions.NewConnectionError as conn:
            error = EndpointConnectionError(
                endpoint_url='https://amplifygen3.us-west-2.api.aws/apps',
                error=conn,
            )
        err = translate_connection_error(error)
        self.assertEqual(str(err), 'Could not reach Amplify.')
        self.assertTrue(err.retryable)

    def test_error_without_a_recorded_cause_stays_generic(self):
        err = translate_connection_error(
            EndpointConnectionError(
                endpoint_url='https://amplifygen3.us-west-1.api.aws/apps'
            )
        )
        self.assertEqual(str(err), 'Could not reach Amplify.')

    def test_connect_timeout_stays_generic(self):
        err = translate_connection_error(
            ConnectTimeoutError(
                endpoint_url='https://amplifygen3.us-west-1.api.aws/apps'
            )
        )
        self.assertEqual(str(err), 'Could not reach Amplify.')
        self.assertTrue(err.retryable)


if __name__ == '__main__':
    unittest.main()
