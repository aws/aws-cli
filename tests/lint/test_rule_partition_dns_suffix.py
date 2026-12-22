# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.engine import load_rules
from lint.testing import check_snippet, lines_of

RULE = 'no-hardcoded-partition-dns-suffix-host-check'
PATH = 'awscli/customizations/codecommit.py'


def check(source, path=PATH, **kw):
    return check_snippet(RULE, path, source, **kw)


# codecommit.py after PR 10916, before PR 10923.
AFTER_10916 = '''\
def run(git_parameters, args):
    if (
        'amazon.com' in git_parameters['host']
        or 'amazonaws.com' in git_parameters['host']
        or 'amazonaws.eu' in git_parameters['host']
        or args.ignore_host_check
    ):
        return True
'''


def test_pr_10916_literal_suffix_membership_checks():
    vs = check(AFTER_10916)
    assert lines_of(vs) == [4, 5]
    assert vs[0].message == (
        "host check `'amazonaws.com' in ...` matches one partition only"
    )


def test_pr_10916_diff_flags_the_added_line_only():
    vs = check(AFTER_10916, mode='diff', status='M', added_lines={5})
    assert lines_of(vs) == [5]


def test_pr_10923_fix_reads_partition_data():
    fixed = '''\
    class Get:
        def run(self, host):
            return any(s in host for s in self._get_dns_suffixes())

        def _get_dns_suffixes(self):
            partitions = self._session.get_data('partitions')['partitions']
            return {p['outputs']['dnsSuffix'] for p in partitions}
    '''
    assert check(fixed) == []


# sso/resolve.py before PR 10465: commercial-only suffix allowlist.
BEFORE_10465 = '''\
_AWS_OWNED_SUFFIXES = (
    '.app.aws',
    '.portal.amazonaws.com',
    '.awsapps.com',
)


def is_aws_owned_domain(hostname):
    for suffix in _AWS_OWNED_SUFFIXES:
        if hostname.endswith(suffix):
            return True
    return False
'''


def test_pr_10465_commercial_only_suffix_tuple():
    vs = check(BEFORE_10465, 'awscli/customizations/sso/resolve.py')
    assert [(v.line, v.message) for v in vs] == [
        (
            10,
            "host check `.endswith()` hard-codes '.portal.amazonaws.com' "
            'and covers only aws',
        )
    ]


def test_pr_10465_editing_the_tuple_points_at_the_tuple():
    vs = check(
        BEFORE_10465,
        'awscli/customizations/sso/resolve.py',
        mode='diff',
        status='M',
        added_lines={3},
    )
    assert lines_of(vs) == [3]
    # A change to the tuple that adds no new suffix line still reports.
    vs = check(
        BEFORE_10465,
        'awscli/customizations/sso/resolve.py',
        mode='diff',
        status='M',
        added_lines={1},
    )
    assert lines_of(vs) == [1]


def test_pr_10465_fix_with_three_partitions_passes():
    fixed = BEFORE_10465.replace(
        "    '.awsapps.com',\n",
        "    '.awsapps.com',\n    '.portal.amazonaws.com.cn',\n"
        "    '.portal.amazonaws.eu',\n",
    )
    assert check(fixed, 'awscli/customizations/sso/resolve.py') == []


@pytest.mark.parametrize(
    'source',
    [
        "ok = host.endswith('.amazonaws.com')\n",
        "ok = host.endswith(('.amazonaws.com', '.amazonaws.com.cn'))\n",
        "ok = url.startswith('https://s3.amazonaws.com')\n",
        "ok = '.amazonaws.com' not in host\n",
        "ok = 'amazonaws.com.cn' in host\n",
        "ok = host.endswith(f'.{region}.amazonwebservices.com')\n",
    ],
)
def test_bad(source):
    assert check(source)


@pytest.mark.parametrize(
    'source',
    [
        "ok = host.endswith('.example.com')\n",
        "ok = host == 'identitycenter.amazonaws.com'\n",
        "ok = 'amazonaws.com' == host\n",
        "ok = 'git-codecommit.us-east-1.amazonaws.com' in hosts\n",
        "URL = 'https://s3.amazonaws.com/doc/2006-03-01/'\n",
        "ok = host.endswith(SUFFIXES)\n",
    ],
)
def test_good(source):
    assert check(source) == []


def test_scope_is_customizations_only():
    rule = load_rules()[RULE]()
    assert not rule.applies_to('awscli/botocore/utils.py')
