# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import re

from lint.core import AstRule, register

# Arn and Crt are deliberately absent: the repo spells them ArnParser,
# CrtSigV4Auth and so on, so all-caps would contradict the codebase.
ACRONYMS = ('Sso', 'Iam', 'Mfa', 'Kms', 'Sts', 'Ecs', 'Eks', 'Imds')
_ACRONYM_RE = re.compile(
    r'(?<![A-Z])(' + '|'.join(ACRONYMS) + r')(?=[A-Z]|_|$)'
)


@register
class AcronymCasingInClassNames(AstRule):
    id = 'acronym-casing-in-class-names'
    title = 'Acronyms in class names are all caps (SSO, IAM, MFA, KMS, ...)'
    rationale = (
        'The repo spells acronyms in class names in capitals '
        '(SSOTokenFetcher, IMDSFetcher, STSClientFactory). In PR 10985 '
        'the reviewer asked for SsoGroup / SsoPeers / SsoWrites to be '
        'renamed SSO*. Arn and Crt are not checked: the codebase uses '
        'ArnParser and CrtSigV4Auth. The two legacy Iam* names in '
        'awscli/ are left alone (diff-only).'
    )
    evidence_prs = (10985,)
    scope = ('awscli/**/*.py',)
    exclude = ('awscli/botocore/data/**',)
    fix = 'spell the acronym in capitals, e.g. SSOGroup'

    def check(self, ctx):
        for node in ast.walk(ctx.tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for m in _ACRONYM_RE.finditer(node.name):
                acronym = m.group(1)
                fixed = (
                    node.name[: m.start()]
                    + acronym.upper()
                    + node.name[m.end() :]
                )
                line = ctx.lines[node.lineno - 1]
                col = line.find(node.name)
                yield ctx.violation(
                    node,
                    f'class `{node.name}` spells {acronym.upper()} as '
                    f'`{acronym}`',
                    col=col + 1 if col >= 0 else None,
                    fix=f'rename it to `{fixed}`',
                )
