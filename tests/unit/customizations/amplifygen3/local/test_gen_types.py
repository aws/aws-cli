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
from pathlib import Path
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from awscli.customizations.amplifygen3.error_kinds import exit_code_for_kind
from awscli.customizations.amplifygen3.local import _runtime
from awscli.customizations.amplifygen3 import gen_types_catalog, gen_types_core
from awscli.customizations.amplifygen3.local import _db
from awscli.customizations.amplifygen3.local import gen_types as gen_mod
from awscli.customizations.amplifygen3.local.db import _leaf
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)


# amplify_admin's connection, as the stack's gateway answers it.
_ADMIN_PARTS = {
    "host": "localhost",
    "port": 55432,
    "user": "amplify_admin",
    "database": "amplify",
}
_RUNNING = {
    'project': {'name': 'demo'},
    'local': {
        'endpoint': 'http://localhost:8443',
        'db_url': 'postgresql://amplify_admin@localhost:5432/amplify',
        'db_port': 5432,
    },
}

# A minimal but valid introspection model the patched build_model returns.
_MODEL = {
    'schemas': [{'id': 1, 'name': 'public', 'owner': 'postgres'}],
    'tables': [],
    'views': [],
    'columns': [],
    'types': [],
    'functions': [],
    'relationships': [],
}


@contextlib.contextmanager
def _chdir_tmp():
    """Enter a fresh temp dir as cwd, restoring cwd before the dir is removed.

    The finally restores cwd BEFORE TemporaryDirectory deletes the dir, so the
    process is never left inside a deleted directory (which fails on Windows,
    where the cwd cannot be removed).
    """
    cwd = os.getcwd()
    with tempfile.TemporaryDirectory() as d:
        os.chdir(d)
        try:
            yield d
        finally:
            os.chdir(cwd)


class Args:
    def __init__(
        self,
        schema='public',
        default_schema=None,
        postgrest_version=None,
        output_file=None,
        language='typescript',
    ):
        self.schema = schema
        self.default_schema = default_schema
        self.postgrest_version = postgrest_version
        self.output_file = output_file
        self.language = language


class _InTempDir(unittest.TestCase):
    """Run each test in an empty temp directory: without --output-file the command
    writes types.ts in the current one."""

    def setUp(self):
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, cwd)
        os.chdir(tmp.name)


