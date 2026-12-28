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
"""Emit the ``Database`` TypeScript type from an introspection model.

Shared core for the *hybrid* (local and cloud) ``gen-types`` command,
mirroring :mod:`awscli.customizations.amplifygen3.backend_core.seed_core`: it is deliberately
output-agnostic (raises plain exceptions; never touches an ``Output``) and
target-agnostic (takes a plain introspection model + options, returns a
string), so the local leaf (``local/gen_types.py``) and the cloud leaf
(``backend/gen_types.py``) share one emitter rather than forking it.

A faithful Python port of supabase/postgres-meta
``src/server/templates/typescript.ts``, with its metadata marker named
``__InternalAmplify``: the key backend-client-js reads the PostgREST version
from (its ``BackendClient`` type parameters). postgres-meta builds
that text unformatted and runs it through Prettier before serving it;
:mod:`awscli.customizations.amplifygen3.backend_core.gen_types_format` ports that step, so
:func:`emit` returns the laid-out text postgres-meta serves, with no Node
dependency and no live database.

Only the model->TypeScript half of ``gen-types`` lives here. The catalog SQL and the introspect/emit flow live in
:mod:`awscli.customizations.amplifygen3.backend_core.gen_types_catalog`; each leaf supplies
only the database connection (local: a Docker psql container; cloud: the same
image's psql through the branch's Postgres relay).
"""

import json
from typing import Dict, List, Optional

from awscli.customizations.amplifygen3.backend_core import gen_types_format


__all__ = [
    'DEFAULT_SCHEMA',
    'VALID_FUNCTION_ARGS_MODE',
    'VALID_UNNAMED_FUNCTION_ARG_TYPES',
    'emit',
]

# The schema whose Tables/Views/Enums/CompositeTypes the tail helper generics
# (Tables<>, Enums<>, ...) default to when no explicit schema is requested.
DEFAULT_SCHEMA = "public"

# json/jsonb/text OIDs -- the only unnamed single-arg types PostgREST exposes.
# Consumed by _function_is_exposed to decide which functions the SDK can call.
VALID_UNNAMED_FUNCTION_ARG_TYPES = {114, 3802, 25}
VALID_FUNCTION_ARGS_MODE = {"in", "inout", "variadic"}

# Base scalar type name -> TS type, from postgres-meta pgTypeToTsType.
_NUMBER_TYPES = {"int2", "int4", "int8", "float4", "float8", "numeric"}
_STRING_TYPES = {
    "bytea",
    "bpchar",
    "varchar",
    "date",
    "text",
    "citext",
    "time",
    "timetz",
    "timestamp",
    "timestamptz",
    "uuid",
    "vector",
    "interval",
}


def _js(value) -> str:
    """Match JS JSON.stringify for the value kinds this template emits.

    ``ensure_ascii=False`` so a non-ASCII identifier/enum value is emitted as the
    raw character, exactly as postgres-meta's ``JSON.stringify`` does -- Python's
    default would escape it as ``\\uXXXX`` and break byte-parity with the
    reference emitter (the generated types are source-committed).
    """
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _bool(value) -> str:
    return "true" if value else "false"


