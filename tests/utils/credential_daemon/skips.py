# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Skip decorators for credential daemon tests, in the style of
``awscli.testutils.skip_if_windows``."""

import configparser
import os
import platform
import unittest

import pytest


def skip_unless_linux(reason):
    """Skip a test that runs only on Linux, such as one that uses a Linux
    socket path."""
    return unittest.skipIf(platform.system() != 'Linux', reason)


def skip_if_root(reason):
    """Skip a test that relies on file or socket permissions, which root
    ignores."""
    return unittest.skipIf(
        hasattr(os, 'geteuid') and os.geteuid() == 0, reason
    )


# Before Python 3.10, configparser ends a section header at its first
# "]", as ConfigFileWriter does, so both read [dev]] as section 'dev'.
# Tests of headers the two read differently on 3.10+ are skipped there.
HEADER_ENDS_AT_FIRST_BRACKET = (
    configparser.RawConfigParser.SECTCRE.match('[a]]').group('header') == 'a'
)
skip_if_header_ends_at_first_bracket = pytest.mark.skipif(
    HEADER_ENDS_AT_FIRST_BRACKET,
    reason="configparser ends a section header at its first ']'",
)
