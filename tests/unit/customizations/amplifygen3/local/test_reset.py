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
import re
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

from awscli.customizations.amplifygen3.error_kinds import exit_code_for_kind
from awscli.customizations.amplifygen3.local import _shared
from awscli.customizations.amplifygen3.local import reset as reset_mod
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)
from awscli.customizations.amplifygen3.output import format_next_steps


_RUNNING = {
    'project': {'name': 'demo'},
    'local': {'endpoint': 'http://localhost:8443'},
}


class Args:
    def __init__(self, yes=True, seed=False):
        self.yes = yes
        self.seed = seed


class TestLocalReset(unittest.TestCase):
    def setUp(self):
        self.out = Output(json_mode=True)
        # The reset reads the migration ledger back after its SQL. Default it to
        # empty (the reset cleared it) so a test that is not about the ledger
        # does not reach the network; the ledger tests patch it themselves.
        patcher = patch.object(
            reset_mod._apply, '_get_remote_migrations', return_value=[]
        )
        patcher.start()
        self.addCleanup(patcher.stop)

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

    def test_not_initialized_errors(self):
        with patch.object(reset_mod, 'load_config', return_value={}):
            with self.assertRaises(LocalCommandExit) as ctx:
                reset_mod.cmd_reset(Args(), self.out)
        self.assertEqual(ctx.exception.code, 253)

    def test_not_running_errors(self):
        with (
            patch.object(reset_mod, 'load_config', return_value=_RUNNING),
            patch.object(reset_mod, 'container_running', return_value=False),
        ):
            with self.assertRaises(LocalCommandExit) as ctx:
                reset_mod.cmd_reset(Args(), self.out)
        self.assertEqual(ctx.exception.code, 253)

    def test_confirmation_required_without_yes(self):
        # yes=False off a terminal -> confirmation_required, exit 252 (a
        # parameter the command needs), as the cloud delete commands do.
        with (
            patch.object(reset_mod, 'load_config', return_value=_RUNNING),
            patch.object(reset_mod, 'container_running', return_value=True),
        ):
            with self.assertRaises(LocalCommandExit) as ctx:
                reset_mod.cmd_reset(Args(yes=False), self.out)
        self.assertEqual(ctx.exception.code, 252)

    def test_confirmation_command_keeps_seed(self):
        # The rerun-with---yes command must still re-seed, or the user
        # (or agent) that follows it silently loses the seed data.
        stderr = io.StringIO()
        with (
            patch.object(reset_mod, 'load_config', return_value=_RUNNING),
            patch.object(reset_mod, 'container_running', return_value=True),
            contextlib.redirect_stderr(stderr),
        ):
            with self.assertRaises(LocalCommandExit):
                reset_mod.cmd_reset(Args(yes=False, seed=True), self.out)
        error = json.loads(stderr.getvalue().strip().splitlines()[-1])['error']
        self.assertEqual(
            error['resolution'],
            "Run 'aws amplifygen3 local reset --seed --yes' to confirm",
        )

    def test_resets_and_replays_migrations(self):
        with self._run_in() as d:
            self._write_migrations(
                d, ['20260101000000_a.sql', '20260101000001_b.sql']
            )
            applied = []
            with (
                patch.object(reset_mod, 'load_config', return_value=_RUNNING),
                patch.object(
                    reset_mod, 'container_running', return_value=True
                ),
                patch.object(
                    reset_mod, 'clear_mailpit_messages'
                ) as clear_mail,
                patch.object(
                    reset_mod._apply,
                    '_post_apply',
                    side_effect=lambda url, sql, mid: (
                        applied.append(mid) or {}
                    ),
                ),
            ):
                reset_mod.cmd_reset(Args(), self.out)
            clear_mail.assert_called_once_with('demo')
            # First apply is the reset SQL (synthetic __reset_...__ id), then each
            # migration id in order.
            self.assertEqual(len(applied), 3)
            self.assertTrue(applied[0].startswith('__reset_'))
            self.assertEqual(
                applied[1:], ['20260101000000_a', '20260101000001_b']
            )

    def _reset_with_ledger(self, ledger, post_apply=None):
        """Run a reset whose ledger read returns ``ledger`` (or raises it).

        Returns the posted migration ids and the JSON error, if the command
        raised one.
        """
        posted = []
        stderr = io.StringIO()
        ledger_patch = (
            patch.object(
                reset_mod._apply, '_get_remote_migrations', side_effect=ledger
            )
            if isinstance(ledger, BaseException)
            else patch.object(
                reset_mod._apply, '_get_remote_migrations', return_value=ledger
            )
        )
        with self._run_in() as d:
            self._write_migrations(d, ['20260101000000_a.sql'])
            with (
                patch.object(reset_mod, 'load_config', return_value=_RUNNING),
                patch.object(
                    reset_mod, 'container_running', return_value=True
                ),
                patch.object(reset_mod, 'clear_mailpit_messages'),
                patch.object(
                    reset_mod._apply,
                    '_post_apply',
                    side_effect=post_apply
                    or (lambda url, sql, mid: posted.append(mid) or {}),
                ),
                ledger_patch,
                contextlib.redirect_stderr(stderr),
            ):
                try:
                    reset_mod.cmd_reset(Args(), self.out)
                except LocalCommandExit as e:
                    return (
                        posted,
                        e,
                        json.loads(stderr.getvalue().strip().splitlines()[-1])[
                            'error'
                        ],
                    )
        return posted, None, None

    def test_a_kept_ledger_row_stops_the_reset_before_the_replay(self):
        # /mgmt/apply answers success for a migration_id it already holds without running the
        # SQL, so a ledger row that survived the reset means the replay would do nothing. The
        # command must say the reset did not take instead of reporting the replay.
        posted, exc, error = self._reset_with_ledger(
            [{'name': '20260101000000_a', 'applied_at': '2026-01-01 00:00:00'}]
        )
        self.assertIsNotNone(exc)
        self.assertEqual(error['kind'], 'reset_failed')
        self.assertIn('20260101000000_a', error['message'])
        self.assertIn('kept 1 applied migration', error['message'])
        # Only the reset SQL ran: no migration file was posted.
        self.assertEqual(len(posted), 1)
        self.assertTrue(posted[0].startswith('__reset_'))

    def test_the_ledgers_own_rows_do_not_stop_the_reset(self):
        # The reset's own __reset_...__ id and the gateway's mig-... are in the ledger by
        # design; neither names a migration file, so the replay still runs.
        posted, exc, error = self._reset_with_ledger(
            [{'name': '__reset_20260101000000__'}, {'name': 'mig-1234'}]
        )
        self.assertIsNone(exc)
        self.assertEqual(posted[1:], ['20260101000000_a'])

    def test_an_unreadable_ledger_warns_and_still_replays(self):
        # A check that could not run is not a reset that failed: warn and replay.
        posted, exc, _ = self._reset_with_ledger(
            urllib.error.URLError('connection refused')
        )
        self.assertIsNone(exc)
        self.assertEqual(posted[1:], ['20260101000000_a'])

    def _next_steps(self, seed_file):
        with self._run_in() as d:
            if seed_file:
                with open(os.path.join(d, 'seed.sql'), 'w') as f:
                    f.write('insert into t values (1);')
            with (
                patch.object(reset_mod, 'load_config', return_value=_RUNNING),
                patch.object(
                    reset_mod, 'container_running', return_value=True
                ),
                patch.object(reset_mod, 'clear_mailpit_messages'),
                patch.object(reset_mod._apply, '_post_apply', return_value={}),
                patch.object(self.out, 'success') as success,
            ):
                reset_mod.cmd_reset(Args(), self.out)
        return success.call_args.kwargs['next_steps']

    def test_a_terminal_suggests_seed_only_when_there_is_a_seed_file(self):
        # `local init` writes no seed.sql, and `local status` adds nothing after
        # a reset; JSON keeps both steps either way.
        for seed_file, printed in (
            (
                True,
                [
                    'Next:',
                    '  Reload the sample data:',
                    '    aws amplifygen3 local backend seed',
                ],
            ),
            (False, []),
        ):
            with self.subTest(seed_file=seed_file):
                steps = self._next_steps(seed_file)
                self.assertEqual(format_next_steps(steps), printed)
                self.assertEqual(
                    steps,
                    [
                        'aws amplifygen3 local backend seed     # reload sample data',
                        'aws amplifygen3 local status',
                    ],
                )

    def test_seed_flag_applies_seed(self):
        with self._run_in() as d:
            with open(os.path.join(d, 'seed.sql'), 'w') as f:
                f.write('insert into t values (1);')
            seeded = []
            with (
                patch.object(reset_mod, 'load_config', return_value=_RUNNING),
                patch.object(
                    reset_mod, 'container_running', return_value=True
                ),
                patch.object(reset_mod, 'clear_mailpit_messages'),
                patch.object(reset_mod._apply, '_post_apply', return_value={}),
                patch.object(
                    reset_mod.seed_core,
                    'post_seed',
                    side_effect=lambda url, sql: seeded.append(sql) or {},
                ),
            ):
                reset_mod.cmd_reset(Args(seed=True), self.out)
            self.assertEqual(seeded, ['insert into t values (1);'])

    def test_seed_flag_without_seed_file_warns_not_errors(self):
        with self._run_in() as d:
            with (
                patch.object(reset_mod, 'load_config', return_value=_RUNNING),
                patch.object(
                    reset_mod, 'container_running', return_value=True
                ),
                patch.object(reset_mod, 'clear_mailpit_messages'),
                patch.object(reset_mod._apply, '_post_apply', return_value={}),
                patch.object(reset_mod.seed_core, 'post_seed') as post_seed,
            ):
                # Should complete (no raise) and never call post_seed.
                reset_mod.cmd_reset(Args(seed=True), self.out)
            post_seed.assert_not_called()

    def _reset_error(self, post_apply_error=None, config=_RUNNING):
        """Run a reset whose first /mgmt/apply fails, and return the error object it prints.

        With no ``post_apply_error`` the real ``_post_apply`` runs against ``config``'s endpoint.
        """
        stderr = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(self._run_in())
            stack.enter_context(
                patch.object(reset_mod, 'load_config', return_value=config)
            )
            stack.enter_context(
                patch.object(reset_mod, 'container_running', return_value=True)
            )
            stack.enter_context(
                patch.object(reset_mod, 'clear_mailpit_messages')
            )
            if post_apply_error is not None:
                stack.enter_context(
                    patch.object(
                        reset_mod._apply,
                        '_post_apply',
                        side_effect=post_apply_error,
                    )
                )
            stack.enter_context(contextlib.redirect_stderr(stderr))
            with self.assertRaises(LocalCommandExit) as ctx:
                reset_mod.cmd_reset(Args(), self.out)
        error = json.loads(stderr.getvalue().strip().splitlines()[-1])['error']
        self.assertEqual(ctx.exception.code, exit_code_for_kind(error['kind']))
        return error

    def test_refused_reset_sql_says_nothing_changed(self):
        # /mgmt/apply runs the file in one transaction and answers an HTTP error only when it
        # did not commit, so a refused reset changed nothing.
        error = self._reset_error(
            urllib.error.HTTPError(
                'http://localhost:8443/mgmt/apply',
                400,
                'Bad Request',
                {},
                io.BytesIO(b'{"error":"DDL failed"}'),
            )
        )
        self.assertEqual(error['kind'], 'reset_failed')
        self.assertIn('nothing was changed', error['resolution'])
        self.assertNotIn('partially', error['resolution'])

    def test_unreadable_success_reply_does_not_claim_a_rollback(self):
        # A malformed body arrives with a 200, which /mgmt/apply sends only after it committed.
        error = self._reset_error(
            json.JSONDecodeError('Expecting value', '', 0)
        )
        self.assertEqual(error['kind'], 'reset_failed')
        self.assertNotIn('nothing was changed', error['resolution'])
        self.assertIn('applied', error['resolution'])

    def test_undecodable_success_reply_does_not_claim_nothing_was_sent(self):
        # json.loads raises UnicodeDecodeError, a ValueError, on a body that is not UTF-8, so
        # the real _post_apply must reach the "applied" branch, not the bad-endpoint one.
        with patch('urllib.request.urlopen', return_value=io.BytesIO(b'\xff')):
            error = self._reset_error()
        self.assertEqual(error['kind'], 'reset_failed')
        self.assertIn('applied', error['resolution'])
        self.assertNotIn('Nothing was sent', error['resolution'])

    def test_malformed_endpoint_does_not_claim_it_applied(self):
        # urllib refuses a URL with no scheme ("unknown url type") with a ValueError before it
        # sends anything, so nothing reached the backend.
        error = self._reset_error(
            config={
                'project': {'name': 'demo'},
                'local': {'endpoint': 'localhost'},
            }
        )
        self.assertNotIn('applied', error['resolution'])
        self.assertIn('local run', error['resolution'])


