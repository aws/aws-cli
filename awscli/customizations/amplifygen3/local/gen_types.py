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
"""``aws amplifygen3 local gen-types`` -- emit the client SDK ``Database`` type.

Introspects a Postgres database's ``pg_catalog`` and emits the ``Database`` type
shape the client SDK's PostgREST query engine consumes
(Tables/Views/Functions/Enums/CompositeTypes per schema, plus the tail helper
generics and the runtime ``Constants`` export).

This leaf is the LOCAL edge: it logs in as amplify_admin, the login a deployed
backend's introspection uses, through the local db leaves' target
(``local/db/_leaf.py`` ``connect_local``), so objects that login cannot access
are omitted, as in the cloud, and psql runs in the running stack's container.
The catalog SQL, option validation and emit/write flow are target-agnostic and
live in
:mod:`awscli.customizations.amplifygen3.backend_core.gen_types_catalog` (shared with the
cloud leaf, ``aws amplifygen3 backend gen-types``); the pure
``model -> TypeScript`` emitter is
:mod:`awscli.customizations.amplifygen3.backend_core.gen_types_core`.
"""

from awscli.customizations.amplifygen3.output import json_only
from awscli.customizations.amplifygen3.backend_core import gen_types_catalog
from awscli.customizations.amplifygen3.local.db._leaf import connect_local
from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.local._runtime import (
    RuntimeHelpMixin,
)

__all__ = ['LocalGenTypesCommand']

# --- CLI leaf ----------------------------------------------------------------


def cmd_gen_types(args, out, connect=connect_local):
    """Emit TypeScript ``Database`` types from the LOCAL stack's schema."""
    options = gen_types_catalog.resolve_options(args, out)
    # Local is implicit: introspect the running local stack's DB as
    # amplify_admin, with the preflight the local db leaves run.
    target = connect(out)
    gen_types_catalog.generate(
        args,
        out,
        lambda: gen_types_catalog.target_query(target),
        options,
        status_hint=target.status_hint,
        # The types were just read from the running stack: a terminal names
        # only the import step; JSON keeps this one.
        next_steps=[json_only("aws amplifygen3 local status")],
    )


class LocalGenTypesCommand(RuntimeHelpMixin, LocalBaseCommand):
    NAME = 'gen-types'
    DESCRIPTION = (
        'Emit the TypeScript "Database" type for the backend client SDK by introspecting '
        'the local development stack\'s Postgres schema. Reads the running '
        'stack\'s DB connection from amplify.local.json and runs the pg_catalog '
        'introspection with psql in the running stack\'s container ({runtime} '
        'required), then '
        'emits the Tables/Views/Functions/Enums/CompositeTypes shape the SDK\'s '
        'PostgREST query engine consumes. Writes them to types.ts in the current '
        'directory, or to --output-file, replacing a file already there. '
        'For a cloud environment\'s backend, use '
        '``aws amplifygen3 backend gen-types``.'
    )
    ARG_TABLE = gen_types_catalog.GEN_TYPES_ARGS

    REQUIRES_RUNTIME = True

    def _run(self, parsed_args, parsed_globals, out):
        cmd_gen_types(parsed_args, out)
