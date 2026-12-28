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
"""Unit tests for :mod:`amplifygen3.backend_core.migration_core`."""

import os
import tempfile
import unittest
from pathlib import Path

from awscli.customizations.amplifygen3.backend_core import migration_core


class TestReadLocalMigrationIds(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, cwd)

    def test_missing_dir_is_empty(self):
        self.assertEqual(migration_core.read_local_migration_ids(), [])

    def test_ids_in_filename_order_without_suffix(self):
        d = Path(self.tmp.name) / migration_core.MIGRATIONS_DIR
        d.mkdir()
        (d / '20260102000000_users.sql').write_text('')
        (d / '20260101000000_init.sql').write_text('')
        self.assertEqual(
            migration_core.read_local_migration_ids(),
            ['20260101000000_init', '20260102000000_users'],
        )

    def test_bad_name_raises(self):
        d = Path(self.tmp.name) / migration_core.MIGRATIONS_DIR
        d.mkdir()
        (d / 'init.sql').write_text('')
        with self.assertRaises(ValueError):
            migration_core.read_local_migration_ids()


class TestBuildRows(unittest.TestCase):
    def test_union_of_local_and_applied(self):
        rows = migration_core.build_rows(
            {'20260101000000_init': 't1', '20251201000000_gone': ''},
            ['20260101000000_init', '20260102000000_users'],
        )
        self.assertEqual(
            [(r['id'], r['applied'], r['applied_at']) for r in rows],
            [
                ('20251201000000_gone', 'yes', ''),
                ('20260101000000_init', 'yes', 't1'),
                ('20260102000000_users', 'no', ''),
            ],
        )
        self.assertEqual(rows[2]['name'], 'users')

    def _drift(self, applied, local, **options):
        rows = migration_core.build_rows(
            {mid: '' for mid in applied},
            local,
            **options,
        )
        return {r['id']: r.get('drift') for r in rows}

    def test_an_applied_migration_with_no_file_is_missing_locally(self):
        self.assertEqual(
            self._drift(
                ['20260101000000_a', '20260102000000_b'], ['20260101000000_a']
            ),
            {
                '20260101000000_a': None,
                '20260102000000_b': migration_core.MISSING_LOCALLY,
            },
        )

    def test_a_pending_file_before_the_newest_applied_is_out_of_order(self):
        # A deployment refuses a never-applied migration ahead of an applied
        # one, whether or not the applied one's file is still there.
        self.assertEqual(
            self._drift(
                ['20260102000000_b'], ['20260101000000_a', '20260103000000_c']
            ),
            {
                '20260101000000_a': migration_core.OUT_OF_ORDER,
                '20260102000000_b': migration_core.MISSING_LOCALLY,
                '20260103000000_c': None,
            },
        )

    def test_nothing_applied_puts_nothing_out_of_order(self):
        self.assertEqual(
            self._drift([], ['20260101000000_a']),
            {'20260101000000_a': None},
        )

    def test_an_id_no_file_can_have_is_never_missing_nor_the_newest(self):
        # 'local reset' applies under __reset_<stamp>__ and the gateway under
        # mig-<secs>; neither a deploy nor the local stack compares them.
        self.assertEqual(
            self._drift(
                ['__reset_20990101000000__', 'mig-1700000000'],
                ['20260101000000_a'],
            ),
            {
                '20260101000000_a': None,
                '__reset_20990101000000__': None,
                'mig-1700000000': None,
            },
        )

    def test_a_changed_file_is_a_checksum_mismatch(self):
        self.assertEqual(
            self._drift(
                ['20260101000000_a'],
                ['20260101000000_a'],
                changed_ids={'20260101000000_a'},
            ),
            {'20260101000000_a': migration_core.CHECKSUM_MISMATCH},
        )

    def test_order_is_by_id_or_by_file_name(self):
        # A deployment orders its stack by id; the local per-file apply
        # compares file names. They differ for an id that is another plus a
        # suffix sorting before '.sql': '_a' comes before '_a-b' as an id,
        # after it as a file.
        applied, local = (
            ['20260101000000_a'],
            ['20260101000000_a', '20260101000000_a-b'],
        )
        self.assertIsNone(self._drift(applied, local)['20260101000000_a-b'])
        self.assertEqual(
            self._drift(applied, local, by_file_name=True)[
                '20260101000000_a-b'
            ],
            migration_core.OUT_OF_ORDER,
        )
        self.assertEqual(
            migration_core.newest_applied_id(
                ['20260101000000_a', '20260101000000_a-b'],
                by_file_name=True,
            ),
            '20260101000000_a',
        )

    def test_status_text_adds_the_drift(self):
        rows = migration_core.build_rows(
            {'20260102000000_b': ''},
            ['20260101000000_a', '20260103000000_c'],
        )
        self.assertEqual(
            [migration_core.status_text(r) for r in rows],
            ['pending, out of order', 'applied, missing locally', 'pending'],
        )

    def test_display_name_falls_back_to_id(self):
        self.assertEqual(
            migration_core.migration_display_name('no_timestamp'),
            'no_timestamp',
        )
