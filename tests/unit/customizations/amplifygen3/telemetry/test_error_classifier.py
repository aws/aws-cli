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
import errno
import subprocess

import pytest
import urllib3.exceptions as urllib3_exceptions
from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    NoCredentialsError,
    NoRegionError,
    ParamValidationError,
    ProfileNotFound,
    ReadTimeoutError,
    SSOTokenLoadError,
    UnauthorizedSSOTokenError,
    UnknownServiceError,
)

from awscli.customizations.amplifygen3.error_category import (
    ALL_CATEGORIES,
    CLI_ERROR,
    CUSTOMER_ERROR,
    SERVICE_ERROR,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyQuotaExceededError,
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
    AmplifyServiceError,
    AmplifyThrottledError,
    AuthError,
    ConfigError,
    DeploymentFailedError,
    GitConnectionError,
    GitLabConnectionError,
    InternalCLIError,
    NetworkError,
    OperationFailedError,
    ReportedFailure,
    SelectionCancelled,
    UnexpectedResponseError,
    UnknownOutcomeError,
    ValidationError,
    translate_client_error,
)
from awscli.customizations.amplifygen3.exit_codes import (
    DELETING_RC,
    GENERAL_ERROR_RC,
    IN_PROGRESS_RC,
)
from awscli.customizations.amplifygen3.telemetry.error_classifier import (
    Outcome,
    classify_outcome,
)
from awscli.customizations.amplifygen3.waiter import WaitTimeout


def _client_error(code, status, operation='SomeOperation'):
    return ClientError(
        {
            'Error': {'Code': code, 'Message': 'the service said no'},
            'ResponseMetadata': {'HTTPStatusCode': status},
        },
        operation,
    )


def _raised_from(error, cause):
    """``error`` as it looks after ``raise error from cause``."""
    error.__cause__ = cause
    return error


def _category(exception):
    return classify_outcome(GENERAL_ERROR_RC, exception).error_category


# --- exits with no exception ---------------------------------------------


def test_success_has_no_category():
    assert classify_outcome(0) == Outcome('Success', None)


@pytest.mark.parametrize(
    'exit_code, reason',
    [(IN_PROGRESS_RC, 'InProgress'), (DELETING_RC, 'Deleting')],
)
def test_state_codes_are_not_failures(exit_code, reason):
    assert classify_outcome(exit_code) == Outcome(reason, None)


@pytest.mark.parametrize('exit_code', [1, 2, 252, GENERAL_ERROR_RC])
def test_returned_failure_code_is_a_cli_error(exit_code):
    # A failing command must raise so the failure has a cause.
    assert classify_outcome(exit_code) == Outcome('UnreportedExit', CLI_ERROR)


# --- cancels --------------------------------------------------------------


@pytest.mark.parametrize(
    'exception',
    [KeyboardInterrupt(), SelectionCancelled('Selection cancelled.')],
)
def test_cancel_is_not_a_failure(exception):
    assert classify_outcome(130, exception) == Outcome('UserCancelled', None)


# --- AmplifyError subclasses carry their category -------------------------


@pytest.mark.parametrize(
    'exception, reason, category',
    [
        (AuthError('bad creds'), 'Amplify/AuthError', CUSTOMER_ERROR),
        (ConfigError('missing'), 'Amplify/ConfigError', CUSTOMER_ERROR),
        (ValidationError('bad'), 'Amplify/ValidationError', CUSTOMER_ERROR),
        (NetworkError('down'), 'Amplify/NetworkError', CUSTOMER_ERROR),
        (
            GitConnectionError('x'),
            'Amplify/GitConnectionError',
            CUSTOMER_ERROR,
        ),
        (
            GitLabConnectionError('x'),
            'Amplify/GitLabConnectionError',
            CUSTOMER_ERROR,
        ),
        (
            AmplifyResourceNotFoundError('x'),
            'Amplify/AmplifyResourceNotFoundError',
            CUSTOMER_ERROR,
        ),
        (
            AmplifyResourceConflictError('x'),
            'Amplify/AmplifyResourceConflictError',
            CUSTOMER_ERROR,
        ),
        (
            AmplifyQuotaExceededError('x'),
            'Amplify/AmplifyQuotaExceededError',
            CUSTOMER_ERROR,
        ),
        (
            AmplifyServiceError('x'),
            'Amplify/AmplifyServiceError',
            SERVICE_ERROR,
        ),
        (
            AmplifyThrottledError('x'),
            'Amplify/AmplifyThrottledError',
            SERVICE_ERROR,
        ),
        (
            UnknownOutcomeError('x'),
            'Amplify/UnknownOutcomeError',
            SERVICE_ERROR,
        ),
        (WaitTimeout('x'), 'Amplify/WaitTimeout', SERVICE_ERROR),
        (InternalCLIError('x'), 'Amplify/InternalCLIError', CLI_ERROR),
        (
            UnexpectedResponseError('x'),
            'Amplify/UnexpectedResponseError',
            SERVICE_ERROR,
        ),
        (
            OperationFailedError('x'),
            'Amplify/OperationFailedError',
            SERVICE_ERROR,
        ),
    ],
)
def test_subclass_category(exception, reason, category):
    assert classify_outcome(GENERAL_ERROR_RC, exception) == Outcome(
        reason,
        category,
    )


