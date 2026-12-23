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
import io
import unittest
from unittest.mock import patch

from awscli.customizations.amplifygen3 import output
from awscli.customizations.amplifygen3.output import (
    CREATED_HEADER,
    UPDATED_HEADER,
    detail_lines,
    time_rows,
    updated_time,
    write_detail,
)


class TestDetailLines(unittest.TestCase):
    def test_adds_the_colon_and_aligns_values_two_spaces_after_the_longest(
        self,
    ):
        self.assertEqual(
            detail_lines([('App name', 'my-app'), ('ARN', 'arn:x')]),
            ['App name:  my-app', 'ARN:       arn:x'],
        )

    def test_indent_and_gap(self):
        self.assertEqual(
            detail_lines(
                [('Status', 'ACTIVE'), ('ARN', 'a')], indent='  ', gap=1
            ),
            ['  Status: ACTIVE', '  ARN:    a'],
        )

    def test_a_multi_line_value_continues_in_the_value_column(self):
        self.assertEqual(
            detail_lines([('Reason', 'first\nsecond'), ('ID', 'd1')]),
            ['Reason:  first', '         second', 'ID:      d1'],
        )

    def test_a_fixed_label_width_aligns_lines_written_one_at_a_time(self):
        width = len('UpdatedAt:')
        self.assertEqual(
            [
                detail_lines([(name, 'v')], indent='  ', label_width=width)[0]
                for name in ('Type', 'UpdatedAt')
            ],
            ['  Type:       v', '  UpdatedAt:  v'],
        )

    def test_no_rows_no_lines(self):
        self.assertEqual(detail_lines([]), [])

    def test_write_detail_writes_the_lines(self):
        out = io.StringIO()
        write_detail(out, [('A', '1'), ('Bb', '2')], indent='  ')
        self.assertEqual(out.getvalue(), '  A:   1\n  Bb:  2\n')


class TestTimeRows(unittest.TestCase):
    def _rows(self, item, keys, **kwargs):
        with patch.object(
            output,
            'format_timestamp',
            side_effect=lambda v: f'<{v}>' if v else '',
        ):
            return time_rows(item, keys, **kwargs)

    def test_each_time_is_labelled_by_its_json_key_and_formatted(self):
        self.assertEqual(
            self._rows(
                {'CreatedAt': 'c', 'UpdatedAt': 'u'},
                ('CreatedAt', 'UpdatedAt'),
            ),
            [('CreatedAt', '<c>'), ('UpdatedAt', '<u>')],
        )

    def test_a_missing_time_has_no_row_unless_always(self):
        self.assertEqual(
            self._rows({'CreatedAt': 'c'}, ('CreatedAt', 'UpdatedAt')),
            [('CreatedAt', '<c>')],
        )
        self.assertEqual(
            self._rows({}, ('CreatedAt', 'UpdatedAt'), always=('CreatedAt',)),
            [('CreatedAt', '')],
        )

    def test_every_time_is_labelled_by_its_own_key(self):
        # Three different times, so each label is pinned to its own field.
        self.assertEqual(
            self._rows(
                {'CreatedAt': 'c', 'UpdatedAt': 'u', 'EnabledAt': 'e'},
                ('EnabledAt', 'CreatedAt', 'UpdatedAt'),
            ),
            [('EnabledAt', '<e>'), ('CreatedAt', '<c>'), ('UpdatedAt', '<u>')],
        )


class TestListTimes(unittest.TestCase):
    def test_headers(self):
        self.assertEqual(
            (CREATED_HEADER, UPDATED_HEADER), ('CREATED AT', 'UPDATED AT')
        )

    def test_updated_time_falls_back_to_the_creation_time(self):
        self.assertEqual(
            updated_time({'CreatedAt': 'c', 'UpdatedAt': 'u'}), 'u'
        )
        self.assertEqual(updated_time({'CreatedAt': 'c'}), 'c')
        self.assertEqual(
            updated_time({'CreatedAt': 'c', 'UpdatedAt': ''}), 'c'
        )
        self.assertIsNone(updated_time({}))
