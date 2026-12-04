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
"""``aws amplifygen3 db inspect`` -- cloud ``db inspect``.

Runs the shared ``db inspect`` flow (:mod:`amplifygen3.db_commands_core`) over
the cloud edges in :mod:`amplifygen3.backend.db._leaf`; only the description
and the picker for a left-out diagnostic name are leaf-specific.
"""

from awscli.customizations.amplifygen3 import db_commands_core, dbexec_core
from awscli.customizations.amplifygen3.backend.db._leaf import (
    PSQL_NOTE,
    TARGET_NOTE,
    BackendDbLeaf,
)
from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.prompts import (
    HEADLESS_REASON,
    is_headless,
    pick_required_option,
)

# The shared positional, optional here so a left-out name can be picked.
# ``local db inspect`` keeps it required: its leaves do not prompt.
_INSPECT_ARGS = [
    dict(
        arg,
        nargs='?',
        # The synopsis does not bracket a positional on its own.
        synopsis='[<name>]',
        help_text=(
            arg['help_text'] + ' If omitted, the command lists the '
            'diagnostics to pick from; in CI (CI=true) you must pass it.'
        ),
    )
    for arg in db_commands_core.INSPECT_ARGS
]

__all__ = ['BackendDbInspectCommand']


class BackendDbInspectCommand(BackendDbLeaf):
    NAME = 'inspect'
    DESCRIPTION = (
        'Run one read-only Postgres diagnostic against the backend database '
        'and render its rows. Choose the diagnostic with the positional name '
        '(db-stats, bloat, blocking, calls, index-stats, locks, '
        'long-running-queries, outliers, replication-slots, role-stats, '
        'table-stats, vacuum-stats, traffic-profile). Some diagnostics '
        '(calls, outliers) require the pg_stat_statements extension. Use '
        '``aws amplifygen3 db report`` to run every diagnostic at once. '
        'Without a name, the command lists the diagnostics to pick from; '
        'in CI (CI=true) you '
        'must pass one. ' + TARGET_NOTE + PSQL_NOTE
    )
    ARGS = _INSPECT_ARGS

    def _run(self, parsed_args, out, connect):
        if getattr(parsed_args, 'name', None) is None:
            parsed_args.name = _pick_diagnostic()
        db_commands_core.run_inspect(parsed_args, out, connect)


def _pick_diagnostic():
    """The diagnostic to run, picked from the fixed catalog; no call made."""
    names = dbexec_core.inspect_names()
    if is_headless():
        raise ValidationError(
            'A diagnostic name is required. A headless environment was '
            f'detected ({HEADLESS_REASON}), so it cannot be picked '
            'interactively.',
            hint='Pass one of: ' + ', '.join(names),
        )
    return pick_required_option(
        'Select the diagnostic to run:',
        {name: name for name in names},
    )
