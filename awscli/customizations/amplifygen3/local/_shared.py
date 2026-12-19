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
"""Shared helpers for ``aws amplifygen3 local`` commands.

The helpers the local commands need: project scaffolding, auth-config and
client-secret validation, config fingerprinting, and the Docker / Mailpit
lifecycle. The cloud-only helpers (backend/branch resolution, request signing)
belong to the endpoint-backed commands. The
local-only ``/mgmt/apply`` call lives in ``migration/apply.py`` (see ``local
migration apply``); the
cloud apply/seed paths remain the domain of the endpoint-backed commands.
"""

import functools
import hashlib
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

from awscli.customizations.amplifygen3 import _progress
from awscli.customizations.amplifygen3.output import NextStep
from awscli.customizations.amplifygen3.local._auth_config import (
    auth_config_problems,
    auth_config_schema,
    auth_config_warnings,
    email_sign_in_settings,
    strip_jsonc_comments_strictly,
)
from awscli.customizations.amplifygen3.local._config import (
    CONFIG_FILENAME,
    project_name,
)

# The project's one config file. Its `backend.auth` is the local stack's auth
# config, as it is the deployed backend's.
AMPLIFY_CONFIG_FILENAME = "amplify.jsonc"

# Where customer-facing messages say the auth config lives.
PROJECT_AUTH_CONFIG = "backend.auth in amplify.jsonc"

from awscli.customizations.amplifygen3.local._runtime import (
    container_runtime,
    ports_outlive_containers,
    runtime_path,
    runtime_cli,
    runtime_name,
)

# Docker label carrying the fingerprint of the config files a running container
# was started with. Keyed per file so adding a second config file later does not
# have to migrate the existing label.
CONFIG_LABEL_PREFIX = "amplify.config_sha"

# The gitignored dotenv file holding local values for the ${env:NAME}
# references in backend.auth (one NAME=value per line). `run` bind-mounts
# this file into the container (read-only) and the auth server resolves the
# references against it at boot -- the values are never passed on the command
# line.
CLIENT_SECRETS_ENV_FILENAME = ".secrets/client_secrets.env"

# The project config files whose content the local container depends on, by the
# name a message gives each, to the file hashed. A change to any of these means
# the running container is serving stale config. Each is hashed whole: any edit to
# amplify.jsonc restarts the stack, which is local only and keeps its database.
LOCAL_CONFIG_FILES = {
    AMPLIFY_CONFIG_FILENAME: AMPLIFY_CONFIG_FILENAME,
    CLIENT_SECRETS_ENV_FILENAME: CLIENT_SECRETS_ENV_FILENAME,
}

# The project folders whose files the local container reads at boot, by the name a
# message gives each, to the folder hashed (its regular files, by name and content).
# The email templates are read once, at boot, so a changed one restarts the stack.
LOCAL_CONFIG_DIRS = {
    "email-templates/": "email-templates",
}

# Fingerprint for a config file that is not present. Absence is a real state, not
# a missing value.
CONFIG_ABSENT = "absent"

# Fingerprint key for the frontend origins `run` asks the container to trust.
# Not a file, but the container serves it the same way: read once at boot.
FRONTEND_ORIGINS_KEY = "frontend-origins"

GITIGNORE_SECRETS_LINE = ".secrets/"
# amplify.local.json is per machine: every local command reads and run writes it,
# so it is never committed. Anchored, as it sits beside the .gitignore.
GITIGNORE_LOCAL_CONFIG_LINE = "/" + CONFIG_FILENAME


def fold_accents(text):
    """``text`` in NFKD form without its combining marks.

    Accents drop (``ü`` -> ``u``) and compatibility forms fold (``ﬁ`` -> ``fi``,
    full-width ``Ａ`` -> ``A``, ``™`` -> ``TM``, ``²`` -> ``2``), so a name keeps
    its letters when it is reduced to ASCII. Other letters (``ß``, CJK) stay
    non-ASCII.
    """
    return "".join(
        c
        for c in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(c)
    )


# The project name `sanitize_project_name` gives a name with no usable characters.
EMPTY_NAME_FALLBACK = "app"


def sanitize_project_name(raw):
    """Turn an app or directory name into a Docker-safe project name.

    `run` builds container, volume, and network names as `amplify_<name>`, and
    Docker object names must match `[a-zA-Z0-9][a-zA-Z0-9_.-]*`. A directory name
    can contain characters Docker rejects, so accents drop (:func:`fold_accents`),
    runs of invalid characters collapse to `-`, leading/trailing separators are
    trimmed, and an empty result falls back to EMPTY_NAME_FALLBACK.
    """
    name = re.sub(r"[^a-zA-Z0-9_.-]+", "-", fold_accents(raw)).strip("-._")
    return name or EMPTY_NAME_FALLBACK


# A new stack's name ends in `-` and this many hex digits of its checkout's path.
STACK_PATH_HASH_CHARS = 6
# The longest name a new stack takes. The backend reaches Mailpit by container name
# (`mailpit_container_name`), which must stay one DNS label: 63 characters at most.
STACK_NAME_MAX_CHARS = 40


def amplify_app_name(project_dir=None):
    """amplify.jsonc's top-level ``name``, or None when it sets none (or no string), or
    the file is missing or does not parse: the command that reads its blocks reports
    that (`run.py` `_resolve_run_targets`)."""
    from awscli.customizations.amplifygen3.config import AmplifyConfigWriter
    from awscli.customizations.amplifygen3.exceptions import ConfigError

    path = Path(project_dir or Path.cwd()) / AMPLIFY_CONFIG_FILENAME
    try:
        name = AmplifyConfigWriter(str(path)).read().get("name")
    except (ConfigError, OSError):
        return None
    return name if isinstance(name, str) and name.strip() else None


def local_stack_name(app_name, project_dir=None):
    """The name a new local stack in ``project_dir`` takes: ``app_name``, else the
    directory's name, made Docker-safe (:func:`sanitize_project_name`), then ``-`` and
    a hash of the directory's absolute path.

    ``local init`` and ``local run`` both name a new amplify.local.json's project with
    it, so a checkout runs one stack whichever command comes first. The hash gives each
    checkout of an app (a clone, a worktree) a stack of its own: the database password
    and the recorded ports belong to the checkout, and two checkouts on one stack would
    refuse each other's ``local db`` and reset each other's password at each start.
    """
    # The real path: `local run` names a checkout from the working directory, which the
    # OS gives resolved, and `local init --config` from a path that may run through a link.
    path = os.path.realpath(project_dir or Path.cwd())
    name = (
        app_name
        if isinstance(app_name, str) and app_name.strip()
        else os.path.basename(path)
    )
    digest = hashlib.sha256(os.fsencode(os.path.normcase(path))).hexdigest()
    readable = sanitize_project_name(name)[
        : STACK_NAME_MAX_CHARS - STACK_PATH_HASH_CHARS - 1
    ]
    # A name with no usable characters takes sanitize_project_name's fallback.
    return f"{readable.rstrip('-._') or sanitize_project_name('')}-{digest[:STACK_PATH_HASH_CHARS]}"


# What a stack name can hold: Docker object names allow these characters, and every
# name built from one (`stack_container_name` and the rest) starts with a letter.
_STACK_NAME_CHARS = re.compile(r"[a-zA-Z0-9_.-]+")


def recorded_stack_name(config):
    """The stack name amplify.local.json (``config``) records, or None when it
    records none a stack can have: a non-empty string of Docker's name characters.
    `local init` and `local run` keep a recorded name and replace any other with
    ``local_stack_name``.
    """
    name = project_name(config)
    return name if name and _STACK_NAME_CHARS.fullmatch(name) else None