def test_every_category_is_a_known_value():
    for cls in (
        AuthError,
        ConfigError,
        ValidationError,
        NetworkError,
        UnknownOutcomeError,
        GitConnectionError,
        GitLabConnectionError,
        AmplifyResourceConflictError,
        AmplifyResourceNotFoundError,
        AmplifyThrottledError,
        AmplifyServiceError,
        AmplifyQuotaExceededError,
        WaitTimeout,
        InternalCLIError,
        UnexpectedResponseError,
        OperationFailedError,
    ):
        assert cls.category in ALL_CATEGORIES, cls


@pytest.mark.parametrize(
    'error, kept, category',
    [
        (InternalCLIError('x'), {}, CLI_ERROR),
        # deploy rewords a failed deployment to add the logs hint; the
        # rewording must not reset the category to the unknown-code default.
        (
            DeploymentFailedError('x', reason_code='BUILD_FAILED'),
            {'reason_code': 'BUILD_FAILED'},
            CUSTOMER_ERROR,
        ),
        (
            WaitTimeout('x', last_status='ENABLING'),
            {'last_status': 'ENABLING'},
            SERVICE_ERROR,
        ),
        (
            WaitTimeout('x', caller_deadline=True),
            {'caller_deadline': True},
            CUSTOMER_ERROR,
        ),
    ],
)
def test_with_message_keeps_the_class_and_its_state(error, kept, category):
    reworded = error.with_message('reworded')
    assert type(reworded) is type(error)
    assert str(reworded) == 'reworded'
    for attr, value in kept.items():
        assert getattr(reworded, attr) == value
    assert _category(reworded) == category


@pytest.mark.parametrize(
    'reason_code, category',
    [
        ('BUILD_FAILED', CUSTOMER_ERROR),
        ('GIT_CLONE_FAILED', CUSTOMER_ERROR),
        ('ROLE_NOT_ASSUMABLE', CUSTOMER_ERROR),
        ('INTERNAL_SERVICE_ERROR', SERVICE_ERROR),
        ('SOURCE_DOWNLOAD_FAILED', SERVICE_ERROR),
        ('A_CODE_ADDED_LATER', SERVICE_ERROR),
        (None, SERVICE_ERROR),
    ],
)
def test_deployment_failure_is_attributed_by_reason_code(
    reason_code, category
):
    error = DeploymentFailedError('failed', reason_code=reason_code)
    assert classify_outcome(GENERAL_ERROR_RC, error) == Outcome(
        'Amplify/DeploymentFailedError',
        category,
    )


def test_a_wait_timeout_on_the_callers_deadline_is_the_customers():
    timeout = WaitTimeout('x', last_status='ENABLING')
    assert _category(timeout) == SERVICE_ERROR
    marked = timeout.with_caller_deadline()
    assert _category(marked) == CUSTOMER_ERROR
    assert marked.last_status == 'ENABLING'
    assert str(marked) == 'x'


# --- bare AmplifyError: inferred -------------------------------------------


def test_bare_amplify_error_reason():
    assert (
        classify_outcome(GENERAL_ERROR_RC, AmplifyError('x')).exit_reason
        == 'AmplifyError'
    )


def test_bare_amplify_error_with_no_signal_is_a_customer_error():
    assert _category(AmplifyError('Not a git repository.')) == CUSTOMER_ERROR


