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
import configparser
import os
import shutil
import tempfile

import pytest

from awscli.customizations.configure.writer import (
    ConfigFileWriter,
    OptionsNotRemovedError,
)
from awscli.testutils import mock, skip_if_windows, unittest

# Before Python 3.10, configparser ends a section header at its first "]",
# as ConfigFileWriter does, so both read [dev]] as section 'dev'.
skip_if_header_ends_at_first_bracket = pytest.mark.skipif(
    configparser.RawConfigParser.SECTCRE.match('[a]]').group('header') == 'a',
    reason="configparser ends a section header at its first ']'",
)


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

    def test_typed_section_does_not_match_header_with_later_bracket(self):
        # configparser reads up to the last "]", so [profile dev]x] is
        # the profile "dev]x".
        original = (
            '[profile dev]\n' 'foo = 1\n' '[profile dev]x]\n' 'foo = 2\n'
        )
        self.assert_update_config(
            original,
            {'foo': 'newvalue', '__section__': 'profile dev'},
            '[profile dev]\n'
            'foo = newvalue\n'
            '[profile dev]x]\n'
            'foo = 2\n',
        )

    def test_render_sections_updates_and_adds_sections(self):
        lines = ['[default]\n', 'foo = 1\n']
        edits = {
            'default': {'foo': 'newvalue', 'bar': '2'},
            "profile 'my dev'": {'foo': '3'},
        }
        rendered = self.writer.render_sections(lines, edits)
        self.assertEqual(
            rendered,
            [
                '[default]\n',
                'foo = newvalue\n',
                'bar = 2\n',
                "[profile 'my dev']\n",
                'foo = 3\n',
            ],
        )

    def test_render_sections_changes_neither_input(self):
        lines = ['[default]\n', 'foo = 1\n']
        edits = {'default': {'foo': None, 's3': {'addressing_style': 'path'}}}
        self.writer.render_sections(lines, edits)
        self.assertEqual(lines, ['[default]\n', 'foo = 1\n'])
        self.assertEqual(
            edits,
            {'default': {'foo': None, 's3': {'addressing_style': 'path'}}},
        )

    def test_render_sections_rejects_newline_in_value(self):
        with self.assertRaises(ValueError):
            self.writer.render_sections(
                ['[default]\n'], {'default': {'foo': 'x\n[profile other]'}}
            )

    def test_render_sections_rejects_newline_in_section_name(self):
        with self.assertRaises(ValueError):
            self.writer.render_sections([], {'a]\n[b': {'foo': '1'}})

    def test_render_sections_adds_newline_before_new_section(self):
        self.assertEqual(
            self.writer.render_sections(['[default]\n', 'foo = 1'], {'a': {}}),
            ['[default]\n', 'foo = 1\n', '[a]\n'],
        )

    @skip_if_windows('A rewrite also writes CRLF line endings on Windows.')
    def test_new_section_is_appended_without_rewriting_file(self):
        with open(self.config_filename, 'wb') as f:
            f.write(b'[default]\r\nfoo = 1\r\n')
        self.writer.update_config(
            {'__section__': 'profile dev', 'foo': '2'}, self.config_filename
        )
        with open(self.config_filename, 'rb') as f:
            self.assertEqual(
                f.read(),
                b'[default]\r\nfoo = 1\r\n'
                + b'[profile dev]\nfoo = 2\n'.replace(
                    b'\n', os.linesep.encode()
                ),
            )

    def test_find_section_returns_header_index(self):
        contents = ['[default]\n', 'foo = 1\n', '[profile "my dev"]\n']
        self.assertEqual(
            self.writer.find_section(contents, "profile 'my dev'"), 2
        )

    def test_find_section_returns_last_header_for_same_profile(self):
        contents = [
            '[profile "my dev"]\n',
            'foo = 1\n',
            "[profile 'my dev']\n",
            'foo = 2\n',
        ]
        self.assertEqual(
            self.writer.find_section(contents, "profile 'my dev'"), 2
        )

    def test_find_section_returns_none_when_missing(self):
        contents = ['[default]\n', 'foo = 1\n']
        self.assertIsNone(self.writer.find_section(contents, 'profile dev'))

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

    def test_untyped_section_does_not_match_differently_quoted_header(self):
        # Sections in the credentials file are named by the profile name
        # alone, and botocore looks them up by their exact header text,
        # so [my 'dev'] is not the section for profile "my dev".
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
    def test_check_permissions_skipped_for_new_file(self, mock_warn):
        self.writer.update_config(
            {'__section__': 'default', 'key': 'value'},
            self.config_filename,
            check_permissions=True,
        )
        mock_warn.assert_not_called()

    @mock.patch('awscli.customizations.configure.writer.warn_if_permissive')
    def test_no_check_permissions_by_default(self, mock_warn):
        with open(self.config_filename, 'w') as f:
            f.write('[default]\n')
        self.writer.update_config(
            {'__section__': 'default', 'key': 'value'},
            self.config_filename,
        )
        mock_warn.assert_not_called()


