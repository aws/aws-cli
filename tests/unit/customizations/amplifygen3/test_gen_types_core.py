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
"""Unit tests for the pure model -> TypeScript emitter (gen_types_core).

The emitter is exercised over a hand-built introspection model (enums, a table
with varied pg types including an array, a non-updatable view, a composite type,
and a scalar function), so these run with no live database. Focused assertions
document each phase (pgType->TS mapping, Tables Row/Insert/Update optionality,
Enums+Constants, Views, CompositeTypes, and the __InternalAmplify stamp).
"""

import copy
import json
import os
import unittest
from unittest import mock

from awscli.customizations.amplifygen3 import gen_types_core as core


# Base-type OIDs referenced by composite attributes / function returns.
_TEXT, _INT4, _INT8 = 25, 23, 20


def _model():
    """A fresh introspection model per test (the emitter mutates/sorts in place)."""
    return copy.deepcopy(
        {
            "schemas": [{"id": 1, "name": "public", "owner": "postgres"}],
            "tables": [{"id": 100, "schema": "public", "name": "users"}],
            "views": [
                {
                    "id": 200,
                    "schema": "public",
                    "name": "active_users",
                    "is_updatable": False,
                }
            ],
            "columns": [
                # users: identity id, NOT NULL email, nullable enum, array,
                # nullable json, NOT NULL-with-default timestamp.
                _col(
                    100,
                    "users",
                    "id",
                    "int8",
                    is_identity=True,
                    identity_generation="BY DEFAULT",
                    is_nullable=False,
                ),
                _col(100, "users", "email", "text", is_nullable=False),
                _col(100, "users", "status", "user_status", is_nullable=True),
                _col(100, "users", "tags", "_text", is_nullable=True),
                _col(100, "users", "metadata", "jsonb", is_nullable=True),
                _col(
                    100,
                    "users",
                    "created_at",
                    "timestamptz",
                    is_nullable=False,
                    default_value="now()",
                ),
                # active_users view columns (non-updatable).
                _col(
                    200,
                    "active_users",
                    "id",
                    "int8",
                    is_nullable=True,
                    is_updatable=False,
                ),
                _col(
                    200,
                    "active_users",
                    "email",
                    "text",
                    is_nullable=True,
                    is_updatable=False,
                ),
            ],
            "types": [
                {
                    "id": 900,
                    "name": "user_status",
                    "schema": "public",
                    "format": "user_status",
                    "enums": ["ONLINE", "OFFLINE"],
                    "attributes": [],
                    "type_relation_id": None,
                },
                {
                    "id": 901,
                    "name": "address",
                    "schema": "public",
                    "format": "address",
                    "enums": [],
                    "attributes": [
                        {"name": "street", "type_id": _TEXT},
                        {"name": "zip", "type_id": _INT4},
                    ],
                    "type_relation_id": 9010,
                },
                {
                    "id": _TEXT,
                    "name": "text",
                    "schema": "pg_catalog",
                    "format": "text",
                    "enums": [],
                    "attributes": [],
                    "type_relation_id": None,
                },
                {
                    "id": _INT4,
                    "name": "int4",
                    "schema": "pg_catalog",
                    "format": "integer",
                    "enums": [],
                    "attributes": [],
                    "type_relation_id": None,
                },
                {
                    "id": _INT8,
                    "name": "int8",
                    "schema": "pg_catalog",
                    "format": "bigint",
                    "enums": [],
                    "attributes": [],
                    "type_relation_id": None,
                },
            ],
            "functions": [
                {
                    "id": 500,
                    "schema": "public",
                    "name": "get_user_count",
                    "args": [],
                    "argument_types": "",
                    "return_type_id": _INT8,
                    "return_type": "bigint",
                    "return_type_relation_id": None,
                    "is_set_returning_function": False,
                    "prorows": None,
                },
            ],
            "relationships": [],
        }
    )


def _col(
    table_id,
    table,
    name,
    fmt,
    *,
    is_nullable=True,
    is_identity=False,
    identity_generation=None,
    default_value=None,
    is_updatable=True,
):
    return {
        "table_id": table_id,
        "schema": "public",
        "table": table,
        "id": f"{table_id}.{name}",
        "ordinal_position": 1,
        "name": name,
        "default_value": default_value,
        "format": fmt,
        "is_identity": is_identity,
        "identity_generation": identity_generation,
        "is_nullable": is_nullable,
        "is_updatable": is_updatable,
    }


