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
"""Port of the pre-commit ``end-of-file-fixer`` hook."""

from review_checks.core import Rule, register

LINE_ENDINGS = ('\n', '\r\n', '\r')

# The ``exclude`` regex of .pre-commit-config.yaml, as globs.  That regex
# matches path prefixes, so ``configure`` also covers ``configure.ac``.
PRE_COMMIT_EXCLUDES = (
    '.changes/**',
    '.github/**',
    'CHANGELOG.rst',
    'configure',
    'configure.ac',
    'awscli/examples/**',
    'awscli/topics/**',
    'awscli/botocore/compat.py',
    'awscli/s3transfer/compat.py',
    'doc/source/guzzle_sphinx_theme/**',
    'exe/assets/**',
    'tests/functional/botocore/endpoint-rules/**',
    'tests/functional/cloudformation/deploy_templates/booleans/input.yml',
    'tests/functional/cloudformation/deploy_templates/nested-tag/input.yml',
    'tests/unit/botocore/auth/aws4_testsuite/**',
    'tests/unit/botocore/data/endpoints/**',
    'tests/unit/botocore/response_parsing/xml/**',
)

# pre-commit only runs the hook on text files and decides that by file
# extension first.  Files with these suffixes may have no NUL byte (the
# hashed test fixture result_1.csv.gz holds plain text), so the engine's
# binary sniffing does not skip them.
BINARY_SUFFIXES = (
    '**/*.der',
    '**/*.gz',
    '**/*.png',
    '**/*.zip',
)


@register
class FilesEndWithNewline(Rule):
    id = 'files-end-with-newline'
    title = 'Non-empty text files end with exactly one newline'
    why = (
        'A missing final newline or trailing blank lines add noise to '
        'diffs; this enforces the pre-commit end-of-file-fixer hook in CI.'
    )
    # Reviewers asked for a trailing newline in awscli/examples/**/*.rst,
    # but that tree stays excluded to match pre-commit; covering it is a
    # separate doc-only cleanup of about 1773 files.
    source = (
        'https://github.com/pre-commit/pre-commit-hooks#end-of-file-fixer',
        'https://github.com/aws/aws-cli/pull/9957#discussion_r3156255401',
        'https://github.com/aws/aws-cli/pull/9452#issuecomment-4380602422',
    )
    scope = ('**',)
    exclude = PRE_COMMIT_EXCLUDES + BINARY_SUFFIXES

    def check(self, ctx):
        text = ctx.text
        if not text:
            return
        content = text.rstrip('\r\n')
        if not content:
            yield ctx.violation(1, 'file contains only blank lines')
            return
        ending = text[len(content) :]
        if ending in LINE_ENDINGS:
            return
        last_line = content.count('\n') + 1
        if not ending:
            col = len(ctx.lines[-1]) + 1 if ctx.lines else 1
            yield ctx.violation(
                last_line, 'no newline at end of file', col=col
            )
        else:
            yield ctx.violation(last_line + 1, 'blank lines at end of file')
