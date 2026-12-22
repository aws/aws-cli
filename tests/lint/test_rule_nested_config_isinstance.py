# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from lint.testing import check_snippet, lines_of

RULE = 'nested-config-section-isinstance'
PATH = 'awscli/botocore/client.py'

BAD = '''\
class ClientCreator:
    def _use_dualstack(self):
        return self.scoped_config.get('s3', {}).get('use_dualstack_endpoint')

    def _services(self):
        return self._full_config.get('services', dict()).get('x')
'''


def test_chained_get_on_config_section():
    vs = check_snippet(RULE, PATH, BAD)
    assert lines_of(vs) == [3, 6]
    assert "'s3'" in vs[0].message


def test_good_forms():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        def a(self):
            s3 = self.scoped_config.get('s3')
            if not isinstance(s3, dict):
                s3 = {}
            return s3.get('x')

        def b(self):
            section = self.scoped_config.get('s3', {})
            if isinstance(section, dict):
                return self.scoped_config.get('s3', {}).get('x')

        def c(self):
            return self._loaded_config.get('profiles', {}).get('dev')

        def d(response):
            return response.get('Item', {}).get('Name')
        ''',
    )
    assert vs == []


def test_new_vs_base_reports_only_new_call_sites():
    added = BAD + (
        '\n    def _accel(self):\n'
        "        return self.scoped_config.get('s3', {}).get('accel')\n"
    )
    vs = check_snippet(
        RULE,
        PATH,
        added,
        mode='diff',
        status='M',
        added_lines={8, 9},
        base_source=BAD,
    )
    assert lines_of(vs) == [9]


def test_existing_site_moved_is_not_new():
    moved = '\n\n' + BAD
    vs = check_snippet(
        RULE,
        PATH,
        moved,
        mode='diff',
        status='M',
        added_lines={1, 2},
        base_source=BAD,
    )
    assert vs == []
