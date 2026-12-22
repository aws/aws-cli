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
"""Local project config (amplify.local.json) reader for ``aws amplifygen3 local``.

What the local commands need: reading amplify.local.json, the gateway port the
container listens on, and the endpoint parsing that scopes the ECR image repo
name for a per-developer test stack.
"""

import json
from pathlib import Path

from awscli.customizations.amplifygen3 import _localfs
from awscli.customizations.amplifygen3.output import NextStep

# The project config file, written to the project root. Plain JSON (not JSONC):
# nothing hand-authored here relies on comments today, and the stdlib json
# module reads/writes it with no third-party dependency.
CONFIG_FILENAME = "amplify.local.json"

# Port the gateway listens on inside the container (plain HTTP).
GATEWAY_PORT = 8443
# Port Postgres listens on inside the container.
STACK_DB_PORT = 5432
# The local gateway's well-known publishable-key sentinel (maps to `anon`).
LOCAL_PUBLISHABLE_KEY = "hpk_v1.local"
# What a local command signs a `service_role` request with. The local gateway
# checks only that a request is SigV4-signed, so these are placeholders, not AWS
# credentials, and a local command needs no AWS account.
LOCAL_SIGNING_ACCESS_KEY = "local"
LOCAL_SIGNING_SECRET_KEY = "local"
LOCAL_SIGNING_REGION = "us-east-1"
# The resolution for a local command that cannot reach the stack, or that the
# stack stopped answering: `local status` reads its state and says how to get it
# answering again (start it, or restart a paused or unhealthy one), which the
# command itself cannot tell. A slow request is not a reason to restart.
LOCAL_STATUS_HINT = (
    "Check the local stack with 'aws amplifygen3 local status', which says how to get "
    "it answering, and read its output with 'aws amplifygen3 local logs'"
)
# How to get a running stack that does not answer (paused, hung) to answer again:
# it does not recover by itself, and `local run` alone keeps a running stack as it is.
_STOP = "aws amplifygen3 local stop"
_RUN = "aws amplifygen3 local run"
LOCAL_RESTART_HINT = (
    f"Restart it with '{_STOP}', then '{_RUN}'. 'aws amplifygen3 local logs' shows its "
    "output"
)
# The fix for a local database whose applied migrations no longer match the files
# (one missing, edited or out of order), as the clause after an "or": `local
# reset` rebuilds it from the files in name order, and it is destructive, so the
# hint says what it deletes.
LOCAL_RESET_HINT = (
    "rebuild the database from the migration files with 'aws amplifygen3 local "
    "reset' (it deletes local data)"
)
STACK_RESTART_STEPS = [
    NextStep(
        "The local backend does not answer; stop it",
        _STOP,
        json_text=f"{_STOP}   # the local backend does not answer: restart it",
    ),
    NextStep("Then start it again", _RUN),
]
# What a local command says when amplify.local.json names no stack.
NOT_RUNNING_MESSAGE = "No local stack configured in amplify.local.json"
NOT_RUNNING_RESOLUTION = (
    "Run 'aws amplifygen3 local run' to start the local stack"
)
# A table name for the curl examples `local run` / `local status` print; the customer substitutes their own.
EXAMPLE_TABLE = "<table>"


def load_config(config_path=None):
    """Load amplify.local.json from given path or cwd. Returns {} when absent
    or malformed."""
    path = config_path or Path.cwd() / CONFIG_FILENAME
    fs = _localfs.localfs()
    if not fs.exists(path):
        return {}
    try:
        with _localfs.open_read(fs, path) as f:
            return json.load(f)
    except (ValueError, OSError):
        # A corrupt OR unreadable config (bad JSON, permission denied, path is a
        # directory) degrades like an absent one: callers surface a structured
        # "not_initialized"/"not_running" error rather than a raw traceback.
        return {}


def project_name(config):
    """``project.name`` in ``config`` (amplify.local.json), or None when it is
    missing or not a non-empty string, as a malformed file can have it."""
    project = config.get("project") if isinstance(config, dict) else None
    name = project.get("name") if isinstance(project, dict) else None
    return name if isinstance(name, str) and name else None


