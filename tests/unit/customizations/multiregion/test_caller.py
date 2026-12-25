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

import pytest
from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    SSLError,
)
from urllib3.exceptions import NewConnectionError

from awscli.customizations.multiregion.caller import _is_dns_failure


def access_denied(operation_name):
    return ClientError(
        {'Error': {'Code': 'AccessDeniedException', 'Message': 'denied'}},
        operation_name,
    )


def connection_error(resolver_error, chained='cause'):
    """The exception botocore raises when a connection cannot be made.

    urllib3 2.x raises its own error ``from`` the resolver error, so it is
    the ``__cause__``; urllib3 1.x raises it while handling the resolver
    error, so it is only the ``__context__``.  botocore then re-raises it
    as ``EndpointConnectionError(endpoint_url=..., error=e)``.
    """
    try:
        try:
            raise resolver_error
        except OSError as e:
            if chained == 'cause':
                raise NewConnectionError(None, 'Failed to connect') from e
            raise NewConnectionError(None, 'Failed to connect')
    except NewConnectionError as wrapped:
        return EndpointConnectionError(
            endpoint_url='https://newservice.ap-east-1.amazonaws.com',
            error=wrapped,
        )


# The getaddrinfo errors for a hostname that does not exist, listed here
# rather than taken from caller.py so that dropping one fails a test.
# EAI_NODATA is not defined on every platform.
NO_SUCH_HOST_ERRNOS = sorted(
    {
        errno
        for errno in (
            getattr(socket, 'EAI_NONAME', None),
            getattr(socket, 'EAI_NODATA', None),
        )
        if errno is not None
    }
)


class TestIsDnsFailure:
    @pytest.mark.parametrize('errno', NO_SUCH_HOST_ERRNOS)
    @pytest.mark.parametrize('chained', ['cause', 'context'])
    def test_missing_hostname_is_dns_failure(self, errno, chained):
        error = connection_error(socket.gaierror(errno, 'not known'), chained)
        assert _is_dns_failure(error) is True

    def test_temporary_dns_failure_is_not_missing_hostname(self):
        # The hostname may exist; the failure is reported rather than the
        # region being quietly dropped from the output.
        error = connection_error(socket.gaierror(socket.EAI_AGAIN, 'again'))
        assert _is_dns_failure(error) is False

    def test_connection_refused_is_not_dns_failure(self):
        error = connection_error(ConnectionRefusedError(61, 'refused'))
        assert _is_dns_failure(error) is False

    @pytest.mark.parametrize(
        'exception_factory',
        [
            lambda: access_denied('DescribeVpcs'),
            # The right wrapped error, but a timeout is not a DNS answer.
            lambda: ConnectTimeoutError(
                endpoint_url='https://newservice.ap-east-1.amazonaws.com',
                error=socket.gaierror(socket.EAI_NONAME, 'not known'),
            ),
            lambda: SSLError(
                endpoint_url='https://newservice.ap-east-1.amazonaws.com',
                error='certificate verify failed',
            ),
            lambda: ValueError('boom'),
            # An EndpointConnectionError raised without a wrapped error.
            lambda: EndpointConnectionError(
                endpoint_url='https://newservice.ap-east-1.amazonaws.com'
            ),
        ],
    )
    def test_other_errors_are_not_dns_failures(self, exception_factory):
        assert _is_dns_failure(exception_factory()) is False
