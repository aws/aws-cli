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
"""``aws amplifygen3 local migration apply`` -- apply pending migrations to the LOCAL stack.

``apply`` is local-only by design: it targets the local development stack started by
``aws amplifygen3 local run``. Pushing schema to a cloud backend goes through the
endpoint-backed ``aws amplifygen3`` deploy path, not here.

Because the target is always the local runtime, it needs no endpoint-agnostic
machinery: no ``--backend-id``, no ``apikey`` or signing
(the local dev engine does not authenticate ``/mgmt/*``), and plain HTTP against
``local.endpoint`` from amplify.local.json -- so no TLS context is needed.
"""

import hashlib
import json
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from awscli.customizations.amplifygen3 import _localfs
from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3 import db_commands_core
from awscli.customizations.amplifygen3.mgmt_http import NoAnswer, request_json
from awscli.customizations.amplifygen3.local import _config, _db
from awscli.customizations.amplifygen3.local._shared import fold_accents
from awscli.customizations.amplifygen3.local.db._leaf import LocalDbTarget
from awscli.customizations.amplifygen3.migration_core import (
    MIGRATIONS_DIR,
    MIGRATION_PATTERN,
)
from awscli.customizations.amplifygen3.output import json_only, plural


__all__ = [
    'LocalApplyCommand',
    'MigrationError',
    'apply_pending',
    'new_migration_stamp',
    'pending_migrations',
    'warn_security_findings',
    'write_new_migration',
]

# The 14-digit UTC timestamp that starts a migration file name.
STAMP_FORMAT = "%Y%m%d%H%M%S"

# The text the backend's 409 for a pending file that sorts before an applied
# one carries: its message opens "migration '<id>' is out of order".
_OUT_OF_ORDER_MARKER = "' is out of order"

# The local fix for that refusal, which the backend's message, shared with cloud
# deploys, leaves out: keep the file's name and rebuild the local database.
_OUT_OF_ORDER_FIX = (
    "Nothing from it was applied. Rename it as the message says and run 'aws "
    "amplifygen3 local migration apply' again, or, to keep its name (another "
    "branch or the cloud applied it), rebuild the local database from the files "
    "in name order with 'aws amplifygen3 local reset', which deletes its data."
)


def slugify_migration_name(name):
    """Slugify a migration description into the filename slug.

    Folds the name with :func:`fold_accents`, then lowercases and collapses
    runs of anything else outside ``[a-z0-9]`` to ``_`` (matching the
    ``migrations/<14-digit-timestamp>_<slug>.sql`` convention). Returns "" for
    a name with no ASCII alphanumerics left, which callers reject. Shared by the
    ``migration create`` command and ``apply --sql``'s file generation.
    """
    return re.sub(r"[^a-z0-9]+", "_", fold_accents(name).lower()).strip("_")


def new_migration_stamp(migrations_dir, now):
    """The timestamp for a new migration file in ``migrations_dir``.

    ``now`` (UTC) as a 14-digit stamp, or one second past the latest stamp
    already in the directory when ``now`` is not later than it. Migrations apply
    in file name order, and a new one that sorts before an applied one is
    refused, so a new file must sort after every file: one created in the
    same second as another, or after a merged file whose author's clock ran
    ahead, would otherwise sort with or before it. Shared by ``migration create``
    and ``apply --sql``. Raises ``ValueError`` when no 14-digit stamp sorts after
    the latest.
    """
    stamp = now.strftime(STAMP_FORMAT)
    latest = max(
        (
            f.name[:14]
            for f in migrations_dir.glob("*.sql")
            if MIGRATION_PATTERN.match(f.name)
        ),
        default="",
    )
    if latest < stamp:
        return stamp
    try:
        return (
            datetime.strptime(latest, STAMP_FORMAT) + timedelta(seconds=1)
        ).strftime(STAMP_FORMAT)
    except (ValueError, OverflowError):
        # Fourteen digits that are not a time (or the last second of year
        # 9999): the next number still sorts after them.
        bumped = f"{int(latest) + 1:014d}"
    if len(bumped) > 14:
        raise ValueError(f"No 14-digit timestamp sorts after {latest}")
    return bumped


