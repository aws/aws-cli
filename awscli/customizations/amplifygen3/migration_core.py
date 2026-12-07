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
"""Shared core for the local and cloud ``migration list`` leaves.

``aws amplifygen3 local migration list`` and ``aws amplifygen3 backend
migration list`` both diff the project's ``migrations/*.sql`` files against an
applied set; only where the applied set comes from differs (the local stack's
``/mgmt/migrations`` vs. a cloud environment's deployment history). This
module holds the target-agnostic half -- the file naming convention, reading
the migration ids, and building the applied/pending rows -- so the cloud leaf
does not import ``local/``. Like :mod:`amplifygen3.seed_core` it raises plain
exceptions and never touches an output sink.
"""

import re
from pathlib import Path


__all__ = [
    'MIGRATIONS_DIR',
    'MIGRATION_PATTERN',
    'build_rows',
    'migration_display_name',
    'migration_id',
    'read_local_migration_ids',
]

MIGRATIONS_DIR = "migrations"
MIGRATION_PATTERN = re.compile(r"^\d{14}_.+\.sql$")


def migration_id(name):
    """A migration's id: its file name without the ``.sql`` suffix.

    The local stack reports ids already stripped; the service reports
    the file names, so both sides are normalized through here.
    """
    return name.removesuffix(".sql")


def read_local_migration_ids():
    """Return the ids of ``migrations/*.sql`` in filename order.

    Resolved against the current working directory (the project root). A
    missing directory is an empty list. Raises ``ValueError`` for a file that
    breaks the naming convention.
    """
    migrations_dir = Path.cwd() / MIGRATIONS_DIR
    if not migrations_dir.exists():
        return []
    ids = []
    for f in sorted(migrations_dir.glob("*.sql")):
        if not MIGRATION_PATTERN.match(f.name):
            raise ValueError(
                f"Migration file '{f.name}' doesn't follow naming convention. "
                f"Expected format: 20260624235000_description.sql"
            )
        ids.append(migration_id(f.name))
    return ids


def migration_display_name(mid):
    """The description part after the leading ``<14-digit-timestamp>_``.

    Falls back to the full id when it does not follow the convention.
    """
    head, sep, tail = mid.partition("_")
    if sep and head.isdigit():
        return tail
    return mid


def build_rows(applied_at_by_id, local_ids):
    """Ordered rows over the union of local files and applied migrations.

    Listing the union means a migration applied on the target but missing
    locally still shows (and vice versa). ``applied_at_by_id`` maps an applied
    id to its applied-at value ("" if unknown).
    """
    rows = []
    for mid in sorted(set(local_ids) | set(applied_at_by_id)):
        applied = mid in applied_at_by_id
        rows.append(
            {
                "id": mid,
                "name": migration_display_name(mid),
                "applied": "yes" if applied else "no",
                "applied_at": applied_at_by_id.get(mid, "") if applied else "",
            }
        )
    return rows
