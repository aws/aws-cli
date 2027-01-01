# Copyright 2019 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import base64
import datetime
import hmac
import json
import logging
import os
import platform
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer

from botocore.compat import parse_qs, urlparse
from botocore.credentials import JSONFileCache
from botocore.exceptions import (
    AuthCodeFetcherError,
    PendingAuthorizationExpiredError,
)
from botocore.utils import (
    SSOTokenFetcher,
    SSOTokenFetcherAuth,
    original_ld_library_path,
)

from awscli import __version__ as awscli_version
from awscli.customizations.assumerole import (
    CACHE_DIR as AWS_CREDS_CACHE_DIR,  # noqa: F401 - re-exported
)
from awscli.customizations.commands import BasicCommand
from awscli.customizations.exceptions import (
    ConfigurationError,
    ParamValidationError,
)
from awscli.customizations.utils import uni_print

LOG = logging.getLogger(__name__)

SSO_TOKEN_DIR = os.path.expanduser(os.path.join('~', '.aws', 'sso', 'cache'))

REDIRECT_PORT_ARG = {
    'name': 'redirect-port',
    'cli_type_name': 'integer',
    'help_text': (
        'The localhost port to use for the Authorization Code '
        'callback server. When omitted, a random available port is '
        'selected. This option is ignored when the login flow does not '
        'use a callback server.'
    ),
    'required': False,
}

LOGIN_ARGS = [
    {
        'name': 'no-browser',
        'action': 'store_true',
        'default': False,
        'help_text': (
            'Disables automatically opening the verification URL in the '
            'default browser.'
        ),
    },
    {
        'name': 'use-device-code',
        'action': 'store_true',
        'default': False,
        'help_text': (
            'Uses the Device Code authorization grant and login flow '
            'instead of the Authorization Code flow.'
        ),
    },
    REDIRECT_PORT_ARG,
]


def validate_redirect_port(redirect_port):
    if redirect_port is None:
        return
    if redirect_port < 1 or redirect_port > 65535:
        raise ParamValidationError(
            'Invalid value for --redirect-port. '
            'Value must be between 1 and 65535.'
        )


def _serialize_utc_timestamp(obj):
    if isinstance(obj, datetime.datetime):
        return obj.strftime('%Y-%m-%dT%H:%M:%SZ')
    return obj


def _sso_json_dumps(obj):
    return json.dumps(obj, default=_serialize_utc_timestamp)


def do_sso_login(
    session,
    sso_region,
    start_url,
    parsed_globals,
    token_cache=None,
    on_pending_authorization=None,
    force_refresh=False,
    registration_scopes=None,
    session_name=None,
    use_device_code=False,
    resolved_start_url=None,
    redirect_port=None,
):
    if token_cache is None:
        token_cache = JSONFileCache(SSO_TOKEN_DIR, dumps_func=_sso_json_dumps)
    if on_pending_authorization is None:
        on_pending_authorization = OpenBrowserHandler(
            open_browser=open_browser_with_original_ld_path
        )

    # For the auth flow, we need a non-legacy sso-session and check that the
    # user hasn't opted into falling back to the device code flow
    if session_name and not use_device_code:
        token_fetcher = SSOTokenFetcherAuth(
            sso_region=sso_region,
            client_creator=session.create_client,
            parsed_globals=parsed_globals,
            auth_code_fetcher=AuthCodeFetcher(redirect_port=redirect_port),
            cache=token_cache,
            on_pending_authorization=on_pending_authorization,
        )
    else:
        token_fetcher = SSOTokenFetcher(
            sso_region=sso_region,
            client_creator=session.create_client,
            parsed_globals=parsed_globals,
            cache=token_cache,
            on_pending_authorization=on_pending_authorization,
        )

    return token_fetcher.fetch_token(
        start_url=start_url,
        session_name=session_name,
        force_refresh=force_refresh,
        registration_scopes=registration_scopes,
        resolved_start_url=resolved_start_url,
    )


