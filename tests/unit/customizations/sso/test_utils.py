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
import itertools
import json
import os
import select
import socket
import subprocess
import threading
import time
import webbrowser

import pytest
import urllib3
from botocore.exceptions import (
    AuthCodeFetcherError,
    PendingAuthorizationExpiredError,
)
from botocore.session import Session

from awscli.compat import BytesIO, StringIO
from awscli.customizations.exceptions import ParamValidationError
from awscli.customizations.sso import utils as sso_utils
from awscli.customizations.sso.utils import (
    AuthCodeFetcher,
    BaseAuthorizationhandler,
    BaseSSOCommand,
    InvalidSSOConfigError,
    OAuthCallbackHandler,
    OpenBrowserHandler,
    PrintOnlyHandler,
    _DeadlineOAuthCallbackHandler,
    _sso_json_dumps,
    do_sso_login,
    open_browser_with_original_ld_path,
    parse_sso_registration_scopes,
    validate_redirect_port,
)
from awscli.testutils import mock, unittest


@pytest.mark.parametrize(
    'raw_scopes, parsed_scopes',
    [
        ('scope', ['scope']),
        (' scope ', ['scope']),
        ('', []),
        ('scope, ', ['scope']),
        ('scope-1,scope-2', ['scope-1', 'scope-2']),
        ('scope-1, scope-2', ['scope-1', 'scope-2']),
        (' scope-1, scope-2 ', ['scope-1', 'scope-2']),
        ('scope-1,scope-2,scope-3', ['scope-1', 'scope-2', 'scope-3']),
    ],
)
def test_parse_registration_scopes(raw_scopes, parsed_scopes):
    assert parse_sso_registration_scopes(raw_scopes) == parsed_scopes


@pytest.mark.parametrize('redirect_port', [None, 1, 34535, 65535])
def test_validate_redirect_port(redirect_port):
    validate_redirect_port(redirect_port)


@pytest.mark.parametrize('redirect_port', [-1, 0, 65536])
def test_validate_redirect_port_invalid(redirect_port):
    with pytest.raises(ParamValidationError, match='--redirect-port'):
        validate_redirect_port(redirect_port)


class TestDoSSOLogin(unittest.TestCase):
    def setUp(self):
        self.region = 'us-west-2'
        self.start_url = 'https://mystarturl.com'
        self.token_cache = {}
        self.on_pending_authorization_mock = mock.Mock()
        self.session = mock.Mock(Session)
        self.oidc_client = self.get_mock_sso_oidc_client()
        self.session.create_client.return_value = self.oidc_client

    def get_mock_sso_oidc_client(self):
        real_client = Session().create_client(
            'sso-oidc', region_name=self.region
        )
        client = mock.Mock()
        client.exceptions = real_client.exceptions
        client.register_client.return_value = {
            'clientSecretExpiresAt': 1000,
            'clientId': 'foo-client-id',
            'clientSecret': 'foo-client-secret',
        }
        client.start_device_authorization.return_value = {
            'interval': 1,
            'expiresIn': 600,
            'userCode': 'foo',
            'deviceCode': 'foo-device-code',
            'verificationUri': 'https://sso.fake/device',
            'verificationUriComplete': 'https://sso.verify',
        }
        client.create_token.side_effect = [
            client.exceptions.AuthorizationPendingException({}, "CreateToken"),
            {
                'expiresIn': 28800,
                'tokenType': 'Bearer',
                'accessToken': 'access.token',
            },
        ]
        return client

    def assert_client_called_with_start_url(self):
        call_args = self.oidc_client.start_device_authorization.call_args
        self.assertEqual(call_args[1]['startUrl'], self.start_url)

    def assert_used_sso_region(self):
        config = self.session.create_client.call_args[1]['config']
        self.assertEqual(config.region_name, self.region)

    def assert_token_cache_was_filled(self):
        self.assertGreater(len(self.token_cache), 0)

    def assert_on_pending_authorization_called(self):
        self.assertEqual(
            len(self.on_pending_authorization_mock.call_args_list), 1
        )

    def test_do_sso_login(self):
        do_sso_login(
            session=self.session,
            sso_region=self.region,
            parsed_globals=mock.Mock(),
            start_url=self.start_url,
            token_cache=self.token_cache,
            on_pending_authorization=self.on_pending_authorization_mock,
        )
        # We just want to make some quick checks to make sure all of the
        # parameters were plumbed in correctly.
        self.assert_client_called_with_start_url()
        self.assert_used_sso_region()
        self.assert_token_cache_was_filled()
        self.assert_on_pending_authorization_called()

    def test_do_sso_login_preauthorized(self):
        # First call to create token succeeds because client is pre-authorized
        self.oidc_client.create_token.side_effect = [
            {
                'expiresIn': 28800,
                'tokenType': 'Bearer',
                'accessToken': 'access.token',
            }
        ]
        do_sso_login(
            session=self.session,
            sso_region=self.region,
            parsed_globals=mock.Mock(),
            start_url=self.start_url,
            token_cache=self.token_cache,
            on_pending_authorization=self.on_pending_authorization_mock,
        )
        self.assert_client_called_with_start_url()
        self.assert_used_sso_region()
        self.assert_token_cache_was_filled()
        # Handler should not have been invoked as client was pre-authorized
        self.on_pending_authorization_mock.assert_not_called()

    def test_do_sso_login_passes_redirect_port_to_auth_code_fetcher(self):
        with mock.patch(
            'awscli.customizations.sso.utils.AuthCodeFetcher'
        ) as auth_code_fetcher:
            with mock.patch(
                'awscli.customizations.sso.utils.SSOTokenFetcherAuth'
            ) as token_fetcher:
                do_sso_login(
                    session=self.session,
                    sso_region=self.region,
                    parsed_globals=mock.Mock(),
                    start_url=self.start_url,
                    session_name='test-session',
                    redirect_port=34535,
                )

        auth_code_fetcher.assert_called_once_with(redirect_port=34535)
        token_fetcher.return_value.fetch_token.assert_called_once_with(
            start_url=self.start_url,
            session_name='test-session',
            force_refresh=False,
            registration_scopes=None,
            resolved_start_url=None,
        )


