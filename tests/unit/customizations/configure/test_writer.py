# Copyright 2016 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import copy
import os
import shutil
import tempfile

from awscli.botocore.configloader import raw_config_parse
from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.testutils import mock, skip_if_windows, unittest


class TestConfigFileWriter(unittest.TestCase):
    def setUp(self):
        self.dirname = tempfile.mkdtemp()
        self.config_filename = os.path.join(self.dirname, 'config')
        self.writer = ConfigFileWriter()

    def tearDown(self):
        shutil.rmtree(self.dirname)

    def assert_update_config(
        self, original_config_contents, updated_data, updated_config_contents
    ):
        # Given the original_config, when it's updated with update_data,
        # it should produce updated_config_contents.
        with open(self.config_filename, 'w') as f:
            f.write(original_config_contents)
        self.writer.update_config(updated_data, self.config_filename)
        with open(self.config_filename) as f:
            new_contents = f.read()
        if new_contents != updated_config_contents:
            self.fail(
                "Config file contents do not match.\n"
                "Expected contents:\n"
                f"{updated_config_contents}\n\n"
                "Actual Contents:\n"
                f"{new_contents}\n"
            )

    def test_update_single_existing_value(self):
        original = '[default]\nfoo = 1\nbar = 1'
        updated = '[default]\nfoo = newvalue\nbar = 1'
        self.assert_update_config(original, {'foo': 'newvalue'}, updated)

    def test_update_value_with_square_brackets(self):
        original = '[default]\nfoo = old[value]\nbar = 1'
        updated = '[default]\nfoo = new[value]\nbar = 1'
        self.assert_update_config(original, {'foo': 'new[value]'}, updated)

    def test_update_single_existing_value_no_spaces(self):
        original = '[default]\nfoo=1\nbar=1'
        updated = '[default]\nfoo = newvalue\nbar=1'
        self.assert_update_config(original, {'foo': 'newvalue'}, updated)

    def test_update_single_new_values(self):
        expected = '[default]\nfoo = 1\nbar = 2\nbaz = newvalue\n'
        self.assert_update_config(
            '[default]\nfoo = 1\nbar = 2', {'baz': 'newvalue'}, expected
        )

    def test_handles_no_spaces(self):
        expected = '[default]\nfoo=1\nbar=2\nbaz = newvalue\n'
        self.assert_update_config(
            '[default]\nfoo=1\nbar=2', {'baz': 'newvalue'}, expected
        )

    def test_insert_values_in_middle_section(self):
        original_contents = (
            '[a]\n'
            'foo = bar\n'
            'baz = bar\n'
            '\n'
            '[b]\n'
            '\n'
            'foo = bar\n'
            '[c]\n'
            'foo = bar\n'
            'baz = bar\n'
        )
        expected_contents = (
            '[a]\n'
            'foo = bar\n'
            'baz = bar\n'
            '\n'
            '[b]\n'
            '\n'
            'foo = newvalue\n'
            '[c]\n'
            'foo = bar\n'
            'baz = bar\n'
        )
        self.assert_update_config(
            original_contents,
            {'foo': 'newvalue', '__section__': 'b'},
            expected_contents,
        )

    def test_insert_new_value_in_middle_section(self):
        original_contents = (
            '[a]\n'
            'foo = bar\n'
            '\n'
            '[b]\n'
            '\n'
            'foo = bar\n'
            '\n'
            '[c]\n'
            'foo = bar\n'
        )
        expected_contents = (
            '[a]\n'
            'foo = bar\n'
            '\n'
            '[b]\n'
            '\n'
            'foo = bar\n'
            'newvalue = newvalue\n'
            '\n'
            '[c]\n'
            'foo = bar\n'
        )
        self.assert_update_config(
            original_contents,
            {'newvalue': 'newvalue', '__section__': 'b'},
            expected_contents,
        )

    def test_new_config_file(self):
        self.assert_update_config(
            '\n', {'foo': 'value'}, '\n[default]\nfoo = value\n'
        )

    def test_section_does_not_exist(self):
        original_contents = (
            '[notdefault]\n'
            'foo = bar\n'
            'baz = bar\n'
            '\n'
            '\n'
            '\n'
            '[other "section"]\n'
            '\n'
            'foo = bar\n'
        )
        appended_contents = '[default]\n' 'foo = value\n'
        self.assert_update_config(
            original_contents,
            {'foo': 'value'},
            original_contents + appended_contents,
        )

    def test_config_file_does_not_exist(self):
        self.writer.update_config({'foo': 'value'}, self.config_filename)
        with open(self.config_filename) as f:
            new_contents = f.read()
        self.assertEqual(new_contents, '[default]\nfoo = value\n')

    def test_update_config_creates_missing_parent_directories(self):
        filename = os.path.join(self.dirname, 'nested', 'dir', 'config')
        self.writer.update_config(
            {'__section__': 'default', 'region': 'us-west-2'}, filename
        )
        with open(filename) as f:
            self.assertEqual(f.read(), '[default]\nregion = us-west-2\n')

    def test_none_value_removes_existing_option(self):
        self.assert_update_config(
            '[default]\nfoo = 1\nbar = 2\n',
            {'__section__': 'default', 'foo': None},
            '[default]\nbar = 2\n',
        )

    def test_none_value_for_missing_option_is_not_written(self):
        self.assert_update_config(
            '[default]\nfoo = 1\n',
            {'__section__': 'default', 'bar': None, 'baz': '3'},
            '[default]\nfoo = 1\nbaz = 3\n',
        )

    @skip_if_windows("Test not valid on windows.")
    def test_permissions_on_new_file(self):
        self.writer.update_config({'foo': 'value'}, self.config_filename)
        with open(self.config_filename) as f:
            f.read()
        self.assertEqual(os.stat(self.config_filename).st_mode & 0xFFF, 0o600)

    def test_update_config_with_comments(self):
        original = '[default]\n' '#foo = 1\n' 'bar = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue'},
            '[default]\n' '#foo = 1\n' 'bar = 1\n' 'foo = newvalue\n',
        )

    def test_update_config_with_commented_section(self):
        original = '#[default]\n' '[default]\n' '#foo = 1\n' 'bar = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue'},
            '#[default]\n'
            '[default]\n'
            '#foo = 1\n'
            'bar = 1\n'
            'foo = newvalue\n',
        )

    def test_spaces_around_key_names(self):
        original = '[default]\n' 'foo = 1\n' 'bar = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue'},
            '[default]\n' 'foo = newvalue\n' 'bar = 1\n',
        )

    def test_unquoted_profile_name(self):
        original = '[profile foobar]\n' 'foo = 1\n' 'bar = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': 'profile foobar'},
            '[profile foobar]\n' 'foo = newvalue\n' 'bar = 1\n',
        )

    def test_double_quoted_profile_name(self):
        original = '[profile "foobar"]\n' 'foo = 1\n' 'bar = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': 'profile foobar'},
            '[profile "foobar"]\n' 'foo = newvalue\n' 'bar = 1\n',
        )

    def test_profile_with_multiple_spaces(self):
        original = '[profile "two  spaces"]\n' 'foo = 1\n' 'bar = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': 'profile two  spaces'},
            '[profile "two  spaces"]\n' 'foo = newvalue\n' 'bar = 1\n',
        )

    def test_nested_attributes_new_file(self):
        original = ''
        self.assert_update_config(
            original,
            {'__section__': 'default', 's3': {'signature_version': 's3v4'}},
            '[default]\n' 's3 =\n' '    signature_version = s3v4\n',
        )

    def test_add_to_nested_with_nested_in_the_middle(self):
        original = '[default]\n' 's3 =\n' '    other = foo\n' 'ec2 = bar\n'
        self.assert_update_config(
            original,
            {'__section__': 'default', 's3': {'signature_version': 'newval'}},
            '[default]\n'
            's3 =\n'
            '    other = foo\n'
            '    signature_version = newval\n'
            'ec2 = bar\n',
        )

    def test_add_to_nested_with_nested_in_the_end(self):
        original = '[default]\n' 's3 =\n' '    other = foo\n'
        self.assert_update_config(
            original,
            {'__section__': 'default', 's3': {'signature_version': 'newval'}},
            '[default]\n'
            's3 =\n'
            '    other = foo\n'
            '    signature_version = newval\n',
        )

    def test_update_nested_attribute(self):
        original = (
            '[default]\n' 's3 =\n' '    signature_version = originalval\n'
        )
        self.assert_update_config(
            original,
            {'__section__': 'default', 's3': {'signature_version': 'newval'}},
            '[default]\n' 's3 =\n' '    signature_version = newval\n',
        )

    def test_updated_nested_attribute_new_section(self):
        original = (
            '[default]\n'
            's3 =\n'
            '    other = foo\n'
            '[profile foo]\n'
            'foo = bar\n'
        )
        self.assert_update_config(
            original,
            {'__section__': 'default', 's3': {'signature_version': 'newval'}},
            '[default]\n'
            's3 =\n'
            '    other = foo\n'
            '    signature_version = newval\n'
            '[profile foo]\n'
            'foo = bar\n',
        )

    def test_update_nested_attr_no_prior_nesting(self):
        original = '[default]\n' 'foo = bar\n' '[profile foo]\n' 'foo = bar\n'
        self.assert_update_config(
            original,
            {'__section__': 'default', 's3': {'signature_version': 'newval'}},
            '[default]\n'
            'foo = bar\n'
            's3 =\n'
            '    signature_version = newval\n'
            '[profile foo]\n'
            'foo = bar\n',
        )

    def test_can_handle_empty_section(self):
        original = '[default]\n'
        self.assert_update_config(
            original,
            {'region': 'us-west-2', '__section__': 'default'},
            '[default]\n' 'region = us-west-2\n',
        )

    def test_scalar_update_does_not_match_nested_child(self):
        self.assert_update_config(
            '[default]\ns3 =\n    use_dualstack_endpoint = true\n'
            'use_dualstack_endpoint = true\n',
            {'use_dualstack_endpoint': 'false'},
            '[default]\ns3 =\n    use_dualstack_endpoint = true\n'
            'use_dualstack_endpoint = false\n',
        )

    def test_scalar_update_after_comment_and_indented_options(self):
        for marker in ('#', ';'):
            with self.subTest(marker=marker):
                comments = (
                    f'{marker} [profile other]\n'
                    f'{marker} region = example\n'
                )
                self.assert_update_config(
                    '[default]\n'
                    + comments
                    + '  s3 =\n      addressing_style = path\n'
                    '  region = us-east-1\n',
                    {'region': 'us-west-2'},
                    '[default]\n'
                    + comments
                    + '  s3 =\n      addressing_style = path\n'
                    'region = us-west-2\n',
                )

    def test_new_scalar_after_nested_block_is_not_nested(self):
        original = '[default]\ns3 =\n    addressing_style = path\n'
        for ending in ('', '\n[profile other]\nregion = us-east-1\n'):
            with self.subTest(ending=ending):
                with open(self.config_filename, 'w') as f:
                    f.write(original + ending)
                self.writer.update_config(
                    {'region': 'us-west-2'}, self.config_filename
                )
                config = raw_config_parse(self.config_filename)
                self.assertEqual(config['default']['region'], 'us-west-2')
                self.assertEqual(
                    config['default']['s3'], {'addressing_style': 'path'}
                )
                if ending:
                    self.assertEqual(
                        config['profile other'], {'region': 'us-east-1'}
                    )

    def test_nested_insert_preserves_last_line_without_newline(self):
        self.assert_update_config(
            '[default]\ns3 =\n    addressing_style = path',
            {'s3': {'max_concurrent_requests': '20'}},
            '[default]\ns3 =\n    addressing_style = path\n'
            '    max_concurrent_requests = 20\n',
        )

    def test_scalar_insert_preserves_section_without_newline(self):
        self.assert_update_config(
            '[default]',
            {'region': 'us-west-2'},
            '[default]\nregion = us-west-2\n',
        )

    def test_update_does_not_mutate_input(self):
        for original in (
            '',
            '[default]\n',
            '[profile target]\ns3 =\n    addressing_style = virtual\n',
        ):
            with self.subTest(original=original):
                with open(self.config_filename, 'w') as f:
                    f.write(original)
                updates = {
                    '__section__': 'profile target',
                    's3': {'addressing_style': 'path'},
                    'region': 'us-west-2',
                }
                expected = copy.deepcopy(updates)
                self.writer.update_config(updates, self.config_filename)
                self.assertEqual(updates, expected)

    def test_repeating_update_preserves_target_profile(self):
        updates = {
            '__section__': 'profile target',
            's3': {'addressing_style': 'path'},
        }
        self.writer.update_config(updates, self.config_filename)
        with open(self.config_filename) as f:
            expected = f.read()
        self.writer.update_config(updates, self.config_filename)
        with open(self.config_filename) as f:
            self.assertEqual(f.read(), expected)

    def test_update_existing_quoted_profile_name(self):
        for header, section_name in (
            ('profile "two spaces"', "profile 'two spaces'"),
            ("profile 'two spaces'", 'profile "two spaces"'),
            ("profile 'foobar'", 'profile foobar'),
            ('profile "two  spaces"', "profile 'two  spaces'"),
            (
                'profile "team\'s development"',
                'profile \'team\'"\'"\'s development\'',
            ),
        ):
            with self.subTest(header=header, section_name=section_name):
                self.assert_update_config(
                    f'[{header}]\nregion = us-east-1\n',
                    {'__section__': section_name, 'region': 'us-west-2'},
                    f'[{header}]\nregion = us-west-2\n',
                )

    def test_quoted_profile_does_not_match_different_name(self):
        original = '[profile "team development"]\nregion = us-east-1\n'
        self.assert_update_config(
            original,
            {
                '__section__': "profile 'team  development'",
                'region': 'us-west-2',
            },
            original + "[profile 'team  development']\nregion = us-west-2\n",
        )

    def test_malformed_quoted_section_is_not_a_match(self):
        original = '[profile "unfinished]\nregion = us-east-1\n'
        self.assert_update_config(
            original,
            {'__section__': 'profile target', 'region': 'us-west-2'},
            original + '[profile target]\nregion = us-west-2\n',
        )

    def test_update_existing_indented_section(self):
        self.assert_update_config(
            '  [default]\nregion = us-east-1\n',
            {'region': 'us-west-2'},
            '  [default]\nregion = us-west-2\n',
        )

    def test_config_file_without_parent_directory(self):
        original_directory = os.getcwd()
        try:
            os.chdir(self.dirname)
            self.writer.update_config({'region': 'us-west-2'}, 'config')
            with open('config') as f:
                self.assertEqual(f.read(), '[default]\nregion = us-west-2\n')
        finally:
            os.chdir(original_directory)

    def test_appends_newline_on_new_section(self):
        original = '[preview]\n' 'cloudfront = true'
        self.assert_update_config(
            original,
            {'region': 'us-west-2', '__section__': 'new-section'},
            '[preview]\n'
            'cloudfront = true\n'
            '[new-section]\n'
            'region = us-west-2\n',
        )

    def test_newline_in_value_raises(self):
        with open(self.config_filename, 'w') as f:
            f.write('[default]\nfoo = bar\n')
        with self.assertRaises(ValueError):
            self.writer.update_config(
                {'foo': 'bad\nvalue'}, self.config_filename
            )

    def test_carriage_return_in_value_raises(self):
        with open(self.config_filename, 'w') as f:
            f.write('[default]\nfoo = bar\n')
        with self.assertRaises(ValueError):
            self.writer.update_config(
                {'foo': 'bad\rvalue'}, self.config_filename
            )

    def test_newline_in_key_raises(self):
        with open(self.config_filename, 'w') as f:
            f.write('[default]\nfoo = bar\n')
        with self.assertRaises(ValueError):
            self.writer.update_config(
                {'bad\nkey': 'value'}, self.config_filename
            )

    def test_newline_in_section_name_raises(self):
        with open(self.config_filename, 'w') as f:
            f.write('[default]\nfoo = bar\n')
        with self.assertRaises(ValueError):
            self.writer.update_config(
                {'foo': 'value', '__section__': 'bad\nsection'},
                self.config_filename,
            )

    def test_newline_in_nested_value_raises(self):
        with open(self.config_filename, 'w') as f:
            f.write('[default]\n')
        with self.assertRaises(ValueError):
            self.writer.update_config(
                {'__section__': 'default', 's3': {'key': 'bad\nvalue'}},
                self.config_filename,
            )

    @mock.patch('awscli.customizations.configure.writer.warn_if_permissive')
    def test_check_permissions_calls_warn_if_permissive(self, mock_warn):
        with open(self.config_filename, 'w') as f:
            f.write('[default]\n')
        self.writer.update_config(
            {'__section__': 'default', 'key': 'value'},
            self.config_filename,
            check_permissions=True,
        )
        mock_warn.assert_called_once_with(self.config_filename)

    @mock.patch('awscli.customizations.configure.writer.warn_if_permissive')
    def test_no_check_permissions_by_default(self, mock_warn):
        with open(self.config_filename, 'w') as f:
            f.write('[default]\n')
        self.writer.update_config(
            {'__section__': 'default', 'key': 'value'},
            self.config_filename,
        )
        mock_warn.assert_not_called()