def write_new_migration(out, slug, sql, now):
    """Write ``sql`` to a new ``migrations/<stamp>_<slug>.sql``; return its path.

    The stamp is :func:`new_migration_stamp`'s for ``now``. Never overwrites a
    file: the name is taken only when another process wrote it after the stamp
    was chosen, and the exclusive create refuses it. The stamp is then chosen
    again, past the file that took the name; a stamp that does not move is
    ``already_exists``. Failures go to ``out.error``. Shared by ``migration
    create`` and ``apply --sql``.
    """
    migrations_dir = Path.cwd() / MIGRATIONS_DIR
    fs = _localfs.localfs()
    # Creating/writing can fail (permission denied, disk full, read-only fs);
    # surface it as structured output rather than a raw traceback. The mkdir
    # stays outside the FileExistsError branch below: it raises that error when
    # migrations/ is a file, which is not a taken migration name.
    try:
        fs.makedirs(migrations_dir)
    except OSError as e:
        out.error(
            "write_error",
            f"Failed to create the {MIGRATIONS_DIR}/ directory: {e}",
        )
    taken = None
    while True:
        try:
            stamp = new_migration_stamp(migrations_dir, now)
        except ValueError as e:
            out.error(
                "no_timestamp_left", f"{e}, the latest in {MIGRATIONS_DIR}/"
            )
        filepath = migrations_dir / f"{stamp}_{slug}.sql"
        # Same slug, so the names order as their stamps do.
        if taken is not None and filepath.name <= taken.name:
            out.error(
                "already_exists",
                f"{taken} already exists",
                resolution="Run the command again: it takes the next free timestamp.",
            )
        try:
            with _localfs.open_write(
                fs, filepath, binary=False, encoding="utf-8", exclusive=True
            ) as f:
                f.write(sql)
            return filepath
        except FileExistsError:
            taken = filepath
        except OSError as e:
            out.error("write_error", f"Failed to create migration file: {e}")


def _compute_checksum(sql):
    return hashlib.sha256(sql.encode()).hexdigest()


def _get_remote_migrations(base_url):
    """GET /mgmt/migrations. Returns list of {name, checksum, applied_at}."""
    req = urllib.request.Request(f"{base_url}/mgmt/migrations", method="GET")
    return request_json(req, timeout=10)


def _post_apply(base_url, sql, migration_id):
    """POST /mgmt/apply with sql and migration_id. Returns response dict."""
    payload = json.dumps({"sql": sql, "migration_id": migration_id}).encode()
    req = urllib.request.Request(
        f"{base_url}/mgmt/apply", data=payload, method="POST"
    )
    req.add_header("Content-Type", "application/json")
    return request_json(req, timeout=30)


def _read_local_migrations():
    """Read migrations/*.sql sorted by filename. Returns [(name, sql)] or raises."""
    migrations_dir = Path.cwd() / MIGRATIONS_DIR
    fs = _localfs.localfs()
    if not fs.exists(migrations_dir):
        return []
    files = sorted(migrations_dir.glob("*.sql"))
    result = []
    for f in files:
        if not MIGRATION_PATTERN.match(f.name):
            raise ValueError(
                f"Migration file '{f.name}' doesn't follow naming convention. "
                f"Expected format: 20260624235000_description.sql"
            )
        # Pin UTF-8: the checksum (sql.encode()) and the /mgmt/apply payload are
        # UTF-8, so decoding with the platform-default locale encoding could
        # mis-decode a UTF-8 file and produce a checksum that never matches.
        result.append((f.name, _localfs.read_text(fs, f, encoding="utf-8")))
    return result


def cmd_apply(args, out):
    """Apply pending migrations (or inline --sql) to the LOCAL stack only."""
    base_url = _config.resolve_local_endpoint(out)

    # If --sql provided: generate a migration file first, then apply.
    if getattr(args, "sql", None):
        _apply_inline(base_url, args, out)
        return
    _apply_files(base_url, out)