class TestPgTypeToTs(unittest.TestCase):
    def _emitter(self):
        return core._Emitter(_model(), "public", None)

    def test_scalars(self):
        e = self._emitter()
        self.assertEqual(e._pg_type_to_ts("public", "int8"), "number")
        self.assertEqual(e._pg_type_to_ts("public", "text"), "string")
        self.assertEqual(e._pg_type_to_ts("public", "bool"), "boolean")
        self.assertEqual(e._pg_type_to_ts("public", "jsonb"), "Json")
        self.assertEqual(e._pg_type_to_ts("public", "void"), "undefined")

    def test_unknown_and_arrays(self):
        e = self._emitter()
        # tsvector / range types are not mapped -> unknown.
        self.assertEqual(e._pg_type_to_ts("public", "tsvector"), "unknown")
        self.assertEqual(e._pg_type_to_ts("public", "int4range"), "unknown")
        # array of text -> (string)[] (Prettier later drops the parens).
        self.assertEqual(e._pg_type_to_ts("public", "_text"), "(string)[]")

    def test_enum_reference(self):
        e = self._emitter()
        self.assertEqual(
            e._pg_type_to_ts("public", "user_status"),
            'Database["public"][\'Enums\']["user_status"]',
        )

    def test_composite_reference(self):
        e = self._emitter()
        self.assertEqual(
            e._pg_type_to_ts("public", "address"),
            'Database["public"][\'CompositeTypes\']["address"]',
        )


class TestTables(unittest.TestCase):
    def setUp(self):
        self.ts = core.emit(_model())

    def test_row_required_and_nullable(self):
        # NOT NULL -> required; nullable json -> `| null`; enum ref nullable.
        self.assertIn('email: string', self.ts)
        self.assertIn('metadata: Json | null', self.ts)
        self.assertIn(
            'status: Database["public"]["Enums"]["user_status"] | null',
            self.ts,
        )

    def test_row_array_type(self):
        self.assertIn('tags: string[] | null', self.ts)

    def test_insert_optionality(self):
        block = self.ts.split('users: {')[1].split("Functions:")[0]
        insert = block.split("Insert:")[1].split("Update:")[0]
        # NOT NULL, no default -> required.
        self.assertIn('email: string', insert)
        # identity -> optional.
        self.assertIn('id?: number', insert)
        # NOT NULL but has a default -> optional.
        self.assertIn('created_at?: string', insert)

    def test_update_all_optional(self):
        block = self.ts.split('users: {')[1].split("Functions:")[0]
        update = block.split("Update:")[1].split("Relationships:")[0]
        self.assertIn('email?: string', update)
        self.assertIn('created_at?: string', update)

    def test_empty_relationships(self):
        block = self.ts.split('users: {')[1].split("Functions:")[0]
        self.assertIn("Relationships: []\n", block)  # present but empty


class TestEnumsAndConstants(unittest.TestCase):
    def setUp(self):
        self.ts = core.emit(_model())

    def test_enum_union(self):
        self.assertIn('user_status: "ONLINE" | "OFFLINE"', self.ts)

    def test_constants_export(self):
        self.assertIn("export const Constants = {", self.ts)
        self.assertIn('user_status: ["ONLINE", "OFFLINE"]', self.ts)
        self.assertIn("} as const", self.ts)


class TestCompositeTypes(unittest.TestCase):
    def setUp(self):
        self.ts = core.emit(_model())

    def test_composite_attributes(self):
        block = self.ts.split("CompositeTypes: {")[1]
        self.assertIn('address: {', block)
        # text -> string, int4 -> number; composite attributes are always nullable.
        self.assertIn('street: string | null', block)
        self.assertIn('zip: number | null', block)


class TestViews(unittest.TestCase):
    def setUp(self):
        self.ts = core.emit(_model())

    def test_non_updatable_view_has_no_insert_update(self):
        block = self.ts.split('active_users: {')[1].split("Functions:")[0]
        self.assertNotIn("Insert:", block)
        self.assertNotIn("Update:", block)
        self.assertIn('email: string | null', block)


class TestFunctions(unittest.TestCase):
    def setUp(self):
        self.ts = core.emit(_model())

    def test_scalar_function(self):
        block = self.ts.split('get_user_count:')[1][:200]
        self.assertIn("Args: never", block)
        self.assertIn("Returns: number", block)


