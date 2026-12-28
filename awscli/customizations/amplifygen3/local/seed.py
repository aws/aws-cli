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
"""``aws amplifygen3 local backend seed`` -- run seed (data) SQL against the LOCAL stack.

Unlike migrations, seeds are DATA, not schema history: they are NOT recorded
in the applied-migrations ledger and are re-runnable. Reads ``seed.sql`` from the current directory by default
(override with ``--file``) and POSTs it to the local runtime's ``/mgmt/seed``
endpoint.

This leaf is only the LOCAL edge of a hybrid command: it resolves the local
endpoint (amplify.local.json's ``local.endpoint``), sends no auth header (the local dev
engine does not authenticate ``/mgmt/*``), and maps failures to the local
``Output``. The endpoint-agnostic middle -- locating the seed file and POSTing
it to ``/mgmt/seed`` -- lives in :mod:`awscli.customizations.amplifygen3.backend_core.seed_core` so a
future cloud ``seed`` leaf can reuse it rather than forking this logic.
"""

import json
import urllib.error

from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.output import json_only
from awscli.customizations.amplifygen3.backend_core import seed_core
from awscli.customizations.amplifygen3.backend_core.mgmt_http import NoAnswer
from awscli.customizations.amplifygen3.local import _config


__all__ = ['LocalSeedCommand']


def cmd_seed(args, out):
    """Apply seed (data) SQL from seed.sql (or --file) to the LOCAL stack only."""
    seed_path = seed_core.resolve_seed_path(getattr(args, "file", None))

    # Locating and reading the seed file is shared with the cloud path; only the
    # error-to-output mapping is local. FileNotFoundError -> "seed_not_found",
    # any other read failure -> "read_error". UTF-8 is pinned in read_seed_file
    # so the /mgmt/seed payload matches the file's declared encoding.
    try:
        sql = seed_core.read_seed_file(seed_path)
    except FileNotFoundError:
        out.error(
            "seed_not_found",
            f"No seed file found at {seed_path.name}",
            resolution=(
                f"Create a {seed_core.DEFAULT_SEED_FILE} with INSERT statements, "
                "or pass --file"
            ),
        )
    except OSError as e:
        out.error("read_error", f"Failed to read seed file: {e}")

    if not sql.strip():
        out.info(f"{seed_path.name} is empty; nothing to seed")
        return

    base_url = _config.resolve_local_endpoint(out)

    try:
        # Local target: no apikey header (the local dev engine does not
        # authenticate /mgmt).
        seed_core.post_seed(base_url, sql)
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
        out.error(
            f"http_{e.code}",
            body.get("error", str(e)),
            resolution="Check the SQL in your seed file",
        )
    except NoAnswer as e:
        # The stack got the seed SQL, which is not tracked: running it again may
        # insert its rows twice.
        out.error(
            "connection_error",
            str(e.reason),
            resolution=(
                "The seed may have run: check the data before running it again. "
                f"{_config.LOCAL_STATUS_HINT}"
            ),
        )
    except urllib.error.URLError as e:
        out.error(
            "connection_error",
            str(e.reason),
            resolution=_config.LOCAL_STATUS_HINT,
        )
    except ValueError:  # malformed/empty JSON in a 200 /mgmt/seed response
        out.error(
            "seed_error",
            "Malformed JSON in the /mgmt/seed response",
        )

    out.success(
        f"Applied {seed_path.name} to local",
        data={"file": seed_path.name, "target": "local"},
        # It just ran against the stack, so a terminal names no next step;
        # JSON keeps it.
        next_steps=[
            json_only(
                "aws amplifygen3 local status   # verify the local stack"
            )
        ],
    )


class LocalSeedCommand(LocalBaseCommand):
    NAME = 'seed'
    DESCRIPTION = (
        'Run seed (data) SQL against the local development stack started by '
        '``aws amplifygen3 local run``. Unlike migrations, seeds are data, not '
        'schema history: they are NOT recorded in the migration history and are '
        're-runnable. Reads seed.sql from the current directory by '
        'default (override with --file) and applies it via POST '
        '/mgmt/seed. This command is local-only; to seed a cloud '
        'environment, use ``aws amplifygen3 backend seed``.'
    )
    ARG_TABLE = [
        {
            'name': 'file',
            'required': False,
            'help_text': (
                'Seed SQL file to apply, relative to the current '
                'directory. Defaults to seed.sql.'
            ),
        },
    ]

    def _run(self, parsed_args, parsed_globals, out):
        cmd_seed(parsed_args, out)