def ensure_db_password(project_dir=None):
    """Return the local DB password, generating `.secrets/db_password` if absent.

    Written 0600 via O_EXCL so it is created atomically and never
    world-readable.
    """
    base = project_dir or Path.cwd()
    secrets_dir = base / ".secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    path = secrets_dir / "db_password"
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(16))
    return path.read_text().strip()


def ensure_gitignored_lines(lines, project_dir=None):
    """Ensure each of `lines` is a line of the project's .gitignore, creating the
    file if needed. Idempotent: appends only the lines not already present."""
    base = project_dir or Path.cwd()
    gitignore_path = base / ".gitignore"
    if gitignore_path.exists():
        content = gitignore_path.read_text()
        # Whole-line match, not a substring test: a line that merely CONTAINS
        # ".secrets/" (e.g. "foo/.secrets/bar", "!.secrets/keep", or a comment)
        # must not suppress adding the real ignore rule, or the credentials in
        # .secrets/ would stay trackable.
        present = [line.strip() for line in content.splitlines()]
        missing = [line for line in lines if line not in present]
        if missing:
            with open(gitignore_path, "a") as f:
                f.write("\n" + "".join(f"{line}\n" for line in missing))
    else:
        gitignore_path.write_text("".join(f"{line}\n" for line in lines))


def ensure_local_config_gitignored(project_dir=None):
    """Ensure amplify.local.json is gitignored: it holds this machine's local
    state (ports, URLs, the image digest run verified), not shared config."""
    ensure_gitignored_lines([GITIGNORE_LOCAL_CONFIG_LINE], project_dir)


def ensure_secrets_gitignored(project_dir=None):
    """Ensure `.secrets/` and amplify.local.json are listed in the project's
    .gitignore, creating it if needed."""
    ensure_gitignored_lines(
        [GITIGNORE_SECRETS_LINE, GITIGNORE_LOCAL_CONFIG_LINE], project_dir
    )


def ensure_project_scaffold(name, project_dir=None):
    """Create the minimum a local stack needs: amplify.local.json project.name, a DB
    password, and .gitignore entries for .secrets/ and amplify.local.json.

    Called by `run` when there is no project yet, so `run` can boot without a
    prior `init`. amplify.local.json is written only when absent, mirroring init's
    non-overwriting behavior.
    """
    base = project_dir or Path.cwd()
    config_path = base / CONFIG_FILENAME
    if not config_path.exists():
        config_path.write_text(
            json.dumps({"project": {"name": name}}, indent=2) + "\n"
        )
    else:
        # A frontend-only run records only the dev server's port here; give
        # that file the project name. A malformed file is left as it is.
        try:
            doc = json.loads(config_path.read_text())
        except (OSError, ValueError):
            doc = None
        project = doc.get("project") if isinstance(doc, dict) else None
        if isinstance(doc, dict) and recorded_stack_name(doc) is None:
            doc["project"] = {
                **(project if isinstance(project, dict) else {}),
                "name": name,
            }
            config_path.write_text(json.dumps(doc, indent=2) + "\n")
    ensure_db_password(base)
    ensure_secrets_gitignored(base)


def check_auth_config(out, project_dir=None):
    """Fail the command if amplify.jsonc's backend.auth is invalid.

    Validates against the JSON Schema derived from the service's
    AuthConfiguration shape -- the same rules the auth server applies at boot.
    Checked here so a typo surfaces before `run` spends a minute booting Docker.

    The stack mounts amplify.jsonc itself, so it is also read as the image reads it
    first (`_mounted_config_problems`): strict JSONC, and a `backend` and
    `backend.auth` it can descend into.

    `out.error` raises, so this returns only when the config is valid or absent.
    """
    base = Path(project_dir or Path.cwd())
    unreadable = _mounted_config_problems(base / AMPLIFY_CONFIG_FILENAME)
    if unreadable:
        out.error(
            "invalid_config",
            f"{AMPLIFY_CONFIG_FILENAME} cannot be read by the local backend: {unreadable}",
            resolution=f"Fix {AMPLIFY_CONFIG_FILENAME}, then run the command again",
        )
    auth = project_auth_config(project_dir)
    problems = auth_config_problems(auth) if auth is not None else []
    # No backend.auth, or an empty one, boots the local stack on the default auth settings.
    warnings = (
        [] if problems else auth_config_warnings(auth, default_applies=True)
    )
    for warning in warnings:
        out.warn(f"{PROJECT_AUTH_CONFIG} {warning}")
    if not problems:
        smtp_problem = local_smtp_host_problem(auth)
        if smtp_problem:
            out.error(
                "invalid_auth_config",
                f"{PROJECT_AUTH_CONFIG} is not valid:\n  - {smtp_problem}",
                resolution=(
                    "Name a real SMTP server reachable over TLS (STARTTLS, or implicit TLS "
                    "on 465), or remove platform.customEmail.smtp to send to the local Mailpit"
                ),
            )
        return

    out.error(
        "invalid_auth_config",
        f"{PROJECT_AUTH_CONFIG} is not valid:\n"
        + "\n".join(f"  - {p}" for p in problems),
        resolution=f"Fix {PROJECT_AUTH_CONFIG}, or remove it to fall back to the default auth config",
    )


def local_smtp_host_problem(auth):
    """Why `auth`'s custom SMTP host can never take mail from the local backend, or None.

    The backend sends custom SMTP over TLS only and verifies the server's
    certificate against the public roots, so a host no public certificate can name
    fails at launch with a TLS error. Caught here, with a reason: a name with no dot
    (`localhost`, `mailpit`), an IP address, or a `.local` / `.localhost` name. The
    local Mailpit takes plain SMTP and is never that server.
    """
    smtp = (((auth or {}).get("platform") or {}).get("customEmail") or {}).get(
        "smtp"
    )
    host = smtp.get("host") if isinstance(smtp, dict) else None
    if not isinstance(host, str) or not host:
        return None
    name = host.strip().rstrip(".").lower()
    try:
        ipaddress.ip_address(name)
        is_ip = True
    except ValueError:
        is_ip = False
    if is_ip or "." not in name or name.endswith((".local", ".localhost")):
        return (
            f"platform.customEmail.smtp.host \"{host}\" is not a server the backend can reach "
            "over TLS: custom SMTP needs a real SMTP server with a public certificate, and the "
            "local Mailpit cannot serve as that server"
        )
    return None


def _mounted_config_problems(amplify_jsonc):
    """Why the local image would refuse the amplify.jsonc it is given, or None.

    It parses the file as strict JSONC (no trailing commas, which the CLI's own reader
    forgives) and reads its auth config at backend.auth, refusing a `backend` that is not
    an object and a `backend.auth` of null. No file is no problem: nothing is mounted.
    """
    if not amplify_jsonc.is_file():
        return None
    try:
        stripped = strip_jsonc_comments_strictly(
            amplify_jsonc.read_text(encoding="utf-8")
        ).strip()
        document = json.loads(stripped) if stripped else None
    except (OSError, ValueError) as e:
        return f"not valid JSONC ({e})"
    if not isinstance(document, dict) or "backend" not in document:
        return None
    backend = document["backend"]
    if not isinstance(backend, dict):
        return '"backend" is not an object'
    if "auth" in backend and backend["auth"] is None:
        return '"backend.auth" is null; remove it, or set it to an object'
    return None


def project_auth_config(project_dir=None):
    """amplify.jsonc's root `backend.auth`, or None when amplify.jsonc has none, an empty
    one, or none the reader can parse: the stack then boots on the default auth
    config, as a deployed backend does for a block that says nothing. An unreadable
    amplify.jsonc is reported by the command that reads its blocks.
    """
    auth = _backend_auth(
        Path(project_dir or Path.cwd()) / AMPLIFY_CONFIG_FILENAME
    )
    return None if auth is None or auth == {} else auth


