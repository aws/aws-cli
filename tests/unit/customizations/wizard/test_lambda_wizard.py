# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
from botocore.session import Session

from awscli.customizations.wizard.loader import WizardLoader
from awscli.testutils import unittest


class TestLambdaNewFunctionWizard(unittest.TestCase):
    def test_runtime_choices_are_valid_and_unique(self):
        loader = WizardLoader()
        wizard = loader.load_wizard('lambda', 'new-function')
        choices = wizard['plan']['basics']['values']['runtime']['choices']
        actual_values = [choice['actual_value'] for choice in choices]

        self.assertGreater(len(actual_values), 0)
        self.assertEqual(len(actual_values), len(set(actual_values)))

        session = Session()
        service_model = session.get_service_model('lambda')
        valid_runtimes = set(service_model.shape_for('Runtime').enum)
        invalid = [v for v in actual_values if v not in valid_runtimes]
        self.assertEqual(invalid, [])