class TestResetSqlPosture(unittest.TestCase):
    """RESET_SQL empties `public` and leaves its posture as the backend's bootstrap set it."""

    def test_keeps_public_so_the_backends_posture_survives(self):
        # A dropped and recreated `public` loses the grants, default privileges and comment
        # the backend's bootstrap set on it, so reset only empties it, and restates none
        # of that posture itself.
        sql = reset_mod.RESET_SQL.upper()
        for statement in [
            "DROP SCHEMA",
            "CREATE SCHEMA",
            "GRANT ",
            "ALTER DEFAULT PRIVILEGES",
        ]:
            self.assertNotIn(statement, sql)

    def test_matches_extension_members_by_catalog_and_oid(self):
        # Oids repeat across catalogs, so an objid alone can match a different object's
        # extension membership and skip (or keep) the wrong object. Every pass names its catalog.
        self.assertIn("d.classid = objects.classid", reset_mod.RESET_SQL)
        passes = re.findall(r"SELECT (\d+)(?: AS pass)?,", reset_mod.RESET_SQL)
        self.assertEqual(reset_mod.RESET_SQL.count("tableoid"), len(passes))

    def test_drops_relations_before_sequences(self):
        # An identity column's sequence cannot be dropped on its own, CASCADE or not ("cannot
        # drop sequence ... because column ... requires it"), and ORDER BY pass leaves the order
        # inside a pass open. So no relation pass may list sequences, and the sequence pass
        # comes after every relation pass.
        sql = reset_mod.RESET_SQL
        relkind_lists = re.findall(r"relkind IN \(([^)]*)\)", sql)
        self.assertTrue(relkind_lists)
        for relkinds in relkind_lists:
            self.assertNotIn("'S'", relkinds)
        sequence_pass = re.search(r"SELECT (\d+), 'SEQUENCE'", sql)
        self.assertIsNotNone(sequence_pass)
        self.assertGreater(int(sequence_pass.group(1)), 1)

    def test_leaves_column_owned_sequences_to_their_table(self):
        # A serial or OWNED BY sequence ('a') goes with its table in the relation pass. An identity
        # sequence ('i') is left out by the filter every pass shares (next test).
        self.assertRegex(
            reset_mod.RESET_SQL,
            r"relkind = 'S'\s+AND NOT EXISTS \(SELECT 1 FROM pg_depend d WHERE "
            r"d.classid = 'pg_class'::regclass\s+AND d.objid = c.oid AND d.deptype = 'a'\)",
        )

    def test_leaves_internally_owned_objects_to_their_owner(self):
        # Postgres refuses to drop an object another one owns internally ('i'), CASCADE or not:
        # an identity column's sequence, or the constructor functions of a range type ("cannot
        # drop function ... because type ... requires it"). They go with their owner, so the
        # filter every pass shares leaves them out, as it does extension members ('e'). It reads
        # only the object's own row: a partitioned table's key columns depend internally on the
        # table itself, and matching those would keep the table.
        self.assertRegex(
            reset_mod.RESET_SQL,
            r"WHERE NOT EXISTS \(SELECT 1 FROM pg_depend d WHERE d.classid = objects.classid"
            r"\s+AND d.objid = objects.objid AND d.objsubid = 0"
            r"\s+AND d.deptype IN \('e', 'i'\)\)",
        )

    def test_clears_betterauths_user_and_verification_tables(self):
        # BetterAuth's users live in auth."user" (sessions, accounts and plugin rows reference
        # it, so CASCADE takes them); auth.users does not exist.
        sql = reset_mod.RESET_SQL
        self.assertIn('TRUNCATE auth."user" CASCADE', sql)
        self.assertIn("TRUNCATE auth.verification", sql)
        self.assertNotIn("auth.users", sql)

    def test_clears_the_migrations_ledger(self):
        # The ledger is amplify.migrations; a reset that leaves it full replays nothing.
        self.assertIn(
            "IF to_regclass('amplify.migrations') IS NOT NULL THEN\n"
            "    TRUNCATE amplify.migrations;",
            reset_mod.RESET_SQL,
        )

    def test_keeps_the_signing_keys(self):
        # auth.jwks holds the keys the gateway caches; a reset keeps them.
        self.assertIsNone(re.search(r"TRUNCATE[^;]*jwks", reset_mod.RESET_SQL))

    def test_clears_the_auth_users(self):
        self.assertIn('TRUNCATE auth."user" CASCADE', reset_mod.RESET_SQL)


