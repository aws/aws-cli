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
the migration ids, and building the applied/pending rows with each one's
drift -- so the cloud leaf does not import ``local/``. Like
:mod:`amplifygen3.seed_core` it raises plain exceptions and never touches an
output sink.
"""

import re
from pathlib import Path

from awscli.customizations.amplifygen3 import _localfs

__all__ = [
    'CHECKSUM_MISMATCH',
    'MIGRATIONS_DIR',
    'MIGRATION_PATTERN',
    'MISSING_LOCALLY',
    'OUT_OF_ORDER',
    'build_rows',
    'migration_display_name',
    'migration_id',
    'newest_applied_id',
    'read_local_migration_ids',
    'status_text',
]

MIGRATIONS_DIR = "migrations"
MIGRATION_PATTERN = re.compile(r"^\d{14}_.+\.sql$")

# A row's ``drift``: how its file disagrees with what the target applied.
# Each is a state the target refuses, or that a database rebuilt from the
# files would not reproduce, so a list that showed the row as plain applied
# or pending would hide it. A row has at most one; ``None`` when it agrees.
#: Applied, and no file in migrations/ has its id.
MISSING_LOCALLY = "missing_locally"
#: Pending, and it sorts before the newest applied migration
#: (:func:`newest_applied_id`): the target refuses it as out of order.
OUT_OF_ORDER = "out_of_order"
#: Applied, and its file's SQL no longer has the checksum it was applied
#: with. Only the local stack reports checksums.
CHECKSUM_MISMATCH = "checksum_mismatch"

_DRIFT_LABELS = {
    MISSING_LOCALLY: "missing locally",
    OUT_OF_ORDER: "out of order",
    CHECKSUM_MISMATCH: "file changed",
}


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
    if not _localfs.localfs().exists(migrations_dir):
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


def _is_file_id(mid):
    """True when ``mid`` is an id a migration file can have.

    The local ledger also holds ids no file has (``local reset``'s
    ``__reset_<stamp>__``, the gateway's ``mig-<secs>``), which neither a
    deploy nor the local stack compares.
    """
    return bool(MIGRATION_PATTERN.match(f"{mid}.sql"))


def _order_key(by_file_name):
    """The key the target puts migrations in order by.

    A deployment orders its whole stack by id; the local per-file apply
    compares file names (``<id>.sql``), the order ``local migration apply``
    posts them in. The two differ only for an id that is another plus a
    suffix sorting before ``.sql`` (``_a`` and ``_a-b``).
    """
    if by_file_name:
        return lambda mid: f"{mid}.sql"
    return lambda mid: mid


def newest_applied_id(applied_ids, *, by_file_name=False):
    """The applied migration every new one must sort after, or ``None``.

    Only ids a file can have take part (:func:`_is_file_id`).
    """
    return max(
        (mid for mid in applied_ids if _is_file_id(mid)),
        key=_order_key(by_file_name),
        default=None,
    )


def build_rows(
    applied_at_by_id, local_ids, *, changed_ids=(), by_file_name=False
):
    """Ordered rows over the union of local files and applied migrations.

    Listing the union means a migration applied on the target but missing
    locally still shows (and vice versa). ``applied_at_by_id`` maps an applied
    id to its applied-at value ("" if unknown). ``changed_ids`` are the applied
    ids whose file's SQL changed since. ``by_file_name`` orders as the local
    per-file apply does (:func:`_order_key`): the rows list in that order, and
    the out-of-order check compares in it. Each row's ``drift`` is one of the
    drift constants above, or ``None``.
    """
    key = _order_key(by_file_name)
    newest = newest_applied_id(applied_at_by_id, by_file_name=by_file_name)
    local = set(local_ids)
    rows = []
    for mid in sorted(local | set(applied_at_by_id), key=key):
        applied = mid in applied_at_by_id
        if not applied:
            out_of_order = newest is not None and key(mid) < key(newest)
            drift = OUT_OF_ORDER if out_of_order else None
        elif mid not in local:
            drift = MISSING_LOCALLY if _is_file_id(mid) else None
        else:
            drift = CHECKSUM_MISMATCH if mid in changed_ids else None
        rows.append(
            {
                "id": mid,
                "name": migration_display_name(mid),
                "applied": "yes" if applied else "no",
                "applied_at": applied_at_by_id.get(mid, "") if applied else "",
                "drift": drift,
            }
        )
    return rows


def status_text(row):
    """A row's STATUS cell: applied or pending, then its drift."""
    text = "applied" if row["applied"] == "yes" else "pending"
    if row["drift"]:
        text += f", {_DRIFT_LABELS[row['drift']]}"
    return text
