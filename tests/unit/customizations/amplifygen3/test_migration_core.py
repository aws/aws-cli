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
"""Unit tests for :mod:`amplifygen3.migration_core`."""

import os
import tempfile
import unittest
from pathlib import Path

from awscli.customizations.amplifygen3 import migration_core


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

    def test_display_name_falls_back_to_id(self):
        self.assertEqual(
            migration_core.migration_display_name('no_timestamp'),
            'no_timestamp',
        )