def _apply_inline(base_url, args, out):
    """Handle --sql: auto-generate a migration file, then run the full apply flow."""
    migration_name = getattr(args, "migration_name", None)
    if not migration_name:
        out.error(
            "missing_name",
            "--migration-name is required when using --sql",
            resolution='aws amplifygen3 local migration apply --sql "..." --migration-name "add orders"',
        )

    slug = slugify_migration_name(migration_name)
    # A name with no ASCII alphanumerics (e.g. "---" or "日本語") slugifies to "",
    # yielding "{timestamp}_.sql" -- which fails MIGRATION_PATTERN and would make
    # the apply below reject the file this command just wrote. Reject it up front.
    if not slug:
        out.error(
            "invalid_name",
            "--migration-name must contain at least one ASCII letter or digit",
        )
    filepath = write_new_migration(
        out, slug, args.sql, datetime.now(timezone.utc)
    )

    if not out.json_mode:
        out.info(f"Created {MIGRATIONS_DIR}/{filepath.name}")

    # Run the full apply flow (picks up this file + any other pending).
    _apply_files(base_url, out)


class MigrationError(Exception):
    """A failure planning or applying migrations, shaped for ``out.error``.

    Raised by :func:`pending_migrations` / :func:`apply_pending` so callers
    other than the ``apply`` leaf (``local run``) can shape their own error
    from it. ``migration`` is the file name the failure is in, when it is in
    one; ``line`` and ``statement`` are where in it Postgres pointed, when the
    stack reported that (``/mgmt/apply``'s answer to a failed migration's SQL).
    """

    def __init__(
        self,
        kind,
        message,
        resolution=None,
        migration=None,
        line=None,
        statement=None,
    ):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.resolution = resolution
        self.migration = migration
        self.line = line
        self.statement = statement


def _read_local_migrations_or_raise():
    try:
        return _read_local_migrations()
    except ValueError as e:
        raise MigrationError("naming_error", str(e))
    except OSError as e:
        # Reading a migration file can fail (permission denied, removed mid-read);
        # surface it as structured output rather than a raw traceback.
        raise MigrationError(
            "read_error", f"Failed to read migration files: {e}"
        )


def pending_migrations(base_url):
    """Diff migrations/*.sql against the local stack.

    Returns ``(local_migrations, pending)`` -- both lists of ``(name, sql)`` in
    filename order. Raises :class:`MigrationError` on a read/naming/wire failure
    or a checksum mismatch.
    """
    local_migrations, pending, _ = migration_state(base_url)
    return local_migrations, pending


def _remote_migrations(base_url):
    """The stack's ``/mgmt/migrations`` rows, each a dict. Raises :class:`MigrationError`."""
    # A brand-new stack has no migrations table yet (404).
    try:
        remote = _get_remote_migrations(base_url)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            remote = []
        else:
            raise MigrationError(
                "fetch_error",
                f"Failed to get remote migrations: HTTP {e.code}",
            )
    except urllib.error.URLError as e:
        raise MigrationError(
            "connection_error",
            str(e.reason),
            resolution=_config.LOCAL_STATUS_HINT,
        )
    except ValueError:  # malformed/empty JSON in a 200 response body
        raise MigrationError(
            "fetch_error",
            "Malformed JSON in the /mgmt/migrations response",
        )

    # A 200 body can be valid JSON but the wrong shape (an object, string, or a
    # list with non-dict items); the comprehension below assumes a list of dicts,
    # so validate the shape rather than let it raise a raw TypeError/KeyError.
    # Also require each checksum to be a string (or absent) -- a non-string
    # checksum would blow up the [:12] slice in the mismatch resolution below.
    if (
        not isinstance(remote, list)
        or not all(isinstance(r, dict) for r in remote)
        or not all(
            isinstance(r.get("checksum"), (str, type(None))) for r in remote
        )
    ):
        raise MigrationError(
            "fetch_error",
            "Unexpected shape in the /mgmt/migrations response",
        )
    return remote


def migration_state(base_url):
    """:func:`pending_migrations`, plus the ids the stack has applied, as a set
    (empty when migrations/ has no file, so the stack was not asked)."""
    local_migrations = _read_local_migrations_or_raise()
    if not local_migrations:
        return [], [], set()
    remote = _remote_migrations(base_url)

    # Use .get so an entry missing "name"/"checksum" can't raise KeyError; an
    # entry with no name is dropped, and a missing checksum reads as None (which
    # the diff below treats as "applied, checksum unknown -> skip").
    remote_by_name = {
        r.get("name"): r.get("checksum") for r in remote if r.get("name")
    }

    # Diff: find pending, and refuse to proceed on a checksum mismatch (an applied
    # migration was edited after the fact).
    pending = []
    for name, sql in local_migrations:
        local_checksum = _compute_checksum(sql)
        # Remote stores migration_id without the .sql suffix.
        remote_key = name.removesuffix(".sql")
        if remote_key in remote_by_name:
            remote_checksum = remote_by_name[remote_key]
            if remote_checksum and remote_checksum != local_checksum:
                raise MigrationError(
                    "checksum_mismatch",
                    f"Migration '{name}' was modified after being applied",
                    resolution=f"Local: {local_checksum[:12]}  Remote: {remote_checksum[:12]}. "
                    "Create a new migration instead of editing an applied one.",
                    migration=name,
                )
            # Already applied, skip.
        else:
            pending.append((name, sql))
    return local_migrations, pending, set(remote_by_name)


