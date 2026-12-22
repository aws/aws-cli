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
"""Target-agnostic half of ``gen-types``: catalog introspection + the flow.

Shared by ``aws amplifygen3 local gen-types`` (:mod:`amplifygen3.local.gen_types`,
psql over Docker against the local stack) and ``aws amplifygen3 backend
gen-types`` (:mod:`amplifygen3.backend.gen_types`, psql in the local backend
image through the branch's Postgres relay). Each leaf supplies only its edge -- how to reach the database (a
``query(sql) -> rows`` function) and its error/status hints; everything else
lives here:

* the ``pg_catalog`` introspection SQL and :func:`build_model`, ported from
  supabase/postgres-meta (``src/lib/sql/*.sql`` and
  ``PostgresMetaRelationships.ts``). Plain SQL over any role's catalog view, so
  it runs unchanged against either target; objects the connecting role has no
  privilege on are filtered out by the queries themselves;
* the argument table and option validation (:data:`GEN_TYPES_ARGS`,
  :func:`resolve_options`);
* :func:`generate` -- introspect, emit via
  :mod:`amplifygen3.gen_types_core`, and write to ``--output-file`` or stdout.

``out`` is the leaf's output sink (``success``/``info``/``error`` and
``json_mode``), as in :mod:`amplifygen3.db_commands_core`.
"""

import json
import os
import re
from typing import Callable

from awscli.customizations.amplifygen3 import _localfs
from awscli.customizations.amplifygen3 import db_commands_core, gen_types_core
from awscli.customizations.amplifygen3.output import NextStep

__all__ = [
    'GEN_TYPES_ARGS',
    'build_model',
    'generate',
    'resolve_options',
    'schema_filter_sql',
    'wrap_json',
]

# --- Catalog introspection ---------------------------------------------------
# Ported from supabase/postgres-meta (`src/lib/sql/*.sql`). Each query is wrapped
# in `json_agg` and run through a caller-supplied `query` function so the same
# builder works against any Postgres reachable over `psql`. The resulting model
# mirrors postgres-meta's `GeneratorMetadata` plus the merged relationship list
# (from `PostgresMetaRelationships.list`), so `gen_types_core.emit` can be a
# direct port of postgres-meta's TypeScript template.


def schema_filter_sql(included_schemas: list[str]) -> str:
    """Build the ``IN (...)`` fragment postgres-meta interpolates after a column ref.

    postgres-meta uses pg-format's ``literal``; these are schema identifiers we
    control (validated by the caller), so a simple single-quote escape is safe
    and keeps this dependency-free.
    """
    quoted = ", ".join(
        "'" + s.replace("'", "''") + "'" for s in sorted(included_schemas)
    )
    return f"IN ({quoted})"


def _schemas_sql(sf: str) -> str:
    return f"""
select
  n.oid::int8 as id,
  n.nspname as name,
  u.rolname as owner
from pg_namespace n, pg_roles u
where n.nspowner = u.oid
  and n.nspname {sf}
"""


def _tables_sql(sf: str) -> str:
    return f"""
SELECT
  c.oid :: int8 AS id,
  nc.nspname AS schema,
  c.relname AS name
FROM pg_namespace nc
  JOIN pg_class c ON nc.oid = c.relnamespace
WHERE
  nc.nspname {sf} AND
  c.relkind IN ('r', 'p')
  AND NOT pg_is_other_temp_schema(nc.oid)
  AND (
    pg_has_role(c.relowner, 'USAGE')
    OR has_table_privilege(c.oid, 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
    OR has_any_column_privilege(c.oid, 'SELECT, INSERT, UPDATE, REFERENCES')
  )
"""


def _views_sql(sf: str) -> str:
    return f"""
SELECT
  c.oid :: int8 AS id,
  n.nspname AS schema,
  c.relname AS name,
  (pg_relation_is_updatable(c.oid, false) & 20) = 20 AS is_updatable
FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE
  n.nspname {sf} AND
  c.relkind = 'v'
"""