class TestRemoveEmptySection(unittest.TestCase):
    KEYS = {'aws_access_key_id': None, 'aws_secret_access_key': None}

    def setUp(self):
        self.dirname = tempfile.mkdtemp()
        self.filename = os.path.join(self.dirname, 'credentials')
        self.writer = ConfigFileWriter()

    def tearDown(self):
        shutil.rmtree(self.dirname)

    def remove_keys(self, original, section='ci', **kwargs):
        with open(self.filename, 'w') as f:
            f.write(original)
        values = dict(self.KEYS, __section__=section)
        self.writer.update_config(
            values, self.filename, remove_empty_section=True, **kwargs
        )
        with open(self.filename) as f:
            return f.read()

    def test_section_goes_with_its_only_keys(self):
        original = '[ci]\naws_access_key_id = a\naws_secret_access_key = b\n'
        self.assertEqual(self.remove_keys(original), '')

    def test_section_with_other_keys_stays(self):
        original = (
            '[ci]\n'
            'aws_access_key_id = a\n'
            'mfa_serial = arn:aws:iam::123456789012:mfa/ci\n'
            'aws_secret_access_key = b\n'
        )
        self.assertEqual(
            self.remove_keys(original),
            '[ci]\nmfa_serial = arn:aws:iam::123456789012:mfa/ci\n',
        )

    def test_neighbours_and_comments_are_unchanged(self):
        before = '# my keys\n[default]\nregion = us-west-2\n; old ci keys\n\n'
        after = (
            '\n[deploy]  # deploy keys\n'
            '#aws_access_key_id = old\n'
            'aws_access_key_id = c\n'
            'aws_secret_access_key = d\n'
        )
        original = (
            before
            + '[ci]\n# rotated 2024\n'
            + 'aws_access_key_id = a\naws_secret_access_key = b\n'
            + after
        )
        self.assertEqual(
            self.remove_keys(original), before + '# rotated 2024\n' + after
        )

    def test_last_section_without_trailing_newline(self):
        original = '[a]\nx = 1\n[ci]\naws_access_key_id = a'
        values = {'aws_access_key_id': None, '__section__': 'ci'}
        with open(self.filename, 'w') as f:
            f.write(original)
        self.writer.update_config(
            values, self.filename, remove_empty_section=True
        )
        with open(self.filename) as f:
            self.assertEqual(f.read(), '[a]\nx = 1\n')

    def test_comment_after_the_header_stays(self):
        for comment in ('# ci keys', '; ci keys'):
            original = (
                f'[ci]  {comment}\n'
                'aws_access_key_id = a\n'
                'aws_secret_access_key = b\n'
            )
            self.assertEqual(self.remove_keys(original), f'{comment}\n')

    def test_default_section(self):
        original = (
            '[default]\naws_access_key_id = a\naws_secret_access_key = b\n'
            '[ci]\nregion = us-west-2\n'
        )
        self.assertEqual(
            self.remove_keys(original, section='default'),
            '[ci]\nregion = us-west-2\n',
        )

    def test_name_with_a_space(self):
        for header in ('[my ci]', '[my "ci"]'):
            original = (
                f'{header}\n'
                'aws_access_key_id = a\n'
                'aws_secret_access_key = b\n'
                '[deploy]\nregion = us-west-2\n'
            )
            self.assertEqual(
                self.remove_keys(original, section='my ci'),
                '[deploy]\nregion = us-west-2\n',
            )

    def test_last_section_of_comments_and_keys_without_trailing_newline(
        self,
    ):
        original = (
            '[a]\nx = 1\n'
            '[ci]  # ci keys\n# only comments\n; and this\n'
            'aws_access_key_id = a\naws_secret_access_key = b'
        )
        self.assertEqual(
            self.remove_keys(original),
            '[a]\nx = 1\n# ci keys\n# only comments\n; and this\n',
        )

    def test_colon_separators(self):
        original = '[ci]\naws_access_key_id: a\naws_secret_access_key:b\n'
        self.assertEqual(self.remove_keys(original), '')

    def test_crlf_lines_are_written_with_the_platform_line_ending(self):
        # Every update_config writes the platform's line endings (text
        # mode), LF outside Windows; this pins it for this path too.
        with open(self.filename, 'w', newline='') as f:
            f.write(
                '[a]\r\nx = 1\r\n'
                '[ci]\r\naws_access_key_id = a\r\n'
                'aws_secret_access_key = b\r\n'
            )
        self.writer.update_config(
            dict(self.KEYS, __section__='ci'),
            self.filename,
            remove_empty_section=True,
        )
        with open(self.filename, 'rb') as f:
            self.assertEqual(
                f.read(),
                b'[a]\nx = 1\n'.replace(b'\n', os.linesep.encode()),
            )

    def test_a_continuation_line_is_not_the_header(self):
        # botocore reads "  [ci]" as part of a's x value, so the real [ci]
        # is the one that goes.
        original = (
            '[a]\nx = 1\n  [ci]\n'
            '[ci]\naws_access_key_id = a\naws_secret_access_key = b\n'
        )
        self.assertEqual(self.remove_keys(original), '[a]\nx = 1\n  [ci]\n')

    def test_empty_section_stays_by_default(self):
        original = '[ci]\naws_access_key_id = a\naws_secret_access_key = b\n'
        with open(self.filename, 'w') as f:
            f.write(original)
        self.writer.update_config(
            dict(self.KEYS, __section__='ci'), self.filename
        )
        with open(self.filename) as f:
            self.assertEqual(f.read(), '[ci]\n')

    @skip_if_windows('File mode is POSIX only.')
    def test_file_mode_is_kept(self):
        with open(self.filename, 'w') as f:
            f.write('[ci]\naws_access_key_id = a\n')
        os.chmod(self.filename, 0o600)
        self.remove_keys('[ci]\naws_access_key_id = a\n')
        self.assertEqual(os.stat(self.filename).st_mode & 0o777, 0o600)


