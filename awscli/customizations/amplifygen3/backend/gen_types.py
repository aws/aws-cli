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
"""``aws amplifygen3 backend gen-types`` -- cloud ``gen-types``.

The cloud counterpart of ``aws amplifygen3 local gen-types``: runs the shared
introspect/emit flow (:mod:`amplifygen3.backend_core.gen_types_catalog`) through the
branch's Postgres relay, via the ``backend db`` leaf base
(:mod:`amplifygen3.backend.db._leaf`) -- the same target resolution, psql in
the local backend image (or the host psql 16+ ``--psql`` names) and Amplify
output as ``backend db query``.

The catalog queries run as the backend's database role rather than the local
``postgres`` superuser, so a table, view or column that role has
no privilege on is left out of the generated types (the queries filter on
``has_table_privilege``/``has_column_privilege``, as postgres-meta does).
"""

from awscli.customizations.amplifygen3.backend.db._leaf import (
    PSQL_NOTE,
    TARGET_NOTE,
    BackendDbLeaf,
)
from awscli.customizations.amplifygen3.backend_core import (
    db_commands_core,
    gen_types_catalog,
)

__all__ = ['BackendGenTypesCommand']


class BackendGenTypesCommand(BackendDbLeaf):
    NAME = 'gen-types'
    DESCRIPTION = (
        'Emit the TypeScript "Database" type for the backend client SDK by '
        "introspecting the backend database's pg_catalog: the "
        'Tables/Views/Functions/Enums/CompositeTypes shape the SDK\'s '
        'PostgREST query engine consumes. Writes them to types.ts in the current '
        'directory, or to --output-file, replacing a file already there. '
        'Objects the connecting role cannot access are omitted. '
        + TARGET_NOTE
        + PSQL_NOTE
        + ' For the local stack, use '
        '``aws amplifygen3 local gen-types``.'
    )
    ARGS = gen_types_catalog.GEN_TYPES_ARGS
    CLIENT = 'psql'

    def _run(self, parsed_args, out, connect):
        options = gen_types_catalog.resolve_options(parsed_args, out)
        target = connect(out)
        gen_types_catalog.generate(
            parsed_args,
            out,
            lambda: gen_types_catalog.target_query(target),
            options,
            status_hint=lambda message: db_commands_core.target_hint(
                target,
                message,
            ),
        )
