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
from awscli.customizations.history.filters import RegexFilter
from awscli.testutils import unittest


class TestRegexFilter(unittest.TestCase):
    def assert_filter(self, pattern, replacement, input_text, expected_result):
        regex_filter = RegexFilter(pattern, replacement)
        result = regex_filter.filter_text(input_text)
        self.assertEqual(result, expected_result)

    def test_can_filter_out_content(self):
        self.assert_filter(
            pattern='foo',
            replacement='bar',
            input_text='Content with foo.',
            expected_result='Content with bar.',
        )

    def test_can_filter_with_backreferences(self):
        self.assert_filter(
            pattern='Key=(....).*',
            replacement=r'Key=\1...',
            input_text='Key=foobar',
            expected_result='Key=foob...',
        )

    def test_does_not_filter_if_no_match(self):
        self.assert_filter(
            pattern='Key=(....).*',
            replacement=r'Key=\1...',
            input_text='Blah=foobar',
            expected_result='Blah=foobar',
        )
