# Copyright 2014 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0e
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
import os
import sys
import tempfile
from io import StringIO

from awscli.customizations.cloudformation import exceptions
from awscli.customizations.cloudformation.artifact_exporter import Template
from awscli.customizations.cloudformation.package import PackageCommand
from awscli.customizations.cloudformation.yamlhelper import yaml_dump
from awscli.testutils import mock
from tests.unit.customizations.cloudformation import BaseYAMLTest


class FakeArgs:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)

    def __contains__(self, key):
        return key in self.__dict__


def get_example_template():
    return {"Parameters": {"Key1": "Value1"}, "Resources": {"Resource1": {}}}


class TestPackageCommand(BaseYAMLTest):
    def setUp(self):
        super(TestPackageCommand, self).setUp()
        self.session = mock.Mock()
        self.session.get_scoped_config.return_value = {}
        # A Mock session would hand back a Mock as the localfs component.
        self.session.get_component.side_effect = ValueError
        self.parsed_args = FakeArgs(
            template_file='./foo',
            s3_bucket="s3bucket",
            s3_prefix="s3prefix",
            kms_key_id="kmskeyid",
            output_template_file="./oputput",
            use_json=False,
            force_upload=False,
            metadata=None,
        )
        self.parsed_globals = FakeArgs(
            region="us-east-1", endpoint_url=None, verify_ssl=None
        )
        self.package_command = PackageCommand(self.session)

    @mock.patch("awscli.customizations.cloudformation.package.yaml_dump")
    def test_main(self, mock_yaml_dump):
        exported_template_str = "hello"

        self.package_command.write_output = mock.Mock()
        self.package_command._export = mock.Mock()
        mock_yaml_dump.return_value = exported_template_str

        # Create a temporary file and make this my template
        with tempfile.NamedTemporaryFile() as handle:
            for use_json in (False, True):
                filename = handle.name
                self.parsed_args.template_file = filename
                self.parsed_args.use_json = use_json

                rc = self.package_command._run_main(
                    self.parsed_args, self.parsed_globals
                )
                self.assertEqual(rc, 0)

                self.package_command._export.assert_called_once_with(
                    filename, use_json
                )
                self.package_command.write_output.assert_called_once_with(
                    self.parsed_args.output_template_file, mock.ANY
                )

                self.package_command._export.reset_mock()
                self.package_command.write_output.reset_mock()

    def test_main_error(self):
        self.package_command._export = mock.Mock()
        self.package_command._export.side_effect = RuntimeError()

        # Create a temporary file and make this my template
        with tempfile.NamedTemporaryFile() as handle:
            filename = handle.name
            self.parsed_args.template_file = filename

            with self.assertRaises(RuntimeError):
                self.package_command._run_main(
                    self.parsed_args, self.parsed_globals
                )

    @mock.patch("awscli.customizations.cloudformation.package.sys.stdout")
    def test_write_output_to_stdout(self, stdoutmock):
        data = "some data"
        filename = None

        self.package_command.write_output(filename, data)
        stdoutmock.write.assert_called_once_with(data)

    def test_write_output_to_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "out.yaml")
            self.package_command.write_output(path, "some data")
            with open(path) as f:
                self.assertEqual(f.read(), "some data")

    @mock.patch("awscli.customizations.cloudformation.package.sys.stdout")
    def test_main_writes_relative_output_file(self, stdoutmock):
        with tempfile.TemporaryDirectory() as tmp:
            template = os.path.join(tmp, "template.yaml")
            with open(template, "w") as f:
                f.write("Parameters:\n  Key1: Value1\n")
            old_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                self.parsed_args.template_file = "template.yaml"
                self.parsed_args.output_template_file = "out.yaml"
                rc = self.package_command._run_main(
                    self.parsed_args, self.parsed_globals
                )
            finally:
                os.chdir(old_cwd)
            self.assertEqual(rc, 0)
            with open(os.path.join(tmp, "out.yaml")) as f:
                self.assertIn("Key1: Value1", f.read())
        written = "".join(c[0][0] for c in stdoutmock.write.call_args_list)
        # The message keeps the name as given, and the absolute path.
        self.assertIn("to file out.yaml.", written)
        expected = os.path.join(os.path.realpath(tmp), "out.yaml")
        self.assertIn("--template-file %s " % expected, written)

    def test_invalid_template_path_keeps_given_value(self):
        self.parsed_args.template_file = "./does-not-exist.yaml"
        with self.assertRaises(exceptions.InvalidTemplatePathError) as cm:
            self.package_command._run_main(
                self.parsed_args, self.parsed_globals
            )
        self.assertEqual(
            str(cm.exception), "Invalid template path ./does-not-exist.yaml"
        )