def resolve_local_endpoint(out):
    """Return the local runtime base URL from amplify.local.json, or error out.

    Shared by the local-only leaves (``apply``, ``seed``): both target the local
    dev stack, so there is no cloud fallback -- pushing schema/data to a cloud
    backend goes through the endpoint-backed path, not here. ``out.error``
    raises, so a missing or malformed endpoint never returns.

    Takes the leaf's ``Output`` so the caller controls the error presentation;
    the resolution itself is identical across leaves, so it lives here rather
    than being copied per leaf.
    """
    endpoint = local_endpoint()
    if not endpoint:
        out.error(
            "not_running",
            NOT_RUNNING_MESSAGE,
            resolution=NOT_RUNNING_RESOLUTION,
        )
    return endpoint


def local_endpoint():
    """The local runtime base URL from amplify.local.json, or ``None``.

    The read alone, for a leaf that reports a missing stack its own way
    (an ``AmplifyBaseCommand`` raises; see :func:`resolve_local_endpoint`).
    """
    config = load_config()
    # amplify.local.json is raw json.load output: a non-object top level, or an explicit
    # "local": null, would make a bare .get chain raise AttributeError. Guard the
    # types so a malformed config still reads as no stack.
    local = config.get("local") if isinstance(config, dict) else None
    endpoint = local.get("endpoint") if isinstance(local, dict) else None
    return endpoint if isinstance(endpoint, str) and endpoint else None


def not_initialized_error(out, config_path=None):
    """Raise the structured ``not_initialized`` error for a missing project.

    ``load_config`` folds an absent and a corrupt amplify.local.json into the
    same ``{}``, but they need different fixes: an absent file is created by
    ``init``/``run``, while ``init`` deliberately leaves a malformed one
    untouched. Say which case it is so the resolution actually recovers.

    Both resolutions name ``--type fullstack``: ``init`` defaults to
    frontend-only, which writes no amplify.local.json, so a bare ``init``
    would not fix this (and would comment out an existing backend).
    """
    path = config_path or Path.cwd() / CONFIG_FILENAME
    if not path.exists():
        out.error(
            "not_initialized",
            f"No {CONFIG_FILENAME} found.",
            resolution=(
                "Run 'aws amplifygen3 local init --type fullstack' (a plain "
                "'aws amplifygen3 local init' defaults to frontend-only, which "
                "has no local backend). "
                "For an app that already has amplify.jsonc, 'aws amplifygen3 "
                "local run' recreates it"
            ),
        )
        return
    out.error(
        "not_initialized",
        f"{CONFIG_FILENAME} exists but is not valid app config "
        "(malformed JSON or missing project.name).",
        resolution=(
            f"Fix {CONFIG_FILENAME} by hand, or delete it and re-run "
            "'aws amplifygen3 local init --type fullstack' to regenerate it. "
            "A plain 'aws amplifygen3 local init' defaults to "
            "frontend-only, which neither recreates it nor keeps the backend"
        ),
    )


def access_next_steps(endpoint):
    """How to call the local Data API by hand, for ``next_steps`` (``local run`` and ``local status``).

    ``service_role`` (RLS bypass) is a SigV4-signed request locally, as on a deployed backend,
    so the same code runs against both. The local gateway checks only that a request is
    SigV4-signed, not the signature or its scope, so any credentials, region and service name
    work; the ones below are placeholders. The SDK does this itself (``createClient`` with an
    ``awsCredentialsProvider``, or ``createServerAdmin``) with placeholder credentials.
    """
    rest = f"{endpoint}/rest/{EXAMPLE_TABLE}"
    anon = f'curl -H "apikey: {LOCAL_PUBLISHABLE_KEY}" "{rest}"'
    service_role = (
        f'curl --aws-sigv4 "aws:amz:{LOCAL_SIGNING_REGION}:local" '
        f'--user {LOCAL_SIGNING_ACCESS_KEY}:{LOCAL_SIGNING_SECRET_KEY} "{rest}"'
    )
    return [
        NextStep(
            "Call the Data API as anon (row level security applies)",
            anon,
            json_text=f"{anon}  # anon (RLS applies)",
        ),
        NextStep(
            "Call it as service_role (bypasses row level security; any "
            "credentials sign locally)",
            service_role,
            json_text=(
                f"{service_role}"
                "  # service_role (bypasses RLS); any credentials sign locally"
            ),
        ),
    ]