class TestGenTypesErrorPaths(_InTempDir):
    def setUp(self):
        super().setUp()
        self.out = Output(json_mode=True)

    def _run_expecting_error(self, args):
        """Run cmd_gen_types, expect an error exit, return the emitted error dict.

        json_mode Output.error writes the structured payload to stderr before
        raising, so asserting on the error *kind* pins the specific failure path
        rather than passing on any error; the exit code is the kind's.
        """
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with self.assertRaises(LocalCommandExit) as ctx:
                gen_mod.cmd_gen_types(args, self.out)
        error = json.loads(stderr.getvalue())["error"]
        self.assertEqual(ctx.exception.code, exit_code_for_kind(error["kind"]))
        return error

    def test_unsupported_language_errors(self):
        err = self._run_expecting_error(Args(language='sql'))
        self.assertEqual(err["kind"], "unsupported_language")

    def test_invalid_schema_errors(self):
        err = self._run_expecting_error(Args(schema='public;DROP'))
        self.assertEqual(err["kind"], "invalid_schema")

    def test_not_initialized_errors(self):
        with patch.object(_leaf, 'load_config', return_value={}):
            err = self._run_expecting_error(Args())
        self.assertEqual(err["kind"], "not_initialized")

    def test_malformed_project_errors(self):
        # project as a non-object, or missing name, must yield not_initialized
        # (not a raw TypeError/KeyError).
        for cfg in ({'project': 'nope'}, {'project': {}}, {'project': 123}):
            with patch.object(_leaf, 'load_config', return_value=cfg):
                err = self._run_expecting_error(Args())
            self.assertEqual(err["kind"], "not_initialized")

    def test_not_running_errors(self):
        with (
            patch.object(_leaf, 'load_config', return_value=_RUNNING),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(
                _runtime,
                'probe_info',
                return_value=_runtime.InfoProbe(installed=True),
            ),
            patch.object(_leaf, 'container_running', return_value=False),
        ):
            err = self._run_expecting_error(Args())
        self.assertEqual(err["kind"], "not_running")

    def test_docker_missing_errors(self):
        # No container reads as running without a runtime to ask.
        with (
            patch.object(_leaf, 'load_config', return_value=_RUNNING),
            patch.object(_leaf, 'container_running', return_value=False),
            patch.object(_runtime.shutil, 'which', return_value=None),
        ):
            err = self._run_expecting_error(Args())
        self.assertEqual(err["kind"], "container_runtime_not_found")

    def test_the_gateways_failure_errors(self):
        # amplify_admin's connection comes from the running stack's gateway;
        # an image without the route fails rather than falling back.
        def too_old(config):
            raise _db.LocalConnectionError(
                "image_too_old", "older than this CLI", "rebuild"
            )

        with (
            patch.object(_leaf, 'load_config', return_value=_RUNNING),
            patch.object(_leaf, 'container_running', return_value=True),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(_db, 'admin_connection', side_effect=too_old),
        ):
            err = self._run_expecting_error(Args())
        self.assertEqual(err["kind"], "image_too_old")

    def test_introspects_as_amplify_admin(self):
        with (
            patch.object(_leaf, 'load_config', return_value=_RUNNING),
            patch.object(_leaf, 'container_running', return_value=True),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(
                _db, 'admin_connection', return_value=(_ADMIN_PARTS, 'pw')
            ),
            patch.object(
                gen_types_catalog, 'target_query', return_value=lambda sql: []
            ) as query,
            patch.object(
                gen_types_catalog, 'build_model', return_value=_MODEL
            ),
            redirect_stdout(io.StringIO()),
        ):
            gen_mod.cmd_gen_types(Args(schema='public'), self.out)
        [target] = query.call_args.args
        self.assertEqual(
            target.conn,
            _db.StackConnection(
                'amplify_demo',
                'postgresql://amplify_admin@127.0.0.1:5432/amplify',
                'pw',
            ),
        )

    def test_introspection_failure_errors(self):
        def boom(query, schemas):
            raise RuntimeError("psql failed")

        with (
            patch.object(_leaf, 'load_config', return_value=_RUNNING),
            patch.object(_leaf, 'container_running', return_value=True),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(
                _db, 'admin_connection', return_value=(_ADMIN_PARTS, 'pw')
            ),
            patch.object(
                gen_types_catalog, 'target_query', return_value=lambda sql: []
            ),
            patch.object(gen_types_catalog, 'build_model', side_effect=boom),
        ):
            err = self._run_expecting_error(Args())
        self.assertEqual(err["kind"], "introspection_error")

    def test_out_write_failure_errors(self):
        with (
            patch.object(_leaf, 'load_config', return_value=_RUNNING),
            patch.object(_leaf, 'container_running', return_value=True),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(
                _db, 'admin_connection', return_value=(_ADMIN_PARTS, 'pw')
            ),
            patch.object(
                gen_types_catalog, 'target_query', return_value=lambda sql: []
            ),
            patch.object(
                gen_types_catalog, 'build_model', return_value=_MODEL
            ),
            # types.ts is written through the file-system layer.
            patch(
                'awscli.customizations.amplifygen3._localfs.write_text',
                side_effect=OSError('read-only fs'),
            ),
        ):
            # types.ts in the empty temp cwd passes the check before the
            # connection, so only the write itself fails, as on a full disk.
            err = self._run_expecting_error(Args())
        self.assertEqual(err["kind"], "write_failed")
        self.assertIn("read-only fs", err["message"])

    def test_missing_requested_schema_errors(self):
        # _MODEL only reports 'public'; requesting an absent schema must fail
        # loudly rather than emit an empty types file.
        with (
            patch.object(_leaf, 'load_config', return_value=_RUNNING),
            patch.object(_leaf, 'container_running', return_value=True),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(
                _db, 'admin_connection', return_value=(_ADMIN_PARTS, 'pw')
            ),
            patch.object(
                gen_types_catalog, 'target_query', return_value=lambda sql: []
            ),
            patch.object(
                gen_types_catalog, 'build_model', return_value=_MODEL
            ),
        ):
            err = self._run_expecting_error(Args(schema='public,absent'))
        self.assertEqual(err["kind"], "schema_not_found")

    def test_default_schema_not_in_requested_errors(self):
        with (
            patch.object(_leaf, 'load_config', return_value=_RUNNING),
            patch.object(_leaf, 'container_running', return_value=True),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(
                _db, 'admin_connection', return_value=(_ADMIN_PARTS, 'pw')
            ),
        ):
            err = self._run_expecting_error(
                Args(schema='public', default_schema='other')
            )
        self.assertEqual(err["kind"], "invalid_default_schema")

    def test_emit_failure_errors(self):
        def boom(model, default_schema='public', postgrest_version=None):
            raise KeyError('columns')

        with (
            patch.object(_leaf, 'load_config', return_value=_RUNNING),
            patch.object(_leaf, 'container_running', return_value=True),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(
                _db, 'admin_connection', return_value=(_ADMIN_PARTS, 'pw')
            ),
            patch.object(
                gen_types_catalog, 'target_query', return_value=lambda sql: []
            ),
            patch.object(
                gen_types_catalog, 'build_model', return_value=_MODEL
            ),
            patch.object(gen_types_core, 'emit', side_effect=boom),
        ):
            err = self._run_expecting_error(Args(schema='public'))
        self.assertEqual(err["kind"], "emit_failed")