class BaseHandlerTest(unittest.TestCase):
    def setUp(self):
        self.stream = StringIO()
        self.user_code = '12345'
        self.verification_uri = 'https://verification.com'
        self.verification_uri_complete = 'https://verification.com?code=12345'
        self.pending_authorization = {
            'userCode': self.user_code,
            'verificationUri': self.verification_uri,
            'verificationUriComplete': self.verification_uri_complete,
            'cross_device_flag': '--use-device-code',
        }

    def assert_text_in_output(self, *args):
        output = self.stream.getvalue()
        for text in args:
            self.assertIn(text, output)


class TestPrintOnlyHandler(BaseHandlerTest):
    def test_prints_message(self):
        handler = PrintOnlyHandler(self.stream)
        handler(**self.pending_authorization)
        self.assert_text_in_output(
            'Browser will not be automatically opened.',
            self.user_code,
            self.verification_uri,
            self.verification_uri_complete,
        )


class TestOpenBrowserHandler(BaseHandlerTest):
    def setUp(self):
        super().setUp()
        self.open_browser = mock.Mock(spec=webbrowser.open_new_tab)
        self.handler = OpenBrowserHandler(
            self.stream,
            open_browser=self.open_browser,
        )

    def test_call_no_browser(self):
        handler = OpenBrowserHandler(self.stream, open_browser=False)
        handler(**self.pending_authorization)
        self.assert_text_in_output(self.user_code, self.verification_uri)

    def test_call_browser_success(self):
        self.handler(**self.pending_authorization)
        self.open_browser.assert_called_with(self.verification_uri_complete)
        self.assert_text_in_output('Attempting', 'open')
        # assert the URI and user coe are still displayed
        self.assert_text_in_output(self.user_code, self.verification_uri)

    def test_call_browser_fails(self):
        self.open_browser.side_effect = webbrowser.Error()
        self.handler(**self.pending_authorization)
        self.assert_text_in_output(self.user_code, self.verification_uri)
        self.open_browser.assert_called_with(self.verification_uri_complete)

    def test_auth_code_flow_suggests_cross_device_flag(self):
        self.pending_authorization['userCode'] = None
        self.handler(**self.pending_authorization)
        self.assertEqual(
            self.stream.getvalue(),
            'Attempting to open your default browser. '
            'If the browser does not open, open the following URL.\n'
            'If you are unable to open the URL on this device, '
            'run this command again with the \'--use-device-code\' option.\n'
            f'\n{self.verification_uri}\n\n',
        )
        self.open_browser.assert_called_with(self.verification_uri_complete)

    def test_auth_code_flow_without_cross_device_flag(self):
        for cross_device_flag in (None, ''):
            self.stream = StringIO()
            handler = OpenBrowserHandler(
                self.stream, open_browser=self.open_browser
            )
            self.pending_authorization['userCode'] = None
            self.pending_authorization['cross_device_flag'] = cross_device_flag
            handler(**self.pending_authorization)
            self.assertEqual(
                self.stream.getvalue(),
                'Attempting to open your default browser. '
                'If the browser does not open, open the following URL.\n'
                f'\n{self.verification_uri}\n\n',
            )
            self.open_browser.assert_called_with(
                self.verification_uri_complete
            )


