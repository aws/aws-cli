# Copyright 2022 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import os

from awscli.clidriver import AWSCLIEntryPoint
from awscli.customizations.configure.configure import ConfigureCommand
from awscli.testutils import (
    BaseAWSCommandParamsTest,
    FileCreator,
    create_clidriver,
    mock,
    skip_if_windows,
    unittest,
)


class TestConfigureCommand(BaseAWSCommandParamsTest):
    def setUp(self):
        super().setUp()
        self.files = FileCreator()
        self.config_filename = self.files.full_path("configure")
        self.environ["AWS_CONFIG_FILE"] = self.config_filename
        self.environ["AWS_SHARED_CREDENTIALS_FILE"] = "asdf-does-not-exist"

    def tearDown(self):
        super().tearDown()
        self.files.remove_all()

    def set_config_file_contents(self, contents):
        self.files.create_file(self.config_filename, contents)
        # Reset the session to pick up the new config file.
        self.driver = create_clidriver()
        self.entry_point = AWSCLIEntryPoint(self.driver)

    def get_config_file_contents(self):
        with open(self.config_filename) as f:
            return f.read()

    def test_list_command(self):
        self.set_config_file_contents(
            "\n"
            "[default]\n"
            "aws_access_key_id=12345\n"
            "aws_secret_access_key=12345\n"
            "region=us-west-2\n"
        )
        self.environ.pop("AWS_DEFAULT_REGION", None)
        self.environ.pop("AWS_ACCESS_KEY_ID", None)
        self.environ.pop("AWS_SECRET_ACCESS_KEY", None)
        stdout, _, _ = self.run_cmd("configure list")
        self.assertRegex(stdout, r"access_key.+config-file")
        self.assertRegex(stdout, r"secret_key.+config-file")
        self.assertRegex(stdout, r"region\s+:\sus-west-2\s+:\sconfig-file")

    def test_get_command(self):
        self.set_config_file_contents(
            "\n"
            "[default]\n"
            "aws_access_key_id=access_key\n"
            "aws_secret_access_key=secret_key\n"
            "region=us-west-2\n"
        )
        stdout, _, _ = self.run_cmd("configure get aws_access_key_id")
        self.assertEqual(stdout.strip(), "access_key")

    def test_get_command_with_profile_set(self):
        self.set_config_file_contents(
            "\n"
            "[default]\n"
            "aws_access_key_id=default_access_key\n"
            "\n"
            "[profile testing]\n"
            "aws_access_key_id=testing_access_key\n"
        )
        stdout, _, _ = self.run_cmd(
            "configure get aws_access_key_id --profile testing",
        )
        self.assertEqual(stdout.strip(), "testing_access_key")

    def test_get_command_with_nonexisting_profile(self):
        self.set_config_file_contents(
            "\n[default]\naws_access_key_id=default_access_key\n\n"
        )
        _, stderr, _ = self.run_cmd(
            "configure get --profile doesntexist sso_region",
            expected_rc=255,
        )
        self.assertIn("could not be found", stderr)

    def test_get_with_fq_name(self):
        # test get configs with fully qualified name.
        self.set_config_file_contents(
            "\n"
            "[default]\n"
            "aws_access_key_id=default_access_key\n"
            "\n"
            "[profile testing]\n"
            "aws_access_key_id=testing_access_key\n"
        )
        stdout, _, _ = self.run_cmd(
            "configure get default.aws_access_key_id --profile testing",
        )
        self.assertEqual(stdout.strip(), "default_access_key")

    def test_get_with_fq_profile_name(self):
        self.set_config_file_contents(
            "\n"
            "[default]\n"
            "aws_access_key_id=default_access_key\n"
            "\n"
            "[profile testing]\n"
            "aws_access_key_id=testing_access_key\n"
        )
        stdout, _, _ = self.run_cmd(
            "configure get profile.testing.aws_access_key_id "
            "--profile default",
        )
        self.assertEqual(stdout.strip(), "testing_access_key")

    def test_get_fq_with_quoted_profile_name(self):
        self.set_config_file_contents(
            "\n"
            "[default]\n"
            "aws_access_key_id=default_access_key\n"
            "\n"
            '[profile "testing"]\n'
            "aws_access_key_id=testing_access_key\n"
        )
        stdout, _, _ = self.run_cmd(
            "configure get profile.testing.aws_access_key_id "
            "--profile default",
        )
        self.assertEqual(stdout.strip(), "testing_access_key")

    def test_get_command_with_subsection(self):
        self.set_config_file_contents(
            "\n"
            "[default]\n"
            "aws_access_key_id=default_access_key\n"
            "\n"
            "[sso-session my-sso-session]\n"
            "sso_region = us-west-2\n"
        )
        stdout, _, _ = self.run_cmd(
            "configure get --sso-session my-sso-session sso_region",
        )
        self.assertEqual(stdout.strip(), "us-west-2")

    def test_get_command_with_subsection_nested_property(self):
        self.set_config_file_contents(
            "\n"
            "[default]\n"
            "aws_access_key_id=default_access_key\n"
            "\n"
            "[services my-services]\n"
            "ec2 = \n"
            "    endpoint_url = http://localhost:4567/"
        )
        stdout, _, _ = self.run_cmd(
            "configure get --services my-services ec2.endpoint_url",
        )
        self.assertEqual(stdout.strip(), "http://localhost:4567/")

    def test_get_command_with_nonexisting_subsection(self):
        self.set_config_file_contents(
            "\n[default]\naws_access_key_id=default_access_key\n\n"
        )
        _, stderr, _ = self.run_cmd(
            "configure get --sso-session my-sso-session sso_region",
            expected_rc=255,
        )
        self.assertIn("could not be found", stderr)

    def test_get_command_with_subsection_set_nonexisting_subsection(self):
        self.set_config_file_contents(
            "\n"
            "[default]\n"
            "aws_access_key_id=default_access_key\n"
            "\n"
            "[sso-session my-sso-session]\n"
            "sso_region = us-west-2\n"
        )
        _, stderr, _ = self.run_cmd(
            "configure get --services my-services ec2.endpoint_url",
            expected_rc=255,
        )
        self.assertIn("could not be found", stderr)

    def test_set_with_config_file_no_exist(self):
        self.run_cmd("configure set region us-west-1")
        self.assertEqual(
            "[default]\nregion = us-west-1\n",
            self.get_config_file_contents(),
        )

    def test_set_with_a_url(self):
        self.run_cmd(
            "configure set endpoint http://www.example.com",
        )
        self.assertEqual(
            "[default]\nendpoint = http://www.example.com\n",
            self.get_config_file_contents(),
        )

    def test_set_with_empty_config_file(self):
        with open(self.config_filename, "w"):
            pass

        self.run_cmd("configure set region us-west-1")
        self.assertEqual(
            "[default]\nregion = us-west-1\n",
            self.get_config_file_contents(),
        )

    def test_set_with_updating_value(self):
        self.set_config_file_contents("[default]\nregion = us-west-2\n")
        self.run_cmd("configure set region us-west-1")
        self.assertEqual(
            "[default]\nregion = us-west-1\n",
            self.get_config_file_contents(),
        )

    def test_set_with_profile_spaces(self):
        self.run_cmd(
            [
                "configure",
                "set",
                "region",
                "us-west-1",
                "--profile",
                "test with spaces",
            ]
        )
        self.assertEqual(
            "[profile 'test with spaces']\nregion = us-west-1\n",
            self.get_config_file_contents(),
        )

    def test_set_with_profile_unknown_nested_key(self):
        self.run_cmd(
            [
                "configure",
                "set",
                "un.known",
                "us-west-1",
                "--profile",
                "space test",
            ]
        )
        self.assertEqual(
            "[profile 'space test']\nun =\n    known = us-west-1\n",
            self.get_config_file_contents(),
        )

    def test_set_with_profile_spaces_scoped(self):
        self.run_cmd(
            [
                "configure",
                "set",
                "profile.test with spaces.region",
                "us-west-1",
            ]
        )
        self.assertEqual(
            "[profile 'test with spaces']\nregion = us-west-1\n",
            self.get_config_file_contents(),
        )

    def test_set_with_profile(self):
        self.run_cmd(
            "configure set region us-west-1 --profile testing",
        )
        self.assertEqual(
            "[profile testing]\nregion = us-west-1\n",
            self.get_config_file_contents(),
        )

    def test_set_with_fq_double_dot(self):
        self.run_cmd(
            "configure set profile.testing.region us-west-2",
        )
        self.assertEqual(
            "[profile testing]\nregion = us-west-2\n",
            self.get_config_file_contents(),
        )

    def test_set_with_triple_nesting(self):
        self.run_cmd(
            "configure set default.s3.signature_version s3v4",
        )
        self.assertEqual(
            "[default]\ns3 =\n    signature_version = s3v4\n",
            self.get_config_file_contents(),
        )

    def test_set_with_existing_config(self):
        self.set_config_file_contents(
            "[default]\n"
            "region = us-west-2\n"
            "ec2 =\n"
            "    signature_version = v4\n"
        )
        self.run_cmd(
            "configure set default.s3.signature_version s3v4",
        )
        self.assertEqual(
            "[default]\n"
            "region = us-west-2\n"
            "ec2 =\n"
            "    signature_version = v4\n"
            "s3 =\n"
            "    signature_version = s3v4\n",
            self.get_config_file_contents(),
        )

    def test_set_with_new_profile(self):
        self.set_config_file_contents(
            "[default]\ns3 =\n    signature_version = s3v4\n"
        )
        self.run_cmd(
            "configure set profile.dev.s3.signature_version s3v4",
        )
        self.assertEqual(
            "[default]\n"
            "s3 =\n"
            "    signature_version = s3v4\n"
            "[profile dev]\n"
            "s3 =\n"
            "    signature_version = s3v4\n",
            self.get_config_file_contents(),
        )

    def test_override_existing_value(self):
        self.set_config_file_contents(
            "[default]\ns3 =\n    signature_version = v4\n"
        )
        self.run_cmd(
            "configure set default.s3.signature_version NEWVALUE",
        )
        self.assertEqual(
            "[default]\ns3 =\n    signature_version = NEWVALUE\n",
            self.get_config_file_contents(),
        )

    def test_get_nested_attribute(self):
        self.set_config_file_contents(
            "[default]\ns3 =\n    signature_version = v4\n"
        )
        stdout, _, _ = self.run_cmd(
            "configure get default.s3.signature_version"
        )

        self.assertEqual(stdout.strip(), "v4")
        stdout, _, _ = self.run_cmd(
            "configure get default.bad.doesnotexist", expected_rc=1
        )
        self.assertEqual(stdout, "")

    def test_set_with_subsection_no_name_provided(self):
        _, stderr, _ = self.run_cmd(
            [
                "configure",
                "set",
                "--sso-session",
                '',
                "space",
                "test",
            ],
            expected_rc=252,
        )
        self.assertIn("Invalid value for --sso-session", stderr)

    def test_set_deeply_nested_property_in_subsection_results_in_error(self):
        self.set_config_file_contents(
            "[services my-services]\nec2 =\n    endpoint_url = localhost\n"
        )

        _, stderr, _ = self.run_cmd(
            [
                "configure",
                "set",
                "--services",
                'my-services',
                "s3.express.endpoint_url",
                "localhost",
            ],
            expected_rc=252,
        )
        self.assertIn(
            "Found more than two parts in the property to set.", stderr
        )

    def test_set_with_two_subsections_specified_results_in_error(self):
        _, stderr, _ = self.run_cmd(
            [
                "configure",
                "set",
                "--sso-session",
                'my-sso',
                "--services",
                'my-services',
                "space",
                "test",
            ],
            expected_rc=252,
        )
        self.assertIn(
            "cannot be specified when one of the following keys are also specified:",
            stderr,
        )

    def test_set_updates_existing_property_in_subsection(self):
        self.set_config_file_contents(
            "[sso-session my-sso-session]\nsso_region = us-west-2\n"
        )

        self.run_cmd(
            [
                "configure",
                "set",
                "--sso-session",
                'my-sso-session',
                "sso_region",
                "eu-central-1",
            ],
            expected_rc=0,
        )
        self.assertEqual(
            "[sso-session my-sso-session]\nsso_region = eu-central-1\n",
            self.get_config_file_contents(),
        )
    def test_set_rejects_newline_in_value(self):
        _, stderr, _ = self.run_cmd(
            ["configure", "set", "region", "us-east-1\nus-west-2"],
            expected_rc=255,
        )
        self.assertIn("newline", stderr)
        # To avoid leaking sensitive values,
        # values should not appear in stderr.
        self.assertNotIn("us-east-1\nus-west-2", stderr)

    def test_set_rejects_carriage_return_in_value(self):
        _, stderr, _ = self.run_cmd(
            ["configure", "set", "region", "us-east-1\rus-west-2"],
            expected_rc=255,
        )
        self.assertIn("newline", stderr)
        # To avoid leaking sensitive values,
        # values should not appear in stderr.
        self.assertNotIn("us-east-1\rus-west-2", stderr)

    def test_set_rejects_newline_in_nested_value(self):
        _, stderr, _ = self.run_cmd(
            ["configure", "set", "default.s3.signature_version", "s3v4\nfoo"],
            expected_rc=255,
        )
        self.assertIn("newline", stderr)
        # To avoid leaking sensitive values,
        # values should not appear in stderr.
        self.assertNotIn("s3v4\nfoo", stderr)

    def test_newline_injection_does_not_write_injected_key_to_file(self):
        # Simulates: aws configure set output $'table\nregion = us-east-1'
        # The injected key must not appear anywhere in the config file.
        self.set_config_file_contents("[default]\n")
        self.run_cmd(
            ["configure", "set", "output", "table\nregion = us-east-1"],
            expected_rc=255,
        )
        contents = self.get_config_file_contents()
        self.assertNotIn("region", contents)

    def test_newline_injection_does_not_set_injected_key_in_parsed_config(self):
        # Even if the file were somehow written, the injected key must not be
        # readable back via 'configure get'.
        self.set_config_file_contents("[default]\n")
        self.run_cmd(
            ["configure", "set", "output", "table\nregion = us-east-1"],
            expected_rc=255,
        )
        # Re-create the driver so it re-reads the (unchanged) config file.
        self.driver = create_clidriver()
        stdout, _, _ = self.run_cmd(
            "configure get region", expected_rc=1
        )
        self.assertEqual(stdout.strip(), "")


