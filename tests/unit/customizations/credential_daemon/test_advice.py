# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from awscli.compat import compat_shell_quote
from awscli.customizations.credential_daemon.advice import files_way
from awscli.customizations.credential_daemon.storage.setting import (
    FilesStorageOverride,
)


class TestFilesWay:
    def test_names_are_quoted_and_stripped(self):
        way = files_way(
            'my dev\x1b[2K', FilesStorageOverride('~/.aws/cre\x1bdentials')
        )
        assert '\x1b' not in way
        assert way == (
            ', set credential_storage = file in ~/.aws/credentials '
            '[my dev[2K], and then run aws configure --profile '
            f"{compat_shell_quote('my dev[2K')} to enter its keys"
        )
