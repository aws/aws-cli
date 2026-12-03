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
import os
import shutil
import tempfile

from botocore.configloader import load_config, raw_config_parse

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
                "%s\n\n"
                "Actual Contents:\n"
                "%s\n" % (updated_config_contents, new_contents)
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

    def test_shell_quoted_section_matches_double_quoted_header(self):
        original = '[profile "my dev"]\n' 'foo = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': "profile 'my dev'"},
            '[profile "my dev"]\n' 'foo = newvalue\n',
        )

    def test_shell_quoted_section_matches_single_quoted_header(self):
        original = "[profile 'my dev']\n" 'foo = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': "profile 'my dev'"},
            "[profile 'my dev']\n" 'foo = newvalue\n',
        )

    def test_shell_quoted_section_matches_escaped_header(self):
        original = '[profile my\\ dev]\n' 'foo = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': "profile 'my dev'"},
            '[profile my\\ dev]\n' 'foo = newvalue\n',
        )

    def test_shell_quoted_section_matches_header_with_extra_spaces(self):
        original = '[profile  "my dev" ]\n' 'foo = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': "profile 'my dev'"},
            '[profile  "my dev" ]\n' 'foo = newvalue\n',
        )

    def test_shell_quoted_sso_session_matches_double_quoted_header(self):
        original = '[sso-session "my sso"]\n' 'foo = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': "sso-session 'my sso'"},
            '[sso-session "my sso"]\n' 'foo = newvalue\n',
        )

    def test_shell_quoted_services_matches_double_quoted_header(self):
        original = '[services "my services"]\n' 'foo = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': "services 'my services'"},
            '[services "my services"]\n' 'foo = newvalue\n',
        )

    def test_section_without_spaces_matches_single_quoted_header(self):
        original = "[profile 'dev']\n" 'foo = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': 'profile dev'},
            "[profile 'dev']\n" 'foo = newvalue\n',
        )

    def test_shell_quoted_section_matches_header_with_trailing_space(self):
        original = '[profile "my dev"]   \n' 'foo = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': "profile 'my dev'"},
            '[profile "my dev"]   \n' 'foo = newvalue\n',
        )

    def test_updates_last_of_several_headers_for_same_profile(self):
        # botocore uses the last section when several headers name the
        # same profile.
        original = (
            '[profile "my dev"]\n'
            'foo = 1\n'
            "[profile 'my dev']\n"
            'foo = 2\n'
        )
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': "profile 'my dev'"},
            '[profile "my dev"]\n'
            'foo = 1\n'
            "[profile 'my dev']\n"
            'foo = newvalue\n',
        )

    def test_typed_section_does_not_match_header_without_type_prefix(self):
        # botocore does not read [ profile dev ] as a profile section.
        original = '[ profile dev ]\n' 'foo = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': 'profile dev'},
            '[ profile dev ]\n'
            'foo = 1\n'
            '[profile dev]\n'
            'foo = newvalue\n',
        )

    def test_typed_section_header_ends_where_configparser_ends_it(self):
        # [profile dev]x] is the profile "dev" on Python 3.9 and "dev]x"
        # on 3.10 and later; the write goes where this Python reads it.
        original = '[profile dev]x]\n' 'foo = 1\n'
        with open(self.config_filename, 'w') as f:
            f.write(original)
        read_as_dev = 'dev' in load_config(self.config_filename)['profiles']
        self.writer.update_config(
            {'foo': 'newvalue', '__section__': 'profile dev'},
            self.config_filename,
        )
        with open(self.config_filename) as f:
            new_contents = f.read()
        if read_as_dev:
            expected = '[profile dev]x]\n' 'foo = newvalue\n'
        else:
            expected = original + '[profile dev]\n' 'foo = newvalue\n'
        self.assertEqual(new_contents, expected)
        profiles = load_config(self.config_filename)['profiles']
        self.assertEqual(profiles['dev']['foo'], 'newvalue')

    def test_typed_section_matches_header_with_trailing_comment(self):
        original = '[profile "my dev"] ; comment\n' 'foo = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': "profile 'my dev'"},
            '[profile "my dev"] ; comment\n' 'foo = newvalue\n',
        )

    def test_name_changed_by_splitting_keeps_exact_matching(self):
        # "profile a\b" splits to the profile "ab", which is not the
        # profile named a\b, so [profile ab] must not be matched.
        original = (
            '[profile ab]\n' 'foo = 1\n' '[profile "a\\b"]\n' 'foo = 2\n'
        )
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': 'profile a\\b'},
            '[profile ab]\n'
            'foo = 1\n'
            '[profile "a\\b"]\n'
            'foo = newvalue\n',
        )

    def test_shell_quoted_section_does_not_match_other_profile(self):
        original = '[profile "my dev2"]\n' 'foo = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': "profile 'my dev'"},
            '[profile "my dev2"]\n'
            'foo = 1\n'
            "[profile 'my dev']\n"
            'foo = newvalue\n',
        )

    def test_shell_quoted_section_does_not_match_quotes_in_name(self):
        # [profile "'my dev'"] is the profile named "'my dev'", quotes
        # included, not the profile "my dev".
        original = '[profile "\'my dev\'"]\n' 'foo = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': "profile 'my dev'"},
            '[profile "\'my dev\'"]\n'
            'foo = 1\n'
            "[profile 'my dev']\n"
            'foo = newvalue\n',
        )

    def test_shell_quoted_section_does_not_match_continuation_line(self):
        original = '[default]\n' 'foo = 1\n' '  [profile "my dev"]\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': "profile 'my dev'"},
            '[default]\n'
            'foo = 1\n'
            '  [profile "my dev"]\n'
            "[profile 'my dev']\n"
            'foo = newvalue\n',
        )

    def test_unsplittable_section_name_keeps_exact_matching(self):
        original = "[profile it's]\n" 'foo = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': "profile it's"},
            "[profile it's]\n" 'foo = newvalue\n',
        )

    def test_unquoted_section_name_matches_quoted_header(self):
        # get_section_header() leaves "a#b" bare; [profile 'a#b'] is the
        # same profile.
        original = "[profile 'a#b']\n" 'foo = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': 'profile a#b'},
            "[profile 'a#b']\n" 'foo = newvalue\n',
        )

    def test_untyped_section_does_not_match_differently_quoted_header(self):
        # botocore reads untyped sections by exact header text, so
        # [my 'dev'] is not the section for profile "my dev".
        original = "[my 'dev']\n" 'foo = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': 'my dev'},
            "[my 'dev']\n" 'foo = 1\n' '[my dev]\n' 'foo = newvalue\n',
        )

    def test_shell_quoted_section_does_not_match_unparsable_header(self):
        original = '[profile "my dev]\n' 'foo = 1\n'
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': "profile 'my dev'"},
            '[profile "my dev]\n'
            'foo = 1\n'
            "[profile 'my dev']\n"
            'foo = newvalue\n',
        )

    def update_credentials_file(self, original, updated_data):
        with open(self.config_filename, 'w') as f:
            f.write(original)
        self.writer.update_config(
            updated_data, self.config_filename, typed_sections=False
        )
        with open(self.config_filename) as f:
            return f.read()

    def test_untyped_sections_update_only_exact_header(self):
        # In the credentials file, [profile x] and [profile 'x'] are the
        # profiles "profile x" and "profile 'x'".
        original = (
            '[profile x]\n'
            'aws_access_key_id = MINE\n'
            "[profile 'x']\n"
            'aws_access_key_id = OTHER\n'
        )
        new_contents = self.update_credentials_file(
            original,
            {'aws_access_key_id': 'NEW', '__section__': 'profile x'},
        )
        self.assertEqual(
            new_contents,
            '[profile x]\n'
            'aws_access_key_id = NEW\n'
            "[profile 'x']\n"
            'aws_access_key_id = OTHER\n',
        )
        profiles = raw_config_parse(self.config_filename)
        self.assertEqual(profiles['profile x']['aws_access_key_id'], 'NEW')
        self.assertEqual(
            profiles["profile 'x'"]['aws_access_key_id'], 'OTHER'
        )

    def test_untyped_sections_add_section_for_differently_quoted_header(self):
        original = "[profile 'x']\n" 'aws_access_key_id = OTHER\n'
        new_contents = self.update_credentials_file(
            original,
            {'aws_access_key_id': 'NEW', '__section__': 'profile x'},
        )
        self.assertEqual(
            new_contents,
            original + '[profile x]\n' 'aws_access_key_id = NEW\n',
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
            self.writer.update_config({'foo': 'bad\nvalue'}, self.config_filename)

    def test_carriage_return_in_value_raises(self):
        with open(self.config_filename, 'w') as f:
            f.write('[default]\nfoo = bar\n')
        with self.assertRaises(ValueError):
            self.writer.update_config({'foo': 'bad\rvalue'}, self.config_filename)

    def test_newline_in_key_raises(self):
        with open(self.config_filename, 'w') as f:
            f.write('[default]\nfoo = bar\n')
        with self.assertRaises(ValueError):
            self.writer.update_config({'bad\nkey': 'value'}, self.config_filename)

    def test_newline_in_section_name_raises(self):
        with open(self.config_filename, 'w') as f:
            f.write('[default]\nfoo = bar\n')
        with self.assertRaises(ValueError):
            self.writer.update_config(
                {'foo': 'value', '__section__': 'bad\nsection'},
                self.config_filename
            )

    def test_newline_in_nested_value_raises(self):
        with open(self.config_filename, 'w') as f:
            f.write('[default]\n')
        with self.assertRaises(ValueError):
            self.writer.update_config(
                {'__section__': 'default', 's3': {'key': 'bad\nvalue'}},
                self.config_filename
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
