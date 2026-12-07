# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from awscli.customizations.credential_daemon.keys.writer_sections import (
    WrittenSection,
    section_as_written,
)
from tests.utils.credential_daemon.skips import (
    skip_if_header_ends_at_first_bracket,
)

KEYS = ('aws_access_key_id', 'aws_secret_access_key')


def written(tmp_path, text, section='dev'):
    path = tmp_path / 'credentials'
    path.write_text(text)
    return section_as_written(str(path), section)


class TestSectionAsWritten:
    def test_the_names_in_the_section(self, tmp_path):
        text = (
            '[other]\nregion = x\n[dev] # mine\n# aws_access_key_id = old\n'
            'AWS_ACCESS_KEY_ID = A\naws_secret_access_key = s\n\n'
            's3 =\n    region = r\n[next]\nregion = y\n'
        )
        assert written(tmp_path, text) == WrittenSection(
            ('AWS_ACCESS_KEY_ID', 'aws_secret_access_key', 's3'),
            ('region',),
            ('s3',),
        )

    @pytest.mark.parametrize(
        'wrapped', ['  rest\n', '  rest==\n', '\n  rest\n', '  # c\n  rest\n']
    )
    def test_a_value_on_more_lines_is_continued(self, tmp_path, wrapped):
        text = f'[dev]\naws_session_token = first\n{wrapped}region = x\n'
        assert written(tmp_path, text).continued == ('aws_session_token',)

    def test_comments_and_blank_lines_dont_continue(self, tmp_path):
        text = '[dev]\naws_session_token = t\n\n  # note\nregion = x\n'
        assert written(tmp_path, text).continued == ()

    @pytest.mark.parametrize(
        'text, section',
        [
            # An indented header, which the session reads but the writer
            # misses.
            ('  [dev]\nregion = x\n', 'dev'),
            # A quoted header the writer matches for another profile.
            ('[my "dev"]\nregion = x\n', 'my dev'),
            # Headers the session reads as profile 'dev]' and 'd]ev', which
            # the writer matches for dev and d.
            pytest.param(
                '[dev]]\nregion = x\n[dev]\nregion = y\n',
                'dev',
                marks=skip_if_header_ends_at_first_bracket,
            ),
            pytest.param(
                '[d]ev]\nregion = x\n[d]\nregion = y\n',
                'd',
                marks=skip_if_header_ends_at_first_bracket,
            ),
            ('[other]\nregion = x\n', 'dev'),
            # An indented header inside the section, which the writer stops
            # at and the session reads as foo's next line.
            ('[dev]\nfoo = bar\n  [other]\naws_access_key_id = A\n', 'dev'),
        ],
    )
    def test_none_when_the_writer_edits_another_header(
        self, tmp_path, text, section
    ):
        assert written(tmp_path, text, section) is None

    def test_a_missing_file_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            section_as_written(str(tmp_path / 'missing'), 'dev')


class TestLeaves:
    def test_lowercase_names_on_their_own_lines(self):
        section = WrittenSection(KEYS + ('region',))
        assert not section.leaves(KEYS)
        assert section.not_lowercase(KEYS) == ()

    def test_a_name_in_another_case(self):
        section = WrittenSection(('AWS_ACCESS_KEY_ID', KEYS[1], 'Region'))
        assert section.leaves(KEYS)
        assert section.not_lowercase(KEYS) == ('AWS_ACCESS_KEY_ID',)

    def test_a_key_name_on_an_indented_line(self):
        # The writer would edit the indented line, not the key's own.
        section = WrittenSection(KEYS + ('s3',), ('aws_access_key_id',))
        assert section.leaves(KEYS)
        assert section.not_lowercase(KEYS) == ()

    def test_a_key_whose_value_goes_on_to_another_line(self):
        # The writer would remove only the key's own line.
        section = WrittenSection(KEYS, (), ('aws_access_key_id',))
        assert section.leaves(KEYS)

    def test_other_continued_names_dont_count(self):
        section = WrittenSection(KEYS + ('s3',), ('region',), ('s3',))
        assert not section.leaves(KEYS)

    def test_other_indented_names_dont_count(self):
        # Such as AWS_ACCESS_KEY_ID under s3 =: the writer leaves it, and
        # it isn't the profile's key.
        section = WrittenSection(KEYS, ('AWS_ACCESS_KEY_ID', 'region'))
        assert not section.leaves(KEYS)