@pytest.mark.parametrize(
    'error_cls, category',
    [
        (InternalCLIError, CLI_ERROR),
        (UnexpectedResponseError, SERVICE_ERROR),
        (ValidationError, CUSTOMER_ERROR),
    ],
)
@pytest.mark.parametrize('status', [400, 500])
def test_a_class_category_wins_over_the_status(error_cls, category, status):
    assert _category(error_cls('x', status=status)) == category


@pytest.mark.parametrize(
    'status, category',
    [
        (400, CUSTOMER_ERROR),
        (404, CUSTOMER_ERROR),
        (409, CUSTOMER_ERROR),
        (422, CUSTOMER_ERROR),
        (429, SERVICE_ERROR),
        (500, SERVICE_ERROR),
        (503, SERVICE_ERROR),
        (302, SERVICE_ERROR),
    ],
)
def test_bare_amplify_error_status(status, category):
    assert _category(AmplifyError('x', status=status)) == category


@pytest.mark.parametrize(
    'cause, category',
    [
        (_client_error('AccessDenied', 403), CUSTOMER_ERROR),
        (_client_error('NoSuchEntity', 404), CUSTOMER_ERROR),
        (_client_error('Throttling', 400), SERVICE_ERROR),
        (_client_error('ServiceFailure', 500), SERVICE_ERROR),
        (EndpointConnectionError(endpoint_url='https://x'), CUSTOMER_ERROR),
        (ReadTimeoutError(endpoint_url='https://x'), SERVICE_ERROR),
        (NoCredentialsError(), CUSTOMER_ERROR),
        (AmplifyServiceError('x'), SERVICE_ERROR),
        (FileNotFoundError('x'), CUSTOMER_ERROR),
        (OSError(errno.ENOSPC, 'No space left on device'), CUSTOMER_ERROR),
    ],
)
def test_bare_amplify_error_is_attributed_by_its_cause(cause, category):
    assert _category(_raised_from(AmplifyError('x'), cause)) == category


@pytest.mark.parametrize('cause', [ValueError('bad'), KeyError('k')])
def test_an_uninformative_cause_leaves_the_raise_site_in_charge(cause):
    # The raise site caught it and explained the failure; a parse error in
    # the customer's input must not turn into a CLI error.
    assert _category(_raised_from(AmplifyError('x'), cause)) == CUSTOMER_ERROR


def test_a_cause_is_only_followed_without_a_status():
    error = _raised_from(
        AmplifyError('x', status=400),
        _client_error('InternalCLIError', 500),
    )
    assert _category(error) == CUSTOMER_ERROR


# --- translated wire errors ------------------------------------------------


@pytest.mark.parametrize(
    'code, status, category',
    [
        ('ValidationException', 400, CUSTOMER_ERROR),
        ('AccessDeniedException', 403, CUSTOMER_ERROR),
        ('ResourceNotFoundException', 404, CUSTOMER_ERROR),
        ('ConflictException', 409, CUSTOMER_ERROR),
        ('RoleNotAssumableException', 409, CUSTOMER_ERROR),
        ('ServiceQuotaExceededException', 402, CUSTOMER_ERROR),
        ('ThrottlingException', 429, SERVICE_ERROR),
        ('InternalServerException', 500, SERVICE_ERROR),
        # Unmapped codes fall back to the status.
        ('SomethingNew', 401, CUSTOMER_ERROR),
        ('SomethingNew', 418, CUSTOMER_ERROR),
        ('502', 502, SERVICE_ERROR),
    ],
)
def test_translated_client_error(code, status, category):
    error = translate_client_error(_client_error(code, status))
    assert _category(error) == category


# --- exceptions that escaped the CLI's handling ----------------------------


