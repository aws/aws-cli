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
import tempfile
import io
import json
import os
import unittest
import urllib.error
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
import unittest.mock
from unittest.mock import patch

from awscli.customizations.amplifygen3.local.migration import (
    apply as apply_mod,
)
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)


def _http_error(code, content_type, body_bytes):
    """Build a urllib HTTPError whose .read()/.headers behave like a real one."""
    hdrs = Message()
    hdrs['content-type'] = content_type
    return urllib.error.HTTPError(
        'http://localhost:8443/mgmt/apply',
        code,
        'err',
        hdrs,
        io.BytesIO(body_bytes),
    )


# amplify_admin's connection, as the stack's gateway answers it.
_ADMIN_PARTS = {
    'host': 'localhost',
    'port': 55432,
    'user': 'amplify_admin',
    'database': 'amplify',
}


class _FakeResponse:
    """Minimal context-manager stand-in for a urlopen 200 response."""

    def __init__(self, body_bytes):
        self._body = body_bytes

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


class Args:
    def __init__(self, **kwargs):
        self.sql = kwargs.get('sql')
        self.migration_name = kwargs.get('migration_name')


class TestLocalApply(unittest.TestCase):
    def setUp(self):
        # JSON mode keeps output deterministic and off the TTY path.
        self.out = Output(json_mode=True)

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

    def test_no_local_stack_errors(self):
        with patch.object(apply_mod._config, 'load_config', return_value={}):
            with self.assertRaises(LocalCommandExit) as ctx:
                apply_mod.cmd_apply(Args(), self.out)
        self.assertEqual(ctx.exception.code, 253)

    def test_malformed_config_shapes_error_cleanly(self):
        # A non-dict top level, or an explicit "local": null, must yield the
        # structured "not_running" error rather than an AttributeError.
        for cfg in ([], {'local': None}, 'nope'):
            with patch.object(
                apply_mod._config, 'load_config', return_value=cfg
            ):
                with self.assertRaises(LocalCommandExit) as ctx:
                    apply_mod.cmd_apply(Args(), self.out)
                self.assertEqual(ctx.exception.code, 253)

    def test_the_result_block_lists_migrations_not_in_the_folder(self):
        # One name per line, and "-" when there is none: never a Python list.
        for not_in_folder, tail in (
            ([], ['    Not in folder: -']),
            (
                ['20261101000000_orders', '20261102000000_tags'],
                [
                    '    Not in folder: 20261101000000_orders',
                    '                   20261102000000_tags',
                ],
            ),
        ):
            with self.subTest(not_in_folder=not_in_folder):
                result = {
                    'applied': 1,
                    'skipped': 0,
                    'total': 1,
                    'not_in_folder': not_in_folder,
                }
                stdout = io.StringIO()
                with (
                    patch.object(
                        apply_mod, 'apply_pending', return_value=result
                    ),
                    patch.object(apply_mod, 'warn_security_findings'),
                    contextlib.redirect_stdout(stdout),
                ):
                    apply_mod._apply_files('http://x', Output(json_mode=False))
                self.assertEqual(
                    stdout.getvalue().splitlines(),
                    [
                        '\u2713 Applied 1 migration to local '
                        '(0 already up-to-date)',
                        '    Applied:       1',
                        '    Skipped:       0',
                        '    Total:         1',
                        *tail,
                    ],
                )

    def test_no_migrations_is_success(self):
        with self._run_in() as d:
            with patch.object(
                apply_mod._config,
                'load_config',
                return_value={
                    'project': {'name': 'demo'},
                    'local': {'endpoint': 'http://localhost:8443'},
                },
            ):
                # No migrations/ dir -> nothing to apply, no HTTP calls.
                apply_mod.cmd_apply(Args(), self.out)

    def test_applies_pending_and_skips_applied(self):
        with self._run_in() as d:
            mig = os.path.join(d, 'migrations')
            os.makedirs(mig)
            applied_sql = 'create table a();'
            with open(os.path.join(mig, '20260101000000_a.sql'), 'w') as f:
                f.write(applied_sql)
            with open(os.path.join(mig, '20260101000001_b.sql'), 'w') as f:
                f.write('create table b();')

            checksum_a = apply_mod._compute_checksum(applied_sql)
            posted = []
            with (
                patch.object(
                    apply_mod._config,
                    'load_config',
                    return_value={
                        'project': {'name': 'demo'},
                        'local': {'endpoint': 'http://localhost:8443'},
                    },
                ),
                patch.object(
                    apply_mod,
                    '_get_remote_migrations',
                    return_value=[
                        {'name': '20260101000000_a', 'checksum': checksum_a}
                    ],
                ),
                patch.object(
                    apply_mod,
                    '_post_apply',
                    side_effect=lambda url, sql, mid: posted.append(mid) or {},
                ),
            ):
                apply_mod.cmd_apply(Args(), self.out)
            # Only the un-applied migration b is posted; a is skipped.
            self.assertEqual(posted, ['20260101000001_b'])

    def _apply_with_lint(self, **target):
        """Apply one pending migration with the lint target faked; return the JSON result."""
        out = Output(json_mode=True, defer_warnings=True)
        fake_target = unittest.mock.MagicMock(**target)
        with self._run_in() as d:
            os.makedirs(os.path.join(d, 'migrations'))
            with open(
                os.path.join(d, 'migrations', '20260101000000_a.sql'), 'w'
            ) as f:
                f.write('create table a();')
            with (
                patch.object(
                    apply_mod._config,
                    'load_config',
                    return_value={
                        'project': {'name': 'demo'},
                        'local': {'endpoint': 'http://localhost:8443'},
                    },
                ),
                patch.object(
                    apply_mod, '_get_remote_migrations', return_value=[]
                ),
                patch.object(apply_mod, '_post_apply', return_value={}),
                patch.object(
                    apply_mod, 'LocalDbTarget', return_value=fake_target
                ),
                patch.object(
                    apply_mod._db,
                    'admin_connection',
                    return_value=(_ADMIN_PARTS, 'pw'),
                ),
                patch('sys.stdout', new_callable=io.StringIO) as stdout,
            ):
                apply_mod.cmd_apply(Args(), out)
        return json.loads(stdout.getvalue()), fake_target

    def test_the_security_lint_logs_in_as_amplify_admin(self):
        with (
            patch.object(apply_mod, 'LocalDbTarget') as target,
            patch.object(
                apply_mod._db,
                'admin_connection',
                return_value=(_ADMIN_PARTS, 'pw'),
            ),
            patch.object(
                apply_mod._config,
                'load_config',
                return_value={'project': {'name': 'demo'}},
            ),
            patch.object(
                apply_mod.db_commands_core,
                'security_lint_warnings',
                return_value=[],
            ),
        ):
            apply_mod.warn_security_findings(Output(json_mode=True))
        target.assert_called_once_with(
            apply_mod._db.StackConnection(
                'amplify_demo',
                'postgresql://amplify_admin@127.0.0.1:5432/amplify',
                'pw',
            )
        )

    def _findings_printed(self, findings, json_mode):
        stdout = io.StringIO()
        config = {'project': {'name': 'demo'}}
        with (
            patch.object(apply_mod, 'LocalDbTarget'),
            patch.object(
                apply_mod._db,
                'admin_connection',
                return_value=(_ADMIN_PARTS, 'pw'),
            ),
            patch.object(
                apply_mod._config, 'load_config', return_value=config
            ),
            patch.object(
                apply_mod.db_commands_core,
                'security_lint_warnings',
                return_value=findings,
            ),
            patch('sys.stdout', stdout),
        ):
            apply_mod.warn_security_findings(Output(json_mode=json_mode))
        return stdout.getvalue().splitlines()

    def test_a_terminal_does_not_say_warning_twice(self):
        lines = self._findings_printed(
            [
                'warning no_api_grant public.notes: no grant',
                'error rls_disabled_in_public public.t: anon',
            ],
            json_mode=False,
        )
        self.assertEqual(
            lines,
            [
                'Warning: no_api_grant public.notes: no grant',
                # Another level stays, so an error-level finding still says so.
                'Warning: error rls_disabled_in_public public.t: anon',
            ],
        )

    def test_json_keeps_the_finding_text(self):
        finding = 'warning no_api_grant public.notes: no grant'
        lines = self._findings_printed([finding], json_mode=True)
        self.assertEqual(
            [json.loads(line) for line in lines],
            [{'ok': True, 'warning': finding}],
        )

    def test_an_image_without_the_route_only_skips_the_lint(self):
        out = Output(json_mode=True, defer_warnings=True)

        def too_old(config):
            raise apply_mod._db.LocalConnectionError(
                'image_too_old', 'older than this CLI', 'rebuild'
            )

        with (
            patch.object(
                apply_mod._db, 'admin_connection', side_effect=too_old
            ),
            patch.object(
                apply_mod._config,
                'load_config',
                return_value={'project': {'name': 'demo'}},
            ),
        ):
            apply_mod.warn_security_findings(out)
        self.assertEqual(
            out._warnings,
            [
                'Security lint NOT run: row level security on the migrated tables '
                'was not checked.\n'
                '  Why: older than this CLI.\n'
                '  Run it: aws amplifygen3 local db lint'
            ],
        )

    def test_apply_warns_with_the_security_lint(self):
        csv = (
            'schema,object,line,level,lint,message\n'
            'public,open_t,,error,rls_disabled_in_public,anon can access the table\n'
            'public,gaps,,info,rls_enabled_no_policy,no policy\n'
        )
        result, target = self._apply_with_lint(
            **{'run_sql_csv.return_value': csv}
        )
        self.assertTrue(result['ok'])
        self.assertEqual(result['data']['applied'], 1)
        # Same lint and minimum level as a bare `db lint`: info is left out.
        self.assertEqual(
            result['warnings'],
            [
                'error rls_disabled_in_public public.open_t: anon can access the table'
            ],
        )
        self.assertIn(
            "'rls_disabled_in_public'", target.run_sql_csv.call_args[0][0]
        )

    def test_apply_succeeds_when_the_security_lint_cannot_run(self):
        result, _ = self._apply_with_lint(
            **{'run_sql_csv.side_effect': RuntimeError('docker: not found')},
        )
        self.assertTrue(result['ok'])
        self.assertEqual(
            result['warnings'],
            [
                'Security lint NOT run: row level security on the migrated tables '
                'was not checked.\n'
                '  Why: docker: not found.\n'
                '  Run it: aws amplifygen3 local db lint'
            ],
        )

    def test_checksum_mismatch_errors(self):
        with self._run_in() as d:
            mig = os.path.join(d, 'migrations')
            os.makedirs(mig)
            with open(os.path.join(mig, '20260101000000_a.sql'), 'w') as f:
                f.write('create table a();')
            with (
                patch.object(
                    apply_mod._config,
                    'load_config',
                    return_value={
                        'project': {'name': 'demo'},
                        'local': {'endpoint': 'http://localhost:8443'},
                    },
                ),
                patch.object(
                    apply_mod,
                    '_get_remote_migrations',
                    return_value=[
                        {'name': '20260101000000_a', 'checksum': 'deadbeef'}
                    ],
                ),
            ):
                with self.assertRaises(LocalCommandExit) as ctx:
                    apply_mod.cmd_apply(Args(), self.out)
            self.assertEqual(ctx.exception.code, 255)

    def test_inline_sql_requires_migration_name(self):
        with self._run_in() as d:
            with patch.object(
                apply_mod._config,
                'load_config',
                return_value={
                    'project': {'name': 'demo'},
                    'local': {'endpoint': 'http://localhost:8443'},
                },
            ):
                with self.assertRaises(LocalCommandExit):
                    apply_mod.cmd_apply(Args(sql='select 1;'), self.out)

    def test_inline_sql_writes_migration_and_applies(self):
        with self._run_in() as d:
            posted = []
            with (
                patch.object(
                    apply_mod._config,
                    'load_config',
                    return_value={
                        'project': {'name': 'demo'},
                        'local': {'endpoint': 'http://localhost:8443'},
                    },
                ),
                patch.object(
                    apply_mod,
                    '_get_remote_migrations',
                    return_value=[],
                ),
                patch.object(
                    apply_mod,
                    '_post_apply',
                    side_effect=lambda url, sql, mid: (
                        posted.append((mid, sql)) or {}
                    ),
                ),
            ):
                apply_mod.cmd_apply(
                    Args(sql='select 1;', migration_name='Add Orders'),
                    self.out,
                )
            files = os.listdir(os.path.join(d, 'migrations'))
            self.assertEqual(len(files), 1)
            self.assertTrue(files[0].endswith('_add_orders.sql'))
            self.assertEqual(len(posted), 1)
            self.assertEqual(posted[0][1], 'select 1;')

    def test_inline_sql_file_sorts_after_existing_files(self):
        with self._run_in() as d:
            mig = os.path.join(d, 'migrations')
            os.makedirs(mig)
            with open(os.path.join(mig, '20991231235959_later.sql'), 'w') as f:
                f.write('select 2;')
            posted = []
            with (
                patch.object(
                    apply_mod._config,
                    'load_config',
                    return_value={
                        'project': {'name': 'demo'},
                        'local': {'endpoint': 'http://localhost:8443'},
                    },
                ),
                patch.object(
                    apply_mod,
                    '_get_remote_migrations',
                    return_value=[],
                ),
                patch.object(
                    apply_mod,
                    '_post_apply',
                    side_effect=lambda url, sql, mid: posted.append(mid) or {},
                ),
            ):
                apply_mod.cmd_apply(
                    Args(sql='select 1;', migration_name='Add Orders'),
                    self.out,
                )
            self.assertEqual(
                posted, ['20991231235959_later', '21000101000000_add_orders']
            )

    def test_bad_migration_name_errors(self):
        with self._run_in() as d:
            mig = os.path.join(d, 'migrations')
            os.makedirs(mig)
            with open(os.path.join(mig, 'not_timestamped.sql'), 'w') as f:
                f.write('select 1;')
            with patch.object(
                apply_mod._config,
                'load_config',
                return_value={
                    'project': {'name': 'demo'},
                    'local': {'endpoint': 'http://localhost:8443'},
                },
            ):
                with self.assertRaises(LocalCommandExit):
                    apply_mod.cmd_apply(Args(), self.out)

    def test_inline_sql_rejects_name_without_alphanumerics(self):
        with self._run_in() as d:
            with patch.object(
                apply_mod._config,
                'load_config',
                return_value={
                    'project': {'name': 'demo'},
                    'local': {'endpoint': 'http://localhost:8443'},
                },
            ):
                with self.assertRaises(LocalCommandExit):
                    apply_mod.cmd_apply(
                        Args(sql='select 1;', migration_name='---'), self.out
                    )
            # Nothing should have been written for an unusable name.
            self.assertFalse(os.path.exists(os.path.join(d, 'migrations')))

    def _run_apply_with_post_error(self, http_error):
        """Drive a real _post_apply call whose HTTP transport raises http_error.

        Sets up one pending migration and lets the actual _post_apply run (only
        the underlying urlopen is mocked), so the HTTPError body-parse guard is
        exercised end to end.
        """
        with self._run_in() as d:
            mig = os.path.join(d, 'migrations')
            os.makedirs(mig)
            with open(os.path.join(mig, '20260101000000_a.sql'), 'w') as f:
                f.write('create table a();')
            with (
                patch.object(
                    apply_mod._config,
                    'load_config',
                    return_value={
                        'project': {'name': 'demo'},
                        'local': {'endpoint': 'http://localhost:8443'},
                    },
                ),
                patch.object(
                    apply_mod,
                    '_get_remote_migrations',
                    return_value=[],
                ),
                patch('urllib.request.urlopen', side_effect=http_error),
            ):
                with self.assertRaises(LocalCommandExit) as ctx:
                    apply_mod.cmd_apply(Args(), self.out)
            self.assertEqual(ctx.exception.code, 255)

    def test_post_apply_empty_json_body_routes_to_error(self):
        # Empty body with a JSON content-type: json.loads raises -> guard -> error.
        self._run_apply_with_post_error(
            _http_error(500, 'application/json', b'')
        )

    def test_post_apply_non_dict_json_body_routes_to_error(self):
        # Valid JSON that is not an object (a string): body.get must not blow up.
        self._run_apply_with_post_error(
            _http_error(500, 'application/json', b'"boom"')
        )

    def test_migration_file_read_as_utf8(self):
        # A UTF-8 migration file must round-trip verbatim (not via the locale
        # encoding), so its checksum matches the server's.
        sql = 'create table t (name text); -- 日本語 ─\n'
        with self._run_in() as d:
            mig = os.path.join(d, 'migrations')
            os.makedirs(mig)
            with open(
                os.path.join(mig, '20260101000000_a.sql'),
                'w',
                encoding='utf-8',
            ) as f:
                f.write(sql)
            posted = []
            with (
                patch.object(
                    apply_mod._config,
                    'load_config',
                    return_value={
                        'project': {'name': 'demo'},
                        'local': {'endpoint': 'http://localhost:8443'},
                    },
                ),
                patch.object(
                    apply_mod,
                    '_get_remote_migrations',
                    return_value=[],
                ),
                patch.object(
                    apply_mod,
                    '_post_apply',
                    side_effect=lambda u, s, m: posted.append(s) or {},
                ),
            ):
                apply_mod.cmd_apply(Args(), self.out)
            self.assertEqual(posted, [sql])

    def test_inline_write_oserror_routes_to_error(self):
        with self._run_in() as d:
            with (
                patch.object(
                    apply_mod._config,
                    'load_config',
                    return_value={
                        'project': {'name': 'demo'},
                        'local': {'endpoint': 'http://localhost:8443'},
                    },
                ),
                patch(
                    'pathlib.Path.open',
                    side_effect=OSError('disk full'),
                ),
            ):
                with self.assertRaises(LocalCommandExit) as ctx:
                    apply_mod.cmd_apply(
                        Args(sql='select 1;', migration_name='add orders'),
                        self.out,
                    )
            self.assertEqual(ctx.exception.code, 255)

    def test_read_oserror_routes_to_error(self):
        with self._run_in() as d:
            with (
                patch.object(
                    apply_mod._config,
                    'load_config',
                    return_value={
                        'project': {'name': 'demo'},
                        'local': {'endpoint': 'http://localhost:8443'},
                    },
                ),
                patch.object(
                    apply_mod,
                    '_read_local_migrations',
                    side_effect=OSError('permission denied'),
                ),
            ):
                with self.assertRaises(LocalCommandExit) as ctx:
                    apply_mod.cmd_apply(Args(), self.out)
            self.assertEqual(
                ctx.exception.code, 253
            )  # an unreadable migrations/ is the project's

    def _run_apply_with_ok_body(self, path, body_bytes):
        """One pending migration; the given urlopen target returns body_bytes."""
        with self._run_in() as d:
            mig = os.path.join(d, 'migrations')
            os.makedirs(mig)
            with open(os.path.join(mig, '20260101000000_a.sql'), 'w') as f:
                f.write('create table a();')
            patches = [
                patch.object(
                    apply_mod._config,
                    'load_config',
                    return_value={
                        'project': {'name': 'demo'},
                        'local': {'endpoint': 'http://localhost:8443'},
                    },
                ),
                patch(
                    'urllib.request.urlopen',
                    return_value=_FakeResponse(body_bytes),
                ),
            ]
            for p in patches:
                p.start()
                self.addCleanup(p.stop)
            with self.assertRaises(LocalCommandExit) as ctx:
                apply_mod.cmd_apply(Args(), self.out)
            self.assertEqual(ctx.exception.code, 255)

    def test_get_migrations_malformed_json_routes_to_error(self):
        # First urlopen (GET /mgmt/migrations) returns a 200 with a broken body.
        self._run_apply_with_ok_body('migrations', b'not json{')

    def test_get_migrations_wrong_shape_routes_to_error(self):
        # Valid JSON of the wrong shape (an object, not a list of dicts) must not
        # raise a raw TypeError/KeyError from the remote_by_name comprehension.
        self._run_apply_with_ok_body('migrations', b'{"oops": true}')

    def test_get_migrations_non_string_checksum_routes_to_error(self):
        # A numeric checksum would break the [:12] slice in the mismatch path;
        # it must be rejected as an unexpected shape instead.
        self._run_apply_with_ok_body(
            'migrations', b'[{"name": "20260101000000_a", "checksum": 123}]'
        )

    def test_post_apply_malformed_json_success_body_routes_to_error(self):
        # GET succeeds (mocked), so the real _post_apply is what hits the broken
        # 200 body -- proving its success-path json.loads is guarded too.
        with self._run_in() as d:
            mig = os.path.join(d, 'migrations')
            os.makedirs(mig)
            with open(os.path.join(mig, '20260101000000_a.sql'), 'w') as f:
                f.write('create table a();')
            with (
                patch.object(
                    apply_mod._config,
                    'load_config',
                    return_value={
                        'project': {'name': 'demo'},
                        'local': {'endpoint': 'http://localhost:8443'},
                    },
                ),
                patch.object(
                    apply_mod,
                    '_get_remote_migrations',
                    return_value=[],
                ),
                patch(
                    'urllib.request.urlopen', return_value=_FakeResponse(b'')
                ),
            ):
                with self.assertRaises(LocalCommandExit) as ctx:
                    apply_mod.cmd_apply(Args(), self.out)
            self.assertEqual(ctx.exception.code, 255)


