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
row logic both share lives in :mod:`amplifygen3.migration_core`.
"""

import sys
import urllib.error

from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.output import (
    NextStep,
    format_next_steps,
    write_table,
)
from awscli.customizations.amplifygen3.local import _config
from awscli.customizations.amplifygen3.local.migration.apply import (
    _get_remote_migrations,
    _read_local_migrations,
)
from awscli.customizations.amplifygen3.migration_core import (
    build_rows,
    migration_id,
)


__all__ = ['MigrationListCommand']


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
    local_ids = [migration_id(name) for name, _sql in local_migrations]
    rows = build_rows(applied_at_by_id, local_ids)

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
                    "applied" if r["applied"] == "yes" else "pending",
                    format_timestamp(r["applied_at"])
                    if r["applied_at"]
                    else "",
                )
                for r in rows
            ],
            indent="  ",
        )
    if pending:
        # Only the local step: what is pending here may already be applied in a
        # cloud environment, or be behind it.
        print("")
        print(
            "\n".join(
                format_next_steps(
                    [
                        NextStep(
                            "Apply the pending migrations locally",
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
        'Requires the local stack running. For a cloud environment, use '
        '``aws amplifygen3 migration list``.'
    )
    ARG_TABLE = []

    def _run(self, parsed_args, parsed_globals, out):
        cmd_migration_list(parsed_args, out)
