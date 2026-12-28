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
import uuid

from awscli.customizations.cloudfront.arguments import unique_string
from awscli.testutils import mock, unittest


class TestUniqueString(unittest.TestCase):
    def test_default_prefix_uses_uuid4(self):
        value = unique_string()
        prefix, _, raw_uuid = value.partition('-')
        parsed = uuid.UUID(raw_uuid)
        self.assertEqual(prefix, 'cli')
        self.assertEqual(parsed.version, 4)
        self.assertEqual(parsed.variant, uuid.RFC_4122)
        self.assertEqual(str(parsed), raw_uuid)

    def test_custom_prefix_with_hyphens_preserved(self):
        prefix = 'my-example.s3.amazonaws.com'
        value = unique_string(prefix=prefix)
        self.assertTrue(value.startswith(prefix + '-'))
        raw_uuid = value[len(prefix) + 1 :]
        parsed = uuid.UUID(raw_uuid)
        self.assertEqual(parsed.version, 4)

    def test_consecutive_calls_do_not_collide_within_same_second(self):
        with mock.patch('time.time', return_value=1700000000.0):
            values = [unique_string() for _ in range(1000)]
        self.assertEqual(len(set(values)), 1000)