class TestGenTypesHappyPath(_InTempDir):
    def _patches(self):
        return [
            patch.object(_leaf, 'load_config', return_value=_RUNNING),
            patch.object(_leaf, 'container_running', return_value=True),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(
                _db, 'admin_connection', return_value=(_ADMIN_PARTS, 'pw')
            ),
            patch.object(
                gen_types_catalog, 'target_query', return_value=lambda sql: []
            ),
            patch.object(
                gen_types_catalog, 'build_model', return_value=_MODEL
            ),
        ]

    def test_writes_to_out_file(self):
        with tempfile.TemporaryDirectory() as d:
            out_file = os.path.join(d, 'types.generated.ts')
            out = Output(json_mode=True)
            ctxs = self._patches()
            for c in ctxs:
                c.start()
            try:
                gen_mod.cmd_gen_types(
                    Args(schema='public', output_file=out_file), out
                )
            finally:
                for c in ctxs:
                    c.stop()
            with open(out_file) as f:
                written = f.read()
            self.assertEqual(
                written,
                gen_types_catalog.AUTO_GENERATED_HEADER
                + gen_types_core.emit(_MODEL, default_schema='public'),
            )
            self.assertIn('export type Database = {', written)

    def _run(self, args, json_mode=False):
        """Run the command; return what it printed to stdout."""
        ctxs = self._patches()
        for c in ctxs:
            c.start()
        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                gen_mod.cmd_gen_types(args, Output(json_mode=json_mode))
        finally:
            for c in ctxs:
                c.stop()
        return buf.getvalue()

    def test_writes_types_ts_in_the_current_directory_by_default(self):
        printed = self._run(Args(schema='public'))
        written = Path('types.ts').read_text(encoding='utf-8')
        self.assertEqual(
            written,
            gen_types_catalog.AUTO_GENERATED_HEADER
            + gen_types_core.emit(_MODEL, default_schema='public'),
        )
        # The source is in the file, not on the terminal, and the output says where it went.
        self.assertNotIn('export type Database', printed)
        # "File:" pads to "Schemas:", the longest label in the block.
        self.assertIn('    File:    types.ts', printed.splitlines())

    def test_the_file_starts_with_the_auto_generated_header(self):
        self._run(Args(schema='public'))
        first_line = (
            Path('types.ts').read_text(encoding='utf-8').splitlines()[0]
        )
        self.assertEqual(
            first_line, '// This file was auto-generated. Do not edit.'
        )

    def test_a_terminal_run_says_how_to_use_the_file(self):
        lines = self._run(Args(schema='public')).splitlines()
        step = lines.index(
            '  Import the Database type, then pass it to '
            'createClient<Database>(url, key):'
        )
        self.assertEqual(
            lines[step + 1], "    import type { Database } from './types'"
        )

    def test_a_json_run_keeps_its_next_step_text(self):
        printed = self._run(Args(schema='public'), json_mode=True)
        result = json.loads(printed.splitlines()[-1])
        self.assertEqual(
            result['next_steps'][0],
            "import type { Database } from './types'"
            "   # then: createClient<Database>(url, key)",
        )

    def test_a_json_run_writes_the_same_file_and_names_it(self):
        printed = self._run(Args(schema='public'), json_mode=True)
        result = json.loads(printed.splitlines()[-1])
        self.assertEqual(result['data']['file'], 'types.ts')
        self.assertNotIn('types', result['data'])
        self.assertTrue(
            Path('types.ts')
            .read_text(encoding='utf-8')
            .startswith('// This file')
        )

    def test_a_second_run_replaces_the_file_and_never_appends(self):
        Path('types.ts').write_text('// my notes\nexport const keep = 1\n')
        self._run(Args(schema='public'))
        first = Path('types.ts').read_text(encoding='utf-8')
        self._run(Args(schema='public'))
        self.assertEqual(Path('types.ts').read_text(encoding='utf-8'), first)
        self.assertNotIn('my notes', first)
        self.assertEqual(first.count('This file was auto-generated'), 1)

    def test_an_explicit_output_file_is_replaced_too(self):
        os.makedirs('src')
        Path('src/db.ts').write_text('old')
        self._run(Args(schema='public', output_file='src/db.ts'))
        self.assertTrue(
            Path('src/db.ts')
            .read_text(encoding='utf-8')
            .startswith('// This file')
        )
        self.assertFalse(os.path.exists('types.ts'))

    def test_the_import_step_names_the_file_without_its_extension(self):
        step = gen_types_catalog._import_step
        for path, module in (
            ('types.ts', './types'),
            ('src/db/types.ts', './src/db/types'),
            ('./generated.ts', './generated'),
            ('/abs/types.ts', '/abs/types'),
        ):
            with self.subTest(path=path):
                self.assertIn(f"from '{module}'", step(path))

    def _progress_line(self, schema):
        """The progress line a terminal run prints for ``--schema schema``."""
        ctxs = self._patches()
        for c in ctxs:
            c.start()
        buf = io.StringIO()
        try:
            with (
                redirect_stdout(buf),
                redirect_stderr(io.StringIO()),
                contextlib.suppress(LocalCommandExit),
            ):
                gen_mod.cmd_gen_types(
                    Args(schema=schema), Output(json_mode=False)
                )
        finally:
            for c in ctxs:
                c.stop()
        return buf.getvalue().splitlines()[0]

    def test_progress_names_the_schema_it_reads(self):
        self.assertEqual(
            self._progress_line('public'), 'Reading schema public...'
        )

    def test_progress_names_every_schema_it_reads(self):
        # Only public is in the model, so this run then fails with schema_not_found.
        self.assertEqual(
            self._progress_line('public,app'), 'Reading schemas public, app...'
        )

    def test_postgrest_version_passed_through(self):
        captured = {}

        def fake_emit(model, default_schema='public', postgrest_version=None):
            captured['postgrest_version'] = postgrest_version
            captured['default_schema'] = default_schema
            return 'export type Database = {}'

        ctxs = self._patches()
        for c in ctxs:
            c.start()
        buf = io.StringIO()
        try:
            with (
                patch.object(gen_types_core, 'emit', side_effect=fake_emit),
                redirect_stdout(buf),
            ):
                gen_mod.cmd_gen_types(
                    Args(schema='public', postgrest_version='14.14'),
                    Output(json_mode=False),
                )
        finally:
            for c in ctxs:
                c.stop()
        self.assertEqual(captured['postgrest_version'], '14.14')
        self.assertEqual(captured['default_schema'], 'public')

    def test_default_schema_falls_back_to_first_when_no_public(self):
        captured = {}

        def fake_emit(model, default_schema='public', postgrest_version=None):
            captured['default_schema'] = default_schema
            return ''

        ctxs = self._patches()
        for c in ctxs:
            c.start()
        buf = io.StringIO()
        # The introspection must report the requested schemas, else gen-types
        # rejects them as not-found before reaching the emitter.
        model = {**_MODEL, 'schemas': [{'name': 'app'}, {'name': 'other'}]}
        try:
            with (
                patch.object(gen_types_core, 'emit', side_effect=fake_emit),
                patch.object(
                    gen_types_catalog, 'build_model', return_value=model
                ),
                redirect_stdout(buf),
            ):
                gen_mod.cmd_gen_types(
                    Args(schema='app,other'), Output(json_mode=False)
                )
        finally:
            for c in ctxs:
                c.stop()
        self.assertEqual(captured['default_schema'], 'app')


if __name__ == '__main__':
    unittest.main()