class TestOpenBrowserWithPatchedEnv(unittest.TestCase):
    def test_can_patch_env(self):
        # The various edge case are tested in original_ld_library_path,
        # we're just checking that we're integrating everything together
        # correctly.
        env = {'LD_LIBRARY_PATH': '/foo'}
        with mock.patch('os.environ', env):
            with mock.patch('webbrowser.open_new_tab') as open_new_tab:
                captured_env = {}
                open_new_tab.side_effect = lambda x: captured_env.update(
                    os.environ
                )
                open_browser_with_original_ld_path('http://example.com')
        self.assertIsNone(captured_env.get('LD_LIBRARY_PATH'))

    def _open_in_wsl(self, url, env, which_map=None, run_side_effect=None):
        which_fn = (
            (lambda name: which_map.get(name))
            if which_map is not None
            else (lambda _name: None)
        )
        with (
            mock.patch('sys.platform', 'linux'),
            mock.patch.dict('os.environ', env, clear=True),
            mock.patch(
                'awscli.customizations.sso.utils.shutil.which',
                side_effect=which_fn,
            ),
            mock.patch(
                'awscli.customizations.sso.utils.subprocess.run',
                side_effect=run_side_effect,
            ) as run_mock,
            mock.patch('webbrowser.open_new_tab') as open_new_tab,
        ):
            open_browser_with_original_ld_path(url)
        return run_mock, open_new_tab

    def test_is_wsl_detection(self):
        for plat, env, rel, expected in [
            ('darwin', {'WSL_DISTRO_NAME': 'Ubuntu'}, '6.8.0-generic', False),
            ('linux', {}, '6.8.0-generic', False),
            ('linux', {}, '5.15.153.1-microsoft-standard-WSL2', True),
            ('linux', {'WSL_INTEROP': '/run/WSL/1_interop'}, '6.8.0', True),
        ]:
            with (
                mock.patch('sys.platform', plat),
                mock.patch.dict('os.environ', env, clear=True),
                mock.patch('platform.release', return_value=rel),
            ):
                self.assertIs(sso_utils._is_wsl(), expected)

    def test_open_browser_in_wsl_paths_and_fallbacks(self):
        url = (
            'https://oidc.us-east-1.amazonaws.com/authorize'
            "?response_type=code&client_id=abc&state=a'b"
        )
        # BROWSER or non-HTTP(S) bypasses WSL interop.
        for test_url, env in [
            (url, {'WSL_DISTRO_NAME': 'Ubuntu', 'BROWSER': '/bin/firefox'}),
            ('file:///tmp/a.html', {'WSL_DISTRO_NAME': 'Ubuntu'}),
        ]:
            run_mock, tab = self._open_in_wsl(test_url, env)
            run_mock.assert_not_called()
            tab.assert_called_once_with(test_url)

        # wslview restores original LD_LIBRARY_PATH.
        captured_env = {}
        run_mock, tab = self._open_in_wsl(
            url,
            {'LD_LIBRARY_PATH': '/bundled', 'WSL_DISTRO_NAME': 'Ubuntu'},
            {'wslview': '/usr/bin/wslview'},
            lambda *_a, **_k: captured_env.update(os.environ),
        )
        self.assertIsNone(captured_env.get('LD_LIBRARY_PATH'))
        run_mock.assert_called_once_with(['/usr/bin/wslview', url], check=True)
        tab.assert_not_called()

        # Failing wslview falls back to encoded PowerShell Start-Process.
        def fail_wslview(cmd, check=False):
            if cmd[0] == '/usr/bin/wslview':
                raise subprocess.CalledProcessError(1, cmd)

        ps = '/mnt/c/Windows/System32/powershell.exe'
        run_mock, tab = self._open_in_wsl(
            url,
            {'WSL_DISTRO_NAME': 'Ubuntu'},
            {'wslview': '/usr/bin/wslview', 'powershell.exe': ps},
            fail_wslview,
        )
        ps_cmd = run_mock.call_args_list[1][0][0]
        self.assertEqual(
            ps_cmd[:4],
            [ps, '-NoProfile', '-NonInteractive', '-EncodedCommand'],
        )
        self.assertEqual(
            base64.b64decode(ps_cmd[4]).decode('utf-16-le'),
            f"Start-Process -FilePath '{url.replace(chr(39), chr(39) * 2)}'",
        )
        tab.assert_not_called()

        # rundll32 fallback, then webbrowser.open_new_tab when no interop tool exists.
        rundll = '/mnt/c/Windows/System32/rundll32.exe'
        run_mock, tab = self._open_in_wsl(
            url, {'WSL_DISTRO_NAME': 'Ubuntu'}, {'rundll32.exe': rundll}
        )
        run_mock.assert_called_once_with(
            [rundll, 'url.dll,FileProtocolHandler', url], check=True
        )
        tab.assert_not_called()

        run_mock, tab = self._open_in_wsl(url, {'WSL_DISTRO_NAME': 'Ubuntu'})
        run_mock.assert_not_called()
        tab.assert_called_once_with(url)


class MockRequest:
    def __init__(self, request):
        self._request = request

    def makefile(self, *args, **kwargs):
        return BytesIO(self._request)

    def sendall(self, data):
        pass

    def settimeout(self, timeout):
        pass


class TestOAuthCallbackHandler:
    """Tests for OAuthCallbackHandler, which handles
    individual requests that we receive at the callback uri
    """

    def test_expected_query_params(self):
        fetcher = mock.Mock(AuthCodeFetcher)

        OAuthCallbackHandler(
            fetcher,
            MockRequest(b'GET /?state=123&code=456'),
            mock.MagicMock(),
            mock.MagicMock(),
        )
        fetcher.set_auth_code_and_state.assert_called_once_with('456', '123')

    def test_error(self):
        fetcher = mock.Mock(AuthCodeFetcher)

        OAuthCallbackHandler(
            fetcher,
            MockRequest(b'GET /?error=Error%20message'),
            mock.MagicMock(),
            mock.MagicMock(),
        )

        fetcher.set_auth_code_and_state.assert_called_once_with(None, None)

    def test_missing_expected_query_params(self):
        fetcher = mock.Mock(AuthCodeFetcher)

        # We generally don't expect to be missing the expected query params,
        # but if we do we expect the server to keep waiting for a valid callback
        OAuthCallbackHandler(
            fetcher,
            MockRequest(b'GET /'),
            mock.MagicMock(),
            mock.MagicMock(),
        )

        fetcher.set_auth_code_and_state.assert_not_called()


def _create_mock_fetcher():
    fetcher = mock.Mock(AuthCodeFetcher)
    fetcher._REQUEST_TIMEOUT = AuthCodeFetcher._REQUEST_TIMEOUT
    fetcher._REDIRECT_PATH = AuthCodeFetcher._REDIRECT_PATH
    return fetcher