def warn_undeployable_app_name(out, project_dir=None):
    """Warn when the name ``deploy`` would give this app is not a valid app name.

    The name is resolved the way ``deploy`` resolves it (``resolve_app_name``: amplify.jsonc's
    ``name``, then package.json's, then the directory's) and checked with ``app_name_error``.
    The warning states every rule, says where a fallback name came from, and suggests a valid
    name (``suggest_app_name``). A warning only: ``run`` carries on.
    """
    from awscli.customizations.amplifygen3.app.utils import (
        APP_NAME_MAX_LENGTH,
        APP_NAME_PATTERN,
        app_name_error,
        resolve_app_name,
        suggest_app_name,
    )
    from awscli.customizations.amplifygen3.config import AmplifyConfigWriter
    from awscli.customizations.amplifygen3.exceptions import ConfigError

    base = Path(project_dir or Path.cwd())
    config_path = str(base / AMPLIFY_CONFIG_FILENAME)
    try:
        name = resolve_app_name(config_path=config_path, project_dir=str(base))
        # resolve_app_name's first source, read as it reads it.
        from_config = bool(AmplifyConfigWriter(config_path).read().get('name'))
    except (ConfigError, OSError, ValueError):
        return
    if app_name_error(name) is None:
        return
    if from_config:
        source = ""
    elif name == os.path.basename(os.path.abspath(base)):
        source = " (the directory's name; amplify.jsonc sets no name)"
    else:
        source = " (package.json's name; amplify.jsonc sets no name)"
    suggestion = suggest_app_name(name)
    next_step = (
        f'Try "{suggestion}": set "name" in amplify.jsonc.'
        if suggestion
        else 'Choose one and set it as "name" in amplify.jsonc.'
    )
    out.warn(
        f'App name "{name}"{source} is not valid. An app name uses only lowercase letters, '
        f'digits, ".", "_" and "-", starts with a letter or digit, and is at most '
        f'{APP_NAME_MAX_LENGTH} characters (pattern {APP_NAME_PATTERN.pattern}). {next_step}'
    )


def _backend_auth(amplify_jsonc):
    """amplify.jsonc's root `backend.auth`, or None when the file, the block or the
    key is absent, or the file does not parse."""
    from awscli.customizations.amplifygen3.config import AmplifyConfigWriter
    from awscli.customizations.amplifygen3.exceptions import ConfigError

    if not amplify_jsonc.is_file():
        return None
    try:
        config = AmplifyConfigWriter(str(amplify_jsonc)).read()
    except ConfigError:
        return None
    backend = config.get("backend") if isinstance(config, dict) else None
    if not isinstance(backend, dict) or "auth" not in backend:
        return None
    return backend["auth"]


# --- Client-secret references (${env:NAME}) -----------------------------
# backend.auth never holds a secret value; it holds a ${env:NAME}
# reference. Locally, the value lives in .secrets/client_secrets.env (gitignored);
# `run` bind-mounts that file into the container and the auth server resolves the
# reference against it at boot. The reference regex is read from the
# model-published auth-config JSON Schema (see _find_secret_ref_pattern), the one
# source of truth.


def _find_secret_ref_pattern(node):
    """The ${env:NAME} reference pattern from the auth-config JSON Schema.

    Read from the schema (the OAuthClientSecret @pattern) rather than re-declared
    here, so the CLI cannot drift from the model or the auth server.
    """
    if isinstance(node, dict):
        if node.get("type") == "string" and "env:" in (
            node.get("pattern") or ""
        ):
            return node["pattern"]
        for value in node.values():
            found = _find_secret_ref_pattern(value)
            if found:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_secret_ref_pattern(value)
            if found:
                return found
    return None


@functools.lru_cache(maxsize=1)
def _secret_ref_regex():
    """Compile the model-published ${env:NAME} pattern. NAME is captured as
    group 1. A whole string must be the reference; a value that merely contains
    one is a literal."""
    pattern = _find_secret_ref_pattern(auth_config_schema())
    if pattern is None:
        raise RuntimeError(
            "auth-config schema defines no ${env:NAME} pattern (OAuthClientSecret)"
        )
    return re.compile(pattern)