def parse_sso_registration_scopes(raw_scopes):
    parsed_scopes = []
    for scope in raw_scopes.split(','):
        if scope := scope.strip():
            parsed_scopes.append(scope)
    return parsed_scopes


def _is_wsl():
    """Return True when running inside Windows Subsystem for Linux."""
    if not sys.platform.startswith('linux'):
        return False
    if os.environ.get('WSL_DISTRO_NAME') or os.environ.get('WSL_INTEROP'):
        return True
    return 'microsoft' in platform.release().lower()


def _open_browser_in_wsl(url):
    """Open an HTTP(S) URL via WSL browser interop, returning True on launch."""
    if urlparse(url).scheme.lower() not in ('http', 'https'):
        return False

    wslview = shutil.which('wslview')
    if wslview:
        try:
            subprocess.run([wslview, url], check=True)
            return True
        except (OSError, subprocess.SubprocessError):
            LOG.debug('Failed to open URL with wslview', exc_info=True)

    powershell = shutil.which('powershell.exe') or shutil.which('pwsh.exe')
    if powershell:
        escaped_url = url.replace("'", "''")
        command = f"Start-Process -FilePath '{escaped_url}'"
        encoded = base64.b64encode(command.encode('utf-16-le')).decode('ascii')
        try:
            subprocess.run(
                [
                    powershell,
                    '-NoProfile',
                    '-NonInteractive',
                    '-EncodedCommand',
                    encoded,
                ],
                check=True,
            )
            return True
        except (OSError, subprocess.SubprocessError):
            LOG.debug(
                'Failed to open URL with PowerShell interop', exc_info=True
            )

    rundll32 = shutil.which('rundll32.exe')
    if rundll32:
        try:
            subprocess.run(
                [rundll32, 'url.dll,FileProtocolHandler', url], check=True
            )
            return True
        except (OSError, subprocess.SubprocessError):
            LOG.debug(
                'Failed to open URL with rundll32 interop', exc_info=True
            )

    return False


def open_browser_with_original_ld_path(url):
    with original_ld_library_path():
        if _is_wsl() and not os.environ.get('BROWSER'):
            if _open_browser_in_wsl(url):
                return
        webbrowser.open_new_tab(url)


class BaseAuthorizationhandler:
    def __call__(
        self,
        userCode,
        verificationUri,
        verificationUriComplete,
        cross_device_flag,
        **kwargs,
    ):
        # Pending authorization handlers should always take **kwargs in case
        # the API begins to return new values.
        raise NotImplementedError("authorization_handler")


class PrintOnlyHandler(BaseAuthorizationhandler):
    def __init__(self, outfile=None):
        self._outfile = outfile

    def __call__(
        self, userCode, verificationUri, verificationUriComplete, **kwargs
    ):
        opening_msg = (
            f'Browser will not be automatically opened.\n'
            f'Please visit the following URL:\n'
            f'\n{verificationUri}\n'
        )

        user_code_msg = (
            f'\nThen enter the code:\n'
            f'\n{userCode}\n'
            f'\nAlternatively, you may visit the following URL which will '
            f'autofill the code upon loading:'
            f'\n{verificationUriComplete}\n'
        )

        uni_print(opening_msg, self._outfile)
        if userCode:
            uni_print(user_code_msg, self._outfile)


