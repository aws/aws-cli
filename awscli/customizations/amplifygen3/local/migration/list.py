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
"""``aws amplifygen3 local migration list`` -- show applied vs pending migrations.

Server-backed, no direct DB connection: the applied set comes from the running local stack's
data-plane ``/mgmt/migrations`` endpoint (the same helper ``local migration
apply`` uses),
compared against the local ``migrations/*.sql`` files.

The cloud counterpart is ``aws amplifygen3 migration list``, which
reads the applied set from an environment's deployment history; the file and
row logic both share lives in :mod:`amplifygen3.backend_core.migration_core`.

A row is flagged (``drift``) as the cloud list flags it, in the order the local
per-file apply compares (file names), and also when an applied file changed
since: the stack reports each migration's checksum, which ``local migration
apply`` compares the same way before it applies anything.
"""

import sys
import urllib.error

from awscli.customizations.amplifygen3.backend_core.migration_core import (
    CHECKSUM_MISMATCH,
    MISSING_LOCALLY,
    OUT_OF_ORDER,
    build_rows,
    migration_id,
    newest_applied_id,
    status_text,
)
from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.local import _config
from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.local.migration.apply import (
    _compute_checksum,
    _get_remote_migrations,
    _read_local_migrations,
)
from awscli.customizations.amplifygen3.output import (
    NextStep,
    format_next_steps,
    plural,
    write_table,
)

__all__ = ['MigrationListCommand']


def _drift_notes(rows):
    """The human lines that say what each kind of flagged row does to the
    next local apply, and the fix."""
    lines = []

    def flagged(drift):
        return [r for r in rows if r["drift"] == drift]

    missing = flagged(MISSING_LOCALLY)
    if missing:
        one = len(missing) == 1
        lines.append(
            f"  {plural(len(missing), 'applied migration')} {'is' if one else 'are'} "
            "missing locally, applied from another branch? Restore "
            f"{'its file' if one else 'their files'}, or {_config.LOCAL_RESET_HINT}."
        )
    changed = flagged(CHECKSUM_MISMATCH)
    if changed:
        one = len(changed) == 1
        lines.append(
            f"  {plural(len(changed), 'applied migration')} changed since "
            f"{'it was' if one else 'they were'} applied, so 'aws amplifygen3 "
            "local migration apply' refuses to run. Restore the applied SQL and "
            f"put the change in a new migration, or {_config.LOCAL_RESET_HINT}."
        )
    ahead = flagged(OUT_OF_ORDER)
    if ahead:
        one = len(ahead) == 1
        newest = newest_applied_id(
            (r["id"] for r in rows if r["applied"] == "yes"),
            by_file_name=True,
        )
        lines.append(
            f"  {plural(len(ahead), 'pending migration')} {'is' if one else 'are'} "
            f"out of order: {'it sorts' if one else 'they sort'} before {newest}, "
            "the newest applied migration, so 'aws amplifygen3 local migration "
            f"apply' refuses {'it' if one else 'them'}. Give {'it' if one else 'each'} "
            f"a timestamp later than {newest[:14]}, or {_config.LOCAL_RESET_HINT}."
        )
    return lines


def cmd_migration_list(args, out):
    """Show applied vs pending migrations for the LOCAL stack."""
    base_url = _config.resolve_local_endpoint(out)

    try:
        local_migrations = _read_local_migrations()
    except ValueError as e:
        out.error("naming_error", str(e))
    except OSError as e:
        out.error("read_error", f"Failed to read migration files: {e}")

    try:
        remote = _get_remote_migrations(base_url)
    except urllib.error.HTTPError as e:
        # A brand-new stack that has never applied anything can 404 the endpoint;
        # treat that as "nothing applied yet" rather than a hard failure.
        if e.code == 404:
            remote = []
        else:
            out.error(
                "fetch_error",
                f"Failed to get applied migrations: HTTP {e.code}",
            )
    except urllib.error.URLError as e:
        out.error(
            "connection_error",
            str(e.reason),
            resolution=_config.LOCAL_STATUS_HINT,
        )
    except (
        ValueError
    ):  # malformed/empty JSON in a 200 /mgmt/migrations response
        out.error(
            "fetch_error", "Malformed JSON in the /mgmt/migrations response"
        )

    # Validate the shape: /mgmt/migrations returns [{name, checksum, applied_at}]
    # where name is the migration id (no .sql suffix). A wrong shape would blow
    # up the comprehension below with a raw TypeError/KeyError.
    if not isinstance(remote, list) or not all(
        isinstance(r, dict) for r in remote
    ):
        out.error(
            "fetch_error", "Unexpected shape in the /mgmt/migrations response"
        )

    applied_at_by_id = {
        r.get("name"): r.get("applied_at", "") for r in remote if r.get("name")
    }
    # An empty or missing checksum is a row that predates checksums: unknown,
    # as the apply treats it.
    checksum_by_id = {
        r.get("name"): r.get("checksum")
        for r in remote
        if r.get("name")
        and isinstance(r.get("checksum"), str)
        and r.get("checksum")
    }
    local_ids, changed_ids = [], set()
    for name, sql in local_migrations:
        mid = migration_id(name)
        local_ids.append(mid)
        if mid in checksum_by_id and checksum_by_id[mid] != _compute_checksum(
            sql
        ):
            changed_ids.add(mid)
    rows = build_rows(
        applied_at_by_id,
        local_ids,
        changed_ids=changed_ids,
        by_file_name=True,
    )

    applied = [r["id"] for r in rows if r["applied"] == "yes"]
    pending = [r["id"] for r in rows if r["applied"] == "no"]

    if out.json_mode:
        out.success(
            "ok",
            data={
                "target": "local",
                "migrations": rows,
                "applied": applied,
                "pending": pending,
            },
        )
        return

    out.info(
        f"Migrations for local: {len(applied)} applied, {len(pending)} pending"
    )
    if rows:
        write_table(
            sys.stdout,
            ("MIGRATION", "STATUS", "APPLIED AT"),
            [
                (
                    r["id"],
                    status_text(r),
                    format_timestamp(r["applied_at"])
                    if r["applied_at"]
                    else "",
                )
                for r in rows
            ],
            indent="  ",
        )
    for line in _drift_notes(rows):
        print(line)
    if pending:
        # Only the local step: what is pending here may already be applied in a
        # cloud environment, or be behind it. A changed or out-of-order file
        # makes the apply refuse, so its fix comes first; a missing one does not.
        blocked = any(
            r["drift"] in (CHECKSUM_MISMATCH, OUT_OF_ORDER) for r in rows
        )
        print("")
        print(
            "\n".join(
                format_next_steps(
                    [
                        NextStep(
                            "Fix the migrations flagged above, then apply the pending "
                            "migrations locally"
                            if blocked
                            else "Apply the pending migrations locally",
                            "aws amplifygen3 local migration apply",
                        ),
                    ]
                )
            )
        )


class MigrationListCommand(LocalBaseCommand):
    NAME = 'list'
    DESCRIPTION = (
        'Show applied vs. pending migrations for the local development stack: '
        'compares the ``migrations/*.sql`` files against the migrations the '
        'running local stack has applied (via its /mgmt/migrations endpoint). '
        'A row is flagged when its file is missing locally, changed since it '
        'was applied, or, pending, sorts before the newest applied migration. '
        'Requires the local stack running. For a cloud environment, use '
        '``aws amplifygen3 migration list``.'
    )
    ARG_TABLE = []

    def _run(self, parsed_args, parsed_globals, out):
        cmd_migration_list(parsed_args, out)
