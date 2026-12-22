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
from unittest import mock

import pytest

from awscli.localfs import FileSystemPolicy, LocalFS, PathOutsideRoot
from awscli.localfs_adapters.native import (
    check_native_tls_paths,
    native_tls_paths,
    resolve_ca_bundle,
)


def make_session(config):
    session = mock.Mock()
    session.get_config_variable.side_effect = config.get
    return session


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv('REQUESTS_CA_BUNDLE', raising=False)
    monkeypatch.delenv('SSLKEYLOGFILE', raising=False)


class TestResolveCABundle:
    def test_explicit_verify_wins(self, monkeypatch):
        monkeypatch.setenv('REQUESTS_CA_BUNDLE', '/env.pem')
        session = make_session({'ca_bundle': '/config.pem'})
        assert resolve_ca_bundle(session, '/arg.pem') == '/arg.pem'

    def test_config_then_env(self, monkeypatch):
        monkeypatch.setenv('REQUESTS_CA_BUNDLE', '/env.pem')
        assert resolve_ca_bundle(make_session({'ca_bundle': '/c.pem'})) == (
            '/c.pem'
        )
        assert resolve_ca_bundle(make_session({})) == '/env.pem'

    @pytest.mark.parametrize('verify', [False, True, '  '])
    def test_no_bundle(self, verify):
        assert resolve_ca_bundle(make_session({}), verify) is None


def test_native_tls_paths(monkeypatch):
    monkeypatch.setenv('SSLKEYLOGFILE', '/keys.log')
    session = make_session(
        {
            'ca_bundle': '/ca.pem',
            'proxies_config': {
                'proxy_ca_bundle': '/proxy-ca.pem',
                'proxy_client_cert': ('/cert.pem', '/key.pem'),
            },
        }
    )
    assert native_tls_paths(session) == [
        ('/ca.pem', False, 'OpenSSL (CA bundle)'),
        ('/proxy-ca.pem', False, 'OpenSSL (proxy CA bundle)'),
        ('/cert.pem', False, 'OpenSSL (proxy client certificate)'),
        ('/key.pem', False, 'OpenSSL (proxy client certificate)'),
        ('/keys.log', True, 'OpenSSL (SSLKEYLOGFILE)'),
    ]


def test_default_policy_never_refuses(tmp_path):
    session = make_session({'ca_bundle': str(tmp_path / 'missing.pem')})
    check_native_tls_paths(session, localfs=LocalFS())


def test_strict_policy_refuses_outside_root(tmp_path, tmp_path_factory):
    root = tmp_path_factory.mktemp('root')
    fs = LocalFS(FileSystemPolicy(root=str(root)))
    session = make_session({'ca_bundle': str(tmp_path / 'ca.pem')})
    with pytest.raises(PathOutsideRoot):
        check_native_tls_paths(session, localfs=fs)


def test_calls_for_native_per_path():
    fs = mock.Mock()
    session = make_session({'ca_bundle': '/ca.pem'})
    check_native_tls_paths(session, localfs=fs)
    fs.for_native.assert_called_once_with(
        '/ca.pem', write=False, consumer='OpenSSL (CA bundle)'
    )