def _columns_sql(sf: str) -> str:
    # Adapted from postgres-meta columns.sql (fields used by the emitter only).
    return f"""
SELECT
  c.oid :: int8 AS table_id,
  nc.nspname AS schema,
  c.relname AS "table",
  (c.oid || '.' || a.attnum) AS id,
  a.attnum AS ordinal_position,
  a.attname AS name,
  CASE WHEN a.atthasdef THEN pg_get_expr(ad.adbin, ad.adrelid) ELSE NULL END AS default_value,
  COALESCE(bt.typname, t.typname) AS format,
  a.attidentity IN ('a', 'd') AS is_identity,
  CASE a.attidentity WHEN 'a' THEN 'ALWAYS' WHEN 'd' THEN 'BY DEFAULT' ELSE NULL END AS identity_generation,
  NOT (a.attnotnull OR t.typtype = 'd' AND t.typnotnull) AS is_nullable,
  (
    c.relkind IN ('r', 'p')
    OR c.relkind IN ('v', 'f') AND pg_column_is_updatable(c.oid, a.attnum, FALSE)
  ) AS is_updatable
FROM pg_attribute a
  LEFT JOIN pg_attrdef ad ON a.attrelid = ad.adrelid AND a.attnum = ad.adnum
  JOIN (pg_class c JOIN pg_namespace nc ON c.relnamespace = nc.oid) ON a.attrelid = c.oid
  JOIN (pg_type t JOIN pg_namespace nt ON t.typnamespace = nt.oid) ON a.atttypid = t.oid
  LEFT JOIN (pg_type bt JOIN pg_namespace nbt ON bt.typnamespace = nbt.oid)
    ON t.typtype = 'd' AND t.typbasetype = bt.oid
WHERE
  nc.nspname {sf} AND
  NOT pg_is_other_temp_schema(nc.oid)
  AND a.attnum > 0
  AND NOT a.attisdropped
  AND (c.relkind IN ('r', 'v', 'm', 'f', 'p'))
  AND (
    pg_has_role(c.relowner, 'USAGE')
    OR has_column_privilege(c.oid, a.attnum, 'SELECT, INSERT, UPDATE, REFERENCES')
  )
"""


def _types_sql() -> str:
    # includeTableTypes + includeArrayTypes + includeSystemSchemas: no schema filter.
    return """
select
  t.oid::int8 as id,
  t.typname as name,
  n.nspname as schema,
  format_type(t.oid, null) as format,
  coalesce(t_enums.enums, '[]') as enums,
  coalesce(t_attributes.attributes, '[]') as attributes,
  nullif(t.typrelid::int8, 0) as type_relation_id
from pg_type t
  left join pg_namespace n on n.oid = t.typnamespace
  left join (
    select enumtypid, jsonb_agg(enumlabel order by enumsortorder) as enums
    from pg_enum group by enumtypid
  ) as t_enums on t_enums.enumtypid = t.oid
  left join (
    select oid,
      jsonb_agg(jsonb_build_object('name', a.attname, 'type_id', a.atttypid::int8) order by a.attnum asc) as attributes
    from pg_class c join pg_attribute a on a.attrelid = c.oid
    where c.relkind = 'c' and not a.attisdropped
    group by c.oid
  ) as t_attributes on t_attributes.oid = t.typrelid
where (
    t.typrelid = 0
    or (select c.relkind in ('c', 'r', 'v', 'm', 'p') from pg_class c where c.oid = t.typrelid)
  )
"""


