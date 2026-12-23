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
"""A backend's auth admin API, SigV4-signed: the edge both user commands share.

A backend's auth server manages its sign-in users under ``/auth/admin/*``,
for ``service_role`` callers only, and a SigV4-signed request is
``service_role``. So these requests carry no key. ``createServerAdmin`` in
``@aws-amplifygen3/auth-js/server`` calls the same routes.

The client knows nothing of where the backend runs. ``backend user``
(:mod:`amplifygen3.backend._auth_admin`) signs for a deployed branch with the
caller's AWS credentials; ``local backend user`` (:mod:`amplifygen3.local.user`)
signs for the local stack with placeholder credentials, since the local
gateway checks only that a request is signed.
"""

import json
from urllib.parse import quote, urlencode

from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.exceptions import BotoCoreError
from botocore.httpsession import URLLib3Session

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    AmplifyServiceError,
    AmplifyThrottledError,
    AuthError,
    UnknownOutcomeError,
    ValidationError,
    translate_connection_error,
)

__all__ = [
    'AuthAdminClient',
    'MAX_SEARCH_VALUE_LENGTH',
    'SIGNING_NAME',
]

SIGNING_NAME = 'amplifygen3'
ADMIN_PATH = '/auth/admin'

# The longest ``searchValue`` list-users accepts (the backend's own limit).
MAX_SEARCH_VALUE_LENGTH = 256

# Seconds to wait for each request to the backend.
REQUEST_TIMEOUT_SECONDS = 30


class AuthAdminClient:
    """SigV4-signed calls to a backend's ``/auth/admin/*`` routes.

    ``credentials`` are botocore credentials and ``region`` the signing
    region. ``http`` is the transport, a botocore ``URLLib3Session`` unless a
    test passes another. Where the backend runs decides what a failure
    means, so the caller says it: ``refusal`` is the ``(message, hint)`` of a
    401 or 403, ``signature_refusal`` that of a 401 whose ``code`` is
    ``invalid_credential`` (``None``: ``refusal``), and ``unreachable_hint``
    the hint when the backend cannot be reached (``None``: check the
    network).
    """

    def __init__(
        self,
        credentials,
        backend_url,
        region,
        http=None,
        *,
        refusal,
        signature_refusal=None,
        unreachable_hint=None,
    ):
        self._credentials = credentials
        self._backend_url = backend_url.rstrip('/')
        self._region = region
        self._http = http or URLLib3Session(timeout=REQUEST_TIMEOUT_SECONDS)
        self._unreachable_hint = unreachable_hint
        self._refusal = refusal
        self._signature_refusal = signature_refusal

    def list_users(
        self,
        *,
        limit,
        offset,
        search_field=None,
        search_value=None,
        search_operator=None,
    ):
        """One page of users, sorted by email: ``(users, total)``.

        Sorting by email (unique) keeps pages from repeating a user.
        ``total`` counts the users the search matches.
        """
        query = {
            'limit': limit,
            'offset': offset,
            'sortBy': 'email',
            'sortDirection': 'asc',
        }
        if search_field is not None:
            query.update(searchField=search_field, searchValue=search_value)
        if search_operator is not None:
            query['searchOperator'] = search_operator
        payload = self._send('GET', 'list-users', query=query)
        return payload.get('users') or [], payload.get('total') or 0

    def list_all_users(
        self,
        *,
        page_size,
        search_field=None,
        search_value=None,
        search_operator=None,
    ):
        """Every user the search matches, a page at a time: ``(users, total)``."""
        users, offset = [], 0
        while True:
            page, total = self.list_users(
                limit=page_size,
                offset=offset,
                search_field=search_field,
                search_value=search_value,
                search_operator=search_operator,
            )
            users.extend(page)
            offset += len(page)
            if not page or offset >= total:
                return users, total

    def get_user(self, user_id):
        """The user with id ``user_id``; ``AmplifyResourceNotFoundError`` if none."""
        payload = self._send(
            'GET',
            'get-user',
            query={'id': user_id},
            not_found=_no_user_with_id(user_id),
        )
        return payload.get('user') or {}

    def find_user_by_email(self, email):
        """The user whose email is ``email``, case-insensitively.

        The auth server stores emails in lower case and searches them
        case-insensitively, so a ``starts_with`` search narrows the listing
        to a few users and the exact match is picked here.
        """
        wanted = email.strip().lower()
        if len(wanted) > MAX_SEARCH_VALUE_LENGTH:
            raise ValidationError(
                f'--email is longer than {MAX_SEARCH_VALUE_LENGTH} characters.'
            )
        users, _ = self.list_all_users(
            page_size=100,
            search_field='email',
            search_value=wanted,
            search_operator='starts_with',
        )
        for user in users:
            if (user.get('email') or '').lower() == wanted:
                return user
        raise AmplifyResourceNotFoundError(
            f"No sign-in user has the email '{email}'."
        )

    def create_user(self, *, email, password, name, email_verified=False):
        """Create a user with a password; the new user.

        The auth server applies its password policy and refuses an email
        that is taken. ``email_verified`` marks the email verified, as
        opening the verification link would.
        """
        body = {'email': email, 'name': name, 'password': password}
        if email_verified:
            body['data'] = {'emailVerified': True}
        return self._send('POST', 'create-user', body=body).get('user') or {}

    def update_user(self, user_id, data):
        """Write ``data`` (``name``, ``email``, ``emailVerified``); the user.

        A password is not user data: :meth:`set_user_password` sets it.
        """
        payload = self._send(
            'POST',
            'update-user',
            body={'userId': user_id, 'data': data},
            not_found=_no_user_with_id(user_id),
        )
        return payload.get('user') or {}

    def set_user_password(self, user_id, password):
        """Replace the password of the user ``user_id``; its sessions stay."""
        self._send(
            'POST',
            'set-user-password',
            body={'userId': user_id, 'newPassword': password},
            not_found=_no_user_with_id(user_id),
        )

    def remove_user(self, user_id):
        """Delete the user with id ``user_id``, with its sessions and accounts."""
        self._send(
            'POST',
            'remove-user',
            body={'userId': user_id},
            not_found=_no_user_with_id(user_id),
        )

    def _send(self, method, route, *, query=None, body=None, not_found=None):
        url = f'{self._backend_url}{ADMIN_PATH}/{route}'
        if query:
            # Encoded as SigV4 canonicalizes it, so the signed query string
            # is the one sent.
            url += '?' + urlencode(query, quote_via=quote, safe='-_.~')
        headers = {'Accept': 'application/json'}
        data = None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        request = AWSRequest(
            method=method, url=url, data=data, headers=headers
        )
        SigV4Auth(self._credentials, SIGNING_NAME, self._region).add_auth(
            request
        )
        try:
            response = self._http.send(request.prepare())
        except BotoCoreError as e:
            # A connection that never came up is a NetworkError, safe to
            # retry. One that broke after the request went out (a read
            # timeout, a reset) is an UnknownOutcomeError, whose hint says
            # to check first: remove-user may already have run.
            translated = translate_connection_error(e)
            if translated is None:
                raise
            if isinstance(translated, UnknownOutcomeError):
                raise translated.with_message(
                    f'The backend at {self._backend_url} did not answer.'
                ) from e
            raise translated.with_message(
                f'Could not reach the backend at {self._backend_url}.',
                hint=self._unreachable_hint,
            ) from e
        return _parse_response(
            response,
            route,
            not_found,
            self._refusal,
            self._signature_refusal,
        )


