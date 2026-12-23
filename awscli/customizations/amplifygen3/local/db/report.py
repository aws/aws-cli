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
"""``aws amplifygen3 local db report`` -- run every diagnostic to CSV files.

Runs all of the read-only diagnostics in :data:`amplifygen3.backend_core.dbexec_core.INSPECT_SQL` against the
running local stack and writes one ``<name>.csv`` per diagnostic into
``--output-dir``.

Every diagnostic is written into a temp staging directory FIRST; the CSVs are
only moved into ``--output-dir`` once every diagnostic has succeeded or been
skipped (``calls`` and ``outliers`` on a database without pg_stat_statements,
with a warning each). Any other failure thus leaves NO partial set of CSVs in the
user's output directory, and the staging dir is always cleaned up (the
``finally``), even when ``out.error`` raises.

The target-agnostic flow (shared with ``aws amplifygen3 db report``)
lives in :mod:`amplifygen3.backend_core.db_commands_core`; this module is the local edge.
"""

from awscli.customizations.amplifygen3.backend_core import db_commands_core
from awscli.customizations.amplifygen3.local.db._leaf import connect_local
from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.local._runtime import (
    RuntimeHelpMixin,
)

__all__ = ['LocalDbReportCommand']


def cmd_db_report(args, out):
    """Run the shared ``db report`` flow against the local stack."""
    db_commands_core.run_report(args, out, connect_local)


class LocalDbReportCommand(RuntimeHelpMixin, LocalBaseCommand):
    NAME = 'report'
    DESCRIPTION = (
        'Run every read-only Postgres diagnostic against the local development '
        'stack and write one <name>.csv per diagnostic into --output-dir '
        '(default: current directory). Runs psql in the running stack\'s container '
        '({runtime} required). ' + db_commands_core.REPORT_OUTCOME_HELP + ' '
        'Use "db inspect <name>" to run a single diagnostic.'
    )
    ARG_TABLE = db_commands_core.REPORT_ARGS

    REQUIRES_RUNTIME = True

    def _run(self, parsed_args, parsed_globals, out):
        cmd_db_report(parsed_args, out)