class TestClearMailpitMessages(unittest.TestCase):
    def test_skips_when_mailpit_not_running(self):
        with (
            patch.object(_shared, 'container_running', return_value=False),
            patch.object(_shared.urllib.request, 'urlopen') as urlopen,
        ):
            _shared.clear_mailpit_messages('demo')
        urlopen.assert_not_called()

    def test_deletes_messages_on_published_ui_port(self):
        with (
            patch.object(_shared, 'container_running', return_value=True),
            patch.object(_shared, 'published_host_port', return_value=18025),
            patch.object(_shared.urllib.request, 'urlopen') as urlopen,
        ):
            _shared.clear_mailpit_messages('demo')
        req = urlopen.call_args[0][0]
        self.assertEqual(req.get_method(), 'DELETE')
        self.assertEqual(
            req.full_url, 'http://127.0.0.1:18025/api/v1/messages'
        )

    def test_swallows_connection_errors(self):
        with (
            patch.object(_shared, 'container_running', return_value=True),
            patch.object(_shared, 'published_host_port', return_value=18025),
            patch.object(
                _shared.urllib.request,
                'urlopen',
                side_effect=urllib.error.URLError('refused'),
            ),
        ):
            _shared.clear_mailpit_messages('demo')  # must not raise


if __name__ == '__main__':
    unittest.main()