def _not_in_folder(base_url, local_migrations, applied_ids):
    """The ids the stack applied that no file in migrations/ names, sorted.

    Only ids a migration file can have count: the ledger also holds rows for SQL
    no file holds, `local reset`'s ``__reset_<UTC stamp>__`` and the gateway's
    ``mig-<secs>``. With no file, :func:`migration_state` did not ask the stack, so
    this does, and a stack that cannot say costs only the warning.
    """
    if not local_migrations:
        try:
            applied_ids = {r.get("name") for r in _remote_migrations(base_url)}
        except MigrationError:
            return []
    in_folder = {name.removesuffix(".sql") for name, _ in local_migrations}
    return sorted(
        i
        for i in applied_ids - in_folder
        if isinstance(i, str) and MIGRATION_PATTERN.match(f"{i}.sql")
    )


def _failure_kind(code, message):
    """The error kind for an HTTP ``code`` answer from ``/mgmt/apply``.

    A 409 is a conflict with the applied history; the out-of-order refusal gets its own kind,
    told apart by its message. Other codes keep ``http_<code>``.
    """
    if code != 409:
        return f"http_{code}"
    return (
        "out_of_order"
        if _OUT_OF_ORDER_MARKER in message
        else "migration_conflict"
    )


def _failure_location(body):
    """The ``(line, statement)`` a failed ``/mgmt/apply`` answer points at, each or both ``None``.

    The stack sends them beside ``error`` when Postgres reported where in the
    migration's SQL it failed, and may send neither. A value of the wrong type is dropped rather
    than shown.
    """
    line = body.get("line")
    statement = body.get("statement")
    line = (
        line
        if isinstance(line, int) and not isinstance(line, bool) and line > 0
        else None
    )
    statement = (
        statement.strip()
        if isinstance(statement, str) and statement.strip()
        else None
    )
    return line, statement


def apply_pending(base_url):
    """Apply pending migration files to the local stack, in filename order.

    Returns ``{"applied", "skipped", "total", "not_in_folder"}``, the last the
    migration ids the stack has applied that no file in migrations/ names, sorted
    (:func:`_not_in_folder`). Raises
    :class:`MigrationError` on any failure (earlier migrations in the batch stay
    applied); its resolution counts the migration files applied so far, in all
    and by this run.
    """
    local_migrations, pending, applied_ids = migration_state(base_url)
    not_in_folder = _not_in_folder(base_url, local_migrations, applied_ids)
    total = len(local_migrations)
    already = total - len(pending)

    applied = 0
    for name, sql in pending:
        progress = (
            f"Applied so far: {already + applied} of {total} migration files "
            f"({applied} by this run)."
        )
        migration_id = name.removesuffix(".sql")
        try:
            _post_apply(base_url, sql, migration_id)
        except urllib.error.HTTPError as e:
            try:
                parsed = (
                    json.loads(e.read())
                    if e.headers.get("content-type", "").startswith(
                        "application/json"
                    )
                    else {}
                )
            except (
                ValueError
            ):  # includes json.JSONDecodeError on an empty/malformed body
                parsed = {}
            # A valid JSON body need not be an object (could be a string, list, or
            # number); only a dict has .get, so anything else falls back to {}.
            body = parsed if isinstance(parsed, dict) else {}
            error = body.get("error")
            message = error if isinstance(error, str) else str(e)
            kind = _failure_kind(e.code, message)
            line, statement = _failure_location(body)
            where = f" at line {line}" if line else ""
            if statement:
                where += f": {statement}"
            resolution = f"Failed on migration '{name}'{where}. {progress}"
            if kind == "out_of_order":
                resolution += f" {_OUT_OF_ORDER_FIX}"
            raise MigrationError(
                kind,
                message,
                resolution=resolution,
                migration=name,
                line=line,
                statement=statement,
            )
        except NoAnswer as e:
            # The stack got the file and may still be applying it.
            raise MigrationError(
                "connection_error",
                str(e.reason),
                resolution=(
                    f"'{name}' may have applied, which the count leaves out; check with "
                    f"'aws amplifygen3 local migration list' before applying again. {progress} "
                    f"{_config.LOCAL_STATUS_HINT}."
                ),
                migration=name,
            )
        except urllib.error.URLError as e:
            raise MigrationError(
                "connection_error",
                str(e.reason),
                resolution=f"Failed on migration '{name}'. {progress} {_config.LOCAL_STATUS_HINT}.",
                migration=name,
            )
        except (
            ValueError
        ):  # malformed/empty JSON in a 200 /mgmt/apply response
            raise MigrationError(
                "apply_error",
                f"Malformed JSON in the /mgmt/apply response for '{name}'",
                resolution=(
                    f"'{name}' may have applied, which the count leaves out; check "
                    f"with 'aws amplifygen3 local migration list'. {progress}"
                ),
                migration=name,
            )
        applied += 1

    return {
        "applied": applied,
        "skipped": total - applied,
        "total": total,
        "not_in_folder": not_in_folder,
    }


