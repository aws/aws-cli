# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet, lines_of, rule_hits

RULE = 'acronym-casing-in-class-names'
PATH = 'awscli/customizations/sso/storage.py'


def test_flags_the_pr_10985_names():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        class SsoGroup:
            pass


        class SsoPeers(SsoGroup):
            pass


        class _SsoWrites:
            pass
        ''',
    )
    assert lines_of(vs, RULE) == [1, 5, 9]
    assert vs[0].message == 'class `SsoGroup` spells SSO as `Sso`'
    assert vs[0].fix == 'rename it to `SSOGroup`'
    assert vs[0].col == 7


@pytest.mark.parametrize(
    'name',
    [
        'IamRoleCreator',
        'KmsKeyFetcher',
        'StsClient',
        'MfaPrompter',
        'EcsDeployer',
        'EksUpdater',
        'ImdsFetcher',
        'UnknownIamEndpointError',
        'Sso_Helper',
        'ConfigureSso',
    ],
)
def test_flags_each_acronym(name):
    vs = check_snippet(RULE, PATH, f'class {name}:\n    pass\n')
    assert len(rule_hits(vs, RULE)) == 1


@pytest.mark.parametrize(
    'name',
    [
        'SSOGroup',
        'SSOTokenFetcher',
        'IMDSFetcher',
        'STSClientFactory',
        'ArnParser',  # the repo spells Arn this way
        'CrtSigV4Auth',  # and Crt
        'Ssooo',  # not an acronym boundary
        'Session',
        'Mfaction',
        'AWSSSOProvider',
    ],
)
def test_good_names(name):
    assert check_snippet(RULE, PATH, f'class {name}:\n    pass\n') == []


def test_only_added_class_lines_in_diff_mode():
    src = '''\
        class IamLegacyError(Exception):
            pass


        class IamNewError(Exception):
            pass
        '''
    vs = check_snippet(
        RULE, PATH, src, mode='diff', status='M', added_lines={5, 6}
    )
    assert lines_of(vs) == [5]


def test_suppression_on_class_line():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        class StsLike:  # lint: allow acronym-casing-in-class-names -- API name
            pass
        ''',
    )
    assert vs == []