def _functions_sql(sf: str) -> str:
    return f"""
with functions as (
  select
    p.*,
    coalesce(p.proargmodes, array_fill('i'::text, array[cardinality(coalesce(p.proallargtypes, p.proargtypes))])) as arg_modes,
    coalesce(p.proargnames, array_fill(''::text, array[cardinality(coalesce(p.proallargtypes, p.proargtypes))])) as arg_names,
    coalesce(p.proallargtypes, p.proargtypes) as arg_types,
    array_cat(
      array_fill(false, array[pronargs - pronargdefaults]),
      array_fill(true, array[pronargdefaults])) as arg_has_defaults
  from pg_proc as p
    join pg_namespace n on p.pronamespace = n.oid
  where n.nspname {sf} AND p.prokind = 'f'
)
select
  f.oid::int8 as id,
  n.nspname as schema,
  f.proname as name,
  coalesce(f_args.args, '[]') as args,
  pg_get_function_arguments(f.oid) as argument_types,
  f.prorettype::int8 as return_type_id,
  pg_get_function_result(f.oid) as return_type,
  nullif(rt.typrelid::int8, 0) as return_type_relation_id,
  f.proretset as is_set_returning_function,
  case when f.proretset then nullif(f.prorows, 0) else null end as prorows
from functions f
  left join pg_namespace n on f.pronamespace = n.oid
  left join pg_type rt on rt.oid = f.prorettype
  left join (
    select oid,
      jsonb_agg(jsonb_build_object('mode', t2.mode, 'name', name, 'type_id', type_id, 'has_default', has_default)) as args
    from (
      select oid,
        unnest(arg_modes) as mode,
        unnest(arg_names) as name,
        unnest(arg_types)::int8 as type_id,
        unnest(arg_has_defaults) as has_default
      from functions
    ) as t1,
    lateral (
      select case
        when t1.mode = 'i' then 'in'
        when t1.mode = 'o' then 'out'
        when t1.mode = 'b' then 'inout'
        when t1.mode = 'v' then 'variadic'
        else 'table'
      end as mode
    ) as t2
    group by t1.oid
  ) f_args on f_args.oid = f.oid
"""


def _table_relationships_sql(sf: str) -> str:
    return f"""
WITH pks_uniques_cols AS (
  SELECT connamespace, conrelid, jsonb_agg(column_info.cols) as cols
  FROM pg_constraint
  JOIN lateral (
    SELECT array_agg(cols.attname order by cols.attnum) as cols
    FROM ( select unnest(conkey) as col) _
    JOIN pg_attribute cols on cols.attrelid = conrelid and cols.attnum = col
  ) column_info ON TRUE
  WHERE contype IN ('p', 'u')
    and (select nspname from pg_namespace where oid = connamespace) <> 'pg_catalog'
    and (select nspname from pg_namespace where oid = connamespace) {sf}
  GROUP BY connamespace, conrelid
)
SELECT
  traint.conname AS foreign_key_name,
  ns1.nspname AS schema,
  tab.relname AS relation,
  column_info.cols AS columns,
  ns2.nspname AS referenced_schema,
  other.relname AS referenced_relation,
  column_info.refs AS referenced_columns,
  (column_info.cols IN (SELECT * FROM jsonb_array_elements(pks_uqs.cols))) AS is_one_to_one
FROM pg_constraint traint
JOIN LATERAL (
  SELECT
    jsonb_agg(cols.attname order by ord) AS cols,
    jsonb_agg(refs.attname order by ord) AS refs
  FROM unnest(traint.conkey, traint.confkey) WITH ORDINALITY AS _(col, ref, ord)
  JOIN pg_attribute cols ON cols.attrelid = traint.conrelid AND cols.attnum = col
  JOIN pg_attribute refs ON refs.attrelid = traint.confrelid AND refs.attnum = ref
  WHERE (select nspname from pg_namespace where oid = traint.connamespace) {sf}
) AS column_info ON TRUE
JOIN pg_namespace ns1 ON ns1.oid = traint.connamespace
JOIN pg_class tab ON tab.oid = traint.conrelid
JOIN pg_class other ON other.oid = traint.confrelid
JOIN pg_namespace ns2 ON ns2.oid = other.relnamespace
LEFT JOIN pks_uniques_cols pks_uqs ON pks_uqs.connamespace = traint.connamespace AND pks_uqs.conrelid = traint.conrelid
WHERE traint.contype = 'f'
AND traint.conparentid = 0
and ns1.nspname {sf}
"""


