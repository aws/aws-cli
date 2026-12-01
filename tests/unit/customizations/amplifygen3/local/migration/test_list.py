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
import io
import json
import os
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

from awscli.customizations.amplifygen3.local.migration import list as list_mod
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)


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
        with self._run_in() as d:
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
