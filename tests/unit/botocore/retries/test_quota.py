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
from botocore.retries import quota

from tests import unittest


class TestRetryQuota(unittest.TestCase):
    def setUp(self):
        self.retry_quota = quota.RetryQuota(50)

    def test_can_acquire_amount(self):
        self.assertTrue(self.retry_quota.acquire(5))
        self.assertEqual(self.retry_quota.available_capacity, 45)

    def test_can_release_amount(self):
        self.assertTrue(self.retry_quota.acquire(5))
        self.assertEqual(self.retry_quota.available_capacity, 45)
        self.retry_quota.release(5)
        self.assertEqual(self.retry_quota.available_capacity, 50)

    def test_cant_exceed_max_capacity(self):
        self.assertTrue(self.retry_quota.acquire(5))
        self.assertEqual(self.retry_quota.available_capacity, 45)
        self.retry_quota.release(10)
        self.assertEqual(self.retry_quota.available_capacity, 50)

    def test_noop_if_at_max_capacity(self):
        self.retry_quota.release(10)
        self.assertEqual(self.retry_quota.available_capacity, 50)

    def test_cant_go_below_zero(self):
        self.assertTrue(self.retry_quota.acquire(49))
        self.assertEqual(self.retry_quota.available_capacity, 1)
        self.assertFalse(self.retry_quota.acquire(10))
        self.assertEqual(self.retry_quota.available_capacity, 1)