def _views_key_dependencies_sql(sf: str) -> str:
    # Adapted from postgres-meta views_key_dependencies.sql. The giant nested
    # replace() chain decodes pg_node_tree into JSON to trace view columns back
    # to their base-table origin; reproduced verbatim.
    return r"""
with recursive
pks_fks as (
  select contype::text as contype, conname, array_length(conkey, 1) as ncol,
    conrelid as resorigtbl, col as resorigcol, ord
  from pg_constraint
  left join lateral unnest(conkey) with ordinality as _(col, ord) on true
  where contype IN ('p', 'f')
  union
  select concat(contype, '_ref') as contype, conname, array_length(confkey, 1) as ncol,
    confrelid, col, ord
  from pg_constraint
  left join lateral unnest(confkey) with ordinality as _(col, ord) on true
  where contype='f'
  and (select nspname from pg_namespace where oid = connamespace) __SF__
),
views as (
  select c.oid as view_id, n.nspname as view_schema, c.relname as view_name, r.ev_action as view_definition
  from pg_class c
  join pg_namespace n on n.oid = c.relnamespace
  join pg_rewrite r on r.ev_class = c.oid
  where c.relkind in ('v', 'm')
    and n.nspname __SF__
),
transform_json as (
  select view_id, view_schema, view_name,
    replace(replace(replace(replace(replace(replace(replace(regexp_replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(
        view_definition::text,
         '<>'              , '()'
      ), ','               , ''
      ), E'\\{'            , ''
      ), E'\\}'            , ''
      ), ' :targetList '   , ',"targetList":'
      ), ' :resno '        , ',"resno":'
      ), ' :resorigtbl '   , ',"resorigtbl":'
      ), ' :resorigcol '   , ',"resorigcol":'
      ), '{'               , '{ :'
      ), '(('              , '{(('
      ), '({'              , '{({'
      ), ' :[^}{,]+'       , ',"":'              , 'g'
      ), ',"":}'           , '}'
      ), ',"":,'           , ','
      ), '{('              , '('
      ), '{,'              , '{'
      ), '('               , '['
      ), ')'               , ']'
      ), ' '             , ','
    )::json as view_definition
  from views
),
target_entries as(
  select view_id, view_schema, view_name,
    json_array_elements(view_definition->0->'targetList') as entry
  from transform_json
),
results as(
  select view_id, view_schema, view_name,
    (entry->>'resno')::int as view_column,
    (entry->>'resorigtbl')::oid as resorigtbl,
    (entry->>'resorigcol')::int as resorigcol
  from target_entries
),
recursion(view_id, view_schema, view_name, view_column, resorigtbl, resorigcol, is_cycle, path) as(
  select r.*, false, ARRAY[resorigtbl]
  from results r
  where view_schema __SF__
  union all
  select view.view_id, view.view_schema, view.view_name, view.view_column,
    tab.resorigtbl, tab.resorigcol, tab.resorigtbl = ANY(path), path || tab.resorigtbl
  from recursion view
  join results tab on view.resorigtbl=tab.view_id and view.resorigcol=tab.view_column
  where not is_cycle
),
repeated_references as(
  select view_id, view_schema, view_name, resorigtbl, resorigcol, array_agg(attname) as view_columns
  from recursion
  join pg_attribute vcol on vcol.attrelid = view_id and vcol.attnum = view_column
  group by view_id, view_schema, view_name, resorigtbl, resorigcol
)
select
  sch.nspname as table_schema,
  tbl.relname as table_name,
  rep.view_schema,
  rep.view_name,
  pks_fks.conname as constraint_name,
  pks_fks.contype as constraint_type,
  jsonb_agg(
    jsonb_build_object('table_column', col.attname, 'view_columns', view_columns) order by pks_fks.ord
  ) as column_dependencies
from repeated_references rep
join pks_fks using (resorigtbl, resorigcol)
join pg_class tbl on tbl.oid = rep.resorigtbl
join pg_attribute col on col.attrelid = tbl.oid and col.attnum = rep.resorigcol
join pg_namespace sch on sch.oid = tbl.relnamespace
group by sch.nspname, tbl.relname, rep.view_schema, rep.view_name, pks_fks.conname, pks_fks.contype, pks_fks.ncol
having ncol = array_length(array_agg(row(col.attname, view_columns) order by pks_fks.ord), 1)
""".replace("__SF__", sf)


