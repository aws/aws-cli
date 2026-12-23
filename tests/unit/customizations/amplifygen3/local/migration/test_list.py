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
import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)
from awscli.customizations.amplifygen3.local.migration import list as list_mod

_LOCAL = {'local': {'endpoint': 'http://localhost:8443'}}


class Args:
    pass


class TestMigrationList(unittest.TestCase):
    @contextlib.contextmanager
    def _run_in(self):
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            os.chdir(tmpdir)
            try:
                yield tmpdir
            finally:
                # Restore cwd BEFORE TemporaryDirectory removes the dir, so
                # the process is never left inside a deleted directory (which
                # fails on Windows, where the cwd can't be removed).
                os.chdir(cwd)

    def _write_migrations(self, d, names):
        mig = os.path.join(d, 'migrations')
        os.makedirs(mig, exist_ok=True)
        for n in names:
            with open(os.path.join(mig, n), 'w') as f:
                f.write('create table t();')

    def _run_json(self, args=None):
        """Run in json mode, capture the emitted success payload."""
        out = Output(json_mode=True)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            list_mod.cmd_migration_list(args or Args(), out)
        return json.loads(buf.getvalue())

    def test_not_running_errors(self):
        with self._run_in():
            out = Output(json_mode=True)
            with patch.object(
                list_mod._config, 'load_config', return_value={}
            ):
                with self.assertRaises(LocalCommandExit) as ctx:
                    list_mod.cmd_migration_list(Args(), out)
            self.assertEqual(ctx.exception.code, 253)

    def test_applied_vs_pending(self):
        with self._run_in() as d:
            self._write_migrations(
                d, ['20260101000000_a.sql', '20260101000001_b.sql']
            )
            with (
                patch.object(
                    list_mod._config, 'load_config', return_value=_LOCAL
                ),
                patch.object(
                    list_mod,
                    '_get_remote_migrations',
                    return_value=[
                        {'name': '20260101000000_a', 'applied_at': 'T0'}
                    ],
                ),
            ):
                payload = self._run_json()
            data = payload['data']
            self.assertEqual(data['applied'], ['20260101000000_a'])
            self.assertEqual(data['pending'], ['20260101000001_b'])

    def test_each_row_keeps_its_own_applied_at(self):
        remote = [
            {'name': '20260101000000_a', 'applied_at': '2026-01-01T00:10:03Z'},
            {'name': '20260101000001_b', 'applied_at': '2026-01-01T00:41:50Z'},
        ]
        with self._run_in() as d:
            self._write_migrations(
                d, ['20260101000000_a.sql', '20260101000001_b.sql']
            )
            with (
                patch.object(
                    list_mod._config, 'load_config', return_value=_LOCAL
                ),
                patch.object(
                    list_mod, '_get_remote_migrations', return_value=remote
                ),
            ):
                payload = self._run_json()
                buf = io.StringIO()
                with (
                    contextlib.redirect_stdout(buf),
                    patch.object(
                        list_mod,
                        'format_timestamp',
                        side_effect=lambda v: f'<{v}>',
                    ),
                ):
                    list_mod.cmd_migration_list(
                        Args(), Output(json_mode=False)
                    )
        rows = {
            r['id']: r['applied_at'] for r in payload['data']['migrations']
        }
        # JSON keeps the raw time; the table renders it as `migration list`
        # does, through format_timestamp.
        self.assertEqual(
            rows,
            {
                '20260101000000_a': '2026-01-01T00:10:03Z',
                '20260101000001_b': '2026-01-01T00:41:50Z',
            },
        )
        lines = buf.getvalue().splitlines()
        self.assertIn('  MIGRATION         STATUS   APPLIED AT', lines)
        self.assertIn(
            '  20260101000000_a  applied  <2026-01-01T00:10:03Z>',
            lines,
        )
        self.assertIn(
            '  20260101000001_b  applied  <2026-01-01T00:41:50Z>',
            lines,
        )

    def _run_both(self, files, remote):
        """Run in a folder of ``files`` (name -> SQL) against ``remote``; return
        the JSON payload and the human output."""
        with self._run_in() as d:
            mig = os.path.join(d, 'migrations')
            os.makedirs(mig)
            for name, sql in files.items():
                with open(os.path.join(mig, name), 'w', encoding='utf-8') as f:
                    f.write(sql)
            with (
                patch.object(
                    list_mod._config, 'load_config', return_value=_LOCAL
                ),
                patch.object(
                    list_mod, '_get_remote_migrations', return_value=remote
                ),
            ):
                payload = self._run_json()
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    list_mod.cmd_migration_list(
                        Args(), Output(json_mode=False)
                    )
        return payload, buf.getvalue()

    @staticmethod
    def _applied(name, sql):
        return {
            'name': name,
            'applied_at': 'T0',
            'checksum': hashlib.sha256(sql.encode()).hexdigest(),
        }

    def test_an_applied_migration_with_no_file_is_flagged_missing_locally(
        self,
    ):
        # The local apply only warns about an applied id with no file, and
        # applies the pending c, so the plain apply step stays (unlike a
        # deploy, which refuses the folder).
        payload, out = self._run_both(
            {
                '20260101000000_a.sql': 'create table a();',
                '20260101000002_c.sql': 'create table c();',
            },
            [
                self._applied('20260101000000_a', 'create table a();'),
                self._applied('20260101000001_b', 'create table b();'),
            ],
        )
        drift = {
            r['id']: r.get('drift') for r in payload['data']['migrations']
        }
        self.assertEqual(
            drift,
            {
                '20260101000000_a': None,
                '20260101000001_b': 'missing_locally',
                '20260101000002_c': None,
            },
        )
        self.assertRegex(
            out, r'\n  20260101000001_b +applied, missing locally +T0\n'
        )
        self.assertIn(
            "  1 applied migration is missing locally, applied from another "
            "branch? Restore its file, or rebuild the database from the "
            "migration files with 'aws amplifygen3 local reset' (it deletes "
            "local data).\n",
            out,
        )
        self.assertIn(
            '  Apply the pending migrations locally:\n'
            '    aws amplifygen3 local migration apply\n',
            out,
        )
        self.assertNotIn('Fix the migrations flagged above', out)

    def test_a_crlf_file_matches_the_checksum_its_apply_recorded(self):
        # The apply reads each file as text, so CRLF line ends (a file saved
        # on Windows) reach the stack as LF, and the stack's checksum is of
        # that text. The list reads the file the same way, so the file is
        # not flagged as changed.
        sql = 'create table a();\ncreate table b();\n'
        with self._run_in() as d:
            mig = os.path.join(d, 'migrations')
            os.makedirs(mig)
            path = os.path.join(mig, '20260101000000_a.sql')
            with open(path, 'wb') as f:
                f.write(sql.replace('\n', '\r\n').encode('utf-8'))
            with (
                patch.object(
                    list_mod._config, 'load_config', return_value=_LOCAL
                ),
                patch.object(
                    list_mod,
                    '_get_remote_migrations',
                    return_value=[self._applied('20260101000000_a', sql)],
                ),
            ):
                payload = self._run_json()
        [row] = payload['data']['migrations']
        self.assertIsNone(row.get('drift'))

    def test_a_row_without_a_checksum_is_never_changed(self):
        # A ledger row that predates checksums reaches the CLI as '', which
        # the apply skips (unknown), so the list must not call it changed.
        payload, out = self._run_both(
            {
                '20260101000000_a.sql': 'create table a(); -- not what was hashed',
                '20260101000001_b.sql': 'create table b();',
            },
            [{'name': '20260101000000_a', 'applied_at': 'T0', 'checksum': ''}],
        )
        drift = {
            r['id']: r.get('drift') for r in payload['data']['migrations']
        }
        self.assertEqual(
            drift,
            {
                '20260101000000_a': None,
                '20260101000001_b': None,
            },
        )
        self.assertRegex(out, r'\n  20260101000000_a +applied +T0\n')
        self.assertIn('  Apply the pending migrations locally:\n', out)
        self.assertNotIn('file changed', out)

    def test_pending_order_is_by_file_name_as_the_local_apply_compares(self):
        # '_a-b.sql' sorts before '_a.sql' as a file name, the order the stack
        # checks a posted file against (a deployment, by id, would take it).
        payload, out = self._run_both(
            {
                '20260101000000_a.sql': 'create table a();',
                '20260101000000_a-b.sql': 'create table ab();',
            },
            [self._applied('20260101000000_a', 'create table a();')],
        )
        drift = {
            r['id']: r.get('drift') for r in payload['data']['migrations']
        }
        self.assertEqual(drift['20260101000000_a-b'], 'out_of_order')
        self.assertRegex(
            out, r'\n  20260101000000_a-b +pending, out of order\n'
        )
        # The rows list in the same order, so the flagged file shows ahead
        # of the applied one it sorts before.
        self.assertEqual(
            [r['id'] for r in payload['data']['migrations']],
            ['20260101000000_a-b', '20260101000000_a'],
        )
        self.assertLess(
            out.index('  20260101000000_a-b '),
            out.index('  20260101000000_a '),
        )

    def test_an_applied_file_edited_since_is_flagged_changed(self):
        # The stack's checksum is the one 'local migration apply' compares,
        # and refuses to run on (checksum_mismatch).
        payload, out = self._run_both(
            {
                '20260101000000_a.sql': 'create table a();\n-- edited\n',
                '20260101000001_b.sql': 'create table b();',
            },
            [self._applied('20260101000000_a', 'create table a();')],
        )
        drift = {
            r['id']: r.get('drift') for r in payload['data']['migrations']
        }
        self.assertEqual(
            drift,
            {
                '20260101000000_a': 'checksum_mismatch',
                '20260101000001_b': None,
            },
        )
        self.assertRegex(
            out, r'\n  20260101000000_a +applied, file changed +T0\n'
        )
        self.assertIn(
            "  1 applied migration changed since it was applied, so 'aws "
            "amplifygen3 local migration apply' refuses to run. Restore the "
            "applied SQL and put the change in a new migration, or rebuild "
            "the database from the migration files with 'aws amplifygen3 "
            "local reset' (it deletes local data).\n",
            out,
        )
        self.assertIn(
            '  Fix the migrations flagged above, then apply the pending '
            'migrations locally:\n    aws amplifygen3 local migration apply\n',
            out,
        )
        self.assertNotIn('  Apply the pending migrations locally:\n', out)

    def test_a_pending_file_before_the_newest_applied_is_flagged_out_of_order(
        self,
    ):
        payload, out = self._run_both(
            {
                '20251231000000_older.sql': 'create table o();',
                '20260101000000_a.sql': 'create table a();',
            },
            [self._applied('20260101000000_a', 'create table a();')],
        )
        drift = {
            r['id']: r.get('drift') for r in payload['data']['migrations']
        }
        self.assertEqual(
            drift,
            {
                '20251231000000_older': 'out_of_order',
                '20260101000000_a': None,
            },
        )
        self.assertEqual(payload['data']['pending'], ['20251231000000_older'])
        self.assertRegex(
            out, r'\n  20251231000000_older +pending, out of order\n'
        )
        self.assertIn(
            "  1 pending migration is out of order: it sorts before "
            "20260101000000_a, the newest applied migration, so 'aws "
            "amplifygen3 local migration apply' refuses it. Give it a "
            "timestamp later than 20260101000000, or rebuild the database "
            "from the migration files with 'aws amplifygen3 local reset' (it "
            "deletes local data).\n",
            out,
        )
        self.assertIn(
            '  Fix the migrations flagged above, then apply the pending '
            'migrations locally:\n    aws amplifygen3 local migration apply\n',
            out,
        )
        self.assertNotIn('  Apply the pending migrations locally:\n', out)

    def test_a_reset_row_is_not_a_missing_file(self):
        # 'local reset' applies its SQL under __reset_<stamp>__, which no
        # file has; nor does it set the order a new file must follow.
        payload, out = self._run_both(
            {'20260101000000_a.sql': 'create table a();'},
            [
                {
                    'name': '__reset_20260102000000__',
                    'applied_at': 'T0',
                    'checksum': 'x',
                }
            ],
        )
        drift = {
            r['id']: r.get('drift') for r in payload['data']['migrations']
        }
        self.assertEqual(
            drift,
            {
                '20260101000000_a': None,
                '__reset_20260102000000__': None,
            },
        )
        self.assertIn('  Apply the pending migrations locally:\n', out)

    def test_404_treated_as_nothing_applied(self):
        with self._run_in() as d:
            self._write_migrations(d, ['20260101000000_a.sql'])
            hdrs = __import__('email').message.Message()
            err = urllib.error.HTTPError('u', 404, 'nf', hdrs, io.BytesIO(b''))
            with (
                patch.object(
                    list_mod._config, 'load_config', return_value=_LOCAL
                ),
                patch.object(
                    list_mod, '_get_remote_migrations', side_effect=err
                ),
            ):
                payload = self._run_json()
            self.assertEqual(payload['data']['pending'], ['20260101000000_a'])
            self.assertEqual(payload['data']['applied'], [])

    def test_connection_error_surfaces(self):
        with self._run_in() as d:
            self._write_migrations(d, ['20260101000000_a.sql'])
            out = Output(json_mode=True)
            with (
                patch.object(
                    list_mod._config, 'load_config', return_value=_LOCAL
                ),
                patch.object(
                    list_mod,
                    '_get_remote_migrations',
                    side_effect=urllib.error.URLError('refused'),
                ),
            ):
                with self.assertRaises(LocalCommandExit) as ctx:
                    list_mod.cmd_migration_list(Args(), out)
            self.assertEqual(ctx.exception.code, 255)


if __name__ == '__main__':
    unittest.main()