@pytest.mark.parametrize(
    'exception, category',
    [
        (_client_error('AccessDenied', 403), CUSTOMER_ERROR),
        (_client_error('ExpiredToken', 400), CUSTOMER_ERROR),
        (_client_error('InternalFailure', 500), SERVICE_ERROR),
        (_client_error('Throttling', 400), SERVICE_ERROR),
        (NoCredentialsError(), CUSTOMER_ERROR),
        (NoRegionError(), CUSTOMER_ERROR),
        (ProfileNotFound(profile='dev'), CUSTOMER_ERROR),
        (SSOTokenLoadError(error_msg='expired'), CUSTOMER_ERROR),
        (UnauthorizedSSOTokenError(), CUSTOMER_ERROR),
        (EndpointConnectionError(endpoint_url='https://x'), CUSTOMER_ERROR),
        (ConnectTimeoutError(endpoint_url='https://x'), CUSTOMER_ERROR),
        (ReadTimeoutError(endpoint_url='https://x'), SERVICE_ERROR),
        (urllib3_exceptions.ConnectTimeoutError(), CUSTOMER_ERROR),
        (urllib3_exceptions.ProtocolError('reset'), SERVICE_ERROR),
        (EOFError(), CUSTOMER_ERROR),
        (BrokenPipeError(), CUSTOMER_ERROR),
        (OSError(errno.ENOSPC, 'No space left on device'), CUSTOMER_ERROR),
        # Everything else is the CLI's, file and subprocess errors included
        # (see test_a_file_or_subprocess_error_is_the_customers_only_when_
        # wrapped).
        (
            UnknownServiceError(service_name='x', known_service_names='y'),
            CLI_ERROR,
        ),
        (OSError(errno.EBADF, 'Bad file descriptor'), CLI_ERROR),
        (RuntimeError('oops'), CLI_ERROR),
        (TypeError('oops'), CLI_ERROR),
        (KeyError('k'), CLI_ERROR),
        (AttributeError('a'), CLI_ERROR),
        (ValueError('bad'), CLI_ERROR),
        (UnicodeDecodeError('utf-8', b'', 0, 1, 'bad'), CLI_ERROR),
    ],
)
def test_foreign_exception_category(exception, category):
    assert _category(exception) == category


@pytest.mark.parametrize(
    'exception',
    [
        PermissionError('denied'),
        FileNotFoundError('gone'),
        FileExistsError('there'),
        IsADirectoryError('dir'),
        NotADirectoryError('file'),
        subprocess.CalledProcessError(1, ['git']),
        subprocess.TimeoutExpired(['npm'], 30),
    ],
)
def test_a_file_or_subprocess_error_is_the_customers_only_when_wrapped(
    exception,
):
    # Escaping unwrapped means the CLI never anticipated it; wrapped, it is
    # a path the customer named or a tool their project runs.
    assert _category(exception) == CLI_ERROR
    wrapped = _raised_from(AmplifyError('Could not read x.'), exception)
    assert _category(wrapped) == CUSTOMER_ERROR


_MISSING = 'Missing required parameter in input: "AppName"'
_UNKNOWN = 'Unknown parameter in input: "Bogus", must be one of: AppName'
_TYPE = (
    "Invalid type for parameter AppName, value: 1, type: <class 'int'>, "
    "valid types: <class 'str'>"
)
_LENGTH = 'Invalid length for parameter AppName, value: 0, valid min length: 1'
_RANGE = 'Invalid value for parameter MaxResults, value: 0, valid min value: 1'


@pytest.mark.parametrize(
    'report, category',
    [
        # The CLI built the request wrong.
        (_MISSING, CLI_ERROR),
        (_UNKNOWN, CLI_ERROR),
        (_TYPE, CLI_ERROR),
        # A value the customer passed.
        (_LENGTH, CUSTOMER_ERROR),
        (_RANGE, CUSTOMER_ERROR),
        (f'{_LENGTH}\n{_RANGE}', CUSTOMER_ERROR),
        # One CLI problem among customer ones is still the CLI's.
        (f'{_LENGTH}\n{_MISSING}', CLI_ERROR),
        ('', CLI_ERROR),
    ],
)
def test_param_validation_is_split_on_the_report(report, category):
    error = ParamValidationError(report=report)
    assert _category(error) == category
    # Wrapped the same way: the report is what decides.
    assert _category(_raised_from(AmplifyError('x'), error)) == category


def test_a_real_botocore_report_is_parsed():
    # Through botocore's own validator, not hand-written report text.
    from botocore.session import get_session
    from botocore.validate import ParamValidator

    model = get_session().get_service_model('amplifygen3')
    shape = model.operation_model('GetApp').input_shape
    report = ParamValidator().validate({'AppName': ''}, shape)
    assert report.has_errors()
    error = ParamValidationError(report=report.generate_report())
    assert _category(error) == CUSTOMER_ERROR
    report = ParamValidator().validate({}, shape)
    error = ParamValidationError(report=report.generate_report())
    assert _category(error) == CLI_ERROR


