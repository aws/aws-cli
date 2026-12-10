# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from awscli.customizations.credential_daemon.model import CredentialRow
from awscli.customizations.credential_daemon.names import (
    created_by_cli,
    is_cli_keys_row,
)


def row(tags):
    return CredentialRow.from_wire({'credential': 'keys.ci', 'tags': tags})


class TestCreatedByCli:
    @pytest.mark.parametrize(
        'tags',
        [{'created-by': 'aws-cli'}, {'created-by': 'aws-cli', 'team': 'a'}],
    )
    def test_the_cli_tag_is_created_by_the_cli(self, tags):
        assert created_by_cli(row(tags))

    @pytest.mark.parametrize(
        'tags',
        [None, {}, {'created-by': 'other'}, ['created-by'], 'aws-cli'],
    )
    def test_anything_else_is_not(self, tags):
        assert not created_by_cli(row(tags))

    def test_a_row_that_isnt_an_object_is_not(self):
        assert not created_by_cli(CredentialRow.from_wire('keys.ci'))


class TestIsCliKeysRow:
    def test_tagged_access_keys_are(self):
        assert is_cli_keys_row(
            CredentialRow.from_wire(
                {
                    'credential': 'keys.ci',
                    'source': 'aws_iam_user',
                    'tags': {'created-by': 'aws-cli'},
                }
            )
        )

    @pytest.mark.parametrize(
        'source, tags',
        [
            ('aws_iam_user', {}),
            ('aws_login', {'created-by': 'aws-cli'}),
            (None, {'created-by': 'aws-cli'}),
        ],
    )
    def test_anything_else_is_not(self, source, tags):
        assert not is_cli_keys_row(
            CredentialRow.from_wire(
                {'credential': 'keys.ci', 'source': source, 'tags': tags}
            )
        )
