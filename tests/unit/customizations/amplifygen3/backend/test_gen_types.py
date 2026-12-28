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
"""Unit tests for ``aws amplifygen3 backend gen-types``."""

import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from awscli.customizations.amplifygen3.backend import _db
from awscli.customizations.amplifygen3.backend import gen_types as gen_mod
from awscli.customizations.amplifygen3.backend.command import BackendCommand
from awscli.customizations.amplifygen3.backend.gen_types import (
    BackendGenTypesCommand,
)
from awscli.customizations.amplifygen3.backend_core import gen_types_catalog
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)
from tests.unit.customizations.amplifygen3.backend.test_db import (
    _CONN,
    _args,
    _LeafCase,
)

_MODEL = {
    'schemas': [{'id': 1, 'name': 'public', 'owner': 'postgres'}],
    'tables': [],
    'views': [],
    'columns': [],
    'types': [],
    'functions': [],
    'relationships': [],
}


def _gen_args(**kwargs):
    defaults = {
        'schema': None,
        'default_schema': None,
        'postgrest_version': None,
        'language': 'typescript',
    }
    defaults.update(kwargs)
    return _args(**defaults)


class TestWiring(unittest.TestCase):
    def test_gen_types_under_backend(self):
        entries = {
            e['name']: e['command_class'] for e in BackendCommand.SUBCOMMANDS
        }
        self.assertIs(entries['gen-types'], BackendGenTypesCommand)

    def test_does_not_import_local(self):
        with open(gen_mod.__file__) as f:
            self.assertNotIn('amplifygen3.local', f.read())

    def test_reuses_shared_arg_table(self):
        table = BackendGenTypesCommand(None)._build_arg_table()
        for name in (
            'schema',
            'default-schema',
            'postgrest-version',
            'output-file',
            'language',
            'psql',
            'env',
        ):
            self.assertIn(name, table)


class TestCloudTargetText(unittest.TestCase):
    def test_run_sql_text_is_tuples_only(self):
        target = _db.CloudDbTarget(dict(_CONN), psql='psql')
        done = subprocess.CompletedProcess([], 0, stdout=b'[]\n', stderr=b'')
        with patch.object(_db.subprocess, 'run', return_value=done) as run:
            self.assertEqual(target.run_sql_text('select 1'), '[]\n')
        self.assertEqual(
            run.call_args[0][0][-3:],
            ['-tAq', '-c', 'select 1'],
        )


class TestGenTypes(_LeafCase):
    def setUp(self):
        super().setUp()
        # Without --output-file the command writes types.ts in the current directory.
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, cwd)
        os.chdir(tmp.name)

    def test_introspects_over_cloud_target(self):
        seen = []

        def fake_run_sql(psql, conn, sql, psql_args=None):
            seen.append((psql, sql, psql_args))
            return '[{"a": 1}]\n'

        def fake_build_model(query, schemas):
            # The leaf's query wraps the SQL in json_agg and parses the rows.
            self.assertEqual(query('select 1'), [{'a': 1}])
            self.assertEqual(schemas, ['public'])
            return _MODEL

        with (
            patch.object(_db, 'run_sql', side_effect=fake_run_sql),
            patch.object(
                gen_types_catalog, 'build_model', side_effect=fake_build_model
            ),
        ):
            rc, out, _ = self._run(
                BackendGenTypesCommand,
                _gen_args(),
                output='json',
            )
        self.assertEqual(rc, 0)
        psql, sql, psql_args = seen[0]
        self.assertEqual(psql, '/usr/bin/psql')
        self.assertIn('json_agg', sql)
        self.assertEqual(psql_args, ['-tAq'])
        result = json.loads(out)
        self.assertEqual(result['schemas'], 'public')
        self.assertEqual(result['file'], 'types.ts')
        self.assertNotIn('types', result)
        with open('types.ts', encoding='utf-8') as f:
            written = f.read()
        self.assertTrue(
            written.startswith(
                gen_types_catalog.AUTO_GENERATED_HEADER + 'export type'
            )
        )
        self.assertIn('export type Database', written)

    def test_human_output_names_the_file_and_does_not_print_the_source(self):
        with patch.object(
            gen_types_catalog, 'build_model', return_value=_MODEL
        ):
            rc, out, _ = self._run(BackendGenTypesCommand, _gen_args())
        self.assertEqual(rc, 0)
        self.assertIn('types.ts', out)
        self.assertIn("import type { Database } from './types'", out)
        self.assertNotIn('export type Database', out)
        with open('types.ts', encoding='utf-8') as f:
            self.assertIn('export type Database', f.read())

    def test_a_second_run_replaces_the_file_and_never_appends(self):
        with open('types.ts', 'w', encoding='utf-8') as f:
            f.write('// my notes\n')
        contents = []
        for _ in range(2):
            with patch.object(
                gen_types_catalog, 'build_model', return_value=_MODEL
            ):
                rc, _, _ = self._run(BackendGenTypesCommand, _gen_args())
            self.assertEqual(rc, 0)
            with open('types.ts', encoding='utf-8') as f:
                contents.append(f.read())
        self.assertEqual(contents[0], contents[1])
        self.assertNotIn('my notes', contents[0])
        self.assertEqual(contents[0].count('This file was auto-generated'), 1)

    def test_writes_output_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'types.ts')
            with patch.object(
                gen_types_catalog, 'build_model', return_value=_MODEL
            ):
                rc, out, _ = self._run(
                    BackendGenTypesCommand,
                    _gen_args(output_file=path),
                    output='json',
                )
            self.assertEqual(rc, 0)
            with open(path, encoding='utf-8') as f:
                written = f.read()
            self.assertTrue(
                written.startswith(
                    '// This file was auto-generated. Do not edit.\n'
                )
            )
            self.assertIn('export type Database', written)
        self.assertGreater(json.loads(out)['bytes'], 0)
        self.assertEqual(json.loads(out)['file'], path)

    def test_invalid_schema_fails_before_connecting(self):
        rc, _, err = self._run(
            BackendGenTypesCommand,
            _gen_args(schema='public;drop'),
            output='json',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(json.loads(err)['Code'], 'INVALID_SCHEMA')
        self.resolve_psql.assert_not_called()
        self.mint.assert_not_called()

    def test_introspection_failure_is_structured(self):
        with patch.object(
            _db, 'run_sql', side_effect=_db.AmplifyError('permission denied')
        ):
            rc, _, err = self._run(
                BackendGenTypesCommand,
                _gen_args(),
                output='json',
            )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        error = json.loads(err)
        self.assertEqual(error['Code'], 'INTROSPECTION_ERROR')
        self.assertIn('permission denied', error['Message'])
        self.assertIn('env get', error['Hint'])

    def test_missing_schema_is_reported(self):
        with patch.object(
            gen_types_catalog, 'build_model', return_value=_MODEL
        ):
            rc, _, err = self._run(
                BackendGenTypesCommand,
                _gen_args(schema='shop'),
                output='json',
            )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(json.loads(err)['Code'], 'SCHEMA_NOT_FOUND')