class TestPendingMigrations(unittest.TestCase):
    """pending_migrations/apply_pending raise MigrationError rather than printing."""

    def _in_tmp_with(self, files):
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        os.chdir(tmp.name)
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, cwd)
        os.mkdir('migrations')
        for name, sql in files.items():
            with open(
                os.path.join('migrations', name), 'w', encoding='utf-8'
            ) as f:
                f.write(sql)

    def test_diff_returns_only_unapplied(self):
        self._in_tmp_with(
            {'20260101000000_a.sql': 'A', '20260102000000_b.sql': 'B'}
        )
        remote = [
            {
                'name': '20260101000000_a',
                'checksum': apply_mod._compute_checksum('A'),
            }
        ]
        with patch.object(
            apply_mod, '_get_remote_migrations', return_value=remote
        ):
            local, pending = apply_mod.pending_migrations('http://x')
        self.assertEqual(len(local), 2)
        self.assertEqual([n for n, _ in pending], ['20260102000000_b.sql'])

    def test_checksum_mismatch_raises(self):
        self._in_tmp_with({'20260101000000_a.sql': 'A2'})
        remote = [
            {
                'name': '20260101000000_a',
                'checksum': apply_mod._compute_checksum('A'),
            }
        ]
        with patch.object(
            apply_mod, '_get_remote_migrations', return_value=remote
        ):
            with self.assertRaises(apply_mod.MigrationError) as ctx:
                apply_mod.pending_migrations('http://x')
        self.assertEqual(ctx.exception.kind, 'checksum_mismatch')

    def test_apply_pending_posts_in_order(self):
        self._in_tmp_with(
            {'20260102000000_b.sql': 'B', '20260101000000_a.sql': 'A'}
        )
        with (
            patch.object(apply_mod, '_get_remote_migrations', return_value=[]),
            patch.object(apply_mod, '_post_apply', return_value={}) as post,
        ):
            result = apply_mod.apply_pending('http://x')
        self.assertEqual(
            result,
            {'applied': 2, 'skipped': 0, 'total': 2, 'not_in_folder': []},
        )
        self.assertEqual(
            [c.args[2] for c in post.call_args_list],
            ['20260101000000_a', '20260102000000_b'],
        )

    def test_apply_pending_names_applied_migrations_no_file_holds(self):
        # A branch switch in one checkout: the stack keeps the other branch's migration.
        self._in_tmp_with({'20260101000000_a.sql': 'A'})
        remote = self._applied('20260101000000_a.sql') + [
            {'name': '20260105000000_other_branch', 'checksum': 'c'}
        ]
        with (
            patch.object(
                apply_mod, '_get_remote_migrations', return_value=remote
            ),
            patch.object(apply_mod, '_post_apply', return_value={}),
        ):
            result = apply_mod.apply_pending('http://x')
        self.assertEqual(
            result.get('not_in_folder'), ['20260105000000_other_branch']
        )

    def test_a_reset_or_gateway_ledger_row_is_no_other_branchs_migration(self):
        # `local reset` records its own `__reset_<UTC stamp>__` row, and the gateway a
        # `mig-<secs>` row, for SQL no file holds: neither is a branch's migration.
        self._in_tmp_with({'20260101000000_a.sql': 'A'})
        remote = self._applied('20260101000000_a.sql') + [
            {'name': '__reset_20261119120000__', 'checksum': 'c'},
            {'name': 'mig-1763550000', 'checksum': 'd'},
        ]
        with (
            patch.object(
                apply_mod, '_get_remote_migrations', return_value=remote
            ),
            patch.object(apply_mod, '_post_apply', return_value={}),
        ):
            result = apply_mod.apply_pending('http://x')
        self.assertEqual(result.get('not_in_folder'), [])

    def test_an_empty_migrations_folder_still_names_what_the_stack_applied(
        self,
    ):
        # A switch to a branch with no migration files leaves the other branch's schema.
        for make_dir in (True, False):
            with self.subTest(migrations_dir=make_dir):
                self._in_tmp_with({})
                if not make_dir:
                    os.rmdir('migrations')
                remote = [
                    {'name': '20261101000000_orders', 'checksum': 'c'},
                    {'name': '__reset_20261119120000__', 'checksum': 'd'},
                ]
                with (
                    patch.object(
                        apply_mod,
                        '_get_remote_migrations',
                        return_value=remote,
                    ),
                    patch.object(apply_mod, '_post_apply') as post,
                ):
                    result = apply_mod.apply_pending('http://x')
                self.assertEqual(
                    result,
                    {
                        'applied': 0,
                        'skipped': 0,
                        'total': 0,
                        'not_in_folder': ['20261101000000_orders'],
                    },
                )
                post.assert_not_called()

    def test_an_empty_migrations_folder_and_a_stack_that_cannot_say_is_no_failure(
        self,
    ):
        # With no file to apply, a stack that cannot list its migrations fails nothing:
        # `run` and `migration apply` only lose the warning.
        self._in_tmp_with({})
        failures = [
            urllib.error.HTTPError(
                'http://x/mgmt/migrations', 404, 'Not Found', {}, None
            ),
            urllib.error.HTTPError(
                'http://x/mgmt/migrations', 500, 'Error', {}, None
            ),
            urllib.error.URLError('refused'),
            ValueError('malformed'),
        ]
        for failure in failures:
            with self.subTest(failure=failure):
                with patch.object(
                    apply_mod, '_get_remote_migrations', side_effect=failure
                ):
                    result = apply_mod.apply_pending('http://x')
                self.assertEqual(
                    result,
                    {
                        'applied': 0,
                        'skipped': 0,
                        'total': 0,
                        'not_in_folder': [],
                    },
                )
        with patch.object(
            apply_mod, '_get_remote_migrations', return_value={'not': 'a list'}
        ):
            self.assertEqual(
                apply_mod.apply_pending('http://x')['not_in_folder'], []
            )

    def test_counting_pending_with_no_migration_file_does_not_ask_the_stack(
        self,
    ):
        # `run --skip-migrations` only counts: with no file there is nothing to count.
        self._in_tmp_with({})
        with patch.object(apply_mod, '_get_remote_migrations') as remote:
            self.assertEqual(
                apply_mod.pending_migrations('http://x'), ([], [])
            )
        remote.assert_not_called()

    def _applied(self, *names):
        """The /mgmt/migrations rows for files already applied with their current SQL."""
        rows = []
        for name in names:
            with open(os.path.join('migrations', name), encoding='utf-8') as f:
                rows.append(
                    {
                        'name': name.removesuffix('.sql'),
                        'checksum': apply_mod._compute_checksum(f.read()),
                    }
                )
        return rows

    def _apply_failing(self, remote, post_error):
        """apply_pending against ``remote`` whose real _post_apply raises ``post_error``."""
        with (
            patch.object(
                apply_mod, '_get_remote_migrations', return_value=remote
            ),
            patch('urllib.request.urlopen', side_effect=post_error),
        ):
            with self.assertRaises(apply_mod.MigrationError) as ctx:
                apply_mod.apply_pending('http://x')
        return ctx.exception

    # The backend's text for a pending file that sorts before an applied one, as the local
    # /mgmt/apply returns it with a 409.
    OUT_OF_ORDER = (
        "migration '20261030170532_add_likes' is out of order: it comes before the "
        "already-applied migration '20261030170532_add_tags', and a new migration must come "
        "after every applied one. Give it a timestamp later than 20261030170532. Rename only a "
        "file no other branch has applied: a branch that applied it under its old name "
        "refuses the rename."
    )

    def test_out_of_order_refusal_has_its_own_kind_and_the_backends_message(
        self,
    ):
        self._in_tmp_with(
            {
                '20261030160000_create_notes.sql': 'N',
                '20261030170532_add_likes.sql': 'L',
                '20261030170532_add_tags.sql': 'T',
            }
        )
        body = json.dumps({'error': self.OUT_OF_ORDER}).encode()
        err = self._apply_failing(
            self._applied(
                '20261030160000_create_notes.sql',
                '20261030170532_add_tags.sql',
            ),
            _http_error(409, 'application/json', body),
        )
        self.assertEqual(err.kind, 'out_of_order')
        self.assertEqual(err.message, self.OUT_OF_ORDER)
        # The local fix the shared message leaves out: keep the name, rebuild in name order.
        self.assertEqual(
            err.resolution,
            "Failed on migration '20261030170532_add_likes.sql'. "
            "Applied so far: 2 of 3 migration files (0 by this run). "
            "Nothing from it was applied. Rename it as the message says and run 'aws "
            "amplifygen3 local migration apply' again, or, to keep its name (another "
            "branch or the cloud applied it), rebuild the local database from the files "
            "in name order with 'aws amplifygen3 local reset', which deletes its data.",
        )

    def test_other_conflict_is_a_migration_conflict(self):
        self._in_tmp_with({'20260101000000_a.sql': 'A'})
        message = "migration '20260101000000_a' already applied with a different checksum"
        err = self._apply_failing(
            [],
            _http_error(
                409,
                'application/json',
                json.dumps({'error': message}).encode(),
            ),
        )
        self.assertEqual(err.kind, 'migration_conflict')
        self.assertEqual(err.message, message)
        self.assertNotIn('local reset', err.resolution)

    def test_conflict_without_a_text_error_falls_back_to_the_http_error(self):
        # A 409 whose "error" is not text must still be a MigrationError, not a TypeError.
        self._in_tmp_with({'20260101000000_a.sql': 'A'})
        for body in (
            b'{"error": null}',
            b'{"error": {"code": 1}}',
            b'{"error": 7}',
        ):
            err = self._apply_failing(
                [], _http_error(409, 'application/json', body)
            )
            self.assertEqual(err.kind, 'migration_conflict')
            self.assertIn('409', err.message)

    def test_failure_count_includes_files_applied_by_earlier_runs(self):
        # A fresh stack after `local run` applied the first file: the failure on the
        # second must not read "0 applied".
        self._in_tmp_with(
            {
                '20261030160000_create_notes.sql': 'N',
                '20261030170532_add_likes.sql': 'L',
                '20261030170532_add_tags.sql': 'T',
            }
        )
        body = json.dumps(
            {'error': 'DDL failed: relation "public.tags" does not exist'}
        )
        err = self._apply_failing(
            self._applied('20261030160000_create_notes.sql'),
            _http_error(400, 'application/json', body.encode()),
        )
        self.assertEqual(err.kind, 'http_400')
        self.assertEqual(
            err.resolution,
            "Failed on migration '20261030170532_add_likes.sql'. "
            "Applied so far: 1 of 3 migration files (0 by this run).",
        )
        # `local run` names the failing file from this, and quotes the DDL error.
        self.assertEqual(err.migration, '20261030170532_add_likes.sql')
        self.assertEqual(
            err.message, 'DDL failed: relation "public.tags" does not exist'
        )

    def test_failure_names_the_line_and_statement_the_stack_reports(self):
        # The stack answers a failed migration's SQL with where Postgres pointed.
        self._in_tmp_with({'20261102000000_order.sql': 'A'})
        body = json.dumps(
            {
                'error': 'DDL failed: relation "public.b" does not exist',
                'line': 4,
                'statement': 'using (exists (select 1 from public.b));',
                'sqlstate': '42P01',
            }
        )
        err = self._apply_failing(
            [], _http_error(400, 'application/json', body.encode())
        )
        self.assertEqual(
            (err.line, err.statement),
            (4, 'using (exists (select 1 from public.b));'),
        )
        self.assertEqual(
            err.resolution,
            "Failed on migration '20261102000000_order.sql' at line 4: "
            "using (exists (select 1 from public.b));. "
            "Applied so far: 0 of 1 migration files (0 by this run).",
        )

    def test_a_line_without_a_statement_still_names_the_line(self):
        self._in_tmp_with({'20261102000000_order.sql': 'A'})
        body = json.dumps({'error': 'DDL failed: boom', 'line': 2})
        err = self._apply_failing(
            [], _http_error(400, 'application/json', body.encode())
        )
        self.assertEqual((err.line, err.statement), (2, None))
        self.assertTrue(
            err.resolution.startswith(
                "Failed on migration '20261102000000_order.sql' at line 2. "
            )
        )

    def test_a_malformed_location_is_left_out(self):
        # The stack may send neither; a value of the wrong type is not shown.
        self._in_tmp_with({'20261102000000_order.sql': 'A'})
        for extra in (
            {},
            {'line': '3', 'statement': 7},
            {'line': True, 'statement': '  '},
            {'line': 0},
            {'line': -1, 'statement': None},
        ):
            with self.subTest(extra=extra):
                body = json.dumps({'error': 'DDL failed: boom', **extra})
                err = self._apply_failing(
                    [], _http_error(400, 'application/json', body.encode())
                )
                self.assertEqual((err.line, err.statement), (None, None))
                self.assertTrue(
                    err.resolution.startswith(
                        "Failed on migration '20261102000000_order.sql'. "
                    ),
                    err.resolution,
                )

    def test_failure_count_includes_this_runs_applies(self):
        self._in_tmp_with(
            {
                '20260101000000_a.sql': 'A',
                '20260102000000_b.sql': 'B',
                '20260103000000_c.sql': 'C',
            }
        )
        posted = []

        def post(url, sql, mid):
            posted.append(mid)
            if mid == '20260103000000_c':
                raise urllib.error.URLError('connection refused')
            return {}

        with (
            patch.object(
                apply_mod,
                '_get_remote_migrations',
                return_value=self._applied('20260101000000_a.sql'),
            ),
            patch.object(apply_mod, '_post_apply', side_effect=post),
        ):
            with self.assertRaises(apply_mod.MigrationError) as ctx:
                apply_mod.apply_pending('http://x')
        self.assertEqual(posted, ['20260102000000_b', '20260103000000_c'])
        self.assertEqual(
            ctx.exception.resolution,
            "Failed on migration '20260103000000_c.sql'. "
            "Applied so far: 2 of 3 migration files (1 by this run). "
            f"{apply_mod._config.LOCAL_STATUS_HINT}.",
        )

    def test_unreadable_success_reply_counts_and_says_how_to_check(self):
        self._in_tmp_with(
            {'20260101000000_a.sql': 'A', '20260102000000_b.sql': 'B'}
        )
        with (
            patch.object(
                apply_mod,
                '_get_remote_migrations',
                return_value=self._applied('20260101000000_a.sql'),
            ),
            patch(
                'urllib.request.urlopen',
                return_value=_FakeResponse(b'not json{'),
            ),
        ):
            with self.assertRaises(apply_mod.MigrationError) as ctx:
                apply_mod.apply_pending('http://x')
        self.assertEqual(ctx.exception.kind, 'apply_error')
        self.assertEqual(
            ctx.exception.resolution,
            "'20260102000000_b.sql' may have applied, which the count leaves out; check "
            "with 'aws amplifygen3 local migration list'. "
            "Applied so far: 1 of 2 migration files (0 by this run).",
        )


