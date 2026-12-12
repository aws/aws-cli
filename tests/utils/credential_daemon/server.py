# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A fake credential daemon for tests and local development."""

import json
import logging
import os
import queue
import shutil
import socket
import socketserver
import stat
import struct
import tempfile
import threading
import time

from tests.utils.credential_daemon._faults import FaultsMixin
from tests.utils.credential_daemon._protocol import (
    _PARAMS,
    _PROVIDER_PARAMS,
    _SESSION_END,
    DEFAULT_IAM_USER_PRINCIPAL,
    DEFAULT_PRINCIPAL,
    DEFAULT_ROLES,
    INVALID_REQUEST,
    KIND_IAM_USER,
    KIND_LOGIN,
    KIND_SSO,
    MAX_LINE_BYTES,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    PROTOCOL_VERSION,
    SIGN_IN_METHODS,
    SSO_LOGOUT_ENDED,
    USABLE_STATUSES,
    VERSION,
    DomainError,
    InvalidParams,
    RpcError,
    _check_params,
    _iso,
    _redact,
    _require_name,
    _require_str,
    _role_name,
    _utcnow,
    _validate_name,
)
from tests.utils.credential_daemon._signin import SignInMixin
from tests.utils.credential_daemon._store import StoreMixin

# Other tools load this file by path and read these names off it.
__all__ = [
    'KIND_IAM_USER',
    'KIND_LOGIN',
    'KIND_SSO',
    'USABLE_STATUSES',
    '_PROVIDER_PARAMS',
]


LOG = logging.getLogger(__name__)


def default_socket_path():
    """A per-user socket path for running the fake by hand."""
    base = os.environ.get('XDG_RUNTIME_DIR')
    if not base or not os.path.isdir(base):
        base = tempfile.gettempdir()
    return os.path.join(
        base, f'credential-daemon-mock-{os.getuid()}', 'daemon.sock'
    )


class _ConnectionClosed(Exception):
    """The client hung up while a sign-in was waiting on it."""


