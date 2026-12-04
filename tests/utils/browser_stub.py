# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import contextlib
import sys
import webbrowser

import pytest

from tests import mock

# The CLI modules that hold their own reference to the CLI's browser opener.
# A module not imported yet needs no patch: when it is, its opener calls
# webbrowser, which is stubbed too.
_OPENER = 'open_browser_with_original_ld_path'
_OPENER_MODULES = (
    'awscli.customizations.sso.utils',
    'awscli.customizations.login.login',
    'awscli.customizations.login.credential_daemon',
    'awscli.customizations.agentregistry.browserflow',
)


class BrowserStub:
    """Stands in for the browser. Records each URL it's asked to open.

    Unless a test asked for it (the ``browser_stub`` fixture), opening a
    URL raises, and the test fails at teardown too, since the CLI catches
    and logs a browser that fails to open.
    """

    def __init__(self):
        self.allowed = False
        self.urls = []
        self.unexpected = []

    def open(self, url, *args, **kwargs):
        self.urls.append(url)
        if not self.allowed:
            self.unexpected.append(url)
            raise AssertionError(_unexpected_message([url]))
        return True

    open_new = open
    open_new_tab = open

    def get(self, using=None):
        # webbrowser.get() returns a controller with the same methods.
        return self


def _unexpected_message(urls):
    return (
        f'A test tried to open a real browser on {urls}. Use the '
        f'browser_stub fixture to open it on the stub.'
    )


@contextlib.contextmanager
def stub_browser():
    """Replace webbrowser and the CLI's own opener with a ``BrowserStub``.

    Fails on exit if anything opened a URL without ``stub.allowed``.
    """
    stub = BrowserStub()
    with contextlib.ExitStack() as patches:
        for name in ('open', 'open_new', 'open_new_tab', 'get'):
            patches.enter_context(
                mock.patch.object(webbrowser, name, getattr(stub, name))
            )
        for module_name in _OPENER_MODULES:
            module = sys.modules.get(module_name)
            if module is not None:
                patches.enter_context(
                    mock.patch.object(module, _OPENER, stub.open)
                )
        yield stub
    if stub.unexpected:
        pytest.fail(_unexpected_message(stub.unexpected), pytrace=False)


@pytest.fixture(autouse=True)
def no_real_browser():
    """No test opens a real browser. Import it into a conftest.py, with
    ``browser_stub``, to cover a suite."""
    with stub_browser() as stub:
        yield stub


@pytest.fixture
def browser_stub(no_real_browser):
    """The stub, for a test that expects the CLI to open a browser. Its
    ``urls`` lists what was opened."""
    no_real_browser.allowed = True
    return no_real_browser
