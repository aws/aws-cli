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
import pytest
from review_checks.engine import load_rules
from review_checks.testing import check_snippet

RULE = 'acronym-casing-in-class-names'
PATH = 'awscli/customizations/sso/storage.py'


def _hits(text, path=PATH):
    return [v for v in check_snippet(RULE, path, text) if v.rule_id == RULE]


def test_flags_the_pr_10985_names():
    vs = check_snippet(
        RULE,
        PATH,
        'class SsoGroup:\n'
        '    pass\n'
        '\n'
        '\n'
        '@decorator\n'
        'class SsoPeers(SsoGroup):\n'
        '    pass\n'
        '\n'
        '\n'
        'class _SsoWrites:\n'
        '    pass\n',
    )
    assert [(v.rule_id, v.line, v.col) for v in vs] == [
        (RULE, 1, 7),
        (RULE, 6, 7),
        (RULE, 10, 7),
    ]
    assert vs[0].message == (
        'class SsoGroup should be named SSOGroup '
        '(keep the old name as an alias if it is imported)'
    )


@pytest.mark.parametrize(
    'name, fixed',
    [
        ('IamRoleCreator', 'IAMRoleCreator'),
        ('KmsKeyFetcher', 'KMSKeyFetcher'),
        ('StsClient', 'STSClient'),
        ('MfaPrompter', 'MFAPrompter'),
        ('EcsDeployer', 'ECSDeployer'),
        ('EksUpdater', 'EKSUpdater'),
        ('EcrLogin', 'ECRLogin'),
        ('ImdsFetcher', 'IMDSFetcher'),
        ('UnknownIamEndpointError', 'UnknownIAMEndpointError'),
        ('Sso_Helper', 'SSO_Helper'),
        ('ConfigureSso', 'ConfigureSSO'),
        ('SsoIamBridge', 'SSOIAMBridge'),
    ],
)
def test_flags_each_acronym(name, fixed):
    vs = _hits(f'class {name}:\n    pass\n')
    assert len(vs) == 1
    assert f'should be named {fixed} ' in vs[0].message


@pytest.mark.parametrize(
    'name',
    [
        'SSOGroup',
        'SSOTokenFetcher',
        'IMDSFetcher',
        'STSClientFactory',
        'AWSSSOProvider',
        'ArnParser',  # the repo spells Arn this way
        'CrtSigV4Auth',  # and Crt
        'S3Transfer',
        'Ssooo',  # not the end of a CamelCase word
        'Session',
        'Mfaction',
        'Stsx',
    ],
)
def test_allowed_names(name):
    assert check_snippet(RULE, PATH, f'class {name}:\n    pass\n') == []


def test_backward_compatible_alias_is_not_flagged():
    text = (
        'class IAMPropagationTimeoutError(Exception):\n'
        '    pass\n'
        '\n'
        '\n'
        'IamPropagationTimeoutError = IAMPropagationTimeoutError\n'
    )
    assert check_snippet(RULE, PATH, text) == []


def test_only_class_definitions_are_checked():
    text = (
        'def get_sso_token(): pass\n'
        'SsoConfig = dict\n'
        'x = IamClient()\n'
        'class Child(IamBase):\n'
        '    pass\n'
    )
    assert check_snippet(RULE, PATH, text) == []


def test_nested_class_is_flagged():
    text = 'def factory():\n    class _FakeSts:\n        pass\n'
    vs = _hits(text)
    assert [(v.line, v.col) for v in vs] == [(2, 11)]


def test_column_falls_back_when_name_is_on_another_line():
    vs = _hits('class \\\n    IamThing:\n    pass\n')
    assert [(v.line, v.col) for v in vs] == [(1, 1)]


def test_suppressed():
    text = (
        'class StsLike:  # review-check: allow '
        'acronym-casing-in-class-names -- mirrors an API name\n'
        '    pass\n'
    )
    assert check_snippet(RULE, PATH, text) == []


def test_unused_suppression_is_reported():
    text = (
        'class STSLike:  # review-check: allow '
        'acronym-casing-in-class-names -- mirrors an API name\n'
        '    pass\n'
    )
    vs = check_snippet(RULE, PATH, text)
    assert [v.rule_id for v in vs] == ['unused-suppression']


@pytest.mark.parametrize(
    'path, applies',
    [
        ('awscli/customizations/sso/storage.py', True),
        ('awscli/clidriver.py', True),
        ('awscli/botocore/credentials.py', False),
        ('awscli/s3transfer/manager.py', False),
        ('tests/unit/customizations/test_iam.py', False),
    ],
)
def test_scope(path, applies):
    assert load_rules()[RULE]().applies_to(path) is applies
