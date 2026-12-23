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
import io
import unittest

from awscli.customizations.amplifygen3.output import table_lines, write_table


class TestWriteTable(unittest.TestCase):
    def _render(self, headers, rows, **kwargs):
        out = io.StringIO()
        write_table(out, headers, rows, **kwargs)
        return out.getvalue()

    def test_header_row_and_columns_pad_to_the_widest_cell(self):
        text = self._render(('NAME', 'N'), [('alpha', '1'), ('b', '22')])
        self.assertEqual(text, 'NAME   N\nalpha  1\nb      22\n')

    def test_no_rows_prints_the_header_only(self):
        self.assertEqual(self._render(('A', 'B'), []), 'A  B\n')

    def test_table_lines_match_what_write_table_writes(self):
        headers, rows = ('ENV', 'STATUS'), [('production', 'ENABLED')]
        self.assertEqual(
            table_lines(headers, rows, indent='  '),
            ['  ENV         STATUS', '  production  ENABLED'],
        )
        self.assertEqual(
            self._render(headers, rows, indent='  '),
            ''.join(
                line + '\n' for line in table_lines(headers, rows, indent='  ')
            ),
        )

    def test_indent_and_trailing_blanks(self):
        text = self._render(('A', 'B'), [('x', '')], indent='  ')
        self.assertEqual(text, '  A  B\n  x\n')


if __name__ == '__main__':
    unittest.main()
