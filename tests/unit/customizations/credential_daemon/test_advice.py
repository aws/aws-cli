# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from botocore.exceptions import CredentialDaemonUnsupportedPlatformError

from awscli.compat import compat_shell_quote
from awscli.customizations.credential_daemon.advice import _Advice, files_way
from awscli.customizations.credential_daemon.messages import (
    USE_FILES_HERE_ENV_HINT,
    USE_FILES_HERE_HINT,
)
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


class TestAdviceEnviron:
    @pytest.mark.parametrize(
        'environ, hint',
        [
            ({'AWS_CREDENTIAL_STORAGE': 'daemon'}, USE_FILES_HERE_ENV_HINT),
            ({}, USE_FILES_HERE_HINT),
        ],
        ids=['daemon', 'unset'],
    )
    def test_unsupported_platform_hint_reads_the_given_environ(
        self, monkeypatch, environ, hint
    ):
        # The process says the opposite of the environ passed in.
        if environ:
            monkeypatch.delenv('AWS_CREDENTIAL_STORAGE', raising=False)
        else:
            monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'daemon')
        advice = _Advice(None, 'dev', 'keys.dev', environ=environ)
        error = advice.explain(
            CredentialDaemonUnsupportedPlatformError(error_msg='unsupported')
        )
        assert str(error).endswith(hint)