def _walk_strings(node):
    """Yield every string leaf in a parsed auth-config structure."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _walk_strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk_strings(value)


def discover_secret_refs(auth):
    """The distinct ${env:NAME} names referenced anywhere in `auth`, a parsed
    backend.auth (None when amplify.jsonc sets none).

    Empty when there is no auth config or it references no secrets. Sorted and
    de-duplicated.
    """
    if not auth:
        return []
    names = set()
    regex = _secret_ref_regex()
    for value in _walk_strings(auth):
        match = regex.match(value)
        if match:
            names.add(match.group(1))
    return sorted(names)


def load_client_secrets_file(project_dir=None):
    """Parse .secrets/client_secrets.env (dotenv NAME=value) into a dict.

    Blank lines and #-comments are ignored; surrounding whitespace and a single
    layer of matching quotes are stripped from the value. Lines without '=' are
    skipped. Empty when the file is absent.
    """
    base = project_dir or Path.cwd()
    path = base / CLIENT_SECRETS_ENV_FILENAME
    if not path.is_file():
        return {}
    values = {}
    for line in path.read_text().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, _, value = stripped.partition("=")
        name = name.strip()
        value = value.strip()
        if (
            len(value) >= 2
            and value[0] == value[-1]
            and value[0] in ("'", '"')
        ):
            value = value[1:-1]
        if name:
            values[name] = value
    return values


def check_client_secrets(out, project_dir=None):
    """Validate the ${env:NAME} references in amplify.jsonc's backend.auth against the
    local secrets file, and report whether that file should be mounted.

    Returns True when the config references at least one secret and every
    referenced name is present in the file (so `run` should mount it). Returns
    False when the config references no secrets. FAILS FAST via out.error (which
    raises) when a referenced secret is absent from the file.
    """
    base = project_dir or Path.cwd()
    refs = discover_secret_refs(project_auth_config(base))
    if not refs:
        return False
    file_values = load_client_secrets_file(base)
    missing = [name for name in refs if not file_values.get(name)]
    if missing:
        out.error(
            "missing_client_secret",
            f"{PROJECT_AUTH_CONFIG} references secrets with no value in {CLIENT_SECRETS_ENV_FILENAME}:\n"
            + "\n".join(f"  - ${{env:{name}}}" for name in missing),
            resolution=(
                f"Add each as NAME=value to {CLIENT_SECRETS_ENV_FILENAME} "
                "(gitignored), then re-run"
            ),
        )
    return True


def origins_fingerprint(origins):
    """Fingerprint of the frontend origins a container is asked to trust: the
    origins themselves, short and not secret, so `docker inspect` shows them."""
    return ",".join(origins) if origins else CONFIG_ABSENT


def config_fingerprint(directory=None, origins=None):
    """Fingerprint the project's config files, keyed by filename, plus the
    frontend origins under FRONTEND_ORIGINS_KEY when `origins` is given.

    Hashes file CONTENT rather than using mtime: `git checkout`, `git stash pop`,
    and a save-without-edit all move mtime without changing meaning.
    """
    base = directory or Path.cwd()
    fingerprint = {}
    for filename, relative_path in LOCAL_CONFIG_FILES.items():
        path = base / relative_path
        if path.is_file():
            fingerprint[filename] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
        else:
            fingerprint[filename] = CONFIG_ABSENT
    for name, relative_path in LOCAL_CONFIG_DIRS.items():
        fingerprint[name] = folder_fingerprint(base / relative_path)
    if origins is not None:
        fingerprint[FRONTEND_ORIGINS_KEY] = origins_fingerprint(origins)
    return fingerprint


def folder_fingerprint(folder):
    """One digest of the regular files directly in `folder` (names and contents),
    or CONFIG_ABSENT when it is not a folder or holds none: an empty folder serves
    what a missing one does."""
    if not folder.is_dir():
        return CONFIG_ABSENT
    files = sorted(p for p in folder.iterdir() if p.is_file())
    if not files:
        return CONFIG_ABSENT
    digest = hashlib.sha256()
    for path in files:
        digest.update(
            path.name.encode()
            + b"\0"
            + hashlib.sha256(path.read_bytes()).digest()
        )
    return digest.hexdigest()


def config_labels(fingerprint):
    """`docker run` args stamping a fingerprint onto the container.

    Stored on the container rather than in a CLI-side state file so the record
    cannot outlive what it describes.
    """
    args = []
    for filename, digest in sorted(fingerprint.items()):
        args += ["--label", f"{CONFIG_LABEL_PREFIX}.{filename}={digest}"]
    return args


def container_config_fingerprint(container_name):
    """Read back the fingerprint a running container was started with.

    Returns {} when the labels cannot be read, which callers treat as "no
    evidence of a change" rather than as a change.
    """
    if not runtime_path():
        return {}
    result = subprocess.run(
        [
            runtime_cli(),
            "inspect",
            "-f",
            "{{json .Config.Labels}}",
            container_name,
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return {}
    try:
        labels = json.loads(result.stdout.strip() or "null")
    except json.JSONDecodeError:
        return {}
    if not isinstance(labels, dict):
        return {}

    prefix = f"{CONFIG_LABEL_PREFIX}."
    return {
        key[len(prefix) :]: value
        for key, value in labels.items()
        if key.startswith(prefix)
    }


def container_env(container_name, env_name):
    """`env_name` in the environment `container_name` was started with, such as
    the checkout it was started from (the host app dir `local run` passes), or
    None when it has none or cannot be read."""
    if not runtime_path():
        return None
    result = subprocess.run(
        [
            runtime_cli(),
            "inspect",
            "-f",
            "{{json .Config.Env}}",
            container_name,
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    try:
        env = json.loads(result.stdout.strip() or "null")
    except json.JSONDecodeError:
        return None
    if not isinstance(env, list):
        return None
    values = dict(
        e.split("=", 1) for e in env if isinstance(e, str) and "=" in e
    )
    return values.get(env_name) or None


def container_trusted_origins(container_name):
    """The frontend origins `container_name` was started trusting (the list
    origins_fingerprint stamped), or None when it trusts none or its labels
    cannot be read."""
    stamped = container_config_fingerprint(container_name).get(
        FRONTEND_ORIGINS_KEY
    )
    if not stamped or stamped == CONFIG_ABSENT:
        return None
    return stamped.split(",")


def changed_config_files(container_name, directory=None, origins=None):
    """Config files that differ from what `container_name` is running, plus
    FRONTEND_ORIGINS_KEY when `origins` (the frontend origins this run trusts)
    differ from the container's.

    Also a config source the container was not stamped with that exists now.
    Empty when nothing changed, when the container has no config labels, or
    when docker cannot be reached. Without `origins` (no frontend this run) the
    container keeps whatever origins it trusts.
    """
    stamped = container_config_fingerprint(container_name)
    if not stamped:
        return []

    current = config_fingerprint(directory, origins)
    if origins is not None:
        # A container stamped without origins trusts none.
        stamped = {FRONTEND_ORIGINS_KEY: CONFIG_ABSENT, **stamped}
    # A source the container was not stamped with is one it does not serve: a
    # container is stamped with the files it read, so a source read now that is
    # present is config the container never read.
    changed = {
        filename
        for filename, digest in current.items()
        if stamped.get(filename, CONFIG_ABSENT) != digest
    }
    return sorted(changed)


def describe_changed_config(name):
    """How a message names an entry of `changed_config_files`."""
    if name == FRONTEND_ORIGINS_KEY:
        return "the frontend origin"
    return name


# The word for each state the runtime reports (`{{.State.Status}}`): Docker's own
# word, or Docker's word for what Finch calls it. Finch reports "" for a container
# without a task, which `finch ps` shows as Created: one whose start failed, or
# every container after the Finch VM restarts.
CONTAINER_STATES = {
    "created": "created",
    "": "created",
    "running": "running",
    "paused": "paused",
    "pausing": "paused",
    "restarting": "restarting",
    "removing": "removing",
    "exited": "exited",
    "stopped": "exited",
    "dead": "dead",
}
# Any other state the runtime reports.
UNKNOWN_STATE = "unknown"
# A paused container counts as running (`container_running`) but answers nothing.
PAUSED_STATE = "paused"


def container_state(reported):
    """The word for a state the runtime reported."""
    return CONTAINER_STATES.get(reported.strip().lower(), UNKNOWN_STATE)


def container_status(container_name):
    """The container's state word (`container_state`), or None when there is no such
    container or no runtime to ask."""
    if not runtime_path():
        return None
    result = subprocess.run(
        [runtime_cli(), "inspect", "-f", "{{.State.Status}}", container_name],
        capture_output=True,
        text=True,
    )
    return container_state(result.stdout) if result.returncode == 0 else None


def container_running(container_name):
    """Check if a container is currently running.

    Returns False when docker is not installed: no daemon means no container.
    """
    if not runtime_path():
        return False
    result = subprocess.run(
        [runtime_cli(), "inspect", "-f", "{{.State.Running}}", container_name],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0 and "true" in result.stdout


def _listing(argv):
    """The names the runtime listing ``argv`` prints (one per line), or None when
    the listing fails."""
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, timeout=15
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return {line.strip() for line in result.stdout.splitlines()}


def _listed(argv, name):
    """Whether the runtime listing ``argv`` has ``name``, or None when the listing
    fails. Its name filter matches substrings, so only a whole line counts."""
    names = _listing(argv)
    return None if names is None else name in names


def container_exists(container_name):
    """Whether a container of that name exists, in any state; None when the
    runtime cannot say. Ask this rather than read a failed command's error: each
    runtime words "no such container" its own way (Docker "No such container",
    Finch "no such container"; for a volume, "no such volume" and "not found")."""
    return _listed(
        [
            runtime_cli(),
            "ps",
            "-a",
            "--filter",
            f"name={container_name}",
            "--format",
            "{{.Names}}",
        ],
        container_name,
    )


def container_not_running(container_name):
    """True when the runtime reports the container absent or stopped; False
    when it runs, or when the runtime cannot say (its own failure is then the
    error to report)."""
    exists = container_exists(container_name)
    return exists is False or (
        exists is True and not container_running(container_name)
    )


def volume_exists(volume_name):
    """Whether the volume exists; None when the runtime cannot say (see
    :func:`container_exists`)."""
    return _listed(
        [
            runtime_cli(),
            "volume",
            "ls",
            "--filter",
            f"name={volume_name}",
            "--format",
            "{{.Name}}",
        ],
        volume_name,
    )


# Prefix of the throwaway container that `run` boots a changed config in before it
# replaces a running stack (run.py `_check_changed_config_boots`), and of the network
# that container alone joins. Not STACK_NAME_PREFIX, so the name can never be another
# project's stack (`amplify_<project>`) or sidecar.
CONFIG_CHECK_PREFIX = "amplify-config-check_"


def config_check_name(project_name):
    """Name of the config-check container and of its network."""
    return f"{CONFIG_CHECK_PREFIX}{project_name}"


def remove_config_check(project_name):
    """Remove the config-check container, its anonymous volumes and its network.

    `run` removes them itself when the check ends; `stop` and `destroy` remove
    what a `run` killed mid-check left behind. No-op when they are absent.
    """
    if not runtime_path():
        return
    name = config_check_name(project_name)
    subprocess.run(
        [runtime_cli(), "rm", "-f", "-v", name], capture_output=True
    )
    _remove_network(name, (name,))


def _remove_network(network, containers):
    """Remove `network` unless one of `containers` is still there, or may be.

    Finch removes a network that a stopped container still references, and then
    cannot remove that container: the hook that tears down its networking (the
    CNI port rules, and the process that reserves each host port it publishes)
    looks the network up by name. The container stays, `rm -f` still exits 0, and
    its host ports stay reserved until Finch's VM (on Linux, the machine) restarts.
    """
    if _any_container_may_exist(containers):
        return
    subprocess.run(
        [runtime_cli(), "network", "rm", network], capture_output=True
    )


def _any_container_may_exist(names):
    """Whether one of `names` exists, in any state, or the runtime cannot say: one
    listing for all of them (their common prefix is the name filter)."""
    prefix = os.path.commonprefix(list(names))
    found = _listing(
        [
            runtime_cli(),
            "ps",
            "-a",
            "--filter",
            f"name={prefix}",
            "--format",
            "{{.Names}}",
        ]
    )
    return found is None or bool(found & set(names))


def read_json_object(path):
    """The JSON object in `path`, or {} when it is absent, unreadable or not an object."""
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def write_json_object(path, doc):
    """Write `doc` to `path` through a temporary file and a rename, so a reader
    never sees half a file. Raises OSError."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(doc, indent=2) + "\n")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