def _merge_relationships(
    table_rels: list[dict], view_key_deps: list[dict]
) -> list[dict]:
    """Port of PostgresMetaRelationships.list -- fan a table FK out across every
    view that exposes the referencing/referenced columns (view->table,
    table->view, view->view)."""

    def cartesian(all_entries: list[list[str]]) -> list[list[str]]:
        results: list[list[str]] = [[]]
        for entries in all_entries:
            results = [r + [e] for r in results for e in entries]
        return results

    def expand(col_deps: list[dict]) -> list[dict]:
        table_columns = [cd["table_column"] for cd in col_deps]
        perms = cartesian([cd["view_columns"] for cd in col_deps])
        return [
            {"tableColumns": table_columns, "viewColumns": vc} for vc in perms
        ]

    view_rels: list[dict] = []
    for r in table_rels:
        v2t = [
            vkd
            for vkd in view_key_deps
            if vkd["table_schema"] == r["schema"]
            and vkd["table_name"] == r["relation"]
            and vkd["constraint_name"] == r["foreign_key_name"]
            and vkd["constraint_type"] == "f"
        ]
        t2v = [
            vkd
            for vkd in view_key_deps
            if vkd["table_schema"] == r["referenced_schema"]
            and vkd["table_name"] == r["referenced_relation"]
            and vkd["constraint_name"] == r["foreign_key_name"]
            and vkd["constraint_type"] == "f_ref"
        ]
        for vtkd in v2t:
            for e in expand(vtkd["column_dependencies"]):
                view_rels.append(
                    {
                        "foreign_key_name": r["foreign_key_name"],
                        "schema": vtkd["view_schema"],
                        "relation": vtkd["view_name"],
                        "columns": e["viewColumns"],
                        "is_one_to_one": r["is_one_to_one"],
                        "referenced_schema": r["referenced_schema"],
                        "referenced_relation": r["referenced_relation"],
                        "referenced_columns": r["referenced_columns"],
                    }
                )
        for tvkd in t2v:
            for e in expand(tvkd["column_dependencies"]):
                view_rels.append(
                    {
                        "foreign_key_name": r["foreign_key_name"],
                        "schema": r["schema"],
                        "relation": r["relation"],
                        "columns": r["columns"],
                        "is_one_to_one": r["is_one_to_one"],
                        "referenced_schema": tvkd["view_schema"],
                        "referenced_relation": tvkd["view_name"],
                        "referenced_columns": e["viewColumns"],
                    }
                )
        for vtkd in v2t:
            for e in expand(vtkd["column_dependencies"]):
                for tvkd in t2v:
                    for e2 in expand(tvkd["column_dependencies"]):
                        view_rels.append(
                            {
                                "foreign_key_name": r["foreign_key_name"],
                                "schema": vtkd["view_schema"],
                                "relation": vtkd["view_name"],
                                "columns": e["viewColumns"],
                                "is_one_to_one": r["is_one_to_one"],
                                "referenced_schema": tvkd["view_schema"],
                                "referenced_relation": tvkd["view_name"],
                                "referenced_columns": e2["viewColumns"],
                            }
                        )
    return table_rels + view_rels


def build_model(
    query: Callable[[str], list], included_schemas: list[str]
) -> dict:
    """Run every catalog query and assemble the introspection model.

    ``query(sql)`` must run one SQL statement and return the parsed rows (a list
    of dicts). ``included_schemas`` are the schemas to generate for (types are
    always fetched across all schemas so base/foreign type names resolve).
    """
    sf = schema_filter_sql(included_schemas)
    schemas = query(_schemas_sql(sf))
    tables = query(_tables_sql(sf))
    views = query(_views_sql(sf))
    columns = query(_columns_sql(sf))
    types = query(_types_sql())
    functions = query(_functions_sql(sf))
    functions = [
        f
        for f in functions
        if f.get("return_type") not in ("trigger", "event_trigger")
    ]
    table_rels = query(_table_relationships_sql(sf))
    view_key_deps = query(_views_key_dependencies_sql(sf))
    relationships = _merge_relationships(table_rels, view_key_deps)
    return {
        "schemas": [s for s in schemas if s["name"] in included_schemas],
        "tables": tables,
        "views": views,
        "columns": columns,
        "types": types,
        "functions": functions,
        "relationships": relationships,
    }