class TestNewMigrationStamp(unittest.TestCase):
    """A new migration's stamp sorts after every migration file already in the directory."""

    NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

    def _stamp_with(self, *names):
        with tempfile.TemporaryDirectory() as d:
            for name in names:
                with open(os.path.join(d, name), 'w') as f:
                    f.write('')
            return apply_mod.new_migration_stamp(Path(d), self.NOW)

    def test_empty_or_missing_directory_takes_the_current_second(self):
        self.assertEqual(self._stamp_with(), '20260102030405')
        self.assertEqual(
            apply_mod.new_migration_stamp(Path('does-not-exist'), self.NOW),
            '20260102030405',
        )

    def test_an_earlier_file_leaves_the_current_second(self):
        self.assertEqual(
            self._stamp_with('20260102030404_a.sql'), '20260102030405'
        )

    def test_a_taken_second_moves_to_the_next(self):
        self.assertEqual(
            self._stamp_with('20260102030405_a.sql'), '20260102030406'
        )

    def test_a_later_file_moves_past_it(self):
        # A merged file stamped by a clock ahead of this one.
        self.assertEqual(
            self._stamp_with('20260102030404_a.sql', '20260102235959_b.sql'),
            '20260103000000',
        )

    def test_files_off_the_naming_convention_are_ignored(self):
        self.assertEqual(
            self._stamp_with(
                '99999999999999.sql', 'notes.txt', '20991231000000_x.txt'
            ),
            '20260102030405',
        )

    def test_a_stamp_that_is_not_a_time_still_moves_past_it(self):
        self.assertEqual(
            self._stamp_with('20269999999999_a.sql'), '20270000000000'
        )

    def test_no_stamp_after_the_largest_raises(self):
        with self.assertRaises(ValueError):
            self._stamp_with('99999999999999_a.sql')


class TestLocalApplyHelp(unittest.TestCase):
    def test_help_names_the_command_that_changes_a_cloud_database(self):
        text = ' '.join(apply_mod.LocalApplyCommand.DESCRIPTION.split())
        self.assertIn(
            'to change a cloud database, use ``aws amplifygen3 deploy``.', text
        )
        self.assertNotIn('endpoint-backed', text)


if __name__ == '__main__':
    unittest.main()