class TestStrictOAuthCallbackHandler:
    """Tests for OAuthCallbackHandler when it is given an expected state"""

    def _handle(self, request_line, expected_state='123'):
        fetcher = _create_mock_fetcher()
        request = MockRequest(request_line + b' HTTP/1.1\r\n\r\n')
        handler = mock.MagicMock()
        with (
            mock.patch.object(
                OAuthCallbackHandler, 'send_response'
            ) as send_response,
            mock.patch.object(OAuthCallbackHandler, 'send_header'),
            mock.patch.object(OAuthCallbackHandler, 'end_headers'),
        ):
            OAuthCallbackHandler(
                fetcher,
                request,
                mock.MagicMock(),
                handler,
                expected_state=expected_state,
            )
        return fetcher, send_response

    def test_expected_state_and_code(self):
        fetcher, send_response = self._handle(
            b'GET /oauth/callback?state=123&code=456'
        )
        fetcher.set_auth_code_and_state.assert_called_once_with('456', '123')
        send_response.assert_called_once_with(200)

    @pytest.mark.parametrize(
        'path',
        [
            b'/?state=123&code=456',
            b'/callback?state=123&code=456',
            b'/oauth/callback/extra?state=123&code=456',
        ],
    )
    def test_other_path_is_rejected(self, path):
        fetcher, send_response = self._handle(b'GET ' + path)
        fetcher.set_auth_code_and_state.assert_not_called()
        fetcher.set_error_and_state.assert_not_called()
        send_response.assert_called_once_with(404)

    @pytest.mark.parametrize(
        'query',
        [
            b'code=456',
            b'state=999&code=456',
            b'state=1234&code=456',
            b'state=&code=456',
            b'error=access_denied',
            b'state=999&error=access_denied',
        ],
    )
    def test_missing_or_wrong_state_is_rejected(self, query):
        fetcher, send_response = self._handle(b'GET /oauth/callback?' + query)
        fetcher.set_auth_code_and_state.assert_not_called()
        fetcher.set_error_and_state.assert_not_called()
        send_response.assert_called_once_with(400)

    def test_error_with_expected_state(self):
        fetcher, send_response = self._handle(
            b'GET /oauth/callback?state=123&error=access_denied'
            b'&error_description=User%20denied'
        )
        fetcher.set_error_and_state.assert_called_once_with(
            'access_denied', 'User denied', '123'
        )
        fetcher.set_auth_code_and_state.assert_not_called()
        send_response.assert_called_once_with(200)

    def test_error_without_description(self):
        fetcher, _ = self._handle(
            b'GET /oauth/callback?state=123&error=access_denied'
        )
        fetcher.set_error_and_state.assert_called_once_with(
            'access_denied', None, '123'
        )

    def test_neither_code_nor_error_is_rejected(self):
        fetcher, send_response = self._handle(b'GET /oauth/callback?state=123')
        fetcher.set_auth_code_and_state.assert_not_called()
        fetcher.set_error_and_state.assert_not_called()
        send_response.assert_called_once_with(400)

    def test_sets_per_connection_timeout_only_when_strict(self):
        # setup() applies self.timeout to the connection, so it must be
        # set before BaseRequestHandler.__init__ calls setup()
        timeouts = []

        def record_timeout(handler):
            timeouts.append(handler.timeout)

        fetcher = _create_mock_fetcher()
        fetcher._REQUEST_TIMEOUT = 7
        patch = mock.patch.object
        with (
            patch(OAuthCallbackHandler, 'setup', record_timeout),
            patch(OAuthCallbackHandler, 'handle'),
            patch(OAuthCallbackHandler, 'finish'),
        ):
            for expected_state in ('123', None):
                OAuthCallbackHandler(
                    fetcher,
                    MockRequest(b''),
                    mock.MagicMock(),
                    mock.MagicMock(),
                    expected_state=expected_state,
                )
        assert timeouts == [7, None]

    def test_uses_the_fetchers_redirect_path(self):
        fetcher = _create_mock_fetcher()
        fetcher._REDIRECT_PATH = '/custom/callback'
        with (
            mock.patch.object(
                OAuthCallbackHandler, 'send_response'
            ) as send_response,
            mock.patch.object(OAuthCallbackHandler, 'send_header'),
            mock.patch.object(OAuthCallbackHandler, 'end_headers'),
        ):
            for path in (b'/oauth/callback', b'/custom/callback'):
                OAuthCallbackHandler(
                    fetcher,
                    MockRequest(
                        b'GET '
                        + path
                        + b'?state=123&code=456 HTTP/1.1\r\n\r\n'
                    ),
                    mock.MagicMock(),
                    mock.MagicMock(),
                    expected_state='123',
                )
        assert send_response.call_args_list == [mock.call(404), mock.call(200)]
        fetcher.set_auth_code_and_state.assert_called_once_with('456', '123')


def _create_auth_code_fetcher(**kwargs):
    # Binding the fetcher's HTTPServer does a reverse DNS lookup of the host,
    # which can stall for seconds. The resulting server name is unused.
    with mock.patch('socket.getfqdn', return_value='localhost'):
        return AuthCodeFetcher(**kwargs)