class _Interaction:
    """What a sign-in needs from the connection that started it."""

    def __init__(self, request_id, send, answers, closed, deadline):
        self.request_id = request_id
        self._send = send
        self._answers = answers
        self._closed = closed
        self._deadline = deadline

    def notify(self, notification_type, **fields):
        params = dict(fields, type=notification_type)
        params['request_id'] = self.request_id
        self._send(
            {
                'jsonrpc': '2.0',
                'method': 'notifications/progress',
                'params': params,
            }
        )

    def answer(self):
        """Wait for the client's credential/bootstrap/respond."""
        while True:
            self._check()
            try:
                return self._answers.get(timeout=0.05)
            except queue.Empty:
                pass

    def wait_for(self, event):
        while not event.wait(0.05):
            self._check()

    def sleep(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self._check()
            time.sleep(min(0.05, max(0, end - time.monotonic())))
        self._check()

    def _check(self):
        if self._closed.is_set():
            raise _ConnectionClosed()
        if time.monotonic() >= self._deadline:
            raise DomainError('AUTH_TIMEOUT', 'The sign-in timed out')


class _ConnectionHandler(socketserver.StreamRequestHandler):
    def setup(self):
        super().setup()
        self._write_lock = threading.Lock()
        self._closed = threading.Event()
        self._answers = {}
        self._answers_lock = threading.Lock()
        self.server.connections.add(self)

    def finish(self):
        self._closed.set()
        self.server.connections.discard(self)
        try:
            super().finish()
        except OSError:
            pass

    def close_connection(self):
        self._closed.set()
        try:
            self.request.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def handle(self):
        while not self._closed.is_set():
            try:
                line = self.rfile.readline(MAX_LINE_BYTES + 1)
            except OSError:
                break
            if not line:
                break
            if len(line) > MAX_LINE_BYTES and not line.endswith(b'\n'):
                # The rest of the line is still unread, so there's no
                # way to find the next message. Report it and hang up.
                self._send_error(
                    None,
                    RpcError(INVALID_REQUEST, 'Messages are limited to 1 MiB'),
                )
                break
            if line.strip():
                self._handle_line(line)

    def _handle_line(self, line):
        try:
            message = json.loads(line)
        except ValueError:
            self._send_error(None, RpcError(PARSE_ERROR, 'Parse error'))
            return
        if isinstance(message, list):
            self._send_error(
                None, InvalidParams('Batch requests are not supported')
            )
            return
        if (
            not isinstance(message, dict)
            or message.get('jsonrpc') != '2.0'
            or not isinstance(message.get('method'), str)
        ):
            request_id = (
                message.get('id') if isinstance(message, dict) else None
            )
            self._send_error(
                request_id, RpcError(INVALID_REQUEST, 'Invalid request')
            )
            return
        request_id = message.get('id')
        is_notification = 'id' not in message
        method = message['method']
        params = message.get('params')
        try:
            if params is None:
                params = {}
            if not isinstance(params, dict):
                raise InvalidParams('params must be an object')
            if method in SIGN_IN_METHODS:
                if not is_notification:
                    self._start_signin(request_id, method, params)
                return
            if method == 'credential/bootstrap/respond':
                result = self._deliver_answer(params)
            else:
                result = self.server.fake.dispatch(method, params)
        except RpcError as e:
            if not is_notification:
                self._send_error(request_id, e)
            return
        except Exception:
            LOG.exception('Unexpected error handling %s', method)
            if not is_notification:
                self._send_error(
                    request_id, DomainError('INTERNAL', 'Internal error')
                )
            return
        if not is_notification:
            self._send({'jsonrpc': '2.0', 'id': request_id, 'result': result})

    def _start_signin(self, request_id, method, params):
        answers = queue.Queue()
        with self._answers_lock:
            if request_id in self._answers:
                raise InvalidParams(f'Sign-in {request_id} is already running')
            self._answers[request_id] = answers
        interaction = _Interaction(
            request_id,
            self._send,
            answers,
            self._closed,
            time.monotonic() + self.server.fake.auth_timeout,
        )
        threading.Thread(
            target=self._run_signin,
            args=(request_id, method, params, interaction),
            daemon=True,
        ).start()

    def _run_signin(self, request_id, method, params, interaction):
        fake = self.server.fake
        run = (
            fake.bootstrap if method == 'credential/bootstrap' else fake.login
        )
        try:
            result = run(params, interaction)
        except _ConnectionClosed:
            LOG.debug('Client hung up during sign-in %s', request_id)
        except RpcError as e:
            self._send_error(request_id, e)
        except Exception:
            LOG.exception('Unexpected error in sign-in %s', request_id)
            self._send_error(
                request_id, DomainError('INTERNAL', 'Internal error')
            )
        else:
            self._send({'jsonrpc': '2.0', 'id': request_id, 'result': result})
        finally:
            with self._answers_lock:
                self._answers.pop(request_id, None)

    def _deliver_answer(self, params):
        _check_params('credential/bootstrap/respond', params)
        with self._answers_lock:
            request_id = params.get('request_id')
            if request_id is None and len(self._answers) == 1:
                request_id = next(iter(self._answers))
            answers = self._answers.get(request_id)
        if answers is None:
            raise InvalidParams('No sign-in is waiting for an answer')
        answer = {k: v for k, v in params.items() if k != 'request_id'}
        self.server.fake.record('credential/bootstrap/respond', answer)
        answers.put(answer)
        return {}

    def _send_error(self, request_id, error):
        self._send(
            {'jsonrpc': '2.0', 'id': request_id, 'error': error.to_dict()}
        )

    def _send(self, message):
        data = json.dumps(message, separators=(',', ':')).encode('utf-8')
        with self._write_lock:
            try:
                self.wfile.write(data + b'\n')
                self.wfile.flush()
            except (OSError, ValueError):
                self._closed.set()


if hasattr(socketserver, 'UnixStreamServer'):
    _UnixStreamServer = socketserver.UnixStreamServer
else:

    class _UnixStreamServer:
        # Windows has no Unix stream server. The fake never runs there (the
        # functional tests' fake fixture skips on win32), but this module
        # still imports, so tests that don't need the fake are collected.
        def __init__(self, *args, **kwargs):
            raise RuntimeError('The fake credential daemon needs Unix sockets')


class _UnixServer(socketserver.ThreadingMixIn, _UnixStreamServer):
    daemon_threads = True
    # stop() hangs up every connection itself.
    block_on_close = False

    def __init__(self, path, fake):
        self.fake = fake
        self.connections = set()
        # Create the socket owner-only from the start, not after a chmod.
        old_umask = os.umask(0o177)
        try:
            super().__init__(path, _ConnectionHandler)
        finally:
            os.umask(old_umask)

    def verify_request(self, request, client_address):
        return _peer_is_current_user(request)


def _peer_is_current_user(sock):
    if not hasattr(socket, 'SO_PEERCRED'):
        # Elsewhere the 0600 socket in a 0700 directory is the only guard.
        return True
    # struct ucred: pid_t, then uid_t and gid_t, which are unsigned.
    creds = sock.getsockopt(
        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('iII')
    )
    _, uid, _ = struct.unpack('iII', creds)
    if uid != os.getuid():
        LOG.warning('Refused a connection from uid %s', uid)
        return False
    return True


def _prepare_socket_path(path):
    """Make sure only the current user can reach the socket."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    info = os.lstat(directory)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise RuntimeError(
            f'{directory} must be a directory you own with mode 0700'
        )
    if not os.path.lexists(path):
        return
    info = os.lstat(path)
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError(f'{path} exists and is not a socket you own')
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.connect(path)
    except OSError:
        os.unlink(path)  # Left behind by a fake that has stopped.
    else:
        raise RuntimeError(f'A daemon is already listening on {path}')
    finally:
        probe.close()


class _BackingProfile:
    """Real credentials from another profile, so commands can reach AWS."""

    def __init__(self, profile):
        import botocore.session

        self._profile = profile
        self._session = botocore.session.Session(profile=profile)
        self._lock = threading.Lock()

    def identity(self):
        try:
            sts = self._session.create_client('sts', region_name='us-east-1')
            response = sts.get_caller_identity()
        except Exception as e:
            raise DomainError('PROVIDER_UNAVAILABLE', str(e))
        return response['Arn'], response['Account']

    def credentials(self):
        with self._lock:
            try:
                credentials = self._session.get_credentials()
                frozen = credentials.get_frozen_credentials()
            except Exception as e:
                raise DomainError('PROVIDER_UNAVAILABLE', str(e))
        expiry = getattr(credentials, '_expiry_time', None)
        return frozen, expiry


class FakeCredentialDaemon(StoreMixin, SignInMixin, FaultsMixin):
    """An in-memory credential daemon on a Unix socket.

    Use it as a context manager in tests::

        with FakeCredentialDaemon() as fake:
            client = RawClient(fake.socket_path)

    ``signin='auto'`` completes each browser sign-in after
    ``signin_delay`` seconds. ``signin='manual'`` waits until
    ``complete_signin()`` or the ``mock/complete_signin`` call.
    """

    def __init__(
        self,
        socket_path=None,
        signin='auto',
        signin_delay=0.0,
        auth_timeout=300,
        credential_lifetime=900,
        iam_user_lifetime=3600,
        session_lifetime=90 * 24 * 3600,
        backing_profile=None,
        clock=None,
    ):
        if signin not in ('auto', 'manual'):
            raise ValueError(f'signin must be auto or manual, not {signin}')
        self._socket_path = socket_path
        self._signin = signin
        self._signin_delay = signin_delay
        self.auth_timeout = auth_timeout
        self._credential_lifetime = credential_lifetime
        self._iam_user_lifetime = iam_user_lifetime
        self._session_lifetime = session_lifetime
        self._backing = (
            _BackingProfile(backing_profile) if backing_profile else None
        )
        self._clock = clock or _utcnow
        self._lock = threading.RLock()
        self._stop_lock = threading.Lock()
        self._credentials = {}
        self._signins = {}
        self._failures = {}
        # Why the caller's configuration doesn't validate, while it doesn't
        # (set_config_invalid).
        self._config_errors = None
        # Approval requests for gated bootstraps: id -> [digest, approved].
        self._approvals = {}
        self.protocol_version = PROTOCOL_VERSION
        # What an SSO credential/logout reports SSO did (set_sso_logout).
        self._sso_logout = (SSO_LOGOUT_ENDED, _SESSION_END)
        # Set by fail_auth_code_sign_in.
        self._auth_code_failure = None
        self._sso_renewal_failure = None
        self.next_principal = DEFAULT_PRINCIPAL
        self.iam_user_principal = DEFAULT_IAM_USER_PRINCIPAL
        self.roles = [dict(role) for role in DEFAULT_ROLES]
        # Every call, with secrets redacted, for tests to assert on.
        self.calls = []
        self._server = None
        self._thread = None
        self._owned_dir = None
        self._methods = {
            'system/health': self._health,
            'credential/list': self._list,
            'credential/get': self._get,
            'credential/import': self._import,
            'credential/logout': self._logout,
            'credential/remove': self._remove,
            'credential/tag': self._tag,
            'mock/state': self._mock_state,
            'mock/complete_signin': self._mock_complete_signin,
            'mock/set_principal': self._mock_set_principal,
            'mock/set_roles': self._mock_set_roles,
            'mock/seed': self._mock_seed,
            'mock/expire': self._mock_expire,
            'mock/fail': self._mock_fail,
            'mock/approve': self._mock_approve,
            'mock/reset': self._mock_reset,
        }

    @property
    def socket_path(self):
        return self._socket_path

    def start(self):
        if self._socket_path is None:
            # Resolved, so the path the trust checks show is this one: on
            # macOS the temp folder is under /var, a link to /private/var.
            # A short prefix: Unix socket paths are limited to 104 bytes on
            # macOS, and its temp folder plus /private is about 60.
            self._owned_dir = os.path.realpath(
                tempfile.mkdtemp(prefix='credsd-mock-')
            )
            self._socket_path = os.path.join(self._owned_dir, 'daemon.sock')
        else:
            _prepare_socket_path(self._socket_path)
        self._server = _UnixServer(self._socket_path, self)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={'poll_interval': 0.05},
            daemon=True,
        )
        self._thread.start()
        return self

    def serve_forever(self):
        """Serve until interrupted, starting the fake if needed."""
        if self._server is None:
            self.start()
        try:
            while self._thread.is_alive():
                self._thread.join(0.5)
        finally:
            self.stop()

    def stop(self):
        # serve_forever() stops the fake too, so stop() can run twice.
        with self._stop_lock:
            if self._server is None:
                return
            self._server.shutdown()
            for connection in list(self._server.connections):
                connection.close_connection()
            self._server.server_close()
            self._thread.join(5)
            self._server = None
            if os.path.lexists(self._socket_path):
                os.unlink(self._socket_path)
            if self._owned_dir is not None:
                shutil.rmtree(self._owned_dir, ignore_errors=True)
                self._owned_dir = None
                self._socket_path = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc_info):
        self.stop()

    # Python API for tests. The mock/* calls use the same methods.

    def reset(self):
        with self._lock:
            self._credentials.clear()
            self._failures.clear()
            self._config_errors = None
            self._approvals.clear()
            self._sso_logout = (SSO_LOGOUT_ENDED, _SESSION_END)
            self._auth_code_failure = None
            self._sso_renewal_failure = None
            self.next_principal = DEFAULT_PRINCIPAL
            self.roles = [dict(role) for role in DEFAULT_ROLES]
            self.calls.clear()

    def record(self, method, params):
        with self._lock:
            self.calls.append((method, _redact(params)))
        LOG.debug('%s %s', method, json.dumps(_redact(params)))

    # Protocol.

    def dispatch(self, method, params):
        handler = self._methods.get(method)
        if handler is None:
            raise RpcError(METHOD_NOT_FOUND, f'Method not found: {method}')
        self.record(method, params)
        self._raise_injected(method)
        if method in _PARAMS:
            _check_params(method, params)
        self._refuse_if_config_invalid(method)
        return handler(params)

    def _health(self, params):
        return {'protocol': self.protocol_version, 'version': VERSION}

    def _bootstrap_roles(self, params, provider, interaction):
        region = provider.get('region') or 'us-east-1'
        self._sign_in(None, region, provider, interaction)
        principal, _ = self._identity()
        user = principal.rsplit('/', 1)[-1]
        with self._lock:
            offered = {}
            for role in self.roles:
                role = dict(role, name=_role_name(role))
                existing = self._credentials.get(role['name'])
                role['configured'] = (
                    existing is not None and existing.kind == KIND_LOGIN
                )
                offered[(role['account_id'], role['role_name'])] = role
        interaction.notify(
            'select_role', roles=list(offered.values()), multiple=True
        )
        chosen = interaction.answer().get('roles')
        if not isinstance(chosen, list) or not chosen:
            raise DomainError('AUTH_CANCELLED', 'No roles were chosen')
        picks = []
        for pick in chosen:
            if not isinstance(pick, dict):
                raise InvalidParams('Each chosen role must be an object')
            role = offered.get((pick.get('account_id'), pick.get('role_name')))
            if role is None:
                raise InvalidParams(f'{pick} wasn\'t offered')
            name = pick.get('name') or role['name']
            _validate_name(name)
            picks.append((name, role))
        results = []
        with self._lock:
            for name, _ in picks:
                self._check_replace(name, KIND_LOGIN, params)
            for name, role in picks:
                role_principal = (
                    f'arn:aws:sts::{role["account_id"]}:assumed-role/'
                    f'{role["role_name"]}/{user}'
                )
                credential = self._store_session(
                    name,
                    KIND_LOGIN,
                    role_principal,
                    role['account_id'],
                    {'region': region, 'role_name': role['role_name']},
                    params,
                )
                results.append(
                    {
                        'name': name,
                        'principal': role_principal,
                        'account_id': role['account_id'],
                        'role_name': role['role_name'],
                        'expires_at': _iso(credential.session_expires_at),
                    }
                )
        return {'credentials': results}

    def _select_account_and_role(self, interaction):
        """Ask for one account and one of its roles, as the credential daemon
        does after calling ListAccounts and ListAccountRoles itself."""
        with self._lock:
            roles = [dict(role) for role in self.roles]
        accounts = {}
        for role in roles:
            accounts.setdefault(
                role['account_id'],
                {
                    'id': role['account_id'],
                    'name': role.get('account_name'),
                    'email': f'{role.get("account_name")}@example.com',
                },
            )
        interaction.notify('select_account', accounts=list(accounts.values()))
        account_id = interaction.answer().get('selection')
        if account_id not in accounts:
            raise InvalidParams(f'Unknown account: {account_id}')
        names = [
            r['role_name'] for r in roles if r['account_id'] == account_id
        ]
        interaction.notify('select_role', roles=names)
        role_name = interaction.answer().get('selection')
        if role_name not in names:
            raise InvalidParams(f'Unknown role: {role_name}')
        return {'account_id': account_id, 'role_name': role_name}

    def _now(self):
        return self._clock()

    # mock/* calls.

    def _mock_state(self, params):
        now = self._now()
        with self._lock:
            return {
                'credentials': [
                    credential.describe(now)
                    for _, credential in sorted(self._credentials.items())
                ],
                'next_principal': self.next_principal,
                'roles': self.roles,
                'waiting_signins': self.waiting_signins(),
            }

    def _mock_complete_signin(self, params):
        name = params.get('name')
        return {'completed': self.complete_signin(name)}

    def _mock_set_principal(self, params):
        principal = _require_str(params, 'principal')
        with self._lock:
            self.next_principal = principal
        return {'principal': principal}

    def _mock_set_roles(self, params):
        roles = params.get('roles')
        required = ('account_id', 'role_name')
        if not isinstance(roles, list) or not all(
            isinstance(role, dict) and all(k in role for k in required)
            for role in roles
        ):
            raise InvalidParams(
                'roles must be objects with account_id and ' 'role_name'
            )
        with self._lock:
            self.roles = [dict(role) for role in roles]
        return {'roles': self.roles}

    def _mock_seed(self, params):
        kwargs = {
            key: params[key]
            for key in (
                'kind',
                'principal',
                'status',
                'account_id',
                'mfa_serial',
                'tags',
            )
            if key in params
        }
        credential = self.seed(_require_name(params), **kwargs)
        return credential.describe(self._now())

    def _mock_expire(self, params):
        self.expire(_require_name(params))
        return {}

    def _mock_fail(self, params):
        method = _require_str(params, 'method')
        code = _require_str(params, 'code')
        count = params.get('count', 1)
        if not isinstance(count, int) or count < 1:
            raise InvalidParams('count must be a positive integer')
        self.fail_next(method, code, params.get('message'), count)
        return {}

    def _mock_approve(self, params):
        return {'request_id': self.approve(params.get('request_id'))}

    def _mock_reset(self, params):
        self.reset()
        return {}
