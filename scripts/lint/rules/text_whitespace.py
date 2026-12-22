# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from lint.core import FileRule, register

TEXT_GLOBS = (
    '**/*.py',
    '**/*.pyi',
    '**/*.rst',
    '**/*.md',
    '**/*.txt',
    '**/*.yml',
    '**/*.yaml',
    '**/*.toml',
    '**/*.cfg',
    '**/*.ini',
    '**/*.sh',
    '**/*.json',
    '**/*.in',
    '**/*.ac',
)

# Generated, recorded or byte-exact test data, mirroring the exclude
# list in .pre-commit-config.yaml (minus examples/topics/.github, which
# reviewers do want clean).
GENERATED_OR_FIXTURE = (
    '.changes/2.*.json',
    '.changes/1.*.json',
    'CHANGELOG.rst',
    'configure',
    'awscli/botocore/data/**',
    'doc/source/guzzle_sphinx_theme/**',
    'exe/assets/**',
    'tests/functional/botocore/endpoint-rules/**',
    'tests/functional/cloudformation/deploy_templates/**',
    'tests/unit/botocore/auth/aws4_testsuite/**',
    'tests/unit/botocore/data/endpoints/**',
    'tests/unit/botocore/response_parsing/xml/**',
    'tests/unit/botocore/response_parsing/json/**',
    'tests/**/*.txt',
)


@register
class TextFilesEndWithSingleNewline(FileRule):
    id = 'text-files-end-with-single-newline'
    title = (
        'Text files end with exactly one newline and added lines have no '
        'trailing whitespace'
    )
    rationale = (
        'Reviewers flag missing final newlines and extra trailing blank '
        'lines in examples and .github YAML (PR 9452, 9957, 10096, '
        '10288). The pre-commit end-of-file-fixer and trailing-whitespace '
        'hooks exist but are not enforced in CI, and they exclude '
        'awscli/examples, awscli/topics and .github.'
    )
    evidence_prs = (9452, 10096, 9957, 10288)
    scope = TEXT_GLOBS
    exclude = GENERATED_OR_FIXTURE
    # Whole-file for the final newline (touching a file means fixing its
    # end); line-scoped for trailing whitespace (done in check()).
    diff_scope = 'file'
    fix = 'run pre-commit (end-of-file-fixer, trailing-whitespace)'

    def check(self, ctx):
        text = ctx.text
        lines = ctx.lines
        is_md = ctx.path.endswith('.md')
        for lineno, line in enumerate(lines, 1):
            if not ctx.is_added(lineno):
                continue
            stripped = line.rstrip(' \t\r\f\v')
            if stripped == line:
                continue
            trailing = line[len(stripped) :]
            if is_md and trailing == '  ' and stripped:
                continue  # markdown hard line break
            yield ctx.violation(
                lineno,
                'trailing whitespace',
                col=len(stripped) + 1,
                fix='strip the trailing whitespace',
            )
        if not text:
            return
        last = max(len(lines), 1)
        if not text.endswith('\n'):
            yield ctx.violation(
                last,
                'file does not end with a newline',
                col=len(lines[-1]) + 1 if lines else 1,
                fix='add a single newline at the end of the file',
            )
        elif text.endswith('\n\n') or text.endswith('\r\n\r\n'):
            yield ctx.violation(
                last,
                'file ends with blank lines',
                fix='remove the trailing blank lines',
            )