class OpenBrowserHandler(BaseAuthorizationhandler):
    def __init__(self, outfile=None, open_browser=None):
        self._outfile = outfile
        if open_browser is None:
            open_browser = webbrowser.open_new_tab
        self._open_browser = open_browser

    def __call__(
        self,
        userCode,
        verificationUri,
        verificationUriComplete,
        cross_device_flag,
        **kwargs,
    ):
        if userCode:  # only the device code flow supports different devices
            opening_msg = (
                f'Attempting to open your default browser.\n'
                f'If the browser does not open or '
                f'you wish to use a different device to authorize this '
                f'request, open the following URL:\n'
                f'\n{verificationUri}\n'
            )
        elif cross_device_flag:
            opening_msg = (
                f'Attempting to open your default browser. '
                f'If the browser does not open, open the following URL.\n'
                f'If you are unable to open the URL on this device, '
                f'run this command again with the \'{cross_device_flag}\' option.\n'
                f'\n{verificationUri}\n\n'
            )
        else:  # the caller has no cross-device option to suggest
            opening_msg = (
                f'Attempting to open your default browser. '
                f'If the browser does not open, open the following URL.\n'
                f'\n{verificationUri}\n\n'
            )

        user_code_msg = f'\nThen enter the code:\n\n{userCode}\n'
        uni_print(opening_msg, self._outfile)
        if userCode:
            uni_print(user_code_msg, self._outfile)

        if self._open_browser:
            try:
                return self._open_browser(verificationUriComplete)
            except Exception:
                LOG.debug('Failed to open browser:', exc_info=True)


class AuthCodeFetcher:
    """Manages the local web server that will be used
    to retrieve the authorization code from the OAuth callback
    """

    # How many seconds handle_request should wait for an incoming request
    _REQUEST_TIMEOUT = 10
    # How long we wait overall for the callback
    _OVERALL_TIMEOUT = 60 * 10
    # The path of the redirect URI that the callback is expected on
    _REDIRECT_PATH = '/oauth/callback'

    def __init__(self, redirect_port=None):
        self._auth_code = None
        self._state = None
        self._error = None
        self._is_done = False

        # We do this so that the request handler can have a reference to this
        # AuthCodeFetcher so that it can pass back the state and auth code
        try:
            handler = partial(OAuthCallbackHandler, self)
            server_port = 0 if redirect_port is None else redirect_port
            self.http_server = _QuietHTTPServer(
                ('127.0.0.1', server_port), handler
            )
            self.http_server.timeout = self._REQUEST_TIMEOUT
        except OSError as e:
            raise AuthCodeFetcherError(error_msg=e)

    def redirect_uri_without_port(self):
        return f'http://127.0.0.1{self._REDIRECT_PATH}'

    def redirect_uri_with_port(self):
        return (
            f'http://127.0.0.1:{self.http_server.server_port}'
            f'{self._REDIRECT_PATH}'
        )

    @property
    def error(self):
        """The error the authorization server redirected back with, as a
        dict with ``error`` and ``error_description`` keys, or None. Only
        recorded when waiting with an ``expected_state``.
        """
        if self._error is None:
            return None
        return dict(self._error)

    @property
    def overall_timeout(self):
        """How many seconds get_auth_code_and_state waits for the callback."""
        return self._OVERALL_TIMEOUT

    def get_auth_code_and_state(self, expected_state=None):
        """Blocks until the expected redirect request with either the
        authorization code/state or and error is handled

        When ``expected_state`` (a string) is given, only a GET on the
        redirect URI's path whose ``state`` matches it ends the wait, and
        each connection gets at most ``_REQUEST_TIMEOUT`` in total, and no
        more than the wait has left, so that no client can hold the wait
        past ``_OVERALL_TIMEOUT``. Anything else is rejected and the wait
        continues.
        """
        start = time.time()
        deadline = start + self._OVERALL_TIMEOUT
        if expected_state is not None:
            self.http_server.RequestHandlerClass = partial(
                _DeadlineOAuthCallbackHandler,
                self,
                expected_state=expected_state,
                deadline=deadline,
            )
        LOG.debug(f'Waiting for auth code at {self.redirect_uri_with_port()}')
        while not self._is_done and time.time() < deadline:
            if expected_state is not None:
                # Wait for a connection no longer than the wait has left
                self.http_server.timeout = max(
                    0, min(self._REQUEST_TIMEOUT, deadline - time.time())
                )
            self.http_server.handle_request()
        self.http_server.server_close()

        if not self._is_done:
            raise PendingAuthorizationExpiredError

        return self._auth_code, self._state

    def set_auth_code_and_state(self, auth_code, state):
        self._auth_code = auth_code
        self._state = state
        self._is_done = True

    def set_error_and_state(self, error, error_description, state):
        self._error = {
            'error': error,
            'error_description': error_description,
        }
        self.set_auth_code_and_state(None, state)


