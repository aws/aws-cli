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

from awscli.clidocs import (
    GLOBAL_OPTIONS_FILE,
    GLOBAL_OPTIONS_SYNOPSIS_FILE,
    GlobalOptionsDocumenter,
)
from awscli.testutils import create_clidriver


class TestGlobalOptionsDocumenter(unittest.TestCase):
    def setUp(self):
        self.driver = create_clidriver()
        self.help_command = self.driver.create_help_command()
        self.globals = GlobalOptionsDocumenter(self.help_command)

    def test_doc_global_options_match_saved_content(self):
        with open(GLOBAL_OPTIONS_FILE) as f:
            self.assertEqual(self.globals.doc_global_options(), f.read())

    def test_doc_global_synopsis_match_saved_content(self):
        with open(GLOBAL_OPTIONS_SYNOPSIS_FILE) as f:
            self.assertEqual(self.globals.doc_global_synopsis(), f.read())