def _no_user_with_id(user_id):
    return f"No sign-in user has id '{user_id}'."


def _parse_response(response, route, not_found, refusal, signature_refusal):
    """The JSON body of a 2xx ``response``, else the matching error."""
    status = response.status_code
    request_id = response.headers.get('x-request-id')
    try:
        payload = json.loads(response.content or b'{}')
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    if 200 <= status < 300:
        return payload
    # Every error below is the backend's answer, so each carries ``status``:
    # that selects the service exit codes, as for a service error.
    detail = payload.get('error') or payload.get('message') or ''
    if (
        status == 401
        and signature_refusal is not None
        and payload.get('code') == 'invalid_credential'
    ):
        refusal = signature_refusal
    if status in (401, 403):
        message, hint = refusal
        raise AuthError(
            message,
            hint=hint,
            request_id=request_id,
            status=status,
        )
    if status == 404 and not_found and detail == 'user not found':
        raise AmplifyResourceNotFoundError(
            not_found,
            request_id=request_id,
            status=status,
        )
    if status == 400:
        raise ValidationError(
            f'The backend rejected {route}: {detail or "bad request"}',
            request_id=request_id,
            status=status,
        )
    if status == 429:
        raise AmplifyThrottledError(
            'The backend is throttling requests.',
            request_id=request_id,
            status=status,
        )
    if status >= 500:
        raise AmplifyServiceError(
            f'The backend failed {route} (HTTP {status}).',
            hint='Retry the command.',
            request_id=request_id,
            status=status,
        )
    raise AmplifyError(
        f'The backend answered {route} with HTTP {status}'
        + (f': {detail}' if detail else '.'),
        request_id=request_id,
        status=status,
    )