class _QuietHTTPServer(HTTPServer):
    def handle_error(self, request, client_address):
        # The default prints a traceback to stderr, e.g. when the browser
        # disconnects before reading the page.
        LOG.debug('Auth callback request failed', exc_info=True)


class OAuthCallbackHandler(BaseHTTPRequestHandler):
    """HTTP handler to handle OAuth callback requests, extracting
    the auth code and state parameters, and displaying a page directing
    the user to return to the CLI.

    When ``expected_state`` is given, any local process or web page can
    reach the callback server, so only a GET on the redirect URI's path with
    the expected state is acted on. Everything else gets an error response
    and the wait continues.
    """

    def __init__(
        self, auth_code_fetcher, *args, expected_state=None, **kwargs
    ):
        self._auth_code_fetcher = auth_code_fetcher
        self._expected_state = None
        if expected_state is not None:
            self._expected_state = expected_state.encode('utf-8')
            # StreamRequestHandler.setup() applies this to the connection,
            # so a client that never sends its request can't hold up the
            # server
            self.timeout = auth_code_fetcher._REQUEST_TIMEOUT
        super().__init__(*args, **kwargs)

    def log_message(self, format, *args):
        # Suppress built-in logging, otherwise it prints
        # each request to console
        pass

    def version_string(self):
        # Override the Host header in case helpful for debugging
        return f'AWS CLI/{awscli_version}'

    def do_GET(self):
        if self._expected_state is not None:
            self._handle_strict_callback()
            return

        self._send_index_page()

        query_params = parse_qs(urlparse(self.path).query)

        if 'error' in query_params:
            self._auth_code_fetcher.set_auth_code_and_state(
                None,
                None,
            )
        elif 'code' in query_params and 'state' in query_params:
            self._auth_code_fetcher.set_auth_code_and_state(
                query_params['code'][0],
                query_params['state'][0],
            )

    def _handle_strict_callback(self):
        parsed_url = urlparse(self.path)
        if parsed_url.path != self._auth_code_fetcher._REDIRECT_PATH:
            self._send_text(404, 'Not found.')
            return

        query_params = parse_qs(parsed_url.query)
        state = query_params.get('state', [None])[0]
        if state is None or not hmac.compare_digest(
            state.encode('utf-8'), self._expected_state
        ):
            self._send_text(
                400,
                'This request does not belong to the sign-in in progress. '
                'Return to the terminal and use the URL it displayed.',
            )
            return

        if 'error' in query_params:
            self._auth_code_fetcher.set_error_and_state(
                query_params['error'][0],
                query_params.get('error_description', [None])[0],
                state,
            )
        elif 'code' in query_params:
            self._auth_code_fetcher.set_auth_code_and_state(
                query_params['code'][0],
                state,
            )
        else:
            self._send_text(
                400,
                'The request has neither an authorization code nor an error.',
            )
            return

        # The page shows the error from the query string, if there is one
        self._send_index_page()

    def _send_index_page(self):
        self.send_response(200)
        self.end_headers()
        with open(
            os.path.join(os.path.dirname(__file__), 'index.html'),
            'rb',
        ) as file:
            self.wfile.write(file.read())

    def _send_text(self, status, text):
        LOG.debug(f'Rejected OAuth callback request with HTTP {status}')
        body = f'{text}\n'.encode()
        self.send_response(status)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# The shortest per-read timeout a strict callback connection gets, in seconds
_MIN_READ_TIMEOUT = 0.01