class TestAuthCodeFetcher:
    """Tests for the AuthCodeFetcher class, which is the local
    web server we use to handle the OAuth 2.0 callback
    """

    def setup_method(self):
        self.fetcher = _create_auth_code_fetcher()
        self.url = (
            f'http://127.0.0.1:{self.fetcher.http_server.server_address[1]}/'
        )

        # Start the server on a background thread so that
        # the test thread can make the request
        self.server_thread = threading.Thread(
            target=self.fetcher.get_auth_code_and_state
        )
        self.server_thread.daemon = True
        self.server_thread.start()

    def test_expected_auth_code(self):
        expected_code = '1234'
        expected_state = '4567'
        url = self.url + f'?code={expected_code}&state={expected_state}'

        http = urllib3.PoolManager()
        response = http.request("GET", url)

        actual_code, actual_state = self.fetcher.get_auth_code_and_state()
        assert response.status == 200
        assert actual_code == expected_code
        assert actual_state == expected_state

    def test_error(self):
        expected_code = 'Failed'
        url = self.url + f'?error={expected_code}'

        http = urllib3.PoolManager()
        response = http.request("GET", url)

        actual_code, actual_state = self.fetcher.get_auth_code_and_state()
        assert response.status == 200
        assert actual_code is None
        assert actual_state is None


@mock.patch(
    'awscli.customizations.sso.utils.AuthCodeFetcher._REQUEST_TIMEOUT', 0.1
)
@mock.patch(
    'awscli.customizations.sso.utils.AuthCodeFetcher._OVERALL_TIMEOUT', 0.1
)
def test_get_auth_code_and_state_timeout():
    """Tests the timeout case separately of TestAuthCodeFetcher,
    since we need to override the constants
    """
    with pytest.raises(PendingAuthorizationExpiredError):
        _create_auth_code_fetcher().get_auth_code_and_state()


class TestAuthCodeFetcherWithExpectedState:
    """Tests for the AuthCodeFetcher when waiting for a specific state"""

    expected_state = 'expected-state'

    def setup_method(self):
        self.fetcher = _create_auth_code_fetcher()
        self.url = self.fetcher.redirect_uri_with_port()
        self.result = {}

        def wait():
            try:
                self.result['value'] = self.fetcher.get_auth_code_and_state(
                    expected_state=self.expected_state
                )
            except Exception as e:
                self.result['error'] = e

        self.server_thread = threading.Thread(target=wait)
        self.server_thread.daemon = True
        self.server_thread.start()
        self.http = urllib3.PoolManager(retries=False)

    def teardown_method(self):
        if self.server_thread.is_alive():
            self.fetcher.set_auth_code_and_state(None, None)
            # Wake up handle_request so the wait loop sees it's done
            try:
                urllib3.PoolManager(retries=False).request(
                    'GET', self.url, timeout=1
                )
            except urllib3.exceptions.HTTPError:
                pass
            self.server_thread.join(timeout=5)

    def _get_result(self):
        self.server_thread.join(timeout=5)
        assert not self.server_thread.is_alive()
        return self.result['value']

    def test_expected_auth_code(self):
        response = self.http.request(
            'GET', f'{self.url}?code=1234&state={self.expected_state}'
        )
        assert response.status == 200
        assert self._get_result() == ('1234', self.expected_state)
        assert self.fetcher.error is None

    def test_stray_requests_do_not_end_the_wait(self):
        base = self.url.replace('/oauth/callback', '')
        stray = [
            (f'{base}/?code=1&state={self.expected_state}', 404),
            (f'{base}/favicon.ico', 404),
            (f'{self.url}?code=1&state=wrong', 400),
            (f'{self.url}?code=1', 400),
            (f'{self.url}?error=access_denied', 400),
        ]
        for url, status in stray:
            assert self.http.request('GET', url).status == status
            assert self.server_thread.is_alive()

        response = self.http.request(
            'GET', f'{self.url}?code=1234&state={self.expected_state}'
        )
        assert response.status == 200
        assert self._get_result() == ('1234', self.expected_state)

    def test_error_with_expected_state(self):
        response = self.http.request(
            'GET',
            f'{self.url}?error=access_denied&error_description=Denied'
            f'&state={self.expected_state}',
        )
        assert response.status == 200
        assert self._get_result() == (None, self.expected_state)
        assert self.fetcher.error == {
            'error': 'access_denied',
            'error_description': 'Denied',
        }


@mock.patch(
    'awscli.customizations.sso.utils.AuthCodeFetcher._REQUEST_TIMEOUT', 0.2
)
def test_idle_connection_does_not_block_strict_wait():
    fetcher = _create_auth_code_fetcher()
    result = {}

    def wait():
        result['value'] = fetcher.get_auth_code_and_state(expected_state='abc')

    thread = threading.Thread(target=wait, daemon=True)
    thread.start()
    port = fetcher.http_server.server_port
    # Open a connection and never send a request
    with socket.create_connection(('127.0.0.1', port)):
        thread.join(timeout=0.5)
        response = urllib3.PoolManager(retries=False).request(
            'GET',
            f'http://127.0.0.1:{port}/oauth/callback?code=1&state=abc',
            timeout=5,
        )
    assert response.status == 200
    thread.join(timeout=5)
    assert result['value'] == ('1', 'abc')


def test_auth_code_fetcher_server_logs_handler_errors_at_debug(capsys):
    fetcher = _create_auth_code_fetcher()
    try:
        try:
            raise BrokenPipeError('client went away')
        except BrokenPipeError:
            with mock.patch('awscli.customizations.sso.utils.LOG') as log:
                fetcher.http_server.handle_error(
                    mock.Mock(), ('127.0.0.1', 1234)
                )
        log.debug.assert_called_once_with(
            'Auth callback request failed', exc_info=True
        )
        assert capsys.readouterr().err == ''
    finally:
        fetcher.http_server.server_close()


