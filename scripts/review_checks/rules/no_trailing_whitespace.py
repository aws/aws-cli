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
"""Port of the pre-commit ``trailing-whitespace`` hook."""

from review_checks.core import Rule, register

# The top-level ``exclude`` of .pre-commit-config.yaml, as globs.  The
# generated service models and vendored code are excluded globally.
PRE_COMMIT_EXCLUDES = (
    '.changes/**',
    '.github/**',
    'CHANGELOG.rst',
    'configure',
    'configure.*',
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

# What the hook strips: ASCII whitespace, as ``bytes.rstrip()`` does.
# Non-ASCII spaces such as U+00A0 are kept.
WHITESPACE = ' \t\x0b\x0c\r'

# pre-commit only runs the hook on text files, detected by ``identify``
# from the first 1024 bytes.
_TEXT_BYTES = bytes(
    {7, 8, 9, 10, 11, 12, 13, 27} | set(range(0x20, 0x100)) - {0x7F}
)


def _is_text(text):
    head = text[:1024].encode('utf-8', 'surrogateescape')[:1024]
    return not head.translate(None, _TEXT_BYTES)


@register
class NoTrailingWhitespace(Rule):
    id = 'no-trailing-whitespace'
    title = 'Lines have no trailing whitespace'
    why = (
        'Invisible trailing spaces and tabs add noise to diffs; this ports '
        'the pre-commit trailing-whitespace hook so it runs without '
        'pre-commit.'
    )
    # Reviewers flagged trailing whitespace in these comments; the rule
    # itself ports the pre-commit hook (and keeps its excludes).
    source = (
        'https://github.com/aws/aws-cli/pull/9957#discussion_r3156166242',
        'https://github.com/aws/aws-cli/pull/8995#discussion_r2661917972',
        'https://github.com/pre-commit/pre-commit-hooks#trailing-whitespace',
    )
    scope = ('**',)
    exclude = PRE_COMMIT_EXCLUDES

    def check(self, ctx):
        if not _is_text(ctx.text):
            return
        lines = ctx.text.split('\n')
        for lineno, line in enumerate(lines, 1):
            if lineno < len(lines) and line.endswith('\r'):
                line = line[:-1]  # a \r\n line ending
            stripped = line.rstrip(WHITESPACE)
            if len(stripped) != len(line):
                yield ctx.violation(
                    lineno, 'trailing whitespace', col=len(stripped) + 1
                )