class TestTailAssembly(unittest.TestCase):
    def test_section_headers_present(self):
        ts = core.emit(_model())
        self.assertIn("export type Database = {", ts)
        self.assertIn('  public: {', ts)
        for section in (
            "Tables:",
            "Views:",
            "Functions:",
            "Enums:",
            "CompositeTypes:",
        ):
            self.assertIn(section, ts)
        # Helper generics.
        for helper in (
            "export type Tables<",
            "export type TablesInsert<",
            "export type TablesUpdate<",
            "export type Enums<",
            "export type CompositeTypes<",
        ):
            self.assertIn(helper, ts)

    def test_json_alias_emitted(self):
        ts = core.emit(_model())
        self.assertTrue(
            ts.startswith(
                "export type Json =\n  | string\n  | number\n  | boolean\n  | null\n"
                "  | { [key: string]: Json | undefined }\n  | Json[]\n"
            )
        )

    # The key backend-client-js reads.
    def test_postgrest_version_marker_omitted_by_default(self):
        ts = core.emit(_model())
        self.assertNotIn("__InternalAmplify: {", ts)
        # But the tail Omit still references it.
        self.assertIn('Omit<Database, "__InternalAmplify">', ts)

    # The key backend-client-js reads.
    def test_postgrest_version_marker_stamped_when_versioned(self):
        ts = core.emit(_model(), postgrest_version="14.14")
        self.assertIn("__InternalAmplify: {", ts)
        self.assertIn('PostgrestVersion: "14.14"', ts)

    def test_default_schema_extract(self):
        ts = core.emit(_model(), default_schema="public")
        self.assertIn('Extract<keyof Database, "public">', ts)


class TestEmptySchema(unittest.TestCase):
    def test_empty_buckets_emit_never(self):
        model = {
            "schemas": [{"id": 1, "name": "public", "owner": "postgres"}],
            "tables": [],
            "views": [],
            "columns": [],
            "types": [],
            "functions": [],
            "relationships": [],
        }
        ts = core.emit(model)
        # Each empty section collapses to the postgres-meta `never` mapping.
        self.assertEqual(ts.count("[_ in never]: never"), 5)


_GOLDEN = os.path.join(os.path.dirname(__file__), "gen_types_golden")


def _golden(name):
    with open(os.path.join(_GOLDEN, name), encoding="utf-8") as f:
        return f.read()


class TestPrettierLayout(unittest.TestCase):
    """The output is what Prettier 3 (parser typescript, semi false) prints for
    postgres-meta's unformatted text, as postgres-meta serves it. The golden
    files are Prettier 3.8.3's output for each model's unformatted text."""

    def test_basic_model(self):
        self.assertEqual(core.emit(_model()), _golden("basic_model.ts"))

    def test_rich_model(self):
        # Relationships, function overloads with conflict errors, set-returning
        # functions, table arguments, composite and enum types, array unions,
        # Record<string, unknown>, keys that need quotes, non-ASCII names.
        with open(
            os.path.join(_GOLDEN, "rich_model.json"), encoding="utf-8"
        ) as f:
            model = json.load(f)
        self.assertEqual(
            core.emit(model, postgrest_version="14.14"),
            _golden("rich_model.ts"),
        )

    def test_lines_fit_except_the_fixed_helper_types(self):
        # Prettier keeps a line over 80 columns only when it cannot break it.
        ts = core.emit(_model())
        database = ts.split("type DatabaseWithoutInternals")[0]
        self.assertEqual(
            [line for line in database.splitlines() if len(line) > 80], []
        )

    def test_a_long_default_schema_breaks_its_type_arguments(self):
        ts = core.emit(_model(), default_schema="a_rather_long_schema_name_x")
        self.assertIn(
            "type DefaultSchema = DatabaseWithoutInternals[Extract<\n"
            "  keyof Database,\n"
            '  "a_rather_long_schema_name_x"\n'
            ">]\n",
            ts,
        )


class TestUnformattedFallback(unittest.TestCase):
    def test_text_the_layout_cannot_read_is_written_unformatted(self):
        # Still valid TypeScript, as postgres-meta built it before Prettier.
        with mock.patch.object(
            core.gen_types_format,
            "format_type_alias",
            side_effect=core.gen_types_format.FormatError("x"),
        ):
            ts = core.emit(_model())
        self.assertIn('export type Database = {\n', ts)
        self.assertIn('"users": {', ts)
        self.assertIn(
            "type DefaultSchema = DatabaseWithoutInternals"
            '[Extract<keyof Database, "public">]\n',
            ts,
        )
        self.assertTrue(ts.endswith("} as const\n"))


class TestJsHelper(unittest.TestCase):
    def test_non_ascii_emitted_raw_not_escaped(self):
        # Parity with postgres-meta's JSON.stringify: raw char, not \\uXXXX.
        self.assertEqual(core._js("café"), '"café"')
        self.assertEqual(core._js("日本語"), '"日本語"')


if __name__ == "__main__":
    unittest.main()
