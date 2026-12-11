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

A 503 that says nothing ran (the auth server could not check out a database
connection) is waited out and re-sent: see :meth:`AuthAdminClient._send`.
"""

import json
import math
import shlex
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlencode

from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.exceptions import BotoCoreError
from botocore.httpsession import URLLib3Session

from awscli.customizations.amplifygen3.base import safe_stderr_write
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

# The auth server's 503 ``code`` for a database connection it could not check
# out, with what it means. The refused checkout ran nothing, so a request it
# answered is safe to re-send on any route, a write included.
DATABASE_REFUSALS = {
    'DATABASE_UNAVAILABLE': 'is not taking connections',
    'DATABASE_CONNECTION_LIMIT': 'has no free connection',
}

# The bounds of one wait before a re-send, in seconds. A ``Retry-After``
# below the floor would re-send into the same outage at once; above the
# ceiling, the command would sit silent for longer than a user expects.
MIN_RETRY_WAIT_SECONDS = 1
MAX_RETRY_WAIT_SECONDS = 10

# The most seconds one call waits in total before it gives up and reports
# the last answer.
RETRY_BUDGET_SECONDS = 30

# The most characters of the backend's own text an error message carries.
MAX_DETAIL_LENGTH = 300

# The most digits of a delta-seconds ``Retry-After`` read as a number.
_MAX_DELTA_DIGITS = 9


class AuthAdminClient:
    """SigV4-signed calls to a backend's ``/auth/admin/*`` routes.

    ``credentials`` are botocore credentials and ``region`` the signing
    region. ``http`` is the transport, a botocore ``URLLib3Session`` unless a
    test passes another. Where the backend runs decides what a failure
    means, so the caller says it: ``refusal`` is the ``(message, hint)`` of a
    401 or 403, ``signature_refusal`` that of a 401 whose ``code`` is
    ``invalid_credential`` (``None``: ``refusal``), ``unreachable_hint``
    the hint when the backend cannot be reached (``None``: check the
    network), and ``get_user_command`` the command line that shows one user
    when given ``--email``, named when a re-sent create-user finds its email
    taken (``None``: no command named).

    A 503 that ran nothing is waited out and re-sent (:meth:`_send`); each
    wait prints one line through ``_notify`` (stderr), so stdout carries
    only the command's result. ``_sleep`` and ``_now`` (wall-clock seconds)
    are injectable for tests.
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
        get_user_command=None,
        _sleep=None,
        _now=None,
        _notify=None,
    ):
        self._credentials = credentials
        self._backend_url = backend_url.rstrip('/')
        self._region = region
        self._http = http or URLLib3Session(timeout=REQUEST_TIMEOUT_SECONDS)
        self._unreachable_hint = unreachable_hint
        self._refusal = refusal
        self._signature_refusal = signature_refusal
        self._get_user_command = get_user_command
        self._sleep = _sleep or time.sleep
        self._now = _now or time.time
        self._notify = _notify or _notify_stderr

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
        # A backend that writes the user and its password in two steps can
        # keep the user when the database goes away between them, so a
        # re-sent create-user may find its own email taken.
        check = 'Check whether it exists before you retry.'
        if self._get_user_command:
            check = (
                'Check whether it exists: '
                f'{self._get_user_command} --email {shlex.quote(email)}'
            )
        exists_hint = (
            'An earlier attempt of this command may have created the user '
            f'before the database went away. {check}'
        )
        return (
            self._send(
                'POST', 'create-user', body=body, exists_hint=exists_hint
            ).get('user')
            or {}
        )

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

    def _send(
        self,
        method,
        route,
        *,
        query=None,
        body=None,
        not_found=None,
        exists_hint=None,
    ):
        """Call ``route``; the JSON body of its 2xx answer, else the error.

        A 503 with a ``Retry-After`` is re-sent, signed afresh, when nothing
        ran on it: its ``code`` is one of :data:`DATABASE_REFUSALS` (any
        route), or the method is GET (a read, whatever answered). Each wait
        is the ``Retry-After``, kept within :data:`MIN_RETRY_WAIT_SECONDS`
        and :data:`MAX_RETRY_WAIT_SECONDS`, and the call stops once its
        waits would pass :data:`RETRY_BUDGET_SECONDS`, raising the last
        answer. Nothing else is re-sent: another 5xx or a 503 without
        ``Retry-After`` may have run part of a write, and a connection
        error is the caller's to retry. ``exists_hint`` is the hint of a
        400 ``already exists`` after a re-send, when an earlier attempt may
        have written.
        """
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
        waited = 0
        while True:
            answer = _Answer(
                self._send_once(method, url, data, headers), self._now()
            )
            wait = _retry_wait(method, answer)
            if wait is None or waited + wait > RETRY_BUDGET_SECONDS:
                break
            self._notify(_waiting_notice(route, answer, wait))
            self._sleep(wait)
            waited += wait
        return _parse_response(
            answer,
            route,
            not_found,
            self._refusal,
            self._signature_refusal,
            waited=waited,
            exists_hint=exists_hint,
        )

    def _send_once(self, method, url, data, headers):
        """One signed request: the response, or the connection's error."""
        # A fresh request per attempt, so each carries its own signature
        # and date.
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
        return response