def wrap_json(sql: str) -> str:
    """Wrap ``sql`` so psql prints its rows as one JSON array (``-tA``)."""
    return (
        f"SELECT coalesce(json_agg(t), '[]'::json)::text FROM (\n{sql}\n) t;"
    )


def target_query(target) -> Callable[[str], list]:
    """``query(sql) -> rows`` (what :func:`build_model` takes) over a db
    target's ``run_sql_text``: the local stack's or a cloud branch's."""

    def query(sql):
        return json.loads(target.run_sql_text(wrap_json(sql)).strip() or "[]")

    return query


# --- CLI flow ----------------------------------------------------------------

# A Postgres identifier we are willing to interpolate into the schema filter.
_SCHEMA_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")

#: Where the types go when --output-file is not given: the current directory.
DEFAULT_OUTPUT_FILE = "types.ts"

#: The first lines of every generated file, so nobody edits it by hand. It carries
#: no date, so running the command twice writes the same file.
AUTO_GENERATED_HEADER = "// This file was auto-generated. Do not edit.\n\n"

GEN_TYPES_ARGS = [
    {
        'name': 'schema',
        'required': False,
        'help_text': (
            'Comma-separated list of Postgres schemas to generate types '
            'for. Defaults to "public".'
        ),
    },
    {
        'name': 'default-schema',
        'required': False,
        'help_text': (
            'The schema that the tail helper generics, such as Tables<> and '
            'Enums<>, default to. Defaults to "public" when present, else '
            'the first requested schema.'
        ),
    },
    {
        'name': 'postgrest-version',
        'required': False,
        'help_text': (
            'When set, stamps the PostgrestVersion marker '
            'into the generated Database type.'
        ),
    },
    {
        'name': 'output-file',
        'required': False,
        'help_text': (
            'Path to write the generated TypeScript to. Defaults to '
            'types.ts in the current directory. A file already there is '
            'replaced.'
        ),
    },
    {
        'name': 'language',
        'required': False,
        'default': 'typescript',
        'help_text': (
            'Output language. Only "typescript" is supported (the default).'
        ),
    },
]


def resolve_options(args, out):
    """Validate the flags; return ``(schemas, default_schema, postgrest_version)``.

    Argument checks that need nothing but this machine (the output file must
    be writable here), so a leaf runs this before touching its target.
    """
    language = getattr(args, "language", None) or "typescript"
    if language != "typescript":
        out.error(
            "unsupported_language",
            f"Unsupported types language: {language!r}",
            resolution="Only 'typescript' is supported: --language typescript",
        )

    schemas = [
        s.strip()
        for s in (getattr(args, "schema", None) or "public").split(",")
        if s.strip()
    ]
    if not schemas:
        schemas = ["public"]
    bad = [s for s in schemas if not _SCHEMA_NAME_RE.match(s)]
    if bad:
        out.error(
            "invalid_schema",
            f"Invalid schema name(s): {', '.join(bad)}",
            resolution="Schema names must be valid Postgres identifiers",
        )

    default_schema = getattr(args, "default_schema", None) or (
        "public" if "public" in schemas else schemas[0]
    )
    # An unknown --default-schema is otherwise emitted as
    # Extract<keyof Database, "<value>">, which silently resolves to `never` in
    # TypeScript -- breaking the Tables<>/Enums<> helper generics with no error.
    if default_schema not in schemas:
        out.error(
            "invalid_default_schema",
            f"--default-schema {default_schema!r} is not among the requested "
            f"schemas ({', '.join(schemas)})",
            resolution="Pass --default-schema as one of the --schema values",
        )
    db_commands_core.refuse_unwritable_output_file(_output_path(args), out)
    return schemas, default_schema, getattr(args, "postgrest_version", None)


