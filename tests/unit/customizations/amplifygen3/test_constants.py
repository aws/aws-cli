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
import unittest

from awscli.customizations.amplifygen3 import constants


class TestServiceConstants(unittest.TestCase):
    def test_names_the_console_and_principal(self):
        self.assertEqual(
            constants.CONSOLE_URL_HOST,
            'https://{region}.console.aws.amazon.com',
        )
        self.assertEqual(
            constants.SERVICE_PRINCIPAL, 'amplifygen3.amazonaws.com'
        )

    def test_the_console_host_follows_the_region_in_use(self):
        """The console links are to the console of the region the command ran
        in, so the host is a template with no region of its own."""
        self.assertIn('{region}', constants.CONSOLE_URL_HOST)

    def test_names_the_region_it_signs_in_for(self):
        self.assertTrue(constants.SIGNIN_REGION)
