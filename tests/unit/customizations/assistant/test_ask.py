# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest

from awscli.customizations.assistant.ask import format_answer

ANSWER = 'You have **2** buckets.\n'
PLAIN = 'You have 2 buckets.\n'
COLORED = 'You have \x1b[1m2\x1b[0m buckets.\n'


@pytest.mark.parametrize(
    'color, is_tty, expected',
    [
        ('auto', True, COLORED),
        ('on', True, COLORED),
        ('off', True, PLAIN),
        ('auto', False, ANSWER),
        ('off', False, ANSWER),
        ('on', False, COLORED),
    ],
)
def test_format_answer(color, is_tty, expected):
    assert format_answer(ANSWER, color, is_tty) == expected