class _Emitter:
    def __init__(
        self,
        model: Dict,
        default_schema: str,
        postgrest_version: Optional[str],
    ):
        self.default_schema = default_schema
        self.postgrest_version = postgrest_version

        self.schemas = sorted(model["schemas"], key=lambda s: s["name"])
        # Sort the lists whose cross-schema "first match" fallback in
        # _pg_type_to_ts (enum_types[0]/table_row_types[0]/...) would otherwise be
        # order-dependent on DB row order -- the introspection queries carry no
        # ORDER BY, so an unsorted list makes a duplicated-across-schemas type name
        # resolve nondeterministically, producing spurious diffs in the generated
        # (source-committed) types. Keyed (name, schema) for a stable order.
        self.tables = sorted(
            model["tables"], key=lambda t: (t["name"], t["schema"])
        )
        self.views = sorted(
            model["views"], key=lambda v: (v["name"], v["schema"])
        )
        self.columns = model["columns"]
        self.types = sorted(
            model["types"], key=lambda t: (t["name"], t["schema"])
        )
        self.functions = model["functions"]
        relationships = sorted(
            model["relationships"],
            key=lambda r: (
                r["foreign_key_name"],
                r["referenced_relation"],
                json.dumps(r["referenced_columns"]),
            ),
        )
        self.relationships = relationships

        schema_names = {s["name"] for s in self.schemas}
        self.schema_names = schema_names

        # Per-schema buckets, mirroring introspectionBySchema.
        self.by_schema: Dict[str, Dict[str, list]] = {
            s["name"]: {
                "tables": [],
                "views": [],
                "functions": [],
                "enums": [],
                "composites": [],
            }
            for s in self.schemas
        }

        self.columns_by_table_id: Dict[int, List[dict]] = {}
        self.tables_names_by_table_id: Dict[int, str] = {}
        self.types_by_id: Dict[int, dict] = {}
        self.relation_type_by_ids: Dict[int, dict] = {}

        tables_like = list(self.tables) + list(self.views)
        for tl in tables_like:
            self.columns_by_table_id[tl["id"]] = []
            self.tables_names_by_table_id[tl["id"]] = tl["name"]
        for col in self.columns:
            if col["table_id"] in self.columns_by_table_id:
                self.columns_by_table_id[col["table_id"]].append(col)
        for tid in self.columns_by_table_id:
            self.columns_by_table_id[tid].sort(key=lambda c: c["name"])

        for t in self.types:
            self.types_by_id[t["id"]] = t
            if t.get("type_relation_id"):
                self.relation_type_by_ids[t["id"]] = t
            if t["schema"] in self.by_schema:
                if len(t["enums"]) > 0:
                    self.by_schema[t["schema"]]["enums"].append(t)
                if len(t["attributes"]) > 0:
                    self.by_schema[t["schema"]]["composites"].append(t)

        # Relationships grouped by "schema.relation".
        self.rels_by_relation: Dict[str, List[dict]] = {}
        for r in self.relationships:
            self.rels_by_relation.setdefault(
                f"{r['schema']}.{r['relation']}", []
            ).append(r)

        for table in self.tables:
            if table["schema"] in self.by_schema:
                self.by_schema[table["schema"]]["tables"].append(
                    {
                        "table": table,
                        "relationships": self._get_relationships(table),
                    }
                )
        for view in self.views:
            if view["schema"] in self.by_schema:
                self.by_schema[view["schema"]]["views"].append(
                    {
                        "view": view,
                        "relationships": self._get_relationships(view),
                    }
                )

        for fn in self.functions:
            if fn["schema"] not in self.by_schema:
                continue
            # Sort args on a shallow copy rather than mutating the caller-supplied
            # model in place: this emitter is target-agnostic and a shared/cached
            # model could be reused (e.g. across the local and cloud leaves).
            fn = {**fn, "args": sorted(fn["args"], key=lambda a: a["name"])}
            in_args = [
                a for a in fn["args"] if a["mode"] in VALID_FUNCTION_ARGS_MODE
            ]
            if self._function_is_exposed(fn, in_args):
                self.by_schema[fn["schema"]]["functions"].append(
                    {"fn": fn, "inArgs": in_args}
                )

        for s in self.by_schema.values():
            s["tables"].sort(key=lambda x: x["table"]["name"])
            s["views"].sort(key=lambda x: x["view"]["name"])
            s["functions"].sort(key=lambda x: x["fn"]["name"])
            s["enums"].sort(key=lambda x: x["name"])
            s["composites"].sort(key=lambda x: x["name"])

    # --- helpers ---------------------------------------------------------

    def _get_relationships(self, obj: dict) -> List[dict]:
        candidates = self.rels_by_relation.get(
            f"{obj['schema']}.{obj['name']}"
        )
        if not candidates:
            return []
        return [
            r for r in candidates if r["referenced_schema"] == obj["schema"]
        ]

    def _get_table_name_from_relation_id(
        self, relation_id, return_type_id
    ) -> Optional[str]:
        if not relation_id:
            return None
        if relation_id in self.tables_names_by_table_id:
            return self.tables_names_by_table_id[relation_id]
        reltype = (
            self.relation_type_by_ids.get(return_type_id)
            if return_type_id
            else None
        )
        return reltype["name"] if reltype else None

    def _function_is_exposed(self, fn: dict, in_args: List[dict]) -> bool:
        if len(in_args) == 0:
            return True
        if not any(a["name"] == "" for a in in_args):
            return True

        def all_unnamed_defaulted_valid() -> bool:
            for arg in in_args:
                if arg["name"] == "":
                    if not (
                        arg["has_default"]
                        and arg["type_id"] in VALID_UNNAMED_FUNCTION_ARG_TYPES
                    ):
                        return False
            return True

        if all_unnamed_defaulted_valid():
            return True
        if len(in_args) == 1 and in_args[0]["name"] == "":
            tid = in_args[0]["type_id"]
            if tid in VALID_UNNAMED_FUNCTION_ARG_TYPES:
                return True
            if self.relation_type_by_ids.get(tid):
                # embedded (table-row) function, or table-row for error reporting
                return True
        return False

    def _pg_type_to_ts(self, schema_name: str, pg_type: str) -> str:
        if pg_type == "bool":
            return "boolean"
        if pg_type in _NUMBER_TYPES:
            return "number"
        if pg_type in _STRING_TYPES:
            return "string"
        if pg_type in ("json", "jsonb"):
            return "Json"
        if pg_type == "void":
            return "undefined"
        if pg_type == "record":
            return "Record<string, unknown>"
        if pg_type.startswith("_"):
            return f"({self._pg_type_to_ts(schema_name, pg_type[1:])})[]"

        enum_types = [
            t
            for t in self.types
            if t["name"] == pg_type and len(t["enums"]) > 0
        ]
        if enum_types:
            et = next(
                (t for t in enum_types if t["schema"] == schema_name),
                enum_types[0],
            )
            if et["schema"] in self.schema_names:
                return f"Database[{_js(et['schema'])}]['Enums'][{_js(et['name'])}]"
            return "|".join(_js(v) for v in et["enums"])

        composite_types = [
            t
            for t in self.types
            if t["name"] == pg_type and len(t["attributes"]) > 0
        ]
        if composite_types:
            ct = next(
                (t for t in composite_types if t["schema"] == schema_name),
                composite_types[0],
            )
            if ct["schema"] in self.schema_names:
                return f"Database[{_js(ct['schema'])}]['CompositeTypes'][{_js(ct['name'])}]"
            return "unknown"

        table_row_types = [t for t in self.tables if t["name"] == pg_type]
        if table_row_types:
            trt = next(
                (t for t in table_row_types if t["schema"] == schema_name),
                table_row_types[0],
            )
            if trt["schema"] in self.schema_names:
                return f"Database[{_js(trt['schema'])}]['Tables'][{_js(trt['name'])}]['Row']"
            return "unknown"

        view_row_types = [t for t in self.views if t["name"] == pg_type]
        if view_row_types:
            vrt = next(
                (t for t in view_row_types if t["schema"] == schema_name),
                view_row_types[0],
            )
            if vrt["schema"] in self.schema_names:
                return f"Database[{_js(vrt['schema'])}]['Views'][{_js(vrt['name'])}]['Row']"
            return "unknown"

        return "unknown"

    def _nullable_union(self, ts_type: str, is_nullable: bool) -> str:
        if ts_type in ("unknown", "any") or not is_nullable:
            return ts_type
        return f"{ts_type} | null"

    def _column_def(
        self,
        schema_name: str,
        name: str,
        fmt: str,
        is_nullable: bool,
        is_optional: bool,
    ) -> str:
        opt = "?" if is_optional else ""
        return f"{_js(name)}{opt}: {self._nullable_union(self._pg_type_to_ts(schema_name, fmt), is_nullable)}"

    def _relationship_def(self, r: dict) -> str:
        return (
            "{\n"
            f"      foreignKeyName: {_js(r['foreign_key_name'])}\n"
            f"      columns: {_js(r['columns'])}\n"
            f"isOneToOne: {_bool(r['is_one_to_one'])}\n"
            f"      referencedRelation: {_js(r['referenced_relation'])}\n"
            f"      referencedColumns: {_js(r['referenced_columns'])}\n"
            "    }"
        )

    # --- function return types -------------------------------------------

    def _function_return_type(self, schema_name: str, fn: dict) -> str:
        table_args = [a for a in fn["args"] if a["mode"] == "table"]
        if table_args:
            parts = []
            for a in table_args:
                t = self.types_by_id.get(a["type_id"])
                ts = (
                    self._pg_type_to_ts(schema_name, t["name"])
                    if t
                    else "unknown"
                )
                parts.append(f"{_js(a['name'])}: {ts}")
            return "{\n              " + ",".join(parts) + "\n            }"

        rel = None
        bucket = self.by_schema.get(schema_name)
        if bucket:
            for entry in bucket["tables"]:
                if entry["table"]["id"] == fn["return_type_relation_id"]:
                    rel = entry["table"]
                    break
            if rel is None:
                for entry in bucket["views"]:
                    if entry["view"]["id"] == fn["return_type_relation_id"]:
                        rel = entry["view"]
                        break
        if rel is not None:
            cols = self.columns_by_table_id[rel["id"]]
            defs = [
                self._column_def(
                    schema_name,
                    c["name"],
                    c["format"],
                    c["is_nullable"],
                    False,
                )
                for c in cols
            ]
            return "{\n              " + ",\n".join(defs) + "\n            }"

        t = self.types_by_id.get(fn["return_type_id"])
        if t:
            return self._pg_type_to_ts(schema_name, t["name"])
        return "unknown"

    def _function_ts_return_type(self, fn: dict, return_type: str) -> str:
        setof_info = ""
        return_table_name = self._get_table_name_from_relation_id(
            fn["return_type_relation_id"], fn["return_type_id"]
        )
        returns_setof_table = (
            fn["is_set_returning_function"]
            and fn["return_type_relation_id"] is not None
        )
        returns_multiple_rows = fn["prorows"] is not None and fn["prorows"] > 1

        if return_table_name:
            setof_info = (
                "SetofOptions: {\n"
                '        from: "*"\n'
                f"        to: {_js(return_table_name)}\n"
                f"        isOneToOne: {_bool(not returns_multiple_rows)}\n"
                f"        isSetofReturn: {_bool(fn['is_set_returning_function'])}\n"
                "      }"
            )
        if len(fn["args"]) == 1:
            relation_type = self.relation_type_by_ids.get(
                fn["args"][0]["type_id"]
            )
            if relation_type:
                source_table = relation_type["format"]
                if returns_setof_table and return_table_name:
                    setof_info = (
                        "SetofOptions: {\n"
                        f"          from: {_js(source_table)}\n"
                        f"          to: {_js(return_table_name)}\n"
                        f"          isOneToOne: {_bool(not returns_multiple_rows)}\n"
                        "          isSetofReturn: true\n"
                        "        }"
                    )
                elif return_table_name and not returns_setof_table:
                    setof_info = (
                        "SetofOptions: {\n"
                        f"            from: {_js(source_table)}\n"
                        f"            to: {_js(return_table_name)}\n"
                        "            isOneToOne: true\n"
                        "            isSetofReturn: false\n"
                        "          }"
                    )

        collapsible_single_row = (
            not returns_multiple_rows
        ) and return_table_name is not None
        suffix = (
            "[]"
            if (fn["is_set_returning_function"] and not collapsible_single_row)
            else ""
        )
        return f"{return_type}{suffix}\n                          {setof_info}"

    def _has_table_row_error(self, fn: dict, in_args: List[dict]) -> bool:
        return (
            len(in_args) == 1
            and in_args[0]["name"] == ""
            and self.relation_type_by_ids.get(in_args[0]["type_id"])
            is not None
            and self._get_table_name_from_relation_id(
                fn["return_type_relation_id"], fn["return_type_id"]
            )
            is None
        )

    def _conflict_error(
        self, schema_name: str, fns: List[dict], fn: dict, in_args: List[dict]
    ) -> Optional[str]:
        if len(fns) <= 1:
            return None
        if len(in_args) == 0:
            conflicting = [
                f
                for f in fns
                if f["fn"] is not fn
                and len(f["inArgs"]) == 1
                and f["inArgs"][0]["name"] == ""
                and f["inArgs"][0]["has_default"]
            ]
            if conflicting:
                cfn = conflicting[0]
                rt = self.types_by_id.get(cfn["fn"]["return_type_id"])
                rt_name = rt["name"] if rt else "unknown"
                return (
                    f"Could not choose the best candidate function between: {schema_name}.{fn['name']}(), "
                    f"{schema_name}.{fn['name']}( => {rt_name}). Try renaming the parameters or the function "
                    f"itself in the database so function overloading can be resolved"
                )
        if len(in_args) == 1 and in_args[0]["name"] != "":
            conflicting = [
                f
                for f in fns
                if f["fn"] is not fn
                and len(f["inArgs"]) == 1
                and f["inArgs"][0]["name"] == in_args[0]["name"]
                and f["inArgs"][0]["type_id"] != in_args[0]["type_id"]
            ]
            if conflicting:
                all_conflicting = [{"fn": fn, "inArgs": in_args}] + conflicting
                all_conflicting.sort(
                    key=lambda f: (
                        f["inArgs"][0]["type_id"] if f["inArgs"] else 0
                    )
                )
                parts = []
                for f in all_conflicting:
                    argstr = ", ".join(
                        f"{a['name'] or ''} => {(self.types_by_id.get(a['type_id']) or {}).get('name', 'unknown')}"
                        for a in f["inArgs"]
                    )
                    parts.append(f"{schema_name}.{fn['name']}({argstr})")
                return (
                    f"Could not choose the best candidate function between: {', '.join(parts)}. "
                    f"Try renaming the parameters or the function itself in the database so function "
                    f"overloading can be resolved"
                )
        return None

    def _args_type(self, schema_name: str, in_args: List[dict]) -> str:
        parts = []
        for a in in_args:
            t = self.types_by_id.get(a["type_id"])
            ts = (
                self._pg_type_to_ts(schema_name, t["name"]) if t else "unknown"
            )
            opt = "?" if a["has_default"] else ""
            parts.append(f"{_js(a['name'])}{opt}: {ts}")
        return "{ " + ",".join(parts) + " }"

    def _function_signatures(self, schema_name: str, fns: List[dict]) -> str:
        out = []
        for entry in fns:
            fn, in_args = entry["fn"], entry["inArgs"]
            args_type = "never"
            return_type = self._function_return_type(schema_name, fn)

            conflict = self._conflict_error(schema_name, fns, fn, in_args)
            if conflict:
                if len(in_args) > 0:
                    args_type = self._args_type(schema_name, in_args)
                return_type = f"{{ error: true }} & {_js(conflict)}"
            elif self._has_table_row_error(fn, in_args):
                if len(in_args) > 0:
                    args_type = self._args_type(schema_name, in_args)
                msg = (
                    f"the function {schema_name}.{fn['name']} with parameter or with a single unnamed "
                    f"json/jsonb parameter, but no matches were found in the schema cache"
                )
                return_type = f"{{ error: true }} & {_js(msg)}"
            elif len(in_args) > 0:
                args_type = self._args_type(schema_name, in_args)

            out.append(
                f"{{ Args: {args_type}; Returns: {self._function_ts_return_type(fn, return_type)} }}"
            )
        return " |\n".join(out)

    # --- top-level assembly ----------------------------------------------

    def _schema_block(self, schema: dict) -> str:
        name = schema["name"]
        bucket = self.by_schema[name]
        schema_functions = bucket["functions"]

        # Tables
        if not bucket["tables"]:
            tables_body = "[_ in never]: never"
        else:
            table_defs = []
            for entry in bucket["tables"]:
                table, relationships = entry["table"], entry["relationships"]
                cols = self.columns_by_table_id[table["id"]]
                row_lines = [
                    self._column_def(
                        name, c["name"], c["format"], c["is_nullable"], False
                    )
                    for c in cols
                ]
                for f in schema_functions:
                    if f["fn"]["argument_types"] == table["name"]:
                        row_lines.append(
                            f"{_js(f['fn']['name'])}: "
                            f"{self._nullable_union(self._function_return_type(name, f['fn']), True)}"
                        )
                insert_lines = []
                update_lines = []
                for c in cols:
                    if c["identity_generation"] == "ALWAYS":
                        insert_lines.append(f"{_js(c['name'])}?: never")
                        update_lines.append(f"{_js(c['name'])}?: never")
                        continue
                    is_optional_insert = (
                        c["is_nullable"]
                        or c["is_identity"]
                        or c["default_value"] is not None
                    )
                    insert_lines.append(
                        self._column_def(
                            name,
                            c["name"],
                            c["format"],
                            c["is_nullable"],
                            is_optional_insert,
                        )
                    )
                    update_lines.append(
                        self._column_def(
                            name,
                            c["name"],
                            c["format"],
                            c["is_nullable"],
                            True,
                        )
                    )
                rel_defs = ",".join(
                    self._relationship_def(r) for r in relationships
                )
                table_defs.append(
                    f"{_js(table['name'])}: {{\n"
                    f"                  Row: {{\n                    {','.join(row_lines)}\n                  }}\n"
                    f"                  Insert: {{\n                    {','.join(insert_lines)}\n                  }}\n"
                    f"                  Update: {{\n                    {','.join(update_lines)}\n                  }}\n"
                    f"                  Relationships: [\n                    {rel_defs}\n                  ]\n"
                    f"                }}"
                )
            tables_body = ",".join(table_defs)

        # Views
        if not bucket["views"]:
            views_body = "[_ in never]: never"
        else:
            view_defs = []
            for entry in bucket["views"]:
                view, relationships = entry["view"], entry["relationships"]
                cols = self.columns_by_table_id[view["id"]]
                row_lines = [
                    self._column_def(
                        name, c["name"], c["format"], c["is_nullable"], False
                    )
                    for c in cols
                ]
                for f in schema_functions:
                    if f["fn"]["argument_types"] == view["name"]:
                        row_lines.append(
                            f"{_js(f['fn']['name'])}: "
                            f"{self._nullable_union(self._function_return_type(name, f['fn']), True)}"
                        )
                if view["is_updatable"]:
                    insert_lines = []
                    update_lines = []
                    for c in cols:
                        if not c["is_updatable"]:
                            insert_lines.append(f"{_js(c['name'])}?: never")
                            update_lines.append(f"{_js(c['name'])}?: never")
                        else:
                            insert_lines.append(
                                self._column_def(
                                    name, c["name"], c["format"], True, True
                                )
                            )
                            update_lines.append(
                                self._column_def(
                                    name, c["name"], c["format"], True, True
                                )
                            )
                    io_block = (
                        f"Insert: {{\n                           {','.join(insert_lines)}\n                         }}\n"
                        f"                         Update: {{\n                           {','.join(update_lines)}\n                         }}\n                        "
                    )
                else:
                    io_block = ""
                rel_defs = ",".join(
                    self._relationship_def(r) for r in relationships
                )
                view_defs.append(
                    f"{_js(view['name'])}: {{\n"
                    f"                  Row: {{\n                    {','.join(row_lines)}\n                  }}\n"
                    f"                  {io_block}Relationships: [\n                    {rel_defs}\n                  ]\n"
                    f"                }}"
                )
            views_body = ",".join(view_defs)

        # Functions
        if not schema_functions:
            functions_body = "[_ in never]: never"
        else:
            grouped: Dict[str, List[dict]] = {}
            for f in schema_functions:
                grouped.setdefault(f["fn"]["name"], []).append(f)
            for fn_name in grouped:
                grouped[fn_name].sort(
                    key=lambda x: (
                        x["fn"]["argument_types"],
                        x["fn"]["return_type"],
                    )
                )
            fn_entries = []
            for fn_name, fns in grouped.items():
                fn_entries.append(
                    f"{_js(fn_name)}:\n{self._function_signatures(name, fns)}"
                )
            functions_body = ",\n".join(fn_entries)

        # Enums
        if not bucket["enums"]:
            enums_body = "[_ in never]: never"
        else:
            enums_body = ",".join(
                f"{_js(e['name'])}: {'|'.join(_js(v) for v in e['enums'])}"
                for e in bucket["enums"]
            )

        # CompositeTypes
        if not bucket["composites"]:
            composites_body = "[_ in never]: never"
        else:
            comp_defs = []
            for ct in bucket["composites"]:
                attr_lines = []
                for attr in ct["attributes"]:
                    t = self.types_by_id.get(attr["type_id"])
                    ts = (
                        self._nullable_union(
                            self._pg_type_to_ts(name, t["name"]), True
                        )
                        if t
                        else "unknown"
                    )
                    attr_lines.append(f"{_js(attr['name'])}: {ts}")
                comp_defs.append(
                    f"{_js(ct['name'])}: {{\n                        {','.join(attr_lines)}\n                      }}"
                )
            composites_body = ",".join(comp_defs)

        return (
            f"{_js(name)}: {{\n"
            f"          Tables: {{\n            {tables_body}\n          }}\n"
            f"          Views: {{\n            {views_body}\n          }}\n"
            f"          Functions: {{\n            {functions_body}\n          }}\n"
            f"          Enums: {{\n            {enums_body}\n          }}\n"
            f"          CompositeTypes: {{\n            {composites_body}\n          }}\n"
            f"        }}"
        )

    def _constants(self) -> str:
        parts = []
        for schema in self.schemas:
            enums = self.by_schema[schema["name"]]["enums"]
            enum_lines = ",".join(
                f"{_js(e['name'])}: [{', '.join(_js(v) for v in e['enums'])}]"
                for e in enums
            )
            parts.append(
                f"{_js(schema['name'])}: {{\n          Enums: {{\n            {enum_lines}\n          }}\n        }}"
            )
        return ",".join(parts)

    def emit(self) -> str:
        if self.postgrest_version:
            internal = (
                "// Allows to automatically instantiate createClient with right options\n"
                "  // instead of createClient<Database, { PostgrestVersion: 'XX' }>(URL, KEY)\n"
                "  __InternalAmplify: {\n"
                f"    PostgrestVersion: {_js(self.postgrest_version)}\n"
                "  }"
            )
        else:
            internal = ""

        schema_blocks = ",".join(self._schema_block(s) for s in self.schemas)
        database = f"""{{
  {internal}
  {schema_blocks}
}}"""
        constants = f"""{{
  {self._constants()}
}}"""
        # postgres-meta's text, laid out as the Prettier step it runs lays it
        # out (gen_types_format); the fixed parts are kept already laid out.
        try:
            return self._laid_out(database, constants)
        except gen_types_format.FormatError:
            # Text the layout port cannot read is still valid TypeScript:
            # write it as postgres-meta built it, before its Prettier step.
            return self._unformatted(database, constants)

    def _laid_out(self, database, constants):
        default_schema = gen_types_format.format_type_alias(
            "type DefaultSchema = ",
            f"DatabaseWithoutInternals[Extract<keyof Database, {_js(self.default_schema)}>]",
        )
        return (
            _JSON_TYPE
            + "\n"
            + gen_types_format.format_type_alias(
                "export type Database = ", database
            )
            + "\n"
            + _HELPER_TYPES.replace("@DEFAULT_SCHEMA@\n", default_schema)
            + "\n"
            + gen_types_format.format_const_object(
                "export const Constants = ", constants, " as const"
            )
        )

    def _unformatted(self, database, constants):
        default_schema = (
            "type DefaultSchema = DatabaseWithoutInternals"
            f"[Extract<keyof Database, {_js(self.default_schema)}>]\n"
        )
        return (
            _JSON_TYPE
            + "\n"
            + f"export type Database = {database}\n"
            + "\n"
            + _HELPER_TYPES.replace("@DEFAULT_SCHEMA@\n", default_schema)
            + "\n"
            + f"export const Constants = {constants} as const\n"
        )


