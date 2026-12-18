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
"""``aws amplifygen3 local reset`` -- drop LOCAL data and replay migrations.

Local-only and destructive: it empties the ``public`` schema and clears migration tracking and
captured Mailpit mail, then replays every ``migrations/*.sql`` from scratch
(optionally re-seeding with ``--seed``). On an image that runs the reset as the
database superuser it also clears the auth users (see ``RESET_SQL``).

Migration replay reuses the local ``apply`` leaf's ``/mgmt/apply`` helpers so the
two commands can't drift; seeding reuses :mod:`awscli.customizations.amplifygen3.seed_core`.
"""

import json
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3 import seed_core
from awscli.customizations.amplifygen3.error_category import CLI_ERROR
from awscli.customizations.amplifygen3.error_kinds import http_status_category
from awscli.customizations.amplifygen3.local.migration import apply as _apply
from awscli.customizations.amplifygen3.local._config import (
    LOCAL_STATUS_HINT,
    load_config,
    not_initialized_error,
)
from awscli.customizations.amplifygen3.output import (
    NextStep,
    json_only,
    plural,
)
from awscli.customizations.amplifygen3.local._shared import (
    clear_mailpit_messages,
    container_running,
    stack_container_name,
)
from awscli.customizations.amplifygen3.migration_core import MIGRATION_PATTERN


__all__ = ['LocalResetCommand']

# Empty `public` and clear the internal bookkeeping tables so the replay below starts from a
# clean database, keeping the schema posture the image's bootstrap set. Guarded with IF EXISTS
# so it works whether or not the backend's internal schemas are present.
RESET_SQL = """\
-- Drop every object in `public` (customer tables live there) and keep the schema itself. Its
-- grants, default privileges and comment then stay exactly as the backend's bootstrap set
-- them, which a dropped and recreated schema loses. Runs via /mgmt/apply, which runs a
-- `__reset_` file as the local superuser, who may drop any object there, whoever owns it.
-- Postgres refuses to drop an extension member or an internal member (an identity column's
-- sequence, a range type's constructor functions) on its own, so those are left out and go
-- with what owns them.
DO $$
DECLARE r record;
BEGIN
  FOR r IN
    SELECT format('DROP %s IF EXISTS %s CASCADE', kind, name) AS ddl
    FROM (
      -- Relations first. A serial or identity column's sequence goes with its table.
      SELECT 1 AS pass, CASE c.relkind WHEN 'v' THEN 'VIEW' WHEN 'm' THEN 'MATERIALIZED VIEW'
               WHEN 'f' THEN 'FOREIGN TABLE' ELSE 'TABLE' END AS kind,
             c.oid::regclass::text AS name, c.tableoid AS classid, c.oid AS objid
      FROM pg_class c
      WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
      UNION ALL
      -- Then the sequences no column owns ('a': serial or OWNED BY; an identity one is 'i').
      SELECT 2, 'SEQUENCE', c.oid::regclass::text, c.tableoid, c.oid
      FROM pg_class c
      WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'S'
        AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
                          AND d.objid = c.oid AND d.deptype = 'a')
      UNION ALL
      SELECT 3, CASE p.prokind WHEN 'p' THEN 'PROCEDURE' WHEN 'a' THEN 'AGGREGATE'
               ELSE 'FUNCTION' END, p.oid::regprocedure::text, p.tableoid, p.oid
      FROM pg_proc p
      WHERE p.pronamespace = 'public'::regnamespace
      UNION ALL
      SELECT 4, CASE t.typtype WHEN 'd' THEN 'DOMAIN' ELSE 'TYPE' END, t.oid::regtype::text,
             t.tableoid, t.oid
      FROM pg_type t
      WHERE t.typnamespace = 'public'::regnamespace AND t.typtype IN ('c', 'd', 'e', 'r')
        AND (t.typtype <> 'c' OR (SELECT relkind FROM pg_class WHERE oid = t.typrelid) = 'c')
    ) objects
    -- Leave out extension ('e') and internal ('i') members. Only the object's own row counts
    -- (objsubid 0): a partitioned table's key columns depend internally on the table itself. An
    -- object is named by its catalog and its oid: oids repeat across catalogs.
    WHERE NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = objects.classid
                        AND d.objid = objects.objid AND d.objsubid = 0
                        AND d.deptype IN ('e', 'i'))
    ORDER BY pass
  LOOP
    EXECUTE r.ddl;
  END LOOP;
END $$;

-- Clear the migrations ledger (if it exists). A ledger left full replays nothing.
DO $$
BEGIN
  IF to_regclass('amplify.migrations') IS NOT NULL THEN
    TRUNCATE amplify.migrations;
  END IF;
END $$;

-- Clear auth data: the users, and through CASCADE every table that references auth."user"
-- (sessions, accounts, plugin tables), plus pending verifications. The signing keys (auth.jwks)
-- stay.
DO $$
BEGIN
  IF to_regclass('auth."user"') IS NOT NULL THEN
    TRUNCATE auth."user" CASCADE;
  END IF;
  IF to_regclass('auth.verification') IS NOT NULL THEN
    TRUNCATE auth.verification;
  END IF;
END $$;
"""