@pytest.mark.parametrize(
    'exception, reason',
    [
        (RuntimeError('x'), 'RuntimeError'),
        (OSError('x'), 'OSError'),
        (_client_error('x', 400), 'botocore.exceptions.ClientError'),
        (NoCredentialsError(), 'botocore.exceptions.NoCredentialsError'),
    ],
)
def test_foreign_exception_reason_is_its_qualified_name(exception, reason):
    assert classify_outcome(GENERAL_ERROR_RC, exception).exit_reason == reason


# --- ReportedFailure --------------------------------------------------------


def test_reported_failure_with_reason_and_category():
    failure = ReportedFailure(
        GENERAL_ERROR_RC,
        reason='DomainVerificationFailed',
        category=SERVICE_ERROR,
    )
    assert classify_outcome(failure.exit_code, failure) == Outcome(
        'DomainVerificationFailed',
        SERVICE_ERROR,
    )


def test_reported_failure_takes_its_errors_classification():
    failure = ReportedFailure(
        249,
        errors=[AmplifyResourceNotFoundError('missing')],
    )
    assert classify_outcome(249, failure) == Outcome(
        'Amplify/AmplifyResourceNotFoundError',
        CUSTOMER_ERROR,
    )


@pytest.mark.parametrize(
    'errors, expected',
    [
        # CLI beats service beats customer, wherever each sits in the list.
        (
            [
                AmplifyResourceNotFoundError('a'),
                AmplifyServiceError('b'),
                InternalCLIError('c'),
                ValidationError('d'),
            ],
            Outcome('Amplify/InternalCLIError', CLI_ERROR),
        ),
        (
            [AmplifyResourceNotFoundError('a'), AmplifyThrottledError('b')],
            Outcome('Amplify/AmplifyThrottledError', SERVICE_ERROR),
        ),
        (
            [ValidationError('a'), AmplifyResourceNotFoundError('b')],
            Outcome('Amplify/ValidationError', CUSTOMER_ERROR),
        ),
    ],
)
def test_reported_failure_reports_its_most_severe_error(errors, expected):
    failure = ReportedFailure(GENERAL_ERROR_RC, errors=errors)
    assert classify_outcome(GENERAL_ERROR_RC, failure) == expected


def test_reported_failure_requires_a_cause():
    with pytest.raises(TypeError):
        ReportedFailure(GENERAL_ERROR_RC)
    with pytest.raises(TypeError):
        ReportedFailure(GENERAL_ERROR_RC, reason='OnlyAReason')


# --- robustness -----------------------------------------------------------


def test_never_raises():
    class Hostile(Exception):
        @property
        def __cause__(self):
            raise RuntimeError('boom')

    class HostileAmplify(AmplifyError):
        @property
        def status(self):
            raise RuntimeError('boom')

        @status.setter
        def status(self, value):
            pass

    for exc in (Hostile(), HostileAmplify('x'), BaseException(), Exception()):
        outcome = classify_outcome(GENERAL_ERROR_RC, exc)
        assert isinstance(outcome.exit_reason, str) and outcome.exit_reason
        assert outcome.error_category in ALL_CATEGORIES


def test_a_classifier_crash_does_not_turn_a_success_into_a_failure(
    monkeypatch,
):
    from awscli.customizations.amplifygen3.telemetry import error_classifier

    def crash(*args):
        raise RuntimeError('classifier bug')

    monkeypatch.setattr(error_classifier, '_classify_outcome', crash)
    assert classify_outcome(0) == Outcome('UnknownError', None)
    # A command that did fail is still counted, against the CLI.
    assert classify_outcome(GENERAL_ERROR_RC, RuntimeError('x')) == Outcome(
        'UnknownError',
        CLI_ERROR,
    )


def test_every_failure_has_a_known_category():
    """A failure must never leave the CLI without a category the collector
    recognises, or it drops out of the error breakdown silently."""
    samples = [
        AmplifyError('x'),
        AuthError('x'),
        WaitTimeout('x'),
        _client_error('X', 500),
        RuntimeError('x'),
        EOFError(),
        ReportedFailure(1, errors=[AmplifyError('x')]),
    ]
    for exc in samples:
        assert _category(exc) in ALL_CATEGORIES
