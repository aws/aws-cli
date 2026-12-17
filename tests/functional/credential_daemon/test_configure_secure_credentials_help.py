# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from tests.functional.credential_daemon.login_helpers import rendered_help


def test_help_names_the_command_and_its_options():
    text = rendered_help('configure', 'secure-credentials')
    assert 'aws configure secure-credentials' in text
    for option in ('--profile', '--all', '--yes'):
        assert option in text
