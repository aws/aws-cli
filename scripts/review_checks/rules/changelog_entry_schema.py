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

import json
import posixpath

from review_checks.core import Rule, register

# Keep in sync with tests/unit/test_changelog.py and scripts/new-change.
VALID_TYPES = ('feature', 'bugfix', 'enhancement', 'api-change')
TEXT_KEYS = ('category', 'description')


def _key_line(lines, key):
    """The 1-based line of ``key``'s first occurrence, or 1."""
    needle = json.dumps(key) + ':'
    for lineno, line in enumerate(lines, 1):
        if needle in line:
            return lineno
    return 1


def _first_difference(actual, expected):
    """The 1-based line where two texts first differ."""
    actual_lines = actual.split('\n')
    expected_lines = expected.split('\n')
    for lineno, (a, e) in enumerate(zip(actual_lines, expected_lines), 1):
        if a != e:
            return lineno
    return min(len(actual_lines), len(expected_lines))


@register
class ChangelogEntrySchema(Rule):
    id = 'changelog-entry-schema'
    title = 'Pending changelog entries match the scripts/new-change output'
    why = (
        'Hand-made entries keep showing up in review with a misleading '
        'file name, odd formatting or a broken ``literal``, which then ends '
        'up in the rendered CHANGELOG.'
    )
    scope = ('.changes/next-release/*.json',)

    def check(self, ctx):
        try:
            entry = json.loads(ctx.text)
        except ValueError:
            return
        if not isinstance(entry, dict):
            return
        yield from self._check_filename(ctx, entry)
        yield from self._check_format(ctx, entry)
        yield from self._check_literals(ctx, entry)

    def _check_filename(self, ctx, entry):
        change_type = entry.get('type')
        if change_type not in VALID_TYPES:
            return
        name = posixpath.basename(ctx.path)
        if not name.startswith(change_type + '-'):
            yield ctx.violation(
                _key_line(ctx.lines, 'type'),
                f'file name should start with "{change_type}-" to match '
                'the entry type; create entries with scripts/new-change',
            )

    def _check_format(self, ctx, entry):
        # Compare with LF endings so a CRLF checkout on Windows passes.
        actual = ctx.text.replace('\r\n', '\n')
        expected = json.dumps(entry, indent=2) + '\n'
        if actual != expected:
            yield ctx.violation(
                _first_difference(actual, expected),
                'not formatted like scripts/new-change output '
                '(json.dumps(entry, indent=2) plus a final newline)',
            )

    def _check_literals(self, ctx, entry):
        for key in TEXT_KEYS:
            value = entry.get(key)
            if isinstance(value, str) and value.count('``') % 2:
                yield ctx.violation(
                    _key_line(ctx.lines, key),
                    f'"{key}" has an unbalanced ``inline literal``',
                )