_CHECK_STATUS = json_only("aws amplifygen3 local status")


def _reset_migration_id():
    """Synthetic migration_id for the reset SQL apply.

    /mgmt/apply records a migration_id; the reset itself isn't a real migration,
    so tag it with a timestamped __reset_...__ id that can't collide with a real
    migration filename (which is a bare 14-digit timestamp + description).
    """
    return f"__reset_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}__"


def _surviving_migration_ids(base_url):
    """Migration ids the ledger still holds after the reset SQL, sorted.

    The ledger also holds rows for SQL no file names (the reset's own
    ``__reset_<UTC stamp>__``, the gateway's ``mig-<secs>``), which are
    expected. Anything else is a migration the reset did not clear, and
    ``/mgmt/apply`` answers success for an id it already holds without running
    the SQL, so the replay below would report a replay that never happened.

    Returns ``None`` when the ledger cannot be read: a reset whose check could
    not run is not a reset that failed.
    """
    try:
        rows = _apply._get_remote_migrations(base_url)
    except Exception:
        return None
    if not isinstance(rows, list):
        return None
    return sorted(
        row["name"]
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("name"), str)
        and MIGRATION_PATTERN.match(f"{row['name']}.sql")
    )


def _apply_or_error(out, base_url, sql, migration_id, *, on_failure):
    """POST /mgmt/apply, mapping wire failures to structured output.

    ``on_failure`` is folded into the resolution of an HTTP error so the caller
    can say which step (reset SQL vs. a named migration) failed. /mgmt/apply runs
    the file in one transaction and answers an HTTP error only when it did not
    commit. ``out.error`` raises.
    """
    try:
        _apply._post_apply(base_url, sql, migration_id)
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode()[:500]
        except Exception:
            pass
        out.error(
            "reset_failed",
            f"HTTP {e.code}: {body}",
            resolution=on_failure,
            category=http_status_category(e.code),
        )
    except urllib.error.URLError as e:
        out.error(
            "connection_error",
            str(e.reason),
            resolution=LOCAL_STATUS_HINT,
        )
    except (
        json.JSONDecodeError,
        UnicodeDecodeError,
    ):  # a 200 whose body is not JSON
        # A success status comes only after the file committed, so it was applied.
        out.error(
            "reset_failed",
            f"The local backend's reply to '{migration_id}' was not valid JSON",
            resolution=(
                "The local backend applied it, but the reset stopped there. "
                "Run 'aws amplifygen3 local reset' again."
            ),
            # The local backend image answered a success it could not explain.
            category=CLI_ERROR,
        )
    except (
        ValueError
    ) as e:  # urllib refused the endpoint URL before sending anything
        out.error(
            "reset_failed",
            f"Invalid local endpoint: {e}",
            resolution=(
                "Nothing was sent. Check local.endpoint in amplify.local.json; "
                "'aws amplifygen3 local run' writes it when it starts the stack."
            ),
        )