# --- Local Mailpit mail-catcher sidecar -------------------------------------
# `run` starts a Mailpit container alongside the all-in-one dev container so auth
# email is testable locally with nothing real sent. The two containers share a
# user-defined network so the runtime can reach Mailpit by container name.
#
# Beside a release, Mailpit is the release's signed `mailpit-current` (`run.py`
# `_mailpit_for`). Beside any other backend image (AWS_AMPLIFY_LOCAL_IMAGE), it is the
# Mailpit published beside it, at `MAILPIT_TAG_PREFIX<arch>` (`mailpit_image`).
# AWS_AMPLIFY_MAILPIT_IMAGE overrides the whole reference.
MAILPIT_TAG_PREFIX = "latest-"
MAILPIT_IMAGE_ENV = "AWS_AMPLIFY_MAILPIT_IMAGE"
MAILPIT_IMAGE_OVERRIDE = os.environ.get(MAILPIT_IMAGE_ENV)
MAILPIT_SMTP_PORT = 1025  # SMTP listener inside the Mailpit container
MAILPIT_UI_PORT = 8025  # HTTP web UI / REST API inside the Mailpit container
# The amplify.local.json `local` keys for the host port the web UI and API are
# published on, which the next start takes again, and their URL. Both are written
# only when Mailpit started.
MAIL_PORT_KEY = "mail_port"
MAIL_URL_KEY = "mail_url"


# The prefix of the names `run` gives an app's stack: its container, Mailpit, their
# network and the data volume.
STACK_NAME_PREFIX = "amplify_"


def stack_container_name(project_name):
    """The stack container: gateway, Postgres and the auth server."""
    return f"{STACK_NAME_PREFIX}{project_name}"


def mailpit_container_name(project_name):
    return f"{STACK_NAME_PREFIX}{project_name}_mailpit"


def stack_containers(project_name):
    """The containers on the stack's network (`mailpit_network_name`)."""
    return (
        stack_container_name(project_name),
        mailpit_container_name(project_name),
    )


def mailpit_network_name(project_name):
    """User-defined network shared by the runtime and Mailpit containers.

    The default bridge has no DNS, so a shared user-defined network is what lets
    the runtime resolve Mailpit by container name (MAILPIT_SMTP_HOST).
    """
    return f"{STACK_NAME_PREFIX}{project_name}_net"


def data_volume_name(project_name):
    """The data volume of `project_name`'s stack."""
    return f"{stack_container_name(project_name)}_data"


# A runtime's refusal to publish a host port something else holds, naming the port:
# Docker Engine's "Bind for 127.0.0.1:N failed: port is already allocated" (another
# container), its userland proxy's "listen tcp4 127.0.0.1:N: bind: address already
# in use" (another process), and Docker Desktop's "Ports are not available: ...
# 127.0.0.1:N ... address already in use" (macOS) or "... Only one usage of each
# socket address ..." (Windows).
_TAKEN_PORT = re.compile(
    r"127\.0\.0\.1:(\d+)\b[^\n]*?"
    r"(?:port is already allocated|address already in use|only one usage of each socket address)",
    re.IGNORECASE,
)


def taken_port(stderr):
    """The host port a refused `run` could not publish because something holds it, else None."""
    match = _TAKEN_PORT.search(stderr or "")
    return int(match.group(1)) if match else None


# The loopback addresses a local port can be held on. Both families must be
# probed: a dev server on ::1 or the IPv6 wildcard (Next.js given localhost where it
# resolves to ::1 first, as on macOS, or given `::`) is invisible to an AF_INET-only
# probe, so a port it already owns reads as free. Then the gateway and the frontend
# can both land on 3000 -- Docker publishes the gateway on 127.0.0.1 and the dev
# server binds [::1]:3000 or *:3000, neither bind fails, and `localhost` (::1 first
# on macOS) resolves to the dev server.
LOOPBACK_PROBES = ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1"))


def port_free(port):
    """Check if a TCP port is available on every loopback address family."""
    for family, host in LOOPBACK_PROBES:
        try:
            with socket.socket(family, socket.SOCK_STREAM) as s:
                if s.connect_ex((host, port)) == 0:
                    return False
        except OSError:
            # Family unavailable on this host (e.g. IPv6 disabled). Nothing can
            # be listening on it, so it cannot make the port busy.
            continue
    return True


def find_free_port(preferred, avoid=(), is_free=None):
    """Return `preferred` if `is_free` (default `port_free`) sees it free,
    otherwise scan upward, skipping `avoid`."""
    is_free = is_free or port_free
    for offset in range(100):
        port = preferred + offset
        if port not in avoid and is_free(port):
            return port
    raise RuntimeError(f"No free port found near {preferred}")


# How long a command that removed this project's stack container waits for the
# host ports it published to be free, where the runtime's VM releases them late
# (`_runtime.ports_outlive_containers`: Finch on macOS and Windows). Without it,
# `local run` right after `local stop` or `local destroy` sees the stack's own
# ports held and moves the recorded ones, and a frontend's .env.local goes stale.
PORT_RELEASE_WAIT_SECONDS = 10
PORT_RELEASE_POLL_SECONDS = 0.25


def await_port_release(out, ports, is_free):
    """Wait, up to PORT_RELEASE_WAIT_SECONDS, for those of `ports` that `is_free`
    sees held to be free; return at once when none is held."""
    busy = sorted({port for port in ports if not is_free(port)})
    if not busy:
        return
    out.info(
        f"Waiting up to {PORT_RELEASE_WAIT_SECONDS}s for port(s) "
        f"{', '.join(map(str, busy))} to be released by the removed containers of this "
        "app's local stack..."
    )
    deadline = time.monotonic() + PORT_RELEASE_WAIT_SECONDS
    while busy and time.monotonic() < deadline:
        time.sleep(PORT_RELEASE_POLL_SECONDS)
        busy = [port for port in busy if not is_free(port)]


def port_number(value):
    """`value` as a TCP port number when it is one (an int, or text of digits), else None."""
    if isinstance(value, str) and value.isascii() and value.isdigit():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 1 <= value <= 65535 else None


def recorded_ports(config):
    """The host ports amplify.local.json (`config`) records for the stack, which
    the next `local run` reuses, read as `local run` reads them (`port_number`)."""
    local = config.get("local") if isinstance(config, dict) else None
    if not isinstance(local, dict):
        return []
    ports = (
        port_number(local.get(key))
        for key in ("port", "db_port", "gui_port", MAIL_PORT_KEY)
    )
    return [port for port in ports if port is not None]


