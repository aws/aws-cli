# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet, lines_of

RULE = 'region-not-derived-from-az'
PATH = 'awscli/utils.py'

# The code PR 10843 replaced in awscli/utils.py.
PR_10843_BEFORE = '''\
class InstanceMetadataRegionFetcher(IMDSFetcher):
    _URL_PATH = 'latest/meta-data/placement/availability-zone/'

    def _get_region(self):
        token = self._fetch_metadata_token()
        response = self._get_request(self._URL_PATH, None, token)
        availability_zone = response.text
        region = availability_zone[:-1]
        return region
'''


def test_flags_the_pr_10843_code():
    vs = check_snippet(RULE, PATH, PR_10843_BEFORE, dedent=False)
    assert lines_of(vs) == [2, 8]


@pytest.mark.parametrize(
    'line',
    [
        'region = az[:-1]',
        'region = zone_name[ : -1 ]',
        'region = instance["AvailabilityZone"][:-1]',
        'region = self.availability_zone[:-1]',
        'region = placement["availabilityzone"][:-1]',
        "url = 'latest/meta-data/placement/availability-zone'",
    ],
)
def test_bad(line):
    assert lines_of(check_snippet(RULE, PATH, line + '\n')) == [1]


@pytest.mark.parametrize(
    'line',
    [
        "_URL_PATH = 'latest/meta-data/placement/region'",
        'name = zones[:-2]',
        'trimmed = path[:-1]',
        'region = response.text',
        'zone_id = zones[-1]',
    ],
)
def test_good(line):
    assert check_snippet(RULE, PATH, line + '\n') == []


def test_enforced_on_whole_changed_file():
    src = 'region = az[:-1]\nx = 1\n'
    vs = check_snippet(
        RULE, PATH, src, mode='diff', status='M', added_lines={2}
    )
    assert lines_of(vs) == [1]


def test_suppression():
    src = (
        'region = az[:-1]  # lint: allow region-not-derived-from-az '
        '-- test fixture name\n'
    )
    assert check_snippet(RULE, PATH, src) == []
