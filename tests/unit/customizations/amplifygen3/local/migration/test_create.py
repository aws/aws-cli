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
import datetime as _dt
import io
import json
import os
import pathlib
import re
import tempfile
import unittest
from unittest import mock

from awscli.customizations.amplifygen3.backend_core.error_kinds import (
    exit_code_for_kind,
)
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)
from awscli.customizations.amplifygen3.local.migration import (
    apply as apply_mod,
)
from awscli.customizations.amplifygen3.local.migration import (
    create as create_mod,
)


class Args:
    def __init__(self, description=None):
        self.description = description


class TestMigrationCreate(unittest.TestCase):
    def setUp(self):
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

    def _run_expecting_error(self, args):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(LocalCommandExit) as ctx:
                create_mod.cmd_migration_create(args, self.out)
        error = json.loads(stderr.getvalue())["error"]
        self.assertEqual(ctx.exception.code, exit_code_for_kind(error["kind"]))
        return error

    def test_scaffolds_timestamped_file(self):
        with self._run_in() as d:
            create_mod.cmd_migration_create(Args("Add orders table"), self.out)
            files = os.listdir(os.path.join(d, "migrations"))
            self.assertEqual(len(files), 1)
            name = files[0]
            self.assertTrue(
                re.match(r"^\d{14}_add_orders_table\.sql$", name), name
            )
            with open(os.path.join(d, "migrations", name)) as f:
                self.assertEqual(
                    f.read(), create_mod.migration_template("Add orders table")
                )

    def test_new_file_holds_only_comments(self):
        # Applied as written, the file must run no SQL: a half-uncommented
        # example would create a table the user did not ask for.
        text = create_mod.migration_template("Add orders table")
        self.assertTrue(text.startswith("-- Add orders table\n"), text)
        for line in text.splitlines():
            self.assertTrue(line.startswith("--"), line)

    def test_new_file_carries_the_example_commented_out(self):
        text = create_mod.migration_template("Add orders table")
        commented = "".join(
            f"-- {line}\n" if line else "--\n"
            for line in create_mod.EXAMPLE_SQL.splitlines()
        )
        self.assertIn(commented, text)
        # The parts a first table needs for the Data API to reach it safely.
        for part in (
            "enable row level security",
            "create policy",
            "to authenticated",
            "grant select, insert, update, delete",
        ):
            self.assertIn(part, create_mod.EXAMPLE_SQL)
        self.assertNotIn(" to anon", create_mod.EXAMPLE_SQL)

    def test_a_multi_line_description_stays_a_comment(self):
        text = create_mod.migration_template("add orders\ndrop table x;")
        self.assertTrue(
            text.startswith("-- add orders\n-- drop table x;\n"), text
        )

    def test_accented_letters_keep_their_base_letter_in_the_slug(self):
        with self._run_in() as d:
            create_mod.cmd_migration_create(
                Args("add tags table v2 ünïcode"), self.out
            )
            files = os.listdir(os.path.join(d, "migrations"))
        self.assertEqual(len(files), 1)
        self.assertRegex(files[0], r"^\d{14}_add_tags_table_v2_unicode\.sql$")

    def test_slug_drops_accents_and_separates_other_letters(self):
        # The slug create and apply --sql share.
        for name, slug in (
            ("Café crème brûlée", "cafe_creme_brulee"),
            ("Straße", "stra_e"),
            ("ＡＢＣ ﬁle", "abc_file"),
        ):
            self.assertEqual(
                apply_mod.slugify_migration_name(name), slug, name
            )

    def test_invalid_description_errors(self):
        with self._run_in():
            for desc in ("---", "日本語", ""):
                err = self._run_expecting_error(Args(desc))
                self.assertEqual(err["kind"], "invalid_name")

    def _pinned_now(self):
        """Pin create's clock to 2026-01-02 03:04:05 UTC."""

        class _Fixed:
            @staticmethod
            def now(tz=None):
                return _dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=tz)

        return mock.patch.object(create_mod, "datetime", _Fixed)

    def test_same_second_create_takes_the_next_second(self):
        with self._run_in() as d, self._pinned_now():
            create_mod.cmd_migration_create(Args("dup"), self.out)
            create_mod.cmd_migration_create(Args("dup"), self.out)
            files = sorted(os.listdir(os.path.join(d, "migrations")))
        self.assertEqual(
            files, ["20260102030405_dup.sql", "20260102030406_dup.sql"]
        )

    def test_new_file_sorts_after_a_later_existing_file(self):
        # A merged file stamped by a clock ahead of this one: a new file stamped
        # "now" would sort before it, and the local stack refuses a pending file
        # that sorts before an applied one.
        with self._run_in() as d, self._pinned_now():
            os.makedirs(os.path.join(d, "migrations"))
            with open(
                os.path.join(d, "migrations", "20260102030500_add_tags.sql"),
                "w",
            ) as f:
                f.write("")
            create_mod.cmd_migration_create(Args("add likes"), self.out)
            files = sorted(os.listdir(os.path.join(d, "migrations")))
        self.assertEqual(
            files,
            ["20260102030500_add_tags.sql", "20260102030501_add_likes.sql"],
        )

    def test_no_stamp_left_errors(self):
        with self._run_in() as d, self._pinned_now():
            os.makedirs(os.path.join(d, "migrations"))
            with open(
                os.path.join(d, "migrations", "99999999999999_last.sql"), "w"
            ) as f:
                f.write("")
            err = self._run_expecting_error(Args("one more"))
            self.assertEqual(
                os.listdir(os.path.join(d, "migrations")),
                ["99999999999999_last.sql"],
            )
        self.assertEqual(err["kind"], "no_timestamp_left")
        self.assertIn("99999999999999", err["message"])

    def test_a_name_taken_after_the_stamp_moves_to_the_next_stamp(self):
        # Two creates of one name in one second: the other process writes the
        # name after this one chose its stamp. This one must neither overwrite
        # that file nor fail, but take the next second.
        real_stamp = apply_mod.new_migration_stamp
        stamps = []

        def stamp_then_race(migrations_dir, now):
            stamp = real_stamp(migrations_dir, now)
            if not stamps:
                (migrations_dir / f"{stamp}_dup.sql").write_text(
                    "-- theirs\n", encoding="utf-8"
                )
            stamps.append(stamp)
            return stamp

        with (
            self._run_in() as d,
            self._pinned_now(),
            mock.patch.object(
                apply_mod, "new_migration_stamp", side_effect=stamp_then_race
            ),
        ):
            create_mod.cmd_migration_create(Args("dup"), self.out)
            mdir = os.path.join(d, "migrations")
            files = sorted(os.listdir(mdir))
            with open(os.path.join(mdir, "20260102030405_dup.sql")) as f:
                theirs = f.read()
        self.assertEqual(stamps, ["20260102030405", "20260102030406"])
        self.assertEqual(
            files, ["20260102030405_dup.sql", "20260102030406_dup.sql"]
        )
        self.assertEqual(theirs, "-- theirs\n")

    def test_a_name_taken_with_no_later_stamp_is_refused_with_a_resolution(
        self,
    ):
        # Another process writes each name after this one chose its stamp.
        # exists() answers False for it, as it would have at a check before that
        # write, so only an exclusive create refuses it; a check-then-write
        # overwrites. The stamp never moves here, so it stops retrying.
        name = "20260102030405_dup.sql"
        real_exists = pathlib.Path.exists
        with (
            self._run_in() as d,
            mock.patch.object(
                apply_mod, "new_migration_stamp", return_value="20260102030405"
            ),
            mock.patch.object(
                pathlib.Path,
                "exists",
                autospec=True,
                side_effect=lambda p, *a, **kw: (
                    p.name != name and real_exists(p, *a, **kw)
                ),
            ),
        ):
            os.makedirs(os.path.join(d, "migrations"))
            path = os.path.join(d, "migrations", name)
            with open(path, "w") as f:
                f.write("-- theirs\n")
            err = self._run_expecting_error(Args("dup"))
            with open(path) as f:
                contents = f.read()
        self.assertEqual(err["kind"], "already_exists")
        self.assertIn("resolution", err)
        self.assertEqual(contents, "-- theirs\n")

    def test_migrations_path_that_is_not_a_directory_is_a_write_error(self):
        # Not "already_exists": that would name a migration file that is not there.
        with self._run_in() as d, self._pinned_now():
            with open(os.path.join(d, "migrations"), "w") as f:
                f.write("")
            err = self._run_expecting_error(Args("add likes"))
        self.assertEqual(err["kind"], "write_error")
        self.assertIn("migrations", err["message"])


if __name__ == '__main__':
    unittest.main()