def test_auth_code_fetcher_uses_redirect_port():
    redirect_port = _get_available_port()
    fetcher = _create_auth_code_fetcher(redirect_port=redirect_port)
    try:
        assert fetcher.http_server.server_port == redirect_port
        assert fetcher.redirect_uri_with_port() == (
            f'http://127.0.0.1:{redirect_port}/oauth/callback'
        )
    finally:
        fetcher.http_server.server_close()


def test_auth_code_fetcher_binds_to_loopback_only():
    fetcher = _create_auth_code_fetcher()
    try:
        assert fetcher.http_server.server_address[0] == '127.0.0.1'
    finally:
        fetcher.http_server.server_close()


def _get_available_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class MockSocket(MockRequest):
    def __init__(self, request):
        super().__init__(request)
        self.settimeout = mock.Mock()


class TestDeadlineOAuthCallbackHandler:
    """The expected_state handler that AuthCodeFetcher uses, with a limit on
    each connection's total time."""

    def setup_method(self):
        self.fetcher = mock.Mock(AuthCodeFetcher)
        self.fetcher._REQUEST_TIMEOUT = 0.5
        self.fetcher._REDIRECT_PATH = '/oauth/callback'

    def handle(self, request, deadline):
        request.shutdown = mock.Mock()
        handler = _DeadlineOAuthCallbackHandler(
            self.fetcher,
            request,
            mock.MagicMock(),
            mock.MagicMock(),
            expected_state='123',
            deadline=deadline,
        )
        return handler

    def test_request_timeout_is_the_fetchers_well_before_the_deadline(self):
        request = MockSocket(b'GET /oauth/callback?state=123&code=456')
        self.handle(request, deadline=time.time() + 60)
        request.settimeout.assert_called_once_with(0.5)
        self.fetcher.set_auth_code_and_state.assert_called_once_with(
            '456', '123'
        )

    def test_request_timeout_is_capped_by_the_deadline(self):
        request = MockSocket(b'GET /oauth/callback?state=123&code=456')
        self.handle(request, deadline=time.time() + 0.2)
        [timeout] = request.settimeout.call_args.args
        # Allow for float rounding of the deadline arithmetic
        assert 0 < timeout <= 0.2 + 1e-6

    def test_request_timeout_past_the_deadline_still_blocks(self):
        # A timeout of 0 would make the socket non-blocking
        request = MockSocket(b'GET /oauth/callback?state=123&code=456')
        self.handle(request, deadline=time.time() - 1)
        request.settimeout.assert_called_once_with(0.01)

    def test_wrong_state_is_still_rejected(self):
        request = MockSocket(b'GET /oauth/callback?state=999&code=456')
        self.handle(request, deadline=time.time() + 60)
        self.fetcher.set_auth_code_and_state.assert_not_called()

    def test_connection_errors_other_than_a_cut_off_are_raised(self):
        with pytest.raises(ConnectionResetError):
            self.handle(_ResettingRequest(b''), deadline=time.time() + 60)

    def test_cut_off_after_the_request_finished_does_nothing(self):
        request = MockRequest(b'GET /oauth/callback?state=123&code=456')
        handler = self.handle(request, deadline=time.time() + 60)
        handler._cut_off_connection()
        request.shutdown.assert_not_called()

    def test_cut_off_ignores_a_connection_that_is_already_closed(self):
        request = MockRequest(b'GET /oauth/callback?state=123&code=456')
        handler = self.handle(request, deadline=time.time() + 60)
        handler._finished = False
        request.shutdown.side_effect = OSError('not connected')
        handler._cut_off_connection()
        request.shutdown.assert_called_once()


def _wait_in_thread(fetcher, **kwargs):
    # Runs get_auth_code_and_state on a background thread so that the test
    # thread can make the requests, recording what it returned or raised
    result = {}

    def wait():
        try:
            result['value'] = fetcher.get_auth_code_and_state(**kwargs)
        except Exception as e:
            result['exception'] = e

    thread = threading.Thread(target=wait)
    thread.daemon = True
    thread.start()
    return thread, result


def _get(url):
    return urllib3.PoolManager(retries=False).request('GET', url)


def _trickle(port, give_up_after, stop=None, interval=0.1):
    """Send a request one byte every ``interval`` seconds, well within the
    per-read timeout, until the server ends the connection.

    Returns how many seconds the connection lasted, or None if the server
    kept it for ``give_up_after`` seconds or ``stop`` was set first.
    """
    payload = itertools.chain(
        b'GET /oauth/callback?state=', itertools.repeat(ord('a'))
    )
    start = time.monotonic()
    with socket.create_connection(('127.0.0.1', port)) as sock:
        for byte in payload:
            if time.monotonic() - start > give_up_after or (
                stop is not None and stop.is_set()
            ):
                return None
            try:
                sock.sendall(bytes([byte]))
                readable, _, _ = select.select([sock], [], [], interval)
                if readable:
                    # Closed, or an answer; either way the server is done
                    sock.recv(1024)
                    return time.monotonic() - start
            except OSError:
                return time.monotonic() - start


