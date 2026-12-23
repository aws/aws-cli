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
"""``aws amplifygen3 db report`` -- cloud ``db report``.

Runs the shared ``db report`` flow (:mod:`amplifygen3.backend_core.db_commands_core`) over
the cloud edges in :mod:`amplifygen3.backend.db._leaf`; only the description
is leaf-specific.
"""

from awscli.customizations.amplifygen3.backend.db._leaf import (
    PSQL_NOTE,
    TARGET_NOTE,
    BackendDbLeaf,
)
from awscli.customizations.amplifygen3.backend_core import db_commands_core

__all__ = ['BackendDbReportCommand']


class BackendDbReportCommand(BackendDbLeaf):
    NAME = 'report'
    DESCRIPTION = (
        'Run every read-only Postgres diagnostic against the backend '
        'database and write one <name>.csv per diagnostic into --output-dir '
        '(default: current directory). '
        + db_commands_core.REPORT_OUTCOME_HELP
        + ' '
        + TARGET_NOTE
        + PSQL_NOTE
    )
    ARGS = db_commands_core.REPORT_ARGS

    def _run(self, parsed_args, out, connect):
        db_commands_core.run_report(parsed_args, out, connect)
