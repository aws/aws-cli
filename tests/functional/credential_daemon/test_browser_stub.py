# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import webbrowser
from pathlib import Path

import pytest

from awscli.customizations.login import credential_daemon as login_handler
from awscli.customizations.sso import utils as sso_utils
from awscli.customizations.sso.utils import (
    OpenBrowserHandler,
    open_browser_with_original_ld_path,
)
from tests.utils.browser_stub import stub_browser

TESTS_DIR = Path(__file__).resolve().parents[2]
STUB_IMPORT = 'from tests.utils.browser_stub import'
URL = 'https://us-west-2.signin.credential-daemon.invalid/v1/authorize'
# Imported before the stub replaces it, so it calls webbrowser itself.
REAL_OPENER = open_browser_with_original_ld_path


def test_opening_a_browser_without_asking_fails():
    with pytest.raises(pytest.fail.Exception, match='real browser'):
        with stub_browser():
            with pytest.raises(AssertionError):
                webbrowser.open(URL)


def test_it_fails_even_when_the_cli_swallows_the_error():
    # OpenBrowserHandler logs a browser that fails to open and goes on.
    with pytest.raises(pytest.fail.Exception, match='real browser'):
        with stub_browser():
            OpenBrowserHandler()(
                userCode=None,
                verificationUri=URL,
                verificationUriComplete=URL,
                cross_device_flag=None,
            )


@pytest.mark.parametrize(
    'open_browser',
    [
        lambda url: webbrowser.open_new_tab(url),
        lambda url: webbrowser.open_new(url),
        lambda url: webbrowser.get().open(url),
        lambda url: login_handler.open_browser_with_original_ld_path(url),
        lambda url: sso_utils.open_browser_with_original_ld_path(url),
        lambda url: REAL_OPENER(url),
    ],
    ids=[
        'open_new_tab',
        'open_new',
        'get',
        'login opener',
        'sso opener',
        'real opener',
    ],
)
def test_every_way_to_open_reaches_the_stub(browser_stub, open_browser):
    open_browser(URL)
    assert browser_stub.urls == [URL]


def test_every_fake_credential_daemon_suite_has_the_stub():
    # A new suite that drives the fake gets the stub through a conftest.py
    # above it, or by importing it itself.
    missing = []
    for path in sorted(TESTS_DIR.rglob('*.py')):
        if 'utils' in path.relative_to(TESTS_DIR).parts[:1]:
            continue
        text = path.read_text(encoding='utf-8')
        if 'tests.utils.credential_daemon' not in text:
            continue
        # A module in a shared suite (tests/unit/botocore) imports the
        # stub itself, so the rest of that suite doesn't get it.
        if STUB_IMPORT in text:
            continue
        conftests = [
            parent / 'conftest.py'
            for parent in path.parents
            if parent.is_relative_to(TESTS_DIR)
        ]
        if not any(
            c.exists() and STUB_IMPORT in c.read_text(encoding='utf-8')
            for c in conftests
        ):
            missing.append(str(path.relative_to(TESTS_DIR)))
    assert missing == []