def _output_path(args):
    """Where :func:`generate` writes the types: ``--output-file``, else
    :data:`DEFAULT_OUTPUT_FILE`."""
    return getattr(args, "output_file", None) or DEFAULT_OUTPUT_FILE


def generate(args, out, make_query, options, *, status_hint, next_steps=None):
    """Introspect via ``make_query()``, emit TypeScript, and write it out.

    ``make_query`` returns the target's ``query(sql) -> rows`` function; it is
    called inside the introspection guard so a failure to reach the database
    surfaces as ``introspection_error`` with ``status_hint`` as the resolution:
    a str, or a function of the error's message that returns one.
    ``options`` is :func:`resolve_options`' result.
    """
    schemas, default_schema, postgrest_version = options

    if not out.json_mode:
        out.info(
            f"Reading {'schema' if len(schemas) == 1 else 'schemas'} {', '.join(schemas)}..."
        )

    try:
        model = build_model(make_query(), schemas)
    except (
        Exception
    ) as e:  # surface a clean CLI error for any introspection failure
        resolution = (
            status_hint(str(e)) if callable(status_hint) else status_hint
        )
        out.error("introspection_error", str(e), resolution=resolution)

    # A requested schema absent from the DB is otherwise silently dropped by the
    # filter in build_model, emitting a types file with no Tables/Views/Enums for
    # it and no diagnostic. Fail loudly so a typo doesn't commit empty types.
    found = {s.get("name") for s in model.get("schemas", [])}
    missing = [s for s in schemas if s not in found]
    if missing:
        out.error(
            "schema_not_found",
            f"Requested schema(s) not found in the database: {', '.join(missing)}",
            resolution="Verify the schema exists, or adjust --schema",
        )

    # emit accesses model fields directly and raises plain exceptions (e.g.
    # KeyError) on a malformed model; since `model` comes from live introspection
    # an unexpected shape must surface as a structured error, not a raw traceback
    # -- matching the build_model guard above.
    try:
        ts = gen_types_core.emit(
            model,
            default_schema=default_schema,
            postgrest_version=postgrest_version,
        )
    except Exception as e:
        out.error(
            "emit_failed",
            str(e),
            resolution="The introspected schema produced an unexpected model shape; please report this",
        )

    out_path = _output_path(args)
    # The header goes on every run's file, and the file is replaced, never
    # appended to, so a second run writes what the first did.
    ts = AUTO_GENERATED_HEADER + ts
    if not ts.endswith("\n"):
        ts += "\n"
    # Map a write failure (missing parent dir, permission denied, read-only
    # path) to a structured CLI error like every other failure path, rather
    # than dumping a raw OSError traceback.
    try:
        # UTF-8, not the platform default: the emitter preserves raw
        # non-ASCII identifiers/enum values, which a non-UTF-8 locale would
        # fail to encode (or mangle) on write.
        _localfs.write_text(
            _localfs.localfs(), out_path, ts, encoding="utf-8", atomic=False
        )
    except OSError as e:
        out.error(
            "write_failed",
            str(e),
            resolution=db_commands_core.output_file_resolution(out_path),
        )
    out.success(
        "Wrote TypeScript types",
        data={
            "file": out_path,
            "schemas": ",".join(schemas),
            "bytes": len(ts),
        },
        next_steps=[_import_step(out_path), *(next_steps or [])],
    )


def _import_step(path):
    """The next step after the types are written: import the ``Database`` type
    from the file and pass it to the client. The import names the file without
    its ``.ts``, as TypeScript imports it."""
    module = os.fspath(path).replace(os.sep, "/")
    if module.endswith(".ts"):
        module = module[: -len(".ts")]
    if not module.startswith((".", "/")):
        module = "./" + module
    import_line = f"import type {{ Database }} from '{module}'"
    return NextStep(
        "Import the Database type, then pass it to "
        "createClient<Database>(url, key)",
        import_line,
        json_text=f"{import_line}   # then: createClient<Database>(url, key)",
    )
