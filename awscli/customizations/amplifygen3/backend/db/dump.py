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
"""``aws amplifygen3 db dump`` -- cloud ``db dump``.

Runs the shared ``db dump`` flow (:mod:`amplifygen3.backend_core.db_commands_core`) over
the cloud edges in :mod:`amplifygen3.backend.db._leaf`; only the description
is leaf-specific.
"""

from awscli.customizations.amplifygen3.backend.db._leaf import (
    PG_DUMP_NOTE,
    TARGET_NOTE,
    BackendDbLeaf,
)
from awscli.customizations.amplifygen3.backend_core import db_commands_core

__all__ = ['BackendDbDumpCommand']


class BackendDbDumpCommand(BackendDbLeaf):
    NAME = 'dump'
    DESCRIPTION = (
        'Run pg_dump against the backend database. Writes the dump to '
        '--output-file or prints it to stdout. With --schema the named '
        "schemas are dumped verbatim; without it, the schemas the backend manages "
        'itself (auth, the one recording applied migrations, and storage '
        'and realtime, which it reserves) are excluded '
        'so the dump captures your own data. So that your own login can '
        "restore it, the dump leaves out the backend's event triggers, its "
        "roles' default privileges and the comments on its extensions, and "
        'creates the extensions schema only when it is missing. '
        + TARGET_NOTE
        + PG_DUMP_NOTE
    )
    ARGS = db_commands_core.DUMP_ARGS
    CLIENT = 'pg_dump'

    def _run(self, parsed_args, out, connect):
        db_commands_core.run_dump(parsed_args, out, connect)
