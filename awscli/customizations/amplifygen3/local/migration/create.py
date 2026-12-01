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
"""``aws amplifygen3 local migration create --description <value>`` -- scaffold a migration file.

Writes an empty, timestamped
``migrations/<YYYYMMDDHHMMSS>_<slug>.sql`` file (local; no endpoint) that
``aws amplifygen3 local migration apply`` will pick up. The timestamp prefix
orders migrations, so it is the current UTC second or, when a file there
already has that one or a later one, one second past the latest
(``apply.new_migration_stamp``); the slug is derived from the description.
"""

from datetime import datetime, timezone

from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.output import NextStep
from awscli.customizations.amplifygen3.local.migration.apply import (
    MIGRATIONS_DIR,
    slugify_migration_name,
    write_new_migration,
)


__all__ = ['MigrationCreateCommand']

# argparse derives a positional's dest from its name verbatim; "description"
# has no dash, so parsed_args.description holds the value.
_DESCRIPTION_ARG = 'description'


def cmd_migration_create(args, out):
    """Scaffold an empty timestamped migration file from a description."""
    description = getattr(args, _DESCRIPTION_ARG, None) or ''
    slug = slugify_migration_name(description)
    # A description with no ASCII alphanumerics (e.g. "---" or "日本語") slugifies
    # to "", which would yield "{timestamp}_.sql" -- rejected by the migration
    # naming convention that apply/reset enforce. Reject it up front.
    if not slug:
        out.error(
            "invalid_name",
            "Description must contain at least one ASCII letter or digit",
        )

    filepath = write_new_migration(
        out, slug, f"-- {description}\n\n", datetime.now(timezone.utc)
    )
    filename = filepath.name

    # The instruction stays its own step in JSON; a terminal says it in the
    # step after it, with the command to run.
    edit_sql = f"Edit {MIGRATIONS_DIR}/{filename} with your SQL"
    out.success(
        f"Created {MIGRATIONS_DIR}/{filename}",
        data={"path": str(filepath), "filename": filename},
        next_steps=[
            NextStep(None, None, json_text=edit_sql),
            NextStep(
                f"{edit_sql}, then apply it",
                "aws amplifygen3 local migration apply",
            ),
        ],
    )


class MigrationCreateCommand(LocalBaseCommand):
    NAME = 'create'
    DESCRIPTION = (
        'Scaffold an empty, timestamped SQL migration file under migrations/. '
        'The filename is migrations/<YYYYMMDDHHMMSS>_<slug>.sql, where the slug '
        'is derived from the description. The timestamp is the current UTC '
        'time, or one second past the latest migration file\'s when that is not '
        'earlier, so the new file sorts after every existing one. Local-only '
        '(writes a file; no cloud call). Apply it with '
        '``aws amplifygen3 local migration apply``.'
    )
    ARG_TABLE = [
        {
            # A named ``--description`` flag rather than a bare positional:
            # agents (and the AWS CLI everywhere else) reach for a flag first,
            # and a flag quotes multi-word values naturally. dest stays
            # ``description`` so ``parsed_args.description`` is unchanged.
            'name': _DESCRIPTION_ARG,
            'required': True,
            'cli_type_name': 'string',
            'help_text': (
                'Short description of the migration; used to build the '
                'migration filename slug. Quote multi-word values, for '
                'example: --description "add orders table".'
            ),
        },
    ]

    def _run(self, parsed_args, parsed_globals, out):
        cmd_migration_create(parsed_args, out)
