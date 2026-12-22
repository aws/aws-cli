# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import re

from lint.core import FileRule, register

HEADER_LINES = 15
MARKERS = ('SPDX-License-Identifier: Apache-2.0', 'Licensed under the Apache')
REMOVED_MARKERS = (
    'Licensed under the Apache License',
    'SPDX-License-Identifier',
)
YEAR_FORM_RE = re.compile(r'Copyright \d{4}(-\d{4})? Amazon')


def _leading_comments(ctx):
    """The comment block that opens the file (a license header), not
    ``#`` lines further down such as ones inside a string literal."""
    for line in ctx.lines[:HEADER_LINES]:
        stripped = line.strip()
        if stripped and not stripped.startswith('#'):
            return
        yield line


@register
class LicenseHeaderNewFiles(FileRule):
    id = 'license-header-new-files'
    title = (
        'New Python files carry an Apache-2.0 header (short SPDX form) and '
        'existing headers are not removed'
    )
    rationale = (
        'Reviewers flagged a new file without a header and a header '
        'dropped during a rewrite (PR 10231), and asked for the short '
        'form instead of year ranges (PR 9890). 13 tests/blackbox files '
        'merged without one.'
    )
    evidence_prs = (9890, 10231)
    scope = ('awscli/**/*.py', 'tests/**/*.py', 'scripts/lint/**/*.py')
    exclude = ('awscli/botocore/vendored/**', 'awscli/botocore/data/**')
    diff_scope = 'file'
    fix = (
        'make the first two lines "# Copyright Amazon.com, Inc. or its '
        'affiliates. All Rights Reserved." and '
        '"# SPDX-License-Identifier: Apache-2.0"'
    )

    def check(self, ctx):
        if not ctx.text.strip():
            return
        head = '\n'.join(ctx.lines[:HEADER_LINES])
        has_header = any(m in head for m in MARKERS)
        if not ctx.diff_mode or ctx.is_new:
            if not has_header:
                yield ctx.violation(
                    1, 'new file has no Apache-2.0 license header'
                )
            elif ctx.diff_mode and any(
                YEAR_FORM_RE.search(line) for line in _leading_comments(ctx)
            ):
                yield ctx.violation(
                    1,
                    'new file uses the year-form copyright line; prefer '
                    'the short SPDX header',
                    severity='warning',
                )
            return
        removed = any(
            m in line for line in ctx.removed_lines for m in REMOVED_MARKERS
        )
        if removed and not has_header:
            yield ctx.violation(
                1, 'the change removed the license header from this file'
            )