@mock.patch(
    'awscli.customizations.sso.utils.AuthCodeFetcher._REQUEST_TIMEOUT', 0.5
)
@mock.patch(
    'awscli.customizations.sso.utils.AuthCodeFetcher._OVERALL_TIMEOUT', 5
)
def test_expected_state_trickling_connection_is_cut_off(capsys):
    fetcher = AuthCodeFetcher()
    port = fetcher.http_server.server_port
    server_thread, result = _wait_in_thread(
        fetcher, expected_state='expected-state'
    )

    # Each byte comes in time for the per-read timeout, but the connection
    # only gets _REQUEST_TIMEOUT in total
    lasted = _trickle(port, give_up_after=3)
    assert lasted is not None
    assert 0.4 <= lasted < AuthCodeFetcher._REQUEST_TIMEOUT + 1.5

    # The wait goes on, and the callback that belongs to it still ends it
    assert server_thread.is_alive()
    response = _get(
        f'http://127.0.0.1:{port}/oauth/callback'
        '?state=expected-state&code=1234'
    )
    server_thread.join(timeout=5)
    assert response.status == 200
    assert result == {'value': ('1234', 'expected-state')}
    # Cutting the connection off is not reported as a server error
    assert capsys.readouterr().err == ''


@mock.patch(
    'awscli.customizations.sso.utils.AuthCodeFetcher._REQUEST_TIMEOUT', 10
)
@mock.patch(
    'awscli.customizations.sso.utils.AuthCodeFetcher._OVERALL_TIMEOUT', 1
)
def test_expected_state_trickling_client_cannot_hold_wait_past_deadline():
    fetcher = AuthCodeFetcher()
    port = fetcher.http_server.server_port
    stop = threading.Event()

    def trickle_again_and_again():
        while not stop.is_set():
            try:
                _trickle(port, give_up_after=30, stop=stop)
            except OSError:
                # The server stopped listening
                return

    start = time.monotonic()
    server_thread, result = _wait_in_thread(
        fetcher, expected_state='expected-state'
    )
    client_thread = threading.Thread(target=trickle_again_and_again)
    client_thread.daemon = True
    client_thread.start()
    try:
        server_thread.join(timeout=AuthCodeFetcher._OVERALL_TIMEOUT + 5)
        elapsed = time.monotonic() - start
    finally:
        stop.set()
    assert not server_thread.is_alive()
    assert elapsed < AuthCodeFetcher._OVERALL_TIMEOUT + 1.5
    assert isinstance(
        result.get('exception'), PendingAuthorizationExpiredError
    )
    client_thread.join(timeout=5)


@mock.patch(
    'awscli.customizations.sso.utils.AuthCodeFetcher._REQUEST_TIMEOUT', 10
)
@mock.patch(
    'awscli.customizations.sso.utils.AuthCodeFetcher._OVERALL_TIMEOUT', 0.5
)
def test_expected_state_accept_wait_ends_at_the_deadline():
    fetcher = AuthCodeFetcher()
    start = time.monotonic()
    with pytest.raises(PendingAuthorizationExpiredError):
        fetcher.get_auth_code_and_state(expected_state='expected-state')
    assert time.monotonic() - start < AuthCodeFetcher._OVERALL_TIMEOUT + 1.5


@mock.patch(
    'awscli.customizations.sso.utils.AuthCodeFetcher._REQUEST_TIMEOUT', 0.2
)
@mock.patch(
    'awscli.customizations.sso.utils.AuthCodeFetcher._OVERALL_TIMEOUT', 0.1
)
def test_without_expected_state_accept_wait_is_request_timeout():
    fetcher = AuthCodeFetcher()
    timeouts = []
    handle_request = fetcher.http_server.handle_request

    def record_timeout():
        timeouts.append(fetcher.http_server.timeout)
        handle_request()

    with mock.patch.object(
        fetcher.http_server, 'handle_request', side_effect=record_timeout
    ):
        with pytest.raises(PendingAuthorizationExpiredError):
            fetcher.get_auth_code_and_state()
    assert timeouts and set(timeouts) == {0.2}
    assert fetcher.http_server.RequestHandlerClass.func is (
        OAuthCallbackHandler
    )


def test_auth_code_fetcher_overall_timeout():
    fetcher = AuthCodeFetcher()
    try:
        assert fetcher.overall_timeout == 600
        with mock.patch.object(AuthCodeFetcher, '_OVERALL_TIMEOUT', 5):
            assert fetcher.overall_timeout == 5
    finally:
        fetcher.http_server.server_close()


def test_sso_json_dumps_formats_datetimes_as_iso_z():
    when = datetime.datetime(2030, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)
    assert json.loads(_sso_json_dumps({'expiresAt': when, 'n': 1})) == {
        'expiresAt': '2030-01-02T03:04:05Z',
        'n': 1,
    }


def test_sso_json_dumps_rejects_values_it_cannot_serialize():
    with pytest.raises(ValueError, match='Circular reference detected'):
        _sso_json_dumps({'x': object()})


def test_base_authorization_handler_must_be_subclassed():
    with pytest.raises(NotImplementedError):
        BaseAuthorizationhandler()(
            userCode=None,
            verificationUri='https://sso.fake/auth',
            verificationUriComplete='https://sso.fake/auth',
            cross_device_flag=None,
        )


def test_print_only_handler_omits_code_instructions_without_user_code():
    stream = StringIO()
    PrintOnlyHandler(stream)(
        userCode=None,
        verificationUri='https://sso.fake/auth',
        verificationUriComplete='https://sso.fake/auth?x=1',
    )
    assert stream.getvalue() == (
        'Browser will not be automatically opened.\n'
        'Please visit the following URL:\n'
        '\nhttps://sso.fake/auth\n'
    )


