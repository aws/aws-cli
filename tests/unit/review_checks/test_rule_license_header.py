# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
import pytest
from review_checks.rules.license_header import LicenseHeader
from review_checks.testing import check_snippet

LONG_HEADER = '''\
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
'''
SPDX_HEADER = '''\
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
'''


def check(text, path='awscli/customizations/example.py'):
    return check_snippet(LicenseHeader, path, text)


def rule_ids(violations):
    return [(v.line, v.rule_id) for v in violations]


@pytest.mark.parametrize(
    'text',
    [
        'import os\n',
        '"""Docstring."""\nimport os\n',
        '',
        '\n',
        '# A comment that is not a license.\nimport os\n',
        # The header text only inside a string does not count.
        '"""\nLicensed under the Apache License, Version 2.0\n"""\n',
        # A header below the first code line is not a header.
        'import os\n' + LONG_HEADER,
        # Only the tail of the header survived.
        '# language governing permissions and limitations under the '
        'License.\nimport os\n',
        # A different license.
        '# Copyright Amazon.com, Inc.\n# SPDX-License-Identifier: MIT\n',
    ],
)
def test_flags_files_without_header(text):
    assert rule_ids(check(text)) == [(1, 'license-header')]


@pytest.mark.parametrize(
    'text',
    [
        LONG_HEADER + 'import os\n',
        LONG_HEADER,
        SPDX_HEADER + '"""Docstring."""\n',
        LONG_HEADER.replace('Licensed', 'licensed'),
        '#!/usr/bin/env python\n' + LONG_HEADER + 'import os\n',
        '# -*- coding: utf-8 -*-\n' + SPDX_HEADER,
        '\ufeff' + LONG_HEADER,
        '\n\n' + LONG_HEADER,
        # Blank lines inside the header block, as in awscli/compat.py.
        LONG_HEADER.replace('#\n', '\n') + 'import os\n',
        LONG_HEADER.replace('\n', '\r\n'),
    ],
)
def test_allows_files_with_header(text):
    assert check(text) == []


@pytest.mark.parametrize(
    'path',
    [
        'awscli/foo.py',
        'tests/unit/test_foo.py',
        'tests/unit/pkg/__init__.py',
        'scripts/foo.py',
        'backends/build_system/foo.py',
        'exe/pyinstaller/hook-foo.py',
        'awscli/botocore/client.py',
        'awscli/s3transfer/manager.py',
    ],
)
def test_applies_to_first_party_python(path):
    assert rule_ids(check('import os\n', path)) == [(1, 'license-header')]


@pytest.mark.parametrize(
    'path',
    [
        'doc/source/conf.py',
        'awscli/botocore/retries/standard.py',
        'awscli/botocore/vendored/six.py',
        'awscli/topictags.py',
        'awscli/bcdoc/textwriter.py',
        'scripts/ci/run-tests',
        'awscli/examples/foo.rst',
    ],
)
def test_does_not_apply(path):
    assert not LicenseHeader().applies_to(path)


def test_suppressed_on_first_line():
    text = 'import os  # review-check: allow license-header\n'
    assert check(text) == []


def test_unused_suppression_is_reported():
    text = LONG_HEADER + '# review-check: allow license-header\n'
    assert rule_ids(check(text)) == [(13, 'bad-suppression')]