def cmd_reset(args, out):
    """Drop LOCAL data and replay migrations/ (optionally re-seed)."""
    config = load_config()
    # Guard the shape, not just truthiness: a truthy non-dict "project" (e.g.
    # "project": "demo") would pass a bare .get check and then raise a raw
    # TypeError on ["name"]. Matches the other local leaves.
    project_cfg = config.get("project") if isinstance(config, dict) else None
    if not isinstance(project_cfg, dict) or not project_cfg.get("name"):
        not_initialized_error(out)

    project = project_cfg["name"]

    # Reset talks to the running runtime over /mgmt/apply, so the stack must be up.
    if not container_running(stack_container_name(project)):
        out.error(
            "not_running",
            "Local stack is not running.",
            resolution="Run 'aws amplifygen3 local run' first",
        )

    # Confirmation gate: this drops all local data, so require --yes (or an
    # interactive y/N, where a "no" exits 0 having changed nothing; see
    # Output.confirm_destructive).
    if not out.confirm_destructive(
        yes=getattr(args, "yes", False),
        # Echo --seed back so the command the user (or agent) is told to
        # rerun with --yes still re-seeds.
        command="aws amplifygen3 local reset"
        + (" --seed" if getattr(args, "seed", False) else ""),
        description=(
            f"This will delete ALL local data for '{project}' (tables and auth "
            "users) and replay migrations."
        ),
        declined=f"The local data for '{project}' was not reset.",
    ):
        return

    local = config.get("local") if isinstance(config, dict) else None
    base_url = local.get("endpoint") if isinstance(local, dict) else None
    if not base_url:
        out.error(
            "not_running",
            "No local stack configured in amplify.local.json",
            resolution="Run 'aws amplifygen3 local run' to start the local stack",
        )

    # 1. Drop the public schema and clear internal data.
    out.info("Dropping schema and clearing data...")
    _apply_or_error(
        out,
        base_url,
        RESET_SQL,
        _reset_migration_id(),
        on_failure="Reset SQL failed; nothing was changed.",
    )

    # 1b. The reset SQL clears the migration ledger. If rows a migration file
    # can name survived it, /mgmt/apply treats the replay below as already
    # applied and runs nothing, so the command must say the reset did not take
    # instead of reporting a replay that did not happen.
    surviving = _surviving_migration_ids(base_url)
    if surviving is None:
        out.warn(
            "Could not read the migration ledger after the reset, so the "
            "replay below cannot be checked."
        )
    elif surviving:
        out.error(
            "reset_failed",
            f"The local backend kept {plural(len(surviving), 'applied migration')} "
            f"after the reset ({', '.join(surviving)}), so replaying the "
            "migration files would not run them.",
            resolution=(
                "Run 'aws amplifygen3 local reset' again. If the reset keeps "
                "reporting this, the local backend image is not clearing its "
                "migration ledger: please open an issue with the ids above."
            ),
            # The image answered a success it did not carry out.
            category=CLI_ERROR,
        )

    # 2. Clear captured local email so a reset also starts with an empty mailbox
    # (best-effort; a running Mailpit is not required for reset to succeed).
    clear_mailpit_messages(project)

    # 3. Replay migrations, reusing apply's reader (same naming rules + UTF-8).
    try:
        migrations = _apply._read_local_migrations()
    except ValueError as e:
        out.error("naming_error", str(e))
    except OSError as e:
        out.error("read_error", f"Failed to read migration files: {e}")

    if migrations:
        out.info(f"Replaying {plural(len(migrations), 'migration')}...")
        for name, sql in migrations:
            _apply_or_error(
                out,
                base_url,
                sql,
                name.removesuffix(".sql"),
                on_failure=f"Failed replaying migration '{name}'.",
            )

    # 4. Optionally re-seed from seed.sql.
    seeded = getattr(args, "seed", False)
    if seeded:
        seed_path = seed_core.resolve_seed_path(None)
        if not seed_path.exists():
            out.warn("--seed specified but no seed.sql found in app root")
            seeded = False
        else:
            out.info("Applying seed data...")
            try:
                seed_core.post_seed(
                    base_url, seed_core.read_seed_file(seed_path)
                )
            except urllib.error.HTTPError as e:
                body = ""
                try:
                    body = e.read().decode()[:500]
                except Exception:
                    pass
                out.error(
                    "seed_failed",
                    f"HTTP {e.code}: {body}",
                    category=http_status_category(e.code),
                )
            except urllib.error.URLError as e:
                out.error(
                    "connection_error",
                    str(e.reason),
                    resolution=LOCAL_STATUS_HINT,
                )
            except (OSError, ValueError) as e:
                out.error("seed_failed", f"Failed to apply seed: {e}")

    # The reset already replayed every migration, so `apply` would be a no-op; the
    # useful follow-up is reloading data, unless --seed did. A terminal names it
    # only when there is a seed file to load (`local init` writes none), and
    # leaves out `local status`: the reset just ran against the stack. JSON keeps
    # both.
    reseed = NextStep(
        "Reload the sample data",
        "aws amplifygen3 local backend seed",
        json_text="aws amplifygen3 local backend seed     # reload sample data",
    )
    if not seed_core.resolve_seed_path().is_file():
        reseed = json_only(reseed)
    out.success(
        "Database reset complete",
        data={"migrations": len(migrations), "seeded": seeded},
        next_steps=([_CHECK_STATUS] if seeded else [reseed, _CHECK_STATUS]),
    )


class LocalResetCommand(LocalBaseCommand):
    NAME = 'reset'
    DESCRIPTION = (
        'Drop ALL local data and replay the migrations from scratch against '
        'the local development stack: drops every object in the public schema '
        'and clears migration tracking, then replays every ``migrations/*.sql``. '
        'It also clears the auth users (with their sessions) and pending '
        'verifications. This is destructive: on a terminal it asks first, and '
        'answering no changes nothing and exits 0. Where it cannot ask (not a '
        'terminal, or CI mode) it requires --yes; without it, it changes '
        'nothing and fails with confirmation_required (exit 252). With --seed, '
        'seed.sql is re-applied after the replay.'
    )
    ARG_TABLE = [
        {
            'name': 'seed',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'After replaying migrations, re-apply seed.sql from the '
                'current directory (if present).'
            ),
        },
        {
            'name': 'yes',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Skip the confirmation prompt and reset the local data '
                'immediately. Required when the command runs without a '
                'terminal, where there is no prompt to answer.'
            ),
        },
    ]

    REQUIRES_RUNTIME = True

    def _run(self, parsed_args, parsed_globals, out):
        cmd_reset(parsed_args, out)