def test_open_browser_handler_defaults_to_the_webbrowser_module():
    with mock.patch('webbrowser.open_new_tab') as open_new_tab:
        handler = OpenBrowserHandler(StringIO())
        handler(
            userCode='code',
            verificationUri='https://sso.fake/auth',
            verificationUriComplete='https://sso.fake/auth?x=1',
            cross_device_flag=None,
        )
    open_new_tab.assert_called_once_with('https://sso.fake/auth?x=1')


def test_auth_code_fetcher_redirect_uri_without_port():
    fetcher = _create_auth_code_fetcher()
    try:
        assert (
            fetcher.redirect_uri_without_port()
            == 'http://127.0.0.1/oauth/callback'
        )
    finally:
        fetcher.http_server.server_close()


def test_auth_code_fetcher_reports_redirect_port_in_use():
    # Whether a second bind fails differs by OS, so inject the failure
    with mock.patch(
        'awscli.customizations.sso.utils._QuietHTTPServer',
        side_effect=OSError(98, 'Address already in use'),
    ):
        with pytest.raises(AuthCodeFetcherError, match='use-device-code'):
            _create_auth_code_fetcher(redirect_port=12345)


class _ResettingFile:
    def readline(self, *args):
        raise ConnectionResetError('reset by peer')

    def close(self):
        pass


class _ResettingRequest(MockRequest):
    def makefile(self, mode='r', *args, **kwargs):
        if mode.startswith('r'):
            return _ResettingFile()
        return BytesIO()


class TestBaseSSOCommandConfig:
    @pytest.fixture(autouse=True)
    def _home(self, isolated_aws_env):
        self.home = isolated_aws_env

    def make_command(self, content):
        (self.home / 'config').write_text(content)
        return BaseSSOCommand(Session())

    def test_legacy_profile_returns_start_url_and_region(self):
        command = self.make_command(
            '[default]\nsso_start_url = https://a.awsapps.com/start\n'
            'sso_region = us-east-1\nregion = us-west-2\n',
        )
        assert command._get_sso_config() == {
            'sso_start_url': 'https://a.awsapps.com/start',
            'sso_region': 'us-east-1',
        }

    def test_legacy_profile_lists_every_missing_value(self):
        command = self.make_command('[default]\nregion = us-east-1\n')
        with pytest.raises(InvalidSSOConfigError) as excinfo:
            command._get_sso_config()
        assert str(excinfo.value) == (
            'Missing the following required SSO configuration values: '
            'sso_start_url, sso_region. To make sure this profile is '
            'properly configured to use SSO, please run: aws configure sso'
        )

    def test_legacy_profile_lists_only_the_missing_value(self):
        command = self.make_command(
            '[default]\nsso_start_url = https://a.awsapps.com/start\n',
        )
        with pytest.raises(
            InvalidSSOConfigError, match='values: sso_region\\.'
        ):
            command._get_sso_config()

    def test_sso_session_of_profile_is_used(self):
        command = self.make_command(
            '[default]\nsso_session = s\n\n'
            '[sso-session s]\nsso_start_url = https://a.awsapps.com/start\n'
            'sso_region = us-east-1\n'
            'sso_registration_scopes = a:b, c:d\n',
        )
        assert command._get_sso_config() == {
            'sso_start_url': 'https://a.awsapps.com/start',
            'sso_region': 'us-east-1',
            'session_name': 's',
            'registration_scopes': ['a:b', 'c:d'],
        }

    def test_explicit_sso_session_overrides_the_profile_session(self):
        command = self.make_command(
            '[default]\nsso_session = s\n\n'
            '[sso-session s]\nsso_start_url = https://a.awsapps.com/start\n'
            'sso_region = us-east-1\n\n'
            '[sso-session t]\nsso_start_url = https://t.awsapps.com/start\n'
            'sso_region = eu-west-1\n',
        )
        config = command._get_sso_config(sso_session='t')
        assert config['session_name'] == 't'
        assert config['sso_start_url'] == 'https://t.awsapps.com/start'
        assert 'registration_scopes' not in config

    def test_explicit_sso_session_is_used_for_a_legacy_profile(self):
        command = self.make_command(
            '[default]\nregion = us-east-1\n\n'
            '[sso-session t]\nsso_start_url = https://t.awsapps.com/start\n'
            'sso_region = eu-west-1\n',
        )
        assert command._get_sso_config(sso_session='t')['session_name'] == 't'

    def test_unknown_sso_session_is_an_error(self):
        command = self.make_command('[default]\nsso_session = nope\n')
        with pytest.raises(InvalidSSOConfigError) as excinfo:
            command._get_sso_config()
        assert str(excinfo.value) == (
            'The specified sso-session does not exist: "nope"'
        )

    def test_unknown_sso_session_is_an_error_when_none_are_configured(self):
        command = self.make_command('[default]\nregion = us-east-1\n')
        with pytest.raises(InvalidSSOConfigError, match='"missing"'):
            command._get_sso_config(sso_session='missing')

    def test_sso_session_lists_missing_values(self):
        command = self.make_command(
            '[default]\nsso_session = s\n\n'
            '[sso-session s]\nsso_registration_scopes = a:b\n',
        )
        with pytest.raises(InvalidSSOConfigError) as excinfo:
            command._get_sso_config()
        assert str(excinfo.value) == (
            'Missing the following required SSO configuration values: '
            'sso_start_url, sso_region. '
        )
