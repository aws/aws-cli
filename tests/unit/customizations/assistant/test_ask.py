# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from argparse import Namespace

import pytest

from awscli.customizations.assistant.ask import format_answer
from awscli.customizations.assistant.styles import should_use_color

ANSWER = 'You have **2** buckets.\n'
PLAIN = 'You have 2 buckets.\n'
COLORED = 'You have \x1b[1m2\x1b[0m buckets.\n'


@pytest.mark.parametrize(
    'use_color, is_tty, expected',
    [
        (True, True, COLORED),
        (False, True, PLAIN),
        (True, False, COLORED),
        # A program gets the Markdown as sent.
        (False, False, ANSWER),
    ],
)
def test_format_answer(use_color, is_tty, expected):
    assert format_answer(ANSWER, use_color, is_tty) == expected


@pytest.mark.parametrize(
    'color, is_tty, expected',
    [
        ('auto', True, True),
        ('auto', False, False),
        ('on', False, True),
        ('off', True, False),
    ],
)
def test_should_use_color(color, is_tty, expected):
    assert should_use_color(Namespace(color=color), is_tty) is expected
