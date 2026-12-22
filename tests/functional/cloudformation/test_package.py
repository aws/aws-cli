#!/usr/bin/env python
# Copyright 2013 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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

import io
import os
import shutil
import tempfile
import zipfile
from unittest import TestCase

import pytest

from awscli.customizations.cloudformation.artifact_exporter import Template
from awscli.customizations.cloudformation.yamlhelper import yaml_dump
from awscli.localfs import LocalFS
from awscli.testutils import (
    BaseAWSCommandParamsTest,
    FileCreator,
    skip_if_windows,
)


class TestPackageZipFiles(TestCase):
    def setUp(self):
        self.rootdir = tempfile.mkdtemp()
        self.ziproot = os.path.join(self.rootdir, "zipcontents")

        os.mkdir(self.ziproot)

    def tearDown(self):
        shutil.rmtree(self.rootdir)

    @skip_if_windows(
        "Symlinks are not supported on Python 2.x + Windows, and require "
        "administrator privileges on Python 3.x + Windows."
    )
    def test_must_follow_symlinks(self):
        data = "hello world"
        data_file = os.path.join(self.rootdir, "data.txt")

        with open(data_file, "w") as fp:
            fp.write(data)

        # Create symlink within the zip root
        link_name = os.path.join(self.ziproot, "data-link.txt")
        os.symlink(data_file, link_name)

        # Zip up the contents of folder `ziproot` which contains the symlink
        # (the folder zip `package` uses, under the default policy)
        with LocalFS().build_zip(self.ziproot) as zipfile_path:
            with open(zipfile_path, "rb") as f:
                data_bytes = f.read()

        # Now verify that the zipfile includes contents of the data file we created
        myzip = zipfile.ZipFile(io.BytesIO(data_bytes))
        # Data file should be the only file within the zip
        self.assertEqual(["data-link.txt"], myzip.namelist())
        myfile = myzip.open("data-link.txt", "r")

        # Its content should be equal the value we wrote.
        self.assertEqual(data.encode("utf-8"), myfile.read())


def _generate_template_cases():
    test_case_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), 'deploy_templates'
    )
    cases = []
    for case in os.listdir(test_case_path):
        case_path = os.path.join(test_case_path, case)
        cases.append(
            (
                os.path.join(case_path, 'input.yml'),
                os.path.join(case_path, 'output.yml'),
            )
        )
    return cases


@pytest.mark.parametrize(
    'input_template,output_template', _generate_template_cases()
)
def test_known_templates(input_template, output_template):
    template = Template(input_template, os.getcwd(), None)
    exported = template.export()
    result = yaml_dump(exported)
    expected = open(output_template).read()

    assert result == expected, (
        '\nAcutal template:\n'
        '%s'
        '\nDiffers from expected template:\n'
        '%s' % (result, expected)
    )


class TestPackageTemplateFilePrefix(BaseAWSCommandParamsTest):
    # --template-file and --output-template-file are path parameters in
    # 'legacy' file_prefix mode: a file:// value is substituted exactly as
    # for any other string parameter, so file://p.txt where p.txt holds a
    # template path still packages that template.
    def setUp(self):
        super().setUp()
        self.files = FileCreator()
        self.template = self.files.create_file(
            'template.yaml',
            'Resources:\n  Topic:\n    Type: AWS::SNS::Topic\n',
        )
        self.pointer = self.files.create_file('p.txt', self.template)

    def tearDown(self):
        super().tearDown()
        self.files.remove_all()

    def test_file_prefix_substitutes_contents(self):
        stdout, _, _ = self.run_cmd(
            'cloudformation package --s3-bucket bucket '
            f'--template-file file://{self.pointer}'
        )
        self.assertIn('AWS::SNS::Topic', stdout)

    def test_plain_path(self):
        stdout, _, _ = self.run_cmd(
            'cloudformation package --s3-bucket bucket '
            f'--template-file {self.template}'
        )
        self.assertIn('AWS::SNS::Topic', stdout)