# Where `local stop` keeps the output of a stack container it removed, so `local
# logs` and `local status` still see the stopped stack, as they do where `stop`
# keeps the container (stop.py `_remove_stopped_stack`: Finch in its VM). Per user,
# not in the project (amplify.local.json is committed), and per runtime, as
# container names are.
STOPPED_LOGS_DIR = Path.home() / ".aws" / "amplifygen3" / "stopped-logs"


def stopped_logs_path(container_name):
    return (
        STOPPED_LOGS_DIR / container_runtime().name / f"{container_name}.log"
    )


def save_stopped_logs(container_name):
    """Write the container's output, stdout and stderr together as `local logs`
    prints them, to `stopped_logs_path`, readable by this user only: it is whatever the
    stack's services logged, which the runtime keeps from other users. Returns None,
    or why it could not."""
    path = stopped_logs_path(container_name)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(
            tmp, "wb", opener=lambda name, flags: os.open(name, flags, 0o600)
        ) as f:
            result = subprocess.run(
                [runtime_cli(), "logs", container_name],
                stdout=f,
                stderr=subprocess.STDOUT,
            )
        if result.returncode != 0:
            # The runtime's error went to the file.
            error = tmp.read_text(errors="replace").strip().splitlines()
            return (
                error[-1]
                if error
                else f"'{runtime_cli()} logs' exited {result.returncode}"
            )
        os.replace(tmp, path)
        return None
    except OSError as e:
        return str(e)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def forget_stopped_logs(container_name):
    """Drop the saved output once a new container of that name starts or the stack
    is destroyed."""
    try:
        stopped_logs_path(container_name).unlink()
    except OSError:
        pass


def removed_on_stop(container_name):
    """The saved output of `container_name` when `local stop` removed it, no
    container of that name is there since, and its data volume still is; else None.
    A copy whose volume is gone (removed by hand, or with the Finch VM) is dropped:
    that stack is not stopped but gone."""
    path = stopped_logs_path(container_name)
    if not path.is_file() or container_exists(container_name) is not False:
        return None
    volume = volume_exists(f"{container_name}_data")
    if volume is False:
        forget_stopped_logs(container_name)
    return path if volume else None


class NetworkCreateError(RuntimeError):
    """The container runtime could not create a stack's network; the message is its
    own error. `pools_exhausted` is set when the daemon has no free address pool for
    a new network, even after `reclaim_stack_networks`; `held` then names the other
    projects whose running stacks still hold one."""

    def __init__(self, message, pools_exhausted=False, held=()):
        super().__init__(message)
        self.pools_exhausted = pools_exhausted
        self.held = tuple(held)


# How a runtime reports that it has no address range left for a new network: Docker's
# "could not find an available, non-overlapping IPv4 address pool". Finch's wording was
# not captured, so it is matched only by these generic phrases.
_POOLS_EXHAUSTED = re.compile(
    r"non-overlapping IPv4 address pool|address pools have been fully subnetted"
    r"|no (?:available|free) (?:network|subnet)|could not find (?:an available|a free) subnet",
    re.I,
)


def network_create_resolution(error):
    """What to do about a NetworkCreateError, for an error's resolution.

    Never a blanket `network prune`: the networks are not all this CLI's, and on
    Finch a pruned network strands the stopped container that references it (see
    `_remove_network`). `local run` has already freed every network a stopped or
    removed local backend held (`reclaim_stack_networks`)."""
    rerun = "then run 'aws amplifygen3 local run' again"
    if not error.pools_exhausted:
        return f"Fix the {runtime_name()} error in the message, {rerun}"
    held = ""
    if error.held:
        held = (
            " These running local backends each hold one: "
            + ", ".join(error.held)
            + ". Run 'aws amplifygen3 local stop' in a project you are not using"
            " (its data stays) to free its network."
        )
    pools = (
        " or add default-address-pools to the Docker daemon's config"
        if runtime_cli() == "docker"
        else ""
    )
    return (
        f"{runtime_name()} has no free address range for a new network.{held} "
        f"Remove networks you no longer need with '{runtime_cli()} network rm <name>'"
        f"{pools}, {rerun}"
    )


#: A stack's network (`mailpit_network_name`) and the project it is named for.
_STACK_NETWORK = re.compile(
    rf"^{re.escape(STACK_NAME_PREFIX)}(?P<project>.+)_net$"
)


def remove_stack_network(project_name):
    """Remove `project_name`'s stack network once neither of its containers is left
    (`_remove_network`). `run` creates it again on the next cold start."""
    if not runtime_path():
        return
    _remove_network(
        mailpit_network_name(project_name), stack_containers(project_name)
    )


def reclaim_stack_networks(keep):
    """Free the networks of local backends that are not running, when the runtime
    has no address range left for `keep`. Returns the projects whose running stacks
    still hold one.

    A stopped stack's containers are removed first, as `local stop` does (its output
    saved for `local logs` and `local status`, its data kept in its volume), and a
    network with neither container is a leftover: `run` recreates both. A running
    stack, and any network the runtime cannot account for, is left alone."""
    networks = _listing(
        [
            runtime_cli(),
            "network",
            "ls",
            "--filter",
            f"name={STACK_NAME_PREFIX}",
            "--format",
            "{{.Name}}",
        ]
    )
    held = []
    for network in sorted(networks or ()):
        match = _STACK_NETWORK.match(network)
        if match is None or network == keep:
            continue
        project = match.group("project")
        containers = stack_containers(project)
        running = _listing(
            [
                runtime_cli(),
                "ps",
                "--filter",
                f"name={os.path.commonprefix(list(containers))}",
                "--format",
                "{{.Names}}",
            ]
        )
        if running is None or running & set(containers):
            held.append(project)
            continue
        stack = stack_container_name(project)
        if container_exists(stack) is True and save_stopped_logs(stack) is not None:
            # Its output could not be kept, so it stays, as `local stop` keeps it.
            continue
        for container in containers:
            subprocess.run(
                [runtime_cli(), "rm", "-f", container], capture_output=True
            )
        _remove_network(network, containers)
    return held


def ensure_mailpit_network(network):
    """Create the shared user-defined network if it does not already exist.

    Raises NetworkCreateError when the runtime cannot create it: every later step
    that joins it would otherwise fail with "network not found", which hides why. A
    network another process created meanwhile is no error."""
    if not runtime_path():
        return
    exists = subprocess.run(
        [runtime_cli(), "network", "inspect", network], capture_output=True
    )
    if exists.returncode == 0:
        return
    created = subprocess.run(
        [runtime_cli(), "network", "create", network],
        capture_output=True,
        text=True,
    )
    if created.returncode == 0:
        return
    again = subprocess.run(
        [runtime_cli(), "network", "inspect", network], capture_output=True
    )
    if again.returncode == 0:
        return
    reason = _runtime_error(created)
    held = ()
    if _POOLS_EXHAUSTED.search(reason):
        # Stopped local backends left from before `local stop` removed theirs.
        held = reclaim_stack_networks(keep=network)
        created = subprocess.run(
            [runtime_cli(), "network", "create", network],
            capture_output=True,
            text=True,
        )
        if created.returncode == 0:
            return
        reason = _runtime_error(created)
    raise NetworkCreateError(
        f"could not create the {runtime_name()} network {network}: {reason}",
        pools_exhausted=bool(_POOLS_EXHAUSTED.search(reason)),
        held=held,
    )


