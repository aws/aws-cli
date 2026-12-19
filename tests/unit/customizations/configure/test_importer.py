# Copyright 2018 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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

import pytest

from awscli.compat import StringIO
from awscli.customizations.configure.importer import (
    ConfigureImportCommand,
    CredentialImporter,
    CredentialParserError,
    CSVCredentialParser,
)
from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.testutils import mock, unittest

from . import FakeSession

CSV_HEADERS = (
    'User name,Password,Access key ID,Secret access key,Console login link\n'
)


class TestConfigureImportCommand(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession({'config_file': 'myconfigfile'})
        self.fake_credentials_filename = os.path.expanduser(
            '~/fake_credentials_filename'
        )
        self.session.profile = None
        self.mock_writer = mock.Mock(spec=ConfigFileWriter)
        self.importer = CredentialImporter(self.mock_writer)
        self.stdout = StringIO()
        self.import_command = ConfigureImportCommand(
            self.session,
            importer=self.importer,
            out_stream=self.stdout,
        )

    def _assert_expected_profile(self, args, profile):
        self.import_command(args=args, parsed_globals=None)
        update_args, _ = self.mock_writer.update_config.call_args
        self.assertEqual(update_args[0], profile)
        self.assertIn('/fake_credentials_filename', update_args[1])
        self.assertIn(
            'Successfully imported 1 profile', self.stdout.getvalue()
        )

    def test_import_downloaded_csv(self):
        row = 'PROFILENAME,PW,AKID,SAK,https://console.link\n'
        content = CSV_HEADERS + row
        expected_profile = {
            '__section__': 'PROFILENAME',
            'aws_access_key_id': 'AKID',
            'aws_secret_access_key': 'SAK',
        }
        self._assert_expected_profile(['--csv', content], expected_profile)

    def test_import_downloaded_csv_custom_prefix(self):
        row = 'PROFILENAME,PW,AKID,SAK,https://console.link\n'
        content = CSV_HEADERS + row
        args = ['--csv', content, '--profile-prefix', 'foo-']
        expected_profile = {
            '__section__': 'foo-PROFILENAME',
            'aws_access_key_id': 'AKID',
            'aws_secret_access_key': 'SAK',
        }
        self._assert_expected_profile(args, expected_profile)

    def test_import_downloaded_csv_multiple(self):
        content = (
            'User name,Access key ID,Secret access key\n'
            'PROFILENAME1,AKID1,SAK1\n'
            'PROFILENAME2,AKID2,SAK2\n'
        )
        self.import_command(args=['--csv', content], parsed_globals=None)
        self.assertEqual(self.mock_writer.update_config.call_count, 2)
        self.assertIn(
            'Successfully imported 2 profile', self.stdout.getvalue()
        )

    def test_import_downloaded_bad_headers(self):
        content = 'User name,Secret access key\n'
        with self.assertRaises(CredentialParserError):
            self.import_command(args=['--csv', content], parsed_globals=None)

    def test_raises_error_when_plain_file_path_passed(self):
        with open('temp_creds.csv', 'w') as f:
            f.write('User name,Access key ID,Secret access key\nuser,AKID,SAK')
        try:
            with self.assertRaises(ValueError) as cm:
                self.import_command(
                    args=['--csv', 'temp_creds.csv'], parsed_globals=None
                )
            self.assertIn("without the 'file://' prefix", str(cm.exception))
        finally:
            os.remove('temp_creds.csv')

    def test_inline_csv_succeeds(self):
        csv_string = 'User name,Access key ID,Secret access key\nuser,AKID,SAK'
        self.import_command(args=['--csv', csv_string], parsed_globals=None)
        self.assertIn(
            'Successfully imported 1 profile', self.stdout.getvalue()
        )

    def test_csv_content_from_file_succeeds(self):
        with open('temp_creds.csv', 'w') as f:
            f.write('User name,Access key ID,Secret access key\nuser,AKID,SAK')
        try:
            with open('temp_creds.csv') as f:
                contents = f.read()
            self.import_command(args=['--csv', contents], parsed_globals=None)
            self.assertIn(
                'Successfully imported 1 profile', self.stdout.getvalue()
            )
        finally:
            os.remove('temp_creds.csv')

    @mock.patch('awscli.customizations.configure.importer.warn_if_permissive')
    def test_warn_called_once_when_importing_credentials(self, mock_warn):
        rows = (
            'PROF1,PW,AKID1,SAK1,https://console.link\n'
            'PROF2,PW,AKID2,SAK2,https://console.link\n'
        )
        content = CSV_HEADERS + rows
        self.import_command(args=['--csv', content], parsed_globals=None)
        mock_warn.assert_called_once_with(self.fake_credentials_filename)


class TestCSVCredentialParser(unittest.TestCase):
    def setUp(self):
        self.parser = CSVCredentialParser()
        self.expected_credentials = [('PROFILENAME', 'AKID', 'SAK')]

    def assert_parse_matches_expected(self, contents):
        credentials = self.parser.parse_credentials(contents)
        self.assertEqual(credentials, self.expected_credentials)

    def test_csv_parser_downloaded_csv(self):
        row = 'PROFILENAME,PW,AKID,SAK,https://console.link\n'
        self.assert_parse_matches_expected(CSV_HEADERS + row)

    def test_csv_parser_simple(self):
        contents = (
            'User name,Access key ID,Secret access key\nPROFILENAME,AKID,SAK\n'
        )
        self.assert_parse_matches_expected(contents)

    def test_csv_parser_with_bom(self):
        contents = (
            '\ufeffUser name,Access key ID,Secret access key\n'
            'PROFILENAME,AKID,SAK\n'
        )
        self.assert_parse_matches_expected(contents)

    def test_csv_parser_multiple_entries(self):
        contents = (
            'User name,Access key ID,Secret access key\n'
            'PROFILENAME1,AKID1,SAK1\n'
            'PROFILENAME2,AKID2,SAK2\n'
        )
        self.expected_credentials = [
            ('PROFILENAME1', 'AKID1', 'SAK1'),
            ('PROFILENAME2', 'AKID2', 'SAK2'),
        ]
        self.assert_parse_matches_expected(contents)

    def test_csv_parser_multiple_entries_bom(self):
        contents = (
            '\ufeffUser name,Access key ID,Secret access key\n'
            'PROFILENAME1,AKID1,SAK1\n'
            'PROFILENAME2,AKID2,SAK2\n'
        )
        self.expected_credentials = [
            ('PROFILENAME1', 'AKID1', 'SAK1'),
            ('PROFILENAME2', 'AKID2', 'SAK2'),
        ]
        self.assert_parse_matches_expected(contents)

    def test_csv_parser_multiple_entries_with_bad_entries(self):
        self.parser.strict = False
        contents = (
            'User name,Access key ID,Secret access key\n'
            'PROFILENAME1,AKID1,SAK1\n'
            'PROFILENAME,,SAK\n'
            'PROFILENAME,AKID,\n'
            ',AKID,SAK\n'
            'PROFILENAME2,AKID2,SAK2\n'
        )
        self.expected_credentials = [
            ('PROFILENAME1', 'AKID1', 'SAK1'),
            ('PROFILENAME2', 'AKID2', 'SAK2'),
        ]
        self.assert_parse_matches_expected(contents)

    def test_csv_parser_header_reorder(self):
        contents = (
            'Access key ID,Secret access key, User name\n'
            'AKID,SAK,PROFILENAME\n'
        )
        self.assert_parse_matches_expected(contents)

    def test_csv_parser_header_case_insensitive(self):
        contents = (
            'access key id,secret access key, user name\n'
            'AKID,SAK,PROFILENAME\n'
        )
        self.assert_parse_matches_expected(contents)

    def test_csv_parser_header_whitespace_insensitive(self):
        contents = (
            '  user name,  access key id,  secret access key    \n'
            'PROFILENAME,AKID,SAK,PROFILENAME\n'
        )
        self.assert_parse_matches_expected(contents)

    def test_csv_parser_values_whitespace_insensitive(self):
        contents = (
            'User name,Access key ID,Secret access key\n'
            '   PROFILENAME   , AKID   ,    SAK  \n'
        )
        self.assert_parse_matches_expected(contents)

    def test_csv_parser_empty_contents(self):
        with self.assertRaises(CredentialParserError):
            self.parser.parse_credentials(' ')

    def test_csv_parser_no_username(self):
        row = ',PW,AKID,SAK,https://console.link\n'
        with self.assertRaises(CredentialParserError):
            self.parser.parse_credentials(CSV_HEADERS + row)

    def test_csv_parser_no_username_header(self):
        contents = 'Access key ID,Secret access key\n'
        with self.assertRaises(CredentialParserError):
            self.parser.parse_credentials(contents)

    def test_csv_parser_no_akid(self):
        row = 'PROFILENAME,PW,,SAK,https://console.link\n'
        with self.assertRaises(CredentialParserError):
            self.parser.parse_credentials(CSV_HEADERS + row)

    def test_csv_parser_no_akid_header(self):
        contents = 'User name,Secret access key\n'
        with self.assertRaises(CredentialParserError):
            self.parser.parse_credentials(contents)

    def test_csv_parser_no_sak(self):
        row = 'PROFILENAME,PW,AKID,,https://console.link\n'
        with self.assertRaises(CredentialParserError):
            self.parser.parse_credentials(CSV_HEADERS + row)

    def test_csv_parser_no_sak_header(self):
        contents = 'User name,Access key ID\n'
        with self.assertRaises(CredentialParserError):
            self.parser.parse_credentials(contents)


class TestCredentialImporter(unittest.TestCase):
    def setUp(self):
        self.mock_writer = mock.Mock(spec=ConfigFileWriter)
        self.importer = CredentialImporter(self.mock_writer)

    def test_import_profile(self):
        file = 'credentials_file'
        credential = ('USERNAME', 'AKID', 'SAK')
        self.importer.import_credential(credential, file)
        profile = {
            '__section__': 'USERNAME',
            'aws_access_key_id': 'AKID',
            'aws_secret_access_key': 'SAK',
        }
        self.mock_writer.update_config.assert_called_with(profile, file)

    def test_import_profile_with_prefix(self):
        file = 'credentials_file'
        credential = ('USERNAME', 'AKID', 'SAK')
        self.importer.import_credential(credential, file, profile_prefix='a-')
        profile = {
            '__section__': 'a-USERNAME',
            'aws_access_key_id': 'AKID',
            'aws_secret_access_key': 'SAK',
        }
        self.mock_writer.update_config.assert_called_with(profile, file)


class _CredentialsFileSession(FakeSession):
    def __init__(self, credentials_file):
        config_file = os.path.join(os.path.dirname(credentials_file), 'config')
        super().__init__({'config_file': config_file})
        self._credentials_file = credentials_file
        self.profile = None

    def get_config_variable(self, name, methods=None):
        if name == 'credentials_file':
            return self._credentials_file
        return super().get_config_variable(name, methods)


def test_row_with_too_few_columns_is_rejected_when_strict():
    csv_data = CSV_HEADERS + 'PROFILENAME,PW,AKID\n'
    with pytest.raises(CredentialParserError) as e:
        CSVCredentialParser().parse_credentials(csv_data)
    assert str(e.value) == (
        'Failed to parse entry #1: Row missing value for header '
        '"Secret Access key"'
    )


def test_import_writes_profiles_to_credentials_file_and_skips_invalid(
    tmp_path,
):
    credentials = tmp_path / 'aws' / 'credentials'
    stdout = StringIO()
    command = ConfigureImportCommand(
        _CredentialsFileSession(str(credentials)),
        csv_parser=CSVCredentialParser(),
        out_stream=stdout,
    )
    csv_data = (
        CSV_HEADERS
        + 'good,PW,AKID1,SAK1,https://console.link\n'
        + 'bad,PW,AKID2\n'
        + 'other,PW,AKID3,SAK3,https://console.link\n'
    )
    rc = command(
        args=['--csv', csv_data, '--skip-invalid', '--profile-prefix', 'p-'],
        parsed_globals=None,
    )
    assert rc == 0
    assert credentials.read_text() == (
        '[p-good]\naws_access_key_id = AKID1\naws_secret_access_key = SAK1\n'
        '[p-other]\naws_access_key_id = AKID3\naws_secret_access_key = SAK3\n'
    )
    assert 'Successfully imported 2 profile(s)' in stdout.getvalue()


def test_import_reports_count_on_stdout_by_default(tmp_path, capsys):
    credentials = tmp_path / 'credentials'
    command = ConfigureImportCommand(_CredentialsFileSession(str(credentials)))
    csv_data = CSV_HEADERS + 'good,PW,AKID1,SAK1,https://console.link\n'
    command(args=['--csv', csv_data], parsed_globals=None)
    assert 'Successfully imported 1 profile(s)' in capsys.readouterr().out
    assert credentials.read_text() == (
        '[good]\naws_access_key_id = AKID1\naws_secret_access_key = SAK1\n'
    )
