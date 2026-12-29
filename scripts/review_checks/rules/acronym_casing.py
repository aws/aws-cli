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

import ast
import re

from review_checks.core import Rule, register

# Only acronyms the codebase already spells in capitals in class names
# (SSOTokenFetcher, IMDSFetcher, ECSDeploy, ...).  Arn, Crt, Cli, S3, Emr
# and Json are absent on purpose: the repo uses ArnParser, CrtSigV4Auth,
# S3Transfer and so on, so capitals would contradict it.
ACRONYMS = ('Sso', 'Iam', 'Mfa', 'Kms', 'Sts', 'Ecs', 'Eks', 'Ecr', 'Imds')
# The acronym must start a CamelCase word (not follow a capital, as in
# AWSSso...) and end one (be followed by a capital, '_' or the end, so
# Session or Ssooo are not acronyms).
_ACRONYM_RE = re.compile(
    r'(?<![A-Z])(' + '|'.join(ACRONYMS) + r')(?=[A-Z_]|\Z)'
)


@register
class AcronymCasingInClassNames(Rule):
    id = 'acronym-casing-in-class-names'
    title = 'Acronyms in class names are all caps (SSO, IAM, MFA, ...)'
    why = (
        'The repo spells these acronyms in capitals in class names '
        '(SSOTokenFetcher, IMDSFetcher), and reviewers ask for renames '
        'like SsoGroup -> SSOGroup.'
    )
    # Tests are not checked: test class names follow the function under
    # test (TestCreateIamRoles for create_iam_roles).
    scope = ('awscli/**/*.py',)
    # Vendored forks; fixes there come from upstream.
    exclude = ('awscli/botocore/**', 'awscli/s3transfer/**')
    python = True

    def check(self, ctx):
        for node in ast.walk(ctx.tree):
            if not isinstance(node, ast.ClassDef):
                continue
            fixed = _ACRONYM_RE.sub(lambda m: m.group(1).upper(), node.name)
            if fixed == node.name:
                continue
            line = ctx.lines[node.lineno - 1]
            match = re.search(
                r'\bclass\s+(' + re.escape(node.name) + r')\b', line
            )
            yield ctx.violation(
                node,
                f'class {node.name} should be named {fixed} '
                '(keep the old name as an alias if it is imported)',
                col=match.start(1) + 1 if match else None,
            )