def restore_stack_network(project_name):
    """Recreate the stack's network when a container of the stack is still there
    and the network is not, so the runtime can stop or remove that container.

    The network can be gone while the stack container still references it (see
    `_remove_network`). A network of the same
    name is enough for Finch to tear the container's networking down, but only if
    it is there before the first `stop` or `rm` of that container.
    """
    if not runtime_path():
        return
    if _any_container_may_exist(stack_containers(project_name)):
        try:
            ensure_mailpit_network(mailpit_network_name(project_name))
        except NetworkCreateError:
            # Best effort: `stop` and `destroy` still try the container, and say so
            # if the runtime cannot tear it down.
            pass


def published_host_port(container_name, internal_port):
    """Read the 127.0.0.1 host port a container publishes `internal_port` on."""
    if not runtime_path():
        return None
    result = subprocess.run(
        [runtime_cli(), "port", container_name, f"{internal_port}/tcp"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    # `docker port` prints e.g. "127.0.0.1:8025"; take the port after the last colon.
    line = result.stdout.strip().splitlines()[0]
    try:
        return int(line.rsplit(":", 1)[1])
    except (IndexError, ValueError):
        return None


# The Mailpit repository beside a backend image that is not a release.
MAILPIT_REPOSITORY_NAME = "amplify-local-mailpit"


def _mailpit_repository_beside(backend_image):
    """The Mailpit repository beside `backend_image`: MAILPIT_REPOSITORY_NAME in
    the same registry and namespace (an ECR Public alias)."""
    registry, _, rest = backend_image.partition("/")
    repository = rest.split("@", 1)[0]
    if ":" in repository:
        repository = repository.rsplit(":", 1)[0]
    namespace = repository.rpartition("/")[0]
    prefix = f"/{namespace}" if namespace else ""
    return f"{registry}{prefix}/{MAILPIT_REPOSITORY_NAME}"


def mailpit_image(backend_image, architecture):
    """The Mailpit image beside a backend image that is not a release: the
    repository beside it, at `architecture`'s moving tag (`MAILPIT_TAG_PREFIX`),
    which `_pull_mailpit_image` pulls again on each start."""
    if MAILPIT_IMAGE_OVERRIDE:
        return MAILPIT_IMAGE_OVERRIDE
    return f"{_mailpit_repository_beside(backend_image)}:{MAILPIT_TAG_PREFIX}{architecture}"


class MailpitPortInUse(Exception):
    """The web UI port a flag sets cannot be had: something holds it, or (`claimed`)
    it is also one of this run's stack or dev server ports. Unlike a
    MailpitStartError, this stops `run`: the port was asked for."""

    def __init__(self, port, claimed=False):
        super().__init__(port)
        self.port = port
        self.claimed = claimed


class MailpitStartError(RuntimeError):
    """The Mailpit sidecar could not be started; the message says why (the
    container runtime's own error). `pull_refused` is set when the registry
    refused the pull (no access to the image, or no such image), so another `run`
    cannot start it."""

    def __init__(self, message, pull_refused=False):
        super().__init__(message)
        self.pull_refused = pull_refused


# Attempts at pulling the Mailpit image, and at starting its container. A pull and
# a start on a port another process took since `find_free_port` looked both
# fail transiently.
MAILPIT_ATTEMPTS = 3
MAILPIT_RETRY_DELAY_SECONDS = 2.0


def _runtime_error(result):
    """The last lines of a failed container-runtime command's output, for a message."""
    text = (result.stderr or result.stdout or "").strip()
    return (
        text[-500:]
        or f"{runtime_name()} exited with status {result.returncode}"
    )


# How Docker reports the registry refusing a pull: the registry's `denied:` answer
# (ECR's for an identity with no grant on the repository, IAM's "not authorized to
# perform" included, or for a repository that does not exist). A local "permission
# denied:" (daemon storage) is not the registry's answer. An expired login also
# answers `denied:`, but it is not a refusal: the next `local run` logs in again.
_PULL_REFUSED = re.compile(r"(?<!permission )\bdenied:", re.I)
_LOGIN_EXPIRED = re.compile(r"token has expired", re.I)


def _pull_refused(output):
    """Whether a failed pull's `output` is the registry refusing the pull."""
    return bool(_PULL_REFUSED.search(output)) and not _LOGIN_EXPIRED.search(
        output
    )


def _pull_mailpit_image(image, out):
    """Make sure `image` is present, pulling it (with retries) if it is not.

    Pulled explicitly rather than left to `run`, so a failed pull is retried and
    reported as a pull failure. A pull the registry refuses is not retried: the
    same credentials get the same answer. A digest that is present is not
    pulled; a tag is pulled each time, since it moves, and a copy already present
    runs when that pull fails. Raises MailpitStartError when every attempt fails
    or the registry refuses, and no copy is present.

    The pull of an image that is not here yet is a download: it is announced on
    `out` (`local run`'s output), and on a terminal the runtime prints its own
    progress, as for the backend image (`run.py` `_pull_image`). A tag already
    here is pulled quietly, as a check that it has not moved. Docker and Finch
    print progress on stdout and their error on stderr, so stderr stays
    captured for `_pull_refused` and the message.
    """
    present = (
        subprocess.run(
            [runtime_cli(), "image", "inspect", image], capture_output=True
        ).returncode
        == 0
    )
    if present and "@" in image:
        return
    if not present:
        out.info("Pulling the Mailpit image...")
    show_progress = (
        not present and not out.json_mode and _progress.progress_enabled()
    )
    for attempt in range(1, MAILPIT_ATTEMPTS + 1):
        pull = subprocess.run(
            [runtime_cli(), "pull", image],
            stdout=None if show_progress else subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if pull.returncode == 0:
            return
        refused = _pull_refused(pull.stderr or pull.stdout or "")
        if refused or attempt == MAILPIT_ATTEMPTS:
            break
        time.sleep(MAILPIT_RETRY_DELAY_SECONDS * attempt)
    if present:
        return
    raise MailpitStartError(
        f"could not pull {image}: {_runtime_error(pull)}", pull_refused=refused
    )


# Why a recorded port moves, for `warn_recorded_port_moved`.
PORT_HELD = "is held by another process or local stack"
PORT_CLAIMED = "is also one of this run's stack or dev server ports"


def warn_recorded_port_moved(out, port, role, key, why=PORT_HELD):
    """Say that `port`, the `role` port amplify.local.json records as local.`key`,
    is not reused, and `why`: reusing it would reach whatever holds it, or collide
    with the port this run gives something else."""
    out.warn(
        f"Port {port}, this app's {role} port (local.{key} in amplify.local.json), "
        f"{why}, so 'aws amplifygen3 local run' moves it to a free port and records "
        "that in amplify.local.json."
    )


def start_mailpit(
    project_name,
    image,
    out,
    rebuild=False,
    port=None,
    from_flag=False,
    avoid=(),
    previous=None,
):
    """Ensure the Mailpit sidecar (`image`, see `mailpit_image`) and its shared
    network exist; return `(network_name, ui_host_port)`.

    Owns the full Mailpit-container lifecycle. Idempotent: if Mailpit is already
    running (and not rebuilding), returns its current UI port. A failed pull or
    start is retried (`MAILPIT_ATTEMPTS`); when every attempt fails, raises
    MailpitStartError with the runtime's reason. A pull the registry refuses
    (`_pull_refused`) is not retried: it raises at once, with `pull_refused` set. Mailpit is a dev convenience, so
    the caller treats that as non-fatal. The caller creates the network first
    (`ensure_mailpit_network`, which stops `run` when it cannot), so it can still
    attach the runtime container to `mailpit_network_name(project_name)`; a network
    that cannot be made here is a MailpitStartError too. `out` is for the
    image pull (`_pull_mailpit_image`) and for a move of `port`.

    The web UI is published on `port`, which `--mail-port` (`from_flag`) or
    local.MAIL_PORT_KEY sets and the caller has checked is a port number, as the
    stack's ports are. A recorded port is reused while it is free, so its URL stays
    the same across restarts; when something else holds it, or it is one of
    `avoid` (the stack's and the dev server's ports, which start after Mailpit), it
    moves to a free port, with a warning. A flag's port never moves: it raises
    MailpitPortInUse. Every other port is picked, never one of `avoid`. A running
    sidecar is kept on the port it has, unless a flag asks for another. Where the
    runtime forwards a removed container's ports a while
    (`ports_outlive_containers`), the port the sidecar this start replaces held
    (its published one, else `previous`, the recorded one) gets
    PORT_RELEASE_WAIT_SECONDS to free first, when it is the one asked for.
    """
    if not runtime_path():
        raise MailpitStartError("no container runtime is installed")
    network = mailpit_network_name(project_name)
    name = mailpit_container_name(project_name)

    if from_flag and port in avoid:
        raise MailpitPortInUse(port, claimed=True)
    running = container_running(name)
    current = published_host_port(name, MAILPIT_UI_PORT) if running else None
    if (
        current is not None
        and not rebuild
        and not (from_flag and current != port)
    ):
        return network, current
    # Whether the removal below may leave the port looking held a while: the
    # sidecar it removes, stopped or running, held that port.
    wait = (
        port is not None
        and port == (current if current is not None else previous)
        and port not in avoid
        and ports_outlive_containers()
        and (running or container_exists(name) is not False)
    )
    # A stopped sidecar (a stopped stack), or the running one a rebuild or an
    # unreadable port replaces, would block the start.
    subprocess.run([runtime_cli(), "rm", "-f", name], capture_output=True)

    try:
        ensure_mailpit_network(network)
    except NetworkCreateError as e:
        # `run` creates it first and stops when it cannot; this is a network that went
        # away since (a `destroy` or `network prune` in another terminal).
        raise MailpitStartError(str(e)) from e
    _pull_mailpit_image(image, out=out)
    if wait:
        await_port_release(out, [port], port_free)
    # `avoid` grows by the ports the runtime refuses, which are held, not claimed.
    claimed = frozenset(avoid)
    avoid = set(avoid)
    for attempt in range(1, MAILPIT_ATTEMPTS + 1):
        if port is not None and (port in avoid or not port_free(port)):
            if from_flag:
                raise MailpitPortInUse(port, claimed=port in claimed)
            why = PORT_CLAIMED if port in claimed else PORT_HELD
            warn_recorded_port_moved(
                out, port, "mail catcher", MAIL_PORT_KEY, why
            )
            port = None
        # Picked ports are picked again on each attempt: the usual reason a start
        # fails is that another process took a port after it was found free.
        try:
            ui_host_port = (
                port
                if port is not None
                else find_free_port(MAILPIT_UI_PORT, avoid)
            )
            smtp_host_port = find_free_port(
                MAILPIT_SMTP_PORT, avoid | {ui_host_port}
            )
        except RuntimeError as e:
            raise MailpitStartError(str(e)) from e
        run = subprocess.run(
            [
                runtime_cli(),
                "run",
                "-d",
                "--name",
                name,
                "--network",
                network,
                # Bind published ports to loopback only: this is a local dev mail catcher.
                "-p",
                f"127.0.0.1:{smtp_host_port}:{MAILPIT_SMTP_PORT}",
                "-p",
                f"127.0.0.1:{ui_host_port}:{MAILPIT_UI_PORT}",
                image,
            ],
            capture_output=True,
            text=True,
        )
        if run.returncode == 0:
            return network, ui_host_port
        # The refused container keeps the name, which would block the next start.
        subprocess.run([runtime_cli(), "rm", "-f", name], capture_output=True)
        # A port the runtime names as held is skipped from then on, the recorded one
        # included: the probe can see it free where the runtime publishes ports
        # without a userland proxy.
        held = taken_port(run.stderr)
        if from_flag and held == port:
            raise MailpitPortInUse(port)
        if held is not None:
            avoid.add(held)
        if attempt < MAILPIT_ATTEMPTS:
            time.sleep(MAILPIT_RETRY_DELAY_SECONDS * attempt)
    raise MailpitStartError(_runtime_error(run))


def stop_mailpit(project_name):
    """Stop the Mailpit sidecar if present. Mailpit holds no persistent volume,
    so a stop simply pauses the catcher; captured mail is in-memory and cleared
    on the next cold start."""
    if not runtime_path():
        return
    subprocess.run(
        [runtime_cli(), "stop", mailpit_container_name(project_name)],
        capture_output=True,
    )


def remove_mailpit(project_name):
    """Remove the Mailpit sidecar container AND its shared network (teardown).

    Symmetric with start_mailpit, which creates the network. The network is kept
    while the stack container is still there (`_remove_network`), so remove that
    first; `network rm` no-ops if the network is already gone.
    """
    if not runtime_path():
        return
    subprocess.run(
        [
            runtime_cli(),
            "rm",
            "-f",
            mailpit_container_name(project_name),
        ],
        capture_output=True,
    )
    _remove_network(
        mailpit_network_name(project_name),
        stack_containers(project_name),
    )


def clear_mailpit_messages(project_name):
    """Best-effort: delete all captured messages from a running Mailpit.

    Called by `local reset` so a fresh local state also starts with an empty
    mailbox. Any failure is swallowed -- an un-cleared dev mailbox must never
    fail a reset.
    """
    name = mailpit_container_name(project_name)
    if not container_running(name):
        return
    ui_port = published_host_port(name, MAILPIT_UI_PORT)
    if ui_port is None:
        return
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{ui_port}/api/v1/messages", method="DELETE"
        )
        urllib.request.urlopen(req, timeout=5)
    except (urllib.error.URLError, OSError):
        pass


# `data["mail"]["status"]` in the output of `local run` and `local status`.
MAIL_RUNNING = "running"
MAIL_NOT_RUNNING = "not running"

# Next steps for a running stack whose Mailpit sidecar is not running: `local run`
# starts the sidecar only when it starts the stack.
MAIL_RESTART_STEPS = [
    NextStep(
        "The mail catcher is not running; stop the stack",
        "aws amplifygen3 local stop",
        json_text=(
            "aws amplifygen3 local stop"
            "   # the mail catcher is not running: restart the stack"
        ),
    ),
    NextStep(
        "Then start it again, or see why it cannot start",
        "aws amplifygen3 local run",
        json_text=(
            "aws amplifygen3 local run    # starts it again, or says why it cannot"
        ),
    ),
]


def mail_running(ui_port):
    """`data["mail"]` for a running Mailpit sidecar whose web UI is on `ui_port`."""
    return {"status": MAIL_RUNNING, "ui": f"http://localhost:{ui_port}"}


def mail_not_running(needs, reason=None):
    """`data["mail"]` for a Mailpit sidecar that is not running: why, when that is
    known (`reason`), and the auth config members that need it (`needs`, as
    `email_sign_in_settings` returns them)."""
    return {
        "status": MAIL_NOT_RUNNING,
        **({"reason": reason} if reason is not None else {}),
        "required_by": [member for member, _ in needs],
    }


def mail_status(project_name):
    """`data["mail"]` for `project_name`'s Mailpit sidecar as the runtime reports it;
    `required_by` comes from the auth config in the current directory.

    Running means running with a readable UI port, the test `start_mailpit` applies
    before it reuses a sidecar; anything else (stopped, absent, no runtime, no port)
    is not running.
    """
    name = mailpit_container_name(project_name)
    port = (
        published_host_port(name, MAILPIT_UI_PORT)
        if container_running(name)
        else None
    )
    if port is not None:
        return mail_running(port)
    return mail_not_running(email_sign_in_settings(project_auth_config()))