def warn_security_findings(out):
    """Warn with the security lint ``local db lint`` runs, after migrations applied.

    The migrations are already applied, so a finding, or a lint that cannot
    run, is a warning and never fails the command.
    """
    try:
        target = LocalDbTarget(_db.stack_connection(_config.load_config()))
        warnings = db_commands_core.security_lint_warnings(target)
    except Exception as e:  # noqa: BLE001 -- any failure (no Docker, no psql in the image) only skips the lint
        out.warn(
            db_commands_core.security_lint_skipped(
                e, "aws amplifygen3 local db lint"
            )
        )
        return
    for warning in warnings:
        # A finding's text starts with its level ("warning no_api_grant ...").
        # A terminal's "Warning:" already says that, so drop the repeat there
        # and keep any other level ("error ..."). JSON keeps the text.
        if not out.json_mode:
            warning = warning.removeprefix("warning ")
        out.warn(warning)


def _apply_files(base_url, out):
    """Apply pending migration files to the local stack."""
    try:
        result = apply_pending(base_url)
    except MigrationError as e:
        out.error(e.kind, e.message, resolution=e.resolution)

    total = result["total"]
    if not total:
        out.success(
            "No migrations to apply",
            data={"migrations_dir": MIGRATIONS_DIR},
        )
        return

    if not result["applied"]:
        out.success(
            f"All {total} migrations already applied",
            data=result,
        )
        return

    warn_security_findings(out)
    out.success(
        f"Applied {plural(result['applied'], 'migration')} to local ({result['skipped']} already up-to-date)",
        data=result,
        # It just ran against the stack, so a terminal names no next step;
        # JSON keeps it.
        next_steps=[
            json_only(
                "aws amplifygen3 local status   # verify the local stack"
            )
        ],
    )


class LocalApplyCommand(LocalBaseCommand):
    NAME = 'apply'
    DESCRIPTION = (
        'Apply pending SQL migrations from the migrations/ directory to the '
        'local development stack started by ``aws amplifygen3 local run``. This '
        'command is local-only; to change a cloud database, use '
        '``aws amplifygen3 deploy``. With --sql, a new migration file is '
        'generated (--migration-name required) and then applied along with any '
        'other pending migrations. After applying, it runs the security '
        'checks of ``aws amplifygen3 local db lint`` and prints their findings '
        '(warning and above) as warnings.'
    )
    ARG_TABLE = [
        {
            'name': 'sql',
            'required': False,
            'help_text': (
                'Inline SQL to apply. A timestamped migration file is generated '
                'from it (requires --migration-name) before the apply runs.'
            ),
        },
        {
            'name': 'migration-name',
            'required': False,
            'help_text': (
                'Description used to name the generated migration file when '
                '--sql is provided.'
            ),
        },
    ]

    # Deferred: the security lint's warnings ride in the one JSON result.
    OUTPUT_OPTIONS = {'defer_warnings': True}

    def _run(self, parsed_args, parsed_globals, out):
        cmd_apply(parsed_args, out)
