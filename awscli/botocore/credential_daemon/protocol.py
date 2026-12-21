# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential daemon's JSON-RPC replies and errors."""

from botocore.credential_daemon.messages import _with_approval_instructions
from botocore.credential_daemon.text import strip_control_characters
from botocore.exceptions import (
    CredentialDaemonApprovalRequiredError,
    CredentialDaemonCredentialNotFoundError,
    CredentialDaemonCredentialUnusableError,
    CredentialDaemonIdentityMismatchError,
    CredentialDaemonProtocolError,
    CredentialDaemonProviderRefusedError,
    CredentialDaemonProviderUnavailableError,
    CredentialDaemonReauthRequiredError,
    CredentialDaemonRequestRejectedError,
)

_DOMAIN_ERROR = -32000


_ERRORS_BY_CODE = {
    'REAUTH_REQUIRED': CredentialDaemonReauthRequiredError,
    'CREDENTIAL_NOT_FOUND': CredentialDaemonCredentialNotFoundError,
    'PROVIDER_UNAVAILABLE': CredentialDaemonProviderUnavailableError,
    # AWS refused what the credential daemon sent, so the same request
    # fails again. For example, a sign-in region in no AWS partition, such
    # as xx-east-1, or access keys AWS doesn't recognize. Without
    # this name the error would be the SEP's REQUEST_REJECTED, which can't
    # say what to change.
    'PROVIDER_REFUSED': CredentialDaemonProviderRefusedError,
    'APPROVAL_REQUIRED': CredentialDaemonApprovalRequiredError,
    'CONFIG_DRIFTED': CredentialDaemonCredentialUnusableError,
    # config.toml or credentials.toml parses but doesn't validate.
    'CONFIG_INVALID': CredentialDaemonCredentialUnusableError,
    'INTEGRITY_UNVERIFIABLE': CredentialDaemonCredentialUnusableError,
    'CUSTODY_BROKEN': CredentialDaemonCredentialUnusableError,
    # credential/login signed in as another principal than the credential
    # records. The old session still works, so it isn't REAUTH_REQUIRED.
    'IDENTITY_MISMATCH': CredentialDaemonIdentityMismatchError,
}
# Shown after the credential daemon's message for these codes, so the
# customer can tell them apart.
_CODE_SHOWN = frozenset(
    (
        'CONFIG_DRIFTED',
        'CONFIG_INVALID',
        'INTEGRITY_UNVERIFIABLE',
        'CUSTODY_BROKEN',
        'IDENTITY_MISMATCH',
    )
)


def _result_from_reply(message):
    # The reply's id isn't compared: a connection carries one request.
    if message.get('jsonrpc') != '2.0':
        raise CredentialDaemonProtocolError(
            error_msg=(
                'The credential daemon sent a reply whose jsonrpc '
                'isn\'t "2.0".'
            )
        )
    # A null result or error counts as absent.
    has_result = message.get('result') is not None
    has_error = message.get('error') is not None
    if has_result and has_error:
        raise CredentialDaemonProtocolError(
            error_msg=(
                'The credential daemon sent a reply with both result and '
                'error.'
            )
        )
    if has_error:
        raise _error_from_response(message['error'])
    if not has_result:
        raise CredentialDaemonProtocolError(
            error_msg=(
                'The credential daemon sent a reply with neither result nor '
                'error.'
            )
        )
    return message['result']


def _error_from_response(error):
    if not isinstance(error, dict):
        return CredentialDaemonProtocolError(
            error_msg=(
                'The credential daemon sent an error that can\'t be read.'
            )
        )
    # ``daemon_message`` is only ever what the credential daemon sent; the
    # fallback text is for display only.
    daemon_message = error.get('message')
    if isinstance(daemon_message, str):
        daemon_message = (
            strip_control_characters(daemon_message).strip() or None
        )
    else:
        daemon_message = None
    message = daemon_message or 'The credential daemon returned an error.'
    data = error.get('data')
    if not isinstance(data, dict):
        data = {}
    if error.get('code') != _DOMAIN_ERROR:
        # The daemon refused the request itself: a client bug or a version
        # mismatch.
        return CredentialDaemonRequestRejectedError(
            error_msg=(
                f'The credential daemon rejected the request: {message}'
            ),
            code=error.get('code'),
            data=data,
            daemon_message=daemon_message,
        )
    code = data.get('code')
    if code is not None and not isinstance(code, str):
        # A list or an object isn't a code, and can't be looked up.
        return CredentialDaemonProtocolError(
            error_msg=(
                'The credential daemon sent an error code that can\'t be read.'
            )
        )
    error_class = _ERRORS_BY_CODE.get(code)
    if error_class is None:
        # ``code`` stays the daemon's, so commands can still act on codes they
        # know.
        shown = message
        if isinstance(code, str) and code:
            shown = f'{message} ({strip_control_characters(code)})'
        return CredentialDaemonRequestRejectedError(
            error_msg=shown,
            code=code,
            data=data,
            daemon_message=daemon_message,
        )
    if code == 'APPROVAL_REQUIRED':
        message = _with_approval_instructions(message, data)
    elif code in _CODE_SHOWN:
        message = f'{message} ({code})'
    return error_class(
        error_msg=message,
        code=code,
        data=data,
        daemon_message=daemon_message,
    )