class TestConfigureWithVariablesInFilePaths(BaseAWSCommandParamsTest):
    def setUp(self):
        super().setUp()
        self.files = FileCreator()
        self.environ["AWS_TEST_CONFIG_DIR"] = self.files.rootdir
        self.environ["AWS_CONFIG_FILE"] = "$AWS_TEST_CONFIG_DIR/config"
        self.environ["AWS_SHARED_CREDENTIALS_FILE"] = (
            "$AWS_TEST_CONFIG_DIR/credentials"
        )
        self.config_filename = self.files.full_path("config")
        self.credentials_filename = self.files.full_path("credentials")
        # Run from an empty directory so a write to the literal,
        # unexpanded path would land there instead of in the repo.
        self.cwd = self.files.full_path("cwd")
        os.makedirs(self.cwd)
        self.original_cwd = os.getcwd()
        os.chdir(self.cwd)
        self.driver = create_clidriver()
        self.entry_point = AWSCLIEntryPoint(self.driver)

    def tearDown(self):
        super().tearDown()
        # Change back before removing the files, since Windows can't
        # remove the current directory.
        os.chdir(self.original_cwd)
        self.files.remove_all()

    def get_file_contents(self, filename):
        with open(filename) as f:
            return f.read()

    def assert_nothing_written_to_cwd(self):
        self.assertEqual(os.listdir(self.cwd), [])

    def test_set_writes_to_expanded_config_file(self):
        self.files.create_file(self.config_filename, "[default]\n")
        self.run_cmd("configure set region us-west-1")
        self.assertEqual(
            "[default]\nregion = us-west-1\n",
            self.get_file_contents(self.config_filename),
        )
        self.assert_nothing_written_to_cwd()

    def test_set_value_can_be_read_back(self):
        self.run_cmd("configure set region us-west-1")
        self.driver = create_clidriver()
        self.entry_point = AWSCLIEntryPoint(self.driver)
        stdout, _, _ = self.run_cmd("configure get region")
        self.assertEqual(stdout.strip(), "us-west-1")
        self.assert_nothing_written_to_cwd()

    def test_set_writes_to_expanded_credentials_file(self):
        self.run_cmd("configure set aws_access_key_id foo")
        self.assertEqual(
            "[default]\naws_access_key_id = foo\n",
            self.get_file_contents(self.credentials_filename),
        )
        self.driver = create_clidriver()
        self.entry_point = AWSCLIEntryPoint(self.driver)
        stdout, _, _ = self.run_cmd("configure get aws_access_key_id")
        self.assertEqual(stdout.strip(), "foo")
        self.assert_nothing_written_to_cwd()

    @mock.patch("awscli.customizations.configure.configure.compat_input")
    def test_configure_writes_to_expanded_files(self, mock_input):
        mock_input.side_effect = ["foo", "bar", "us-west-1", "json"]
        self.run_cmd("configure")
        self.assertEqual(
            "[default]\nregion = us-west-1\noutput = json\n",
            self.get_file_contents(self.config_filename),
        )
        self.assertEqual(
            "[default]\n"
            "aws_access_key_id = foo\n"
            "aws_secret_access_key = bar\n",
            self.get_file_contents(self.credentials_filename),
        )
        self.assert_nothing_written_to_cwd()

    @skip_if_windows("File permission checks are not done on Windows.")
    def test_import_warns_about_expanded_credentials_file(self):
        self.files.create_file(self.credentials_filename, "")
        os.chmod(self.credentials_filename, 0o644)
        content = (
            "User name,Password,Access key ID,Secret access key,"
            "Console login link\n"
            "PROF1,PW,AKID1,SAK1,https://console.link\n"
        )
        _, stderr, _ = self.run_cmd(["configure", "import", "--csv", content])
        self.assertIn(
            f"The file '{self.credentials_filename}' is accessible by other",
            stderr,
        )
        self.assertIn(
            "[PROF1]\naws_access_key_id = AKID1\n",
            self.get_file_contents(self.credentials_filename),
        )
        self.assert_nothing_written_to_cwd()

    def use_dir_with_dollar_in_its_name(self):
        # Botocore expands once, so this reads the literal a$AWS_TEST_OTHER.
        dirname = self.files.full_path("a$AWS_TEST_OTHER")
        os.makedirs(dirname)
        self.environ["AWS_TEST_OTHER"] = "other"
        self.environ["AWS_TEST_CONFIG_DIR"] = dirname
        self.driver = create_clidriver()
        self.entry_point = AWSCLIEntryPoint(self.driver)
        return dirname

    def test_import_expands_variables_once(self):
        dirname = self.use_dir_with_dollar_in_its_name()
        content = (
            "User name,Password,Access key ID,Secret access key,"
            "Console login link\n"
            "PROF1,PW,AKID1,SAK1,https://console.link\n"
        )
        self.run_cmd(["configure", "import", "--csv", content])
        self.assertIn(
            "[PROF1]\naws_access_key_id = AKID1\n",
            self.get_file_contents(os.path.join(dirname, "credentials")),
        )
        self.assertFalse(os.path.exists(self.files.full_path("aother")))

    @skip_if_windows("Windows expands ~ from USERPROFILE, not HOME.")
    def test_set_with_dollar_in_home_uses_the_file_botocore_reads(self):
        home = self.files.full_path("a$AWS_TEST_OTHER")
        os.makedirs(home)
        self.environ["AWS_TEST_OTHER"] = "other"
        self.environ["HOME"] = home
        del self.environ["AWS_CONFIG_FILE"]
        del self.environ["AWS_SHARED_CREDENTIALS_FILE"]
        self.driver = create_clidriver()
        self.entry_point = AWSCLIEntryPoint(self.driver)
        self.run_cmd("configure set region us-west-1")
        self.driver = create_clidriver()
        self.entry_point = AWSCLIEntryPoint(self.driver)
        stdout, _, _ = self.run_cmd("configure get region")
        self.assertEqual(stdout.strip(), "us-west-1")
        self.assertEqual(
            "[default]\nregion = us-west-1\n",
            self.get_file_contents(os.path.join(home, ".aws", "config")),
        )


class TestConfigureHasArgTable(unittest.TestCase):
    def test_configure_command_has_arg_table(self):
        m = mock.Mock()
        command = ConfigureCommand(m)
        self.assertEqual(command.arg_table, {})