def _no_user_with_id(user_id):
    return f"No sign-in user has id '{user_id}'."


def _notify_stderr(line):
    safe_stderr_write(line + '\n')


def _printable(value):
    """``value`` as one line of at most :data:`MAX_DETAIL_LENGTH` characters.

    The backend's text reaches a terminal, so control characters are
    dropped (whitespace ones become a space). Anything but a string is
    ``''``.
    """
    if not isinstance(value, str):
        return ''
    text = ' '.join(
        ''.join(
            ' ' if c.isspace() else c
            for c in value
            if c.isprintable() or c.isspace()
        ).split()
    )
    if len(text) > MAX_DETAIL_LENGTH:
        text = text[: MAX_DETAIL_LENGTH - 3].rstrip() + '...'
    return text


def _header(headers, name):
    """Header ``name`` (lower case) of ``headers``, whatever its case."""
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


def _retry_after_seconds(value, now):
    """Seconds a ``Retry-After`` value asks for, from ``now``; else ``None``.

    The value is delta-seconds or an HTTP-date. Anything else counts as no
    ``Retry-After``.
    """
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value and value.isascii() and value.isdigit():
        # More digits than any real wait needs is read as a long wait, so
        # the conversion stays cheap and bounded.
        return int(value) if len(value) <= _MAX_DELTA_DIGITS else math.inf
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, when.timestamp() - now)


class _Answer:
    """One answer of the backend, read once: status, body and headers."""

    def __init__(self, response, now):
        self.status = response.status_code
        self.request_id = response.headers.get('x-request-id')
        try:
            payload = json.loads(response.content or b'{}')
        except ValueError:
            payload = {}
        self.payload = payload if isinstance(payload, dict) else {}
        code = self.payload.get('code')
        self.code = code if isinstance(code, str) else None
        self.retry_after = _retry_after_seconds(
            _header(response.headers, 'retry-after'), now
        )


def _retry_wait(method, answer):
    """Whole seconds to wait before re-sending after ``answer``, else ``None``."""
    if answer.status != 503 or answer.retry_after is None:
        return None
    if answer.code not in DATABASE_REFUSALS and method != 'GET':
        return None
    return max(
        math.ceil(min(answer.retry_after, MAX_RETRY_WAIT_SECONDS)),
        MIN_RETRY_WAIT_SECONDS,
    )


def _waiting_notice(route, answer, wait):
    """The line printed before a ``wait``-second pause to re-send ``route``."""
    meaning = DATABASE_REFUSALS.get(answer.code)
    if meaning is not None:
        said = f"The backend's database {meaning} ({answer.code})"
    else:
        code = _printable(answer.code)
        said = f'The backend answered {route} with HTTP {answer.status}' + (
            f' ({code})' if code else ''
        )
    return f'{said}; retrying in {wait} s.'


def _server_failure_hint(answer, waited):
    """What to do after a 5xx: when to retry, and how long the command did."""
    retried = f'The command retried for {waited} s. ' if waited else ''
    if answer.retry_after is None:
        return f'{retried}Retry the command.'
    if answer.retry_after == math.inf:
        return f'{retried}Retry the command later.'
    seconds = max(math.ceil(answer.retry_after), MIN_RETRY_WAIT_SECONDS)
    return f'{retried}Retry in {seconds} s.'


def _parse_response(
    answer,
    route,
    not_found,
    refusal,
    signature_refusal,
    *,
    waited=0,
    exists_hint=None,
):
    """The JSON body of a 2xx ``answer``, else the matching error.

    ``waited`` is how many seconds the call already waited to re-send, and
    ``exists_hint`` the hint of a 400 ``already exists`` after a re-send.
    """
    status = answer.status
    request_id = answer.request_id
    payload = answer.payload
    if 200 <= status < 300:
        return payload
    # Every error below is the backend's answer, so each carries ``status``:
    # that selects the service exit codes, as for a service error.
    detail = _printable(payload.get('error')) or _printable(
        payload.get('message')
    )
    if (
        status == 401
        and signature_refusal is not None
        and answer.code == 'invalid_credential'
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
        hint = None
        if waited and exists_hint and 'already exists' in detail.lower():
            hint = exists_hint
        raise ValidationError(
            f'The backend rejected {route}: {detail or "bad request"}',
            hint=hint,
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
        code = _printable(answer.code)
        said = f'HTTP {status} {code}' if code else f'HTTP {status}'
        raise AmplifyServiceError(
            f'The backend failed {route} ({said})'
            + (f': {detail}' if detail else '.'),
            hint=_server_failure_hint(answer, waited),
            request_id=request_id,
            status=status,
        )
    raise AmplifyError(
        f'The backend answered {route} with HTTP {status}'
        + (f': {detail}' if detail else '.'),
        request_id=request_id,
        status=status,
    )