# The parts of the output that do not depend on the model, as Prettier lays
# out postgres-meta's text for them. type DefaultSchema names the default
# schema, so it is laid out per run.
_JSON_TYPE = """export type Json =
  | string
  | number
  | boolean
  | null
  | { [key: string]: Json | undefined }
  | Json[]
"""

_HELPER_TYPES = """type DatabaseWithoutInternals = Omit<Database, "__InternalAmplify">

@DEFAULT_SCHEMA@

export type Tables<
  DefaultSchemaTableNameOrOptions extends
    | keyof (DefaultSchema["Tables"] & DefaultSchema["Views"])
    | { schema: keyof DatabaseWithoutInternals },
  TableName extends DefaultSchemaTableNameOrOptions extends {
    schema: keyof DatabaseWithoutInternals
  }
    ? keyof (DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"] &
        DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Views"])
    : never = never,
> = DefaultSchemaTableNameOrOptions extends {
  schema: keyof DatabaseWithoutInternals
}
  ? (DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"] &
      DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Views"])[TableName] extends {
      Row: infer R
    }
    ? R
    : never
  : DefaultSchemaTableNameOrOptions extends keyof (DefaultSchema["Tables"] &
        DefaultSchema["Views"])
    ? (DefaultSchema["Tables"] &
        DefaultSchema["Views"])[DefaultSchemaTableNameOrOptions] extends {
        Row: infer R
      }
      ? R
      : never
    : never

export type TablesInsert<
  DefaultSchemaTableNameOrOptions extends
    | keyof DefaultSchema["Tables"]
    | { schema: keyof DatabaseWithoutInternals },
  TableName extends DefaultSchemaTableNameOrOptions extends {
    schema: keyof DatabaseWithoutInternals
  }
    ? keyof DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"]
    : never = never,
> = DefaultSchemaTableNameOrOptions extends {
  schema: keyof DatabaseWithoutInternals
}
  ? DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"][TableName] extends {
      Insert: infer I
    }
    ? I
    : never
  : DefaultSchemaTableNameOrOptions extends keyof DefaultSchema["Tables"]
    ? DefaultSchema["Tables"][DefaultSchemaTableNameOrOptions] extends {
        Insert: infer I
      }
      ? I
      : never
    : never

export type TablesUpdate<
  DefaultSchemaTableNameOrOptions extends
    | keyof DefaultSchema["Tables"]
    | { schema: keyof DatabaseWithoutInternals },
  TableName extends DefaultSchemaTableNameOrOptions extends {
    schema: keyof DatabaseWithoutInternals
  }
    ? keyof DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"]
    : never = never,
> = DefaultSchemaTableNameOrOptions extends {
  schema: keyof DatabaseWithoutInternals
}
  ? DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"][TableName] extends {
      Update: infer U
    }
    ? U
    : never
  : DefaultSchemaTableNameOrOptions extends keyof DefaultSchema["Tables"]
    ? DefaultSchema["Tables"][DefaultSchemaTableNameOrOptions] extends {
        Update: infer U
      }
      ? U
      : never
    : never

export type Enums<
  DefaultSchemaEnumNameOrOptions extends
    | keyof DefaultSchema["Enums"]
    | { schema: keyof DatabaseWithoutInternals },
  EnumName extends DefaultSchemaEnumNameOrOptions extends {
    schema: keyof DatabaseWithoutInternals
  }
    ? keyof DatabaseWithoutInternals[DefaultSchemaEnumNameOrOptions["schema"]]["Enums"]
    : never = never,
> = DefaultSchemaEnumNameOrOptions extends {
  schema: keyof DatabaseWithoutInternals
}
  ? DatabaseWithoutInternals[DefaultSchemaEnumNameOrOptions["schema"]]["Enums"][EnumName]
  : DefaultSchemaEnumNameOrOptions extends keyof DefaultSchema["Enums"]
    ? DefaultSchema["Enums"][DefaultSchemaEnumNameOrOptions]
    : never

export type CompositeTypes<
  PublicCompositeTypeNameOrOptions extends
    | keyof DefaultSchema["CompositeTypes"]
    | { schema: keyof DatabaseWithoutInternals },
  CompositeTypeName extends PublicCompositeTypeNameOrOptions extends {
    schema: keyof DatabaseWithoutInternals
  }
    ? keyof DatabaseWithoutInternals[PublicCompositeTypeNameOrOptions["schema"]]["CompositeTypes"]
    : never = never,
> = PublicCompositeTypeNameOrOptions extends {
  schema: keyof DatabaseWithoutInternals
}
  ? DatabaseWithoutInternals[PublicCompositeTypeNameOrOptions["schema"]]["CompositeTypes"][CompositeTypeName]
  : PublicCompositeTypeNameOrOptions extends keyof DefaultSchema["CompositeTypes"]
    ? DefaultSchema["CompositeTypes"][PublicCompositeTypeNameOrOptions]
    : never
"""


def emit(
    model: Dict,
    default_schema: str = DEFAULT_SCHEMA,
    postgrest_version: Optional[str] = None,
) -> str:
    """Emit the ``Database`` TypeScript for an introspection model, laid out as
    Prettier lays out postgres-meta's (:mod:`gen_types_format`).

    ``model`` is the normalized introspection dict (schemas/tables/views/
    columns/types/functions/relationships) the local leaf builds from the
    catalog; ``default_schema`` is the schema the tail helper generics default
    to; ``postgrest_version``, when set, stamps the ``__InternalAmplify`` marker.
    Raises plain exceptions (KeyError on a malformed model); never touches an
    ``Output``.
    """
    return _Emitter(model, default_schema, postgrest_version).emit()