class _DeadlineOAuthCallbackHandler(OAuthCallbackHandler):
    """The ``expected_state`` handler, with a limit on each connection's
    total time.

    The per-read timeout alone would let a client that sends a byte at a time
    keep the connection, and the wait, going indefinitely. The connection is
    shut down once it has had ``_REQUEST_TIMEOUT`` in total, or whatever is
    left before ``deadline`` if that is less.
    """

    def __init__(self, auth_code_fetcher, *args, deadline, **kwargs):
        self._time_allowed = max(
            0, min(auth_code_fetcher._REQUEST_TIMEOUT, deadline - time.time())
        )
        self._cut_off_lock = threading.Lock()
        self._finished = False
        self._cut_off = False
        self._cut_off_timer = None
        super().__init__(auth_code_fetcher, *args, **kwargs)

    def setup(self):
        # Cap the per-read timeout by the allowance too, in case shutting the
        # socket down does not end a blocked read. A timeout of 0 would make
        # the socket non-blocking, hence the floor.
        self.timeout = max(_MIN_READ_TIMEOUT, self._time_allowed)
        super().setup()
        self._cut_off_timer = threading.Timer(
            self._time_allowed, self._cut_off_connection
        )
        self._cut_off_timer.daemon = True
        self._cut_off_timer.start()

    def _cut_off_connection(self):
        # Runs on the timer's thread. Shutting the socket down ends a read
        # or write that is blocked on it.
        with self._cut_off_lock:
            if self._finished:
                return
            self._cut_off = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def handle(self):
        try:
            super().handle()
        except OSError:
            # Reading from or writing to a connection that was cut off
            if not self._cut_off:
                raise
        if self._cut_off:
            LOG.debug('Closed an OAuth callback connection that took too long')

    def finish(self):
        with self._cut_off_lock:
            self._finished = True
        if self._cut_off_timer is not None:
            self._cut_off_timer.cancel()
        super().finish()


class InvalidSSOConfigError(ConfigurationError):
    pass


class BaseSSOCommand(BasicCommand):
    _REQUIRED_SSO_CONFIG_VARS = [
        'sso_start_url',
        'sso_region',
    ]

    def _get_sso_config(self, sso_session=None):
        scoped_config = self._session.get_scoped_config()
        if sso_session is None:
            sso_session = scoped_config.get('sso_session')
        if sso_session:
            return self._get_sso_session_config(sso_session)
        else:
            return self._get_legacy_sso_config(scoped_config)

    def _get_sso_session_config(self, session_name):
        full_config = self._session.full_config
        if session_name not in full_config.get('sso_sessions', {}):
            raise InvalidSSOConfigError(
                f'The specified sso-session does not exist: "{session_name}"'
            )
        session_config = full_config['sso_sessions'][session_name]
        sso_config, missing = self._get_required_config_vars(session_config)
        sso_config['session_name'] = session_name

        scopes_var = 'sso_registration_scopes'
        if scopes_var in session_config:
            raw_scopes = session_config[scopes_var]
            parsed_scopes = parse_sso_registration_scopes(raw_scopes)
            sso_config['registration_scopes'] = parsed_scopes

        if missing:
            error_msg = f'Missing the following required SSO configuration values: {", ".join(missing)}. '
            raise InvalidSSOConfigError(error_msg)

        return sso_config

    def _get_legacy_sso_config(self, scoped_config):
        sso_config, missing = self._get_required_config_vars(scoped_config)
        if missing:
            raise InvalidSSOConfigError(
                f'Missing the following required SSO configuration values: {", ".join(missing)}. '
                'To make sure this profile is properly configured to use SSO, '
                'please run: aws configure sso'
            )
        return sso_config

    def _get_required_config_vars(self, config):
        sso_config = {}
        missing_vars = []
        for config_var in self._REQUIRED_SSO_CONFIG_VARS:
            if config_var not in config:
                missing_vars.append(config_var)
            else:
                sso_config[config_var] = config[config_var]
        return sso_config, missing_vars