KEYS = ('aws_access_key_id', 'aws_secret_access_key')


class TestRemoveOptions:
    def remove(self, tmp_path, text, section='dev', names=KEYS, **kwargs):
        path = tmp_path / 'credentials'
        path.write_text(text)
        ConfigFileWriter().remove_options(names, section, str(path), **kwargs)
        return path.read_text()

    def refused(self, tmp_path, text, section='dev', names=KEYS):
        with pytest.raises(OptionsNotRemovedError) as e:
            self.remove(tmp_path, text, section, names)
        # Nothing is written.
        assert (tmp_path / 'credentials').read_text() == text
        return e.value

    def test_removes_every_name(self, tmp_path):
        text = (
            '[other]\nregion = x\n[dev] # mine\n# aws_access_key_id = old\n'
            'aws_access_key_id = A\nregion = r\naws_secret_access_key = s\n'
            '[next]\nregion = y\n'
        )
        assert self.remove(tmp_path, text) == (
            '[other]\nregion = x\n[dev] # mine\n# aws_access_key_id = old\n'
            'region = r\n[next]\nregion = y\n'
        )

    def test_removes_the_empty_section(self, tmp_path):
        text = '[dev]\naws_access_key_id = A\naws_secret_access_key = s\n'
        assert self.remove(tmp_path, text, remove_empty_section=True) == ''

    def test_check_only_writes_nothing(self, tmp_path):
        text = '[dev]\naws_access_key_id = A\naws_secret_access_key = s\n'
        assert self.remove(tmp_path, text, check_only=True) == text

    def test_a_name_in_another_case(self, tmp_path):
        # The parser reads AWS_ACCESS_KEY_ID as the same key; removing only
        # the secret would leave half a pair.
        text = '[dev]\nAWS_ACCESS_KEY_ID = A\naws_secret_access_key = s\n'
        error = self.refused(tmp_path, text)
        assert (error.other_case, error.left) == (('AWS_ACCESS_KEY_ID',), ())

    @pytest.mark.parametrize(
        'wrapped', ['  rest\n', '  rest==\n', '\n  rest\n', '  # c\n  rest\n']
    )
    def test_a_value_that_goes_on_to_an_indented_line(self, tmp_path, wrapped):
        # Blanking the option's own line would leave its next line.
        text = (
            f'[dev]\naws_access_key_id = A\naws_secret_access_key = s\n'
            f'aws_session_token = first\n{wrapped}region = x\n'
        )
        error = self.refused(
            tmp_path, text, names=KEYS + ('aws_session_token',)
        )
        assert (error.other_case, error.left) == ((), ())

    def test_another_options_continuation_lines_dont_count(self, tmp_path):
        text = (
            '[dev]\naws_access_key_id = A\naws_secret_access_key = s\n'
            's3 =\n    region = r\n\n  # note\n'
        )
        assert (
            self.remove(tmp_path, text)
            == '[dev]\ns3 =\n    region = r\n\n  # note\n'
        )

    def test_a_name_on_an_indented_line(self, tmp_path):
        # The edit would blank the s3 sub-key, not dev's key ID.
        text = (
            '[dev]\ns3 =\n    aws_access_key_id = x\naws_access_key_id = A\n'
            'aws_secret_access_key = s\n'
        )
        self.refused(tmp_path, text)

    def test_another_case_on_an_indented_line_doesnt_count(self, tmp_path):
        text = (
            '[dev]\naws_access_key_id = A\naws_secret_access_key = s\n'
            's3 =\n    AWS_ACCESS_KEY_ID = x\n'
        )
        assert self.remove(tmp_path, text) == (
            '[dev]\ns3 =\n    AWS_ACCESS_KEY_ID = x\n'
        )

    @pytest.mark.parametrize(
        'text, section',
        [
            # An indented header, which the parser reads but the writer
            # misses.
            ('  [dev]\naws_access_key_id = A\n', 'dev'),
            # A quoted header the writer matches for another section.
            ('[my "dev"]\naws_access_key_id = A\n', 'my dev'),
            # Headers the parser reads as 'dev]' and 'd]ev', which the
            # writer matches for dev and d.
            pytest.param(
                '[dev]]\naws_access_key_id = A\n[dev]\naws_access_key_id = B\n',
                'dev',
                marks=skip_if_header_ends_at_first_bracket,
            ),
            pytest.param(
                '[d]ev]\naws_access_key_id = A\n[d]\naws_access_key_id = B\n',
                'd',
                marks=skip_if_header_ends_at_first_bracket,
            ),
            ('[other]\naws_access_key_id = A\n', 'dev'),
            # An indented header inside the section, which the writer stops
            # at and the parser reads as foo's next line.
            ('[dev]\nfoo = bar\n  [other]\naws_access_key_id = A\n', 'dev'),
        ],
    )
    def test_a_header_the_writer_doesnt_edit(self, tmp_path, text, section):
        error = self.refused(tmp_path, text, section)
        assert (error.other_case, error.left) == ((), ())

    def test_names_the_edit_would_leave(self, tmp_path):
        # The parser's view of the edited contents is the last check: here
        # an edit that changes nothing.
        class NoEdit(ConfigFileWriter):
            def _update_section_contents(self, contents, section, values):
                pass

        path = tmp_path / 'credentials'
        text = '[dev]\naws_access_key_id = A\naws_secret_access_key = s\n'
        path.write_text(text)
        with pytest.raises(OptionsNotRemovedError) as e:
            NoEdit().remove_options(KEYS, 'dev', str(path))
        assert e.value.left == KEYS
        assert path.read_text() == text

    def test_a_missing_file_raises_and_isnt_created(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            ConfigFileWriter().remove_options(
                KEYS, 'dev', str(tmp_path / 'missing')
            )
        assert not (tmp_path / 'missing').exists()

    def test_update_config_is_unchanged_for_the_same_edit(self, tmp_path):
        # The same line edits as update_config with None values.
        text = (
            '[dev]\naws_access_key_id = A\nregion = r\n'
            'aws_secret_access_key = s\n'
        )
        other = tmp_path / 'other'
        other.write_text(text)
        ConfigFileWriter().update_config(
            {'__section__': 'dev', **dict.fromkeys(KEYS)}, str(other)
        )
        assert self.remove(tmp_path, text) == other.read_text()
