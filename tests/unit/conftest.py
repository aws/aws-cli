import base64
from functools import partial

import pytest
from awscrt.crypto import EC
from botocore.utils import build_dpop_header

from awscli.compat import compat_shell_quote
from awscli.customizations.credential_daemon import messages

EC_PRIVATE_KEY_SEC1_BASE64 = (
    'MHcCAQEEIHjt7c+VnkIkN6RW7QgZPFNLb/9AZEhqSYYMtwrlLb3WoAoGCCqGSM49'
    'AwEHoUQDQgAEv2FjRpMtADMZ4zoZxshV9chEkembgzZnXSUNe+DA8dKqXN/7qTcZ'
    'jYJHKIi+Rn88zUGqCJo3DWF/X+ufVfdU2g=='
)


@pytest.fixture
def private_key():
    """Loads a fixed private key"""
    return EC.new_key_from_der_data(
        base64.b64decode(EC_PRIVATE_KEY_SEC1_BASE64)
    )


@pytest.fixture
def fake_build_dpop_header(private_key):
    """Overrides DPoP signing with frozen key, URI, and UID"""
    return partial(
        build_dpop_header,
        private_key=private_key,
        uri='https://foobar/v1/token',
        uid='uniqueid',
        ts=1760014198,
    )


@pytest.fixture(params=['linux', 'win32'])
def shell_platform(request, monkeypatch):
    """Quote names in printed commands the way this platform's shell
    reads them: single quotes on POSIX, double quotes on Windows."""
    # command_arg is the one place names are quoted, and the messages
    # under test call it, so patching it here reaches all of them.
    monkeypatch.setattr(
        messages,
        'compat_shell_quote',
        partial(compat_shell_quote, platform=request.param),
    )
    return request.param
