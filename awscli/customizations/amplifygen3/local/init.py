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
"""``aws amplifygen3 local init`` -- initialize a new Amplifygen3 project.

Writes the ``amplify.jsonc`` config and, when the backend is active, scaffolds
the local backend (the ``migrations/`` and ``.secrets/`` directories, an
``amplify.local.json`` project file, and a gitignored
local database password).

``amplify.jsonc`` always carries the FULL config -- ``name``, ``env``, the
frontend ``deploy`` block, and the ``backend`` block. The ``--type`` flag only
selects which blocks are active (uncommented) vs. commented out, so switching
type later is just a matter of re-running ``init`` (which re-applies the mask).
A re-run preserves your edits to both active blocks and blocks that are
currently commented out -- a commented block's content is recovered from the
file and carried forward when it is re-enabled. The one exception is a
``deploy`` block init itself generated as a default/placeholder (e.g. an
empty-directory init before the frontend code existed): a re-run re-detects the
framework and regenerates it, so adding a Next.js app after a bare init yields
the right build commands next time. A ``deploy`` block you hand-edited is never
treated as a placeholder and is preserved:

* ``frontend-only`` (default) -- ``deploy`` active, ``backend`` commented out.
  No local backend scaffold.
* ``fullstack``     -- both ``deploy`` and ``backend`` active. Local backend
  scaffold created.

Every app needs a web frontend: ``deploy`` and ``create`` refuse a project
whose ``deploy`` block is commented out or missing
(``config.refuse_missing_frontend``).

When the backend is active and the directory is an npm project, init also
installs the backend client SDK packages. For a Next.js app whose ``deploy``
block init generates, it adds the Next.js adapter as a devDependency with the
app's package manager, like the other framework adapters, so the app's lock
file pins its version. ``--skip-install`` opts out of both, and names the
adapter's install command instead.

This command performs no cloud calls: it only authors local files and installs
packages from your npm registry. Provisioning
the cloud app remains the job of ``aws amplifygen3 create`` / ``deploy``.
"""

import copy
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
from os.path import exists
from pathlib import Path
from urllib.parse import urlparse

from awscli.customizations.amplifygen3._progress import (
    Ticker,
    format_elapsed,
    progress_enabled,
)
from awscli.customizations.amplifygen3.config import (
    AMPLIFY_BUILD_OUTPUT_GITIGNORE_ENTRY,
    AmplifyConfigWriter,
    _strip_jsonc_comments,
    builds_to_amplify_directory,
    builds_with_adapter,
    default_env_config,
    ensure_gitignored,
)
from awscli.customizations.amplifygen3.exceptions import ConfigError
from awscli.customizations.amplifygen3.framework import (
    CONFIGURED_ADAPTERS,
    FRAMEWORK_MAP,
    STATIC_BUILDS,
    STATIC_SITE_BUILD,
    STATIC_SITE_DIR,
    _get_deps,
    _package_json,
    adapter_install_commands,
    adapter_is_declared,
    detect_framework,
    detect_package_manager,
    get_build_config,
    get_default_build_config,
    get_fallback_build_config,
    get_static_build_config,
    has_no_app,
    install_adapter_package,
    is_static_site,
    pnpm_allow_builds_step,
    prebuilt_deploy_command,
    static_build_directories,
)
from awscli.customizations.amplifygen3.local._auth_config import (
    auth_config_problems,
    default_auth_config,
    parse_auth_config_text,
)
from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.local._config import (
    CONFIG_FILENAME,
    load_config,
)
from awscli.customizations.amplifygen3.local._shared import (
    ensure_db_password,
    ensure_secrets_gitignored,
    local_stack_name,
    recorded_stack_name,
)
from awscli.customizations.amplifygen3.local.run import forget_frontend_port
from awscli.customizations.amplifygen3.migration_core import MIGRATIONS_DIR
from awscli.customizations.amplifygen3.output import NextStep, agent_skill_tip

__all__ = ['LocalInitCommand']

# The project shapes selectable with --type. frontend-only is the default
# (Amplify GA use case A): a frontend app deployed to the cloud, no backend.
TYPE_FRONTEND_ONLY = 'frontend-only'
TYPE_FULLSTACK = 'fullstack'
# Every app needs a web frontend, so these are the only shapes; any other
# --type fails cmd_init's validation with the structured ``invalid_type``
# error, which lists these.
PROJECT_TYPES = [TYPE_FRONTEND_ONLY, TYPE_FULLSTACK]

#: The app config this command writes, and the default for every ``--config``.
#: Named here because ``local backend add`` defaults to the same file and the
#: two have to agree on which one that is.
DEFAULT_CONFIG_FILENAME = 'amplify.jsonc'

# Default backend block: empty, which is exactly "give this app a backend
# with its defaults". Its presence is the whole signal -- it is what makes
# ``app create`` ask for a backend at all (see config.backend_request).
#
# It deliberately scaffolds no database settings. They are per-environment,
# not per-app: the service reads ``backend.database`` out of the
# deployed amplify.jsonc on each deployment, and an absent one leaves each
# setting at the plan's default. Writing the smallest legal value for each
# would cap every new app's database, because the service applies those
# settings. Set them per environment with
# ``aws amplifygen3 env edit``, which names both bounds in its help.
#
# The local backend ignores this block; its source of truth is migrations/.
BACKEND_BLOCK = {}


def _new_backend_block(name):
    """The ``backend`` block a new app starts with: ``BACKEND_BLOCK`` with a
    ``backend.auth`` that is the default auth settings
    (:func:`default_auth_config`) with ``appName`` set to *name*.

    Without a ``backend.auth`` the backend runs the default auth settings,
    which show users "App" as the app's name. Reading the default here keeps
    the block in step with it, so the app signs in as it would on the
    default. A *name* the ``appName`` schema refuses (under 3 or over 64
    characters, not printable ASCII, or holding ``:``) is left out, and
    ``local run`` and ``deploy`` warn that users see "App".

    ``backend.auth`` is per-environment and never reaches ``CreateApp``
    (:func:`config.backend_request`), so the block still asks only for a
    backend with its defaults there.
    """
    auth = parse_auth_config_text(default_auth_config())
    auth.pop('appName', None)
    if not auth_config_problems({'appName': name}):
        auth = {'appName': name, **auth}
    return {**copy.deepcopy(BACKEND_BLOCK), 'auth': auth}


# The client SDK packages a backend project's app code imports, installed by
# init so a developer does not add them by hand. auth-js and postgrest-js are
# listed even though backend-client-js depends on both: app code imports them
# directly (auth-js/server, auth-js/react, a standalone PostgrestClient), and
# pnpm and Yarn PnP refuse an import of a package the project does not declare.
BACKEND_CLIENT_PACKAGES = (
    '@aws-amplifygen3/backend-client-js',
    '@aws-amplifygen3/auth-js',
    '@aws-amplifygen3/postgrest-js',
    '@aws-amplifygen3/db-js',
)

# The command that adds packages to package.json, per detected package manager
# (see framework.LOCK_FILES). None is the no-lock-file case, which uses npm --
# the same default the framework install tables apply.
ADD_COMMANDS = {
    'npm': ['npm', 'install'],
    'yarn': ['yarn', 'add'],
    'pnpm': ['pnpm', 'add'],
    'bun': ['bun', 'add'],
    None: ['npm', 'install'],
}
INSTALL_TIMEOUT_SECONDS = 300
# Offline, npm retries each fetch for minutes before failing, so init first
# checks it can open a connection to the registry, bounded by this.
REGISTRY_PROBE_TIMEOUT_SECONDS = 5
# A connection that opens can still fail every fetch: npm does not trust the
# registry's TLS certificate (a proxy that re-signs traffic with its own CA),
# or the proxy npm goes through refuses or resets it. npm retries those too,
# for minutes, so init then asks npm itself for one package, without retries,
# bounded by this.
REGISTRY_FETCH_PROBE_TIMEOUT_SECONDS = 15
# npm's code for an HTTP error status: E and the status, such as E404 or E407.
# The fetch probe lets those through (the registry or proxy answered, npm
# fails a 404, 403 or 407 within a second, and the install reports the status
# itself) and acts on every other code: npm retries every fetch error that is
# not an HTTP status, so any of them means the install would spend minutes
# retrying.
HTTP_STATUS_ERROR_CODE = re.compile(r'E[0-9]{3}')
# npm's offline mode (offline=true) answers only from the cache. The probe's
# cache is empty, so there npm fails the probe with this code, without
# retrying, while the install reads the real cache and either succeeds or
# fails within a second by itself. The fetch probe lets it through.
OFFLINE_CACHE_MISS_ERROR_CODE = 'ENOTCACHED'
# The certificate error codes, grouped by the fix the warning names.
UNTRUSTED_CERTIFICATE_ERROR_CODES = frozenset(
    {
        'CERT_UNTRUSTED',
        'DEPTH_ZERO_SELF_SIGNED_CERT',
        'SELF_SIGNED_CERT_IN_CHAIN',
        'UNABLE_TO_GET_ISSUER_CERT',
        'UNABLE_TO_GET_ISSUER_CERT_LOCALLY',
        'UNABLE_TO_VERIFY_LEAF_SIGNATURE',
    }
)
CERTIFICATE_VALIDITY_ERROR_CODES = frozenset(
    {'CERT_HAS_EXPIRED', 'CERT_NOT_YET_VALID'}
)
CERTIFICATE_HOST_ERROR_CODE = 'ERR_TLS_CERT_ALTNAME_INVALID'
SDK_SCOPE = '@aws-amplifygen3'


def _resolve_frontend_deploy(project_root='.', backend_active=False):
    """Return the frontend build (``deploy``) block for the project.

    Mirrors ``create``'s framework detection: use the detected framework's
    build config, else the npm fallback, else the standard default -- except
    for a static site (:func:`framework.is_static_site`), which has nothing to
    build. Without a backend that is ``None``: the site deploys its folder with
    ``deploy --prebuilt``. With one it is :data:`STATIC_SITE_BUILD`, so a
    source deploy carries the migrations and publishes only that folder.

    A folder with no app at all (:func:`framework.has_no_app`) has nothing for
    a build to run on, so it gets no block either: ``None``, and
    :func:`_resolve_deploy_block` says so.

    A framework app whose own config makes it a static site gets the
    framework's own build, without the adapter
    (:func:`framework.static_output_directory`).
    """
    framework_result = detect_framework(project_root)
    if framework_result:
        framework_name, version = framework_result
        return get_build_config(
            framework_name,
            version,
            project_root,
            app_dir=project_root,
        )
    if is_static_site(project_root):
        return dict(STATIC_SITE_BUILD) if backend_active else None
    # No supported framework: fall back to a plain npm build block.
    fallback = get_fallback_build_config(project_root)
    if fallback:
        return fallback
    # No package.json and no site either: npm has nothing to install or build.
    if has_no_app(project_root):
        return None
    return get_default_build_config(project_root)


def _in_project(project_root, command):
    """*command* run from *project_root*, where its amplify.jsonc is."""
    if project_root in ('.', ''):
        return command
    return f'cd {shlex.quote(project_root)} && {command}'


def _deploy_signature(block):
    """The framework-identifying part of a ``deploy`` block: everything except
    ``install``.

    ``install`` (``npm ci`` / ``npm install``) is derived from whether a
    ``package-lock.json`` is present, not from the framework, and that lockfile
    can appear or disappear between ``init`` runs. It is therefore ignored when
    deciding whether a prior block was ``init``-generated -- only ``build`` /
    ``output_directory`` (which the detected framework determines) are
    compared."""
    return {k: v for k, v in block.items() if k != 'install'}


def _generatable_deploys(project_root):
    """Every ``deploy`` block ``init`` itself could have produced for
    ``project_root``, keyed by signature (``install`` ignored -- see
    :func:`_deploy_signature`).

    A re-run compares the existing/recovered ``deploy`` block against this set
    to tell a block ``init`` generated (a no-framework placeholder, or a
    now-stale framework config -- both safe to regenerate) from one the user
    hand-edited (which must be preserved). It covers every supported
    framework's build config, the static build of each adapter framework
    in each folder it may write (its default one and any the app's config
    names: :func:`framework.static_build_directories`), plus the npm
    fallback/default blocks.

    A static block in a folder the config no longer names (SvelteKit's
    ``pages`` goes with adapter-static when the app moves to another
    adapter) is not recognized, and is kept as a hand edit.
    """
    bases = []
    for framework in FRAMEWORK_MAP:
        # Version is ignored by get_build_config; any placeholder is fine.
        cfg = get_build_config(framework, (0,), project_root)
        if cfg:
            bases.append(cfg)
    for framework in STATIC_BUILDS:
        for directory in static_build_directories(framework, project_root):
            bases.append(
                get_static_build_config(framework, directory, project_root)
            )
    fallback = get_fallback_build_config(project_root)
    if fallback:
        bases.append(fallback)
    bases.append(get_default_build_config(project_root))

    signatures = []
    for base in bases:
        sig = _deploy_signature(base)
        if sig not in signatures:
            signatures.append(sig)
    return signatures


def _warn_no_app(out):
    """Say that a folder with no app cannot be deployed yet (it got no ``deploy``
    block: see :func:`_resolve_frontend_deploy`)."""
    out.warn(
        "This folder has no app (no package.json or index.html), so "
        "'aws amplifygen3 deploy' will fail until you add one and run "
        "'aws amplifygen3 local init' again."
    )


def _resolve_deploy_block(
    existing, commented, project_root, out, backend_active=False
):
    """Choose the ``deploy`` block for this ``init`` run.

    Precedence is active content, else recovered-commented content, else a
    freshly resolved default -- which preserves the user's edits across
    re-runs. But a block ``init`` itself generated on a prior run must not pin
    the config: if framework detection now yields a different block, we
    regenerate it (with a notice), so an empty-dir ``init`` followed by adding
    a Next.js app produces the OpenNext build commands on the next ``init``. A
    block matching none of ``init``'s generatable shapes (compared by signature,
    so an ``install`` that only changed with lockfile presence does not count as
    a user edit) is preserved untouched.
    """
    prior = existing.get('deploy') or commented.get('deploy')
    resolved = _resolve_frontend_deploy(project_root, backend_active)
    no_app = resolved is None and has_no_app(project_root)
    if not prior or prior == resolved:
        if no_app and not prior:
            _warn_no_app(out)
        return resolved if not prior else prior
    # STATIC_SITE_BUILD is compared whole: its install is always 'true', so an
    # install that differs is a hand edit, unlike an npm block's lockfile-driven one.
    if prior == STATIC_SITE_BUILD or _deploy_signature(
        prior
    ) in _generatable_deploys(project_root):
        if no_app:
            out.warn(
                "Removing the 'deploy' build commands an earlier init wrote: "
                "this folder has no app, so there is nothing to build"
            )
            _warn_no_app(out)
        elif resolved is None:
            out.warn(
                "Removing the 'deploy' build commands an earlier init wrote: "
                "this is a static site (an index.html and no package.json), so "
                "there is nothing to build"
            )
        elif resolved == STATIC_SITE_BUILD:
            out.warn(
                "Replacing the 'deploy' build commands an earlier init wrote: this "
                "is a static site (an index.html and no package.json), so the build "
                "does nothing and publishes only public/"
            )
        else:
            out.warn(
                "Regenerating the 'deploy' build commands from the detected "
                "framework (the previous block was init-generated defaults, not a "
                "hand edit)"
            )
        return resolved
    return prior


def _format_entry(key, value):
    """Render a single ``"key": <json>`` entry, indented two spaces for the
    top-level object, with continuation lines of a nested value indented to
    match."""
    rendered = json.dumps(value, indent=2)
    first, *rest = rendered.split('\n')
    lines = [f'  "{key}": {first}']
    lines += ['  ' + line for line in rest]
    return '\n'.join(lines)


def _comment_entry(key, value, hint):
    """Render a ``"key": <json>`` entry commented out with ``//`` on every
    line, preceded by a one-line hint. Because the config reader strips
    comments before parsing, a commented block is inert -- it documents the
    config the current ``--type`` disabled without affecting parsing."""
    out_lines = [f'  // {hint}']
    for line in _format_entry(key, value).split('\n'):
        out_lines.append(
            '  // ' + line[2:] if line.startswith('  ') else '  // ' + line
        )
    return '\n'.join(out_lines)


def _render_amplify_jsonc(
    name, env, deploy, backend, deploy_active, backend_active
):
    """Render amplify.jsonc as JSONC.

    The file always carries the full config -- ``name``, ``env``, the frontend
    ``deploy`` block, and the ``backend`` block. ``--type`` only decides which
    blocks are active vs. commented out: fullstack leaves both active,
    frontend-only comments out ``backend``. Commented blocks are stripped by the reader, so the active
    blocks are the only ones that take effect, while the commented ones stay in
    the file as a ready-to-enable record of the rest of the config.

    Blocks are emitted in a fixed order -- ``name``, ``env``, ``deploy``,
    ``backend`` -- regardless of which ``--type`` leaves active, so a block
    keeps its position in the file when it flips between active and commented
    on a later re-run (rather than jumping to the end).
    """
    deploy_hint = (
        'Frontend config (disabled for this --type; enable with '
        '`aws amplifygen3 local init --type fullstack`):'
    )
    backend_hint = (
        'Backend config (disabled for this --type; enable with '
        '`aws amplifygen3 local init --type fullstack`):'
    )
    entries = [
        ('name', name, True, None),
        ('env', env, True, None),
        ('deploy', deploy, deploy_active, deploy_hint),
        ('backend', backend, backend_active, backend_hint),
    ]

    # Comma-separate the active entries. The comma follows an active entry only
    # when a later entry is also active -- a commented entry is stripped by the
    # reader, so the active entry before it must not be left with a dangling
    # comma. This keeps the fullstack output plain-JSON parsable (no trailing
    # comma) while interleaved commented blocks stay valid JSONC.
    # A static site has no deploy block at all, active or commented.
    entries = [e for e in entries if e[1] is not None]
    active_positions = [i for i, e in enumerate(entries) if e[2]]
    last_active = active_positions[-1] if active_positions else -1

    lines = []
    for i, (key, value, active, hint) in enumerate(entries):
        if active:
            text = _format_entry(key, value)
            if i != last_active:
                text += ','
            lines.append(text)
        else:
            lines.append(_comment_entry(key, value, hint))

    return '{\n' + '\n'.join(lines) + '\n}\n'


# The top-level blocks init writes as commented-out records and can restore on a
# re-enable. name/env are always active, so only deploy/backend are recoverable.
_RECOVERABLE_KEYS = ('deploy', 'backend')
_COMMENTED_KEY_RE = re.compile(
    r'^"({})"\s*:'.format('|'.join(_RECOVERABLE_KEYS))
)


def _brace_delta(text):
    """Net ``{`` minus ``}`` in ``text``, ignoring braces inside JSON strings
    and inside ``//`` / ``/* */`` comments -- so neither a value like ``"a{b}"``
    nor an inline comment like ``// fix later }`` throws off the depth count.

    ``text`` is a single un-commented line, so a ``//`` runs to end of line and a
    ``/* */`` is handled inline (a rare block comment left unclosed on the line
    just ends the scan)."""
    depth = 0
    in_str = False
    escaped = False
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
        elif ch == '/' and i + 1 < n and text[i + 1] == '/':
            break
        elif ch == '/' and i + 1 < n and text[i + 1] == '*':
            end = text.find('*/', i + 2)
            if end == -1:
                break
            i = end + 2
            continue
        elif ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
        i += 1
    return depth


def _uncomment(line):
    """Return the text a ``//`` line comments out (the ``//`` marker and one
    following space stripped), or ``None`` if the line is not a ``//`` comment."""
    stripped = line.lstrip()
    if not stripped.startswith('//'):
        return None
    content = stripped[2:]
    return content[1:] if content.startswith(' ') else content


def _recover_commented_blocks(raw, out=None):
    """Recover the value of any commented-out top-level ``deploy`` / ``backend``
    block from an ``amplify.jsonc`` so re-enabling a block on a later ``init``
    run keeps the user's content instead of regenerating it from scratch.

    ``init`` writes disabled blocks as ``//`` comments and the config reader
    strips comments before parsing, so the normal read path cannot see them.
    This walks the raw text, finds each commented ``"deploy":`` / ``"backend":``
    entry (the prose hint comment above it is skipped -- capture starts only at
    a key line), un-comments its lines until the value's braces balance, and
    parses it.

    The captured text is run through the same comment/trailing-comma stripping
    the reader uses (``_strip_jsonc_comments``) before parsing, so a block a
    user edited in JSONC style (trailing commas, inline ``//`` comments)
    recovers just like an active block would. If a recoverable block is found
    but cannot be parsed (e.g. a hand edit left it malformed), it is skipped and
    -- when ``out`` is given -- a warning is emitted so the user learns the
    content was regenerated rather than preserved.
    """
    blocks = {}
    lines = raw.splitlines()
    i, n = 0, len(lines)
    while i < n:
        content = _uncomment(lines[i])
        if content is None or not _COMMENTED_KEY_RE.match(content):
            i += 1
            continue
        key = _COMMENTED_KEY_RE.match(content).group(1)
        captured = [content]
        depth = _brace_delta(content)
        i += 1
        while i < n and depth > 0:
            piece = _uncomment(lines[i])
            if piece is None:
                # Tolerate a stray blank line inside the block; a real
                # (non-comment) line means the block is no longer fully
                # commented, so stop capturing.
                if lines[i].strip() == '':
                    i += 1
                    continue
                break
            if _COMMENTED_KEY_RE.match(piece):
                # A new recoverable key while this block's braces are still
                # unbalanced means its closing line was lost. Stop WITHOUT
                # advancing i so the outer loop captures the next block on its
                # own, rather than swallowing it into this (unparseable) one.
                break
            captured.append(piece)
            depth += _brace_delta(piece)
            i += 1
        stripped, _ = _strip_jsonc_comments('{' + '\n'.join(captured) + '}')
        try:
            parsed = json.loads(stripped)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and key in parsed:
            blocks[key] = parsed[key]
        elif out is not None:
            out.warn(
                f"Could not preserve the commented-out '{key}' block in the "
                "config (it did not parse); it will be regenerated from "
                "defaults on re-enable"
            )
    return blocks


def _scaffold_local_backend(name, force, out, project_dir):
    """Create the local backend scaffold for a fullstack project.

    Scaffolds into ``project_dir`` -- the directory holding amplify.jsonc --
    so the config and its backend always live together (matters when
    ``--config`` points at a nested path). Idempotent: directories are created
    if absent, and amplify.local.json is written only when missing (or when --force is
    set), so re-running init does not clobber edits. No auth config file is written:
    the auth config is backend.auth in amplify.jsonc, and without one the backend
    uses the default auth config.
    """
    project_dir = Path(project_dir)

    for d in (MIGRATIONS_DIR, '.secrets'):
        (project_dir / d).mkdir(parents=True, exist_ok=True)

    # amplify.local.json's project.name names the stack's containers, volume and
    # network (`local run`/`status`/`stop`/`destroy`). A new one is local_stack_name,
    # the name `run` gives a stack it scaffolds, so a checkout runs one stack whichever
    # command comes first. A name already there is kept, --force included: another
    # name would leave that stack and its database behind (one no stack can have,
    # recorded_stack_name, is replaced). On --force (or a fresh
    # file) write the file from scratch; otherwise preserve the user's file. A
    # malformed existing file is left untouched with a warning (never silently
    # clobbered).
    config_path = project_dir / CONFIG_FILENAME
    stack_name = recorded_stack_name(
        load_config(config_path)
    ) or local_stack_name(name, project_dir)
    if force or not config_path.exists():
        config_path.write_text(
            json.dumps({"project": {"name": stack_name}}, indent=2) + "\n"
        )
    else:
        try:
            data = json.loads(config_path.read_text())
        except ValueError:
            data = None
        if not isinstance(data, dict):
            out.warn(
                f"{CONFIG_FILENAME} exists but is not valid JSON; leaving it "
                "unchanged (use --force to overwrite)"
            )
        else:
            project = data.get("project")
            if not isinstance(project, dict):
                project = {}
                data["project"] = project
            if project.get("name") != stack_name:
                project["name"] = stack_name
                config_path.write_text(json.dumps(data, indent=2) + "\n")

    # Local DB password (gitignored) + ensure .secrets/ is gitignored. Shared
    # with `local run`, which recreates the same minimum for an app whose
    # amplify.local.json is missing.
    ensure_db_password(project_dir)
    ensure_secrets_gitignored(project_dir)


def _unreachable_registry(project_root):
    """Return the SDK's registry URL when a connection to it fails, else None.

    The registry is the one npm resolves for the SDK scope in
    ``project_root`` (pnpm and Yarn 1 read the same .npmrc files). None also
    covers every case the probe cannot judge -- npm absent, a proxy
    configured (the direct connection would be refused while the proxied
    install works), an unreadable answer -- so it never blocks an install
    that could have succeeded.
    """
    if any(
        os.environ.get(v)
        for v in ('HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy')
    ):
        return None
    npm = shutil.which('npm')
    if npm is None:
        return None
    keys = [f'{SDK_SCOPE}:registry', 'registry', 'https-proxy', 'proxy']
    try:
        result = subprocess.run(
            [npm, 'config', 'get'] + keys,
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    config = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition('=')
        if sep and value.strip() not in ('', 'null', 'undefined'):
            config[key.strip()] = value.strip()
    if config.get('https-proxy') or config.get('proxy'):
        return None
    registry = config.get(keys[0]) or config.get('registry')
    if not registry:
        return None
    url = urlparse(registry)
    if not url.hostname:
        return None
    try:
        port = url.port or (80 if url.scheme == 'http' else 443)
    except ValueError:
        # A malformed port (a hand-edited .npmrc): npm reports it itself.
        return None
    try:
        socket.create_connection(
            (url.hostname, port), timeout=REGISTRY_PROBE_TIMEOUT_SECONDS
        ).close()
    except OSError:
        return registry
    return None


def _npm_fetch_error(npm, package, project_root):
    """Return the npm error code when npm cannot fetch ``package``, else None.

    Runs ``npm view`` once, without retries, so it goes through every
    setting the install would (CA file, strict-ssl, proxy, scope registry,
    auth) and fails in about a second where the install would retry for
    minutes. With ``--json``, npm puts a failure on stdout as
    ``{"error": {"code": ...}}`` whatever its log level or color settings.
    Every code but an HTTP status (HTTP_STATUS_ERROR_CODE) or an offline
    cache miss (OFFLINE_CACHE_MISS_ERROR_CODE) counts. None
    covers every other outcome -- a fetch that works, a 404 or an auth error
    the install reports itself, a slow answer, npm failing to start, output
    that is not npm's JSON -- so it never blocks an install that could have
    succeeded.
    """
    # A cache of its own, empty: npm answers ``view`` from its cache without
    # contacting the registry, so on a machine that fetched the package
    # before, the probe would pass however broken the network is.
    try:
        cache = tempfile.mkdtemp(prefix='amplifygen3-npm-probe-')
    except OSError:
        return None
    try:
        # Run like the install: output goes to files rather than pipes, so
        # the timeout holds even where killing npm's launcher leaves node
        # running with the pipes open (npm.cmd on Windows).
        result = _run_install(
            [
                npm,
                'view',
                package,
                'version',
                '--json',
                '--fetch-retries=0',
                f'--cache={cache}',
            ],
            cwd=project_root,
            ticker=Ticker(enabled=False),
            label='npm',
            timeout=REGISTRY_FETCH_PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    finally:
        shutil.rmtree(cache, ignore_errors=True)
    if result.returncode == 0:
        return None
    try:
        code = json.loads(result.stdout)['error']['code']
    except (ValueError, TypeError, KeyError):
        return None
    if (
        not isinstance(code, str)
        or HTTP_STATUS_ERROR_CODE.fullmatch(code)
        or code == OFFLINE_CACHE_MISS_ERROR_CODE
    ):
        return None
    return code


def _fetch_error_warning(code, manual):
    """Return the warning for a fetch probe failure, naming the fix."""
    if code in UNTRUSTED_CERTIFICATE_ERROR_CODES:
        return (
            f"npm does not trust the registry's TLS certificate ({code}), "
            "so the backend client SDK was not installed. If a proxy on "
            "this network re-signs TLS traffic, add its CA certificate for "
            "Node.js (NODE_EXTRA_CA_CERTS=<path-to-ca.pem>), then run: "
            f"{manual}"
        )
    if code in CERTIFICATE_VALIDITY_ERROR_CODES:
        return (
            "The registry's TLS certificate is expired or not yet valid "
            f"({code}), so the backend client SDK was not installed. Check "
            f"this computer's date and time, then run: {manual}"
        )
    if code == CERTIFICATE_HOST_ERROR_CODE:
        return (
            "The registry's TLS certificate does not match its host name "
            f"({code}), so the backend client SDK was not installed. Check "
            f"npm's registry and proxy settings, then run: {manual}"
        )
    return (
        "npm could not fetch the backend client SDK from the registry "
        f"({code}), so it was not installed. Check the network connection "
        f"and npm's proxy settings, then run: {manual}"
    )


def _run_install(argv, cwd, ticker, label, timeout):
    """Run ``argv`` in ``cwd`` while ``ticker`` animates ``label``.

    Returns what ``subprocess.run`` would: a
    :class:`subprocess.CompletedProcess`, :class:`OSError` when the tool
    cannot be started, :class:`subprocess.TimeoutExpired` past ``timeout``
    seconds. Unlike ``subprocess.run`` it lets the wait be shown: a package
    install runs for minutes.

    Output is collected in temporary files, not pipes. ``run`` can use
    pipes because it drains them itself; a caller that wants to do anything
    *while* the child runs cannot, and an undrained pipe deadlocks as soon
    as the child fills it -- which a package manager's output does. A
    temporary file has no such limit and needs no reader thread.
    """
    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        proc = subprocess.Popen(argv, cwd=cwd, stdout=out_f, stderr=err_f)
        try:
            finished = ticker.wait(
                label,
                lambda: proc.poll() is not None,
                timeout=timeout,
            )
        except BaseException:
            # Ctrl-C (or anything else) while waiting must not leave the
            # package manager running against the project behind our back.
            proc.kill()
            proc.wait()
            raise
        if not finished:
            proc.kill()
            proc.wait()
            raise subprocess.TimeoutExpired(argv, timeout)
        out_f.seek(0)
        err_f.seek(0)
        return subprocess.CompletedProcess(
            argv,
            proc.returncode,
            out_f.read().decode('utf-8', 'replace'),
            err_f.read().decode('utf-8', 'replace'),
        )


def _install_backend_client(project_root, out):
    """Add BACKEND_CLIENT_PACKAGES to the project's package.json.

    Only acts on an npm project (a package.json in ``project_root``), skips
    packages package.json already lists, and uses the package manager its lock
    file names. Never fatal: init's files are already written, so any failure
    is a warning naming the command to run by hand. Returns ``(status,
    manual)``: a status string for init's summary (None when there was nothing
    to do) and, when the install did not happen, the exact command to run by
    hand (else None).
    """
    package_json = os.path.join(project_root, 'package.json')
    if not os.path.isfile(package_json):
        return None, None
    try:
        with open(package_json, encoding='utf-8') as f:
            deps = _get_deps(json.load(f))
    except (ValueError, OSError, AttributeError):
        # An unreadable or non-object package.json: let the package manager
        # decide, rather than guessing which packages are present.
        deps = {}
    missing = [p for p in BACKEND_CLIENT_PACKAGES if p not in deps]
    if not missing:
        return 'already installed', None

    command = ADD_COMMANDS[detect_package_manager(project_root)] + missing
    manual = ' '.join(command)
    # Resolve the executable so Windows' npm.cmd / yarn.cmd shims are found.
    executable = shutil.which(command[0])
    if executable is None:
        out.warn(
            f"{command[0]} not found; install the backend client SDK "
            f"yourself: {manual}"
        )
        return 'not installed', manual
    registry = _unreachable_registry(project_root)
    if registry:
        out.warn(
            f"Could not reach {registry} (offline?), so the backend client "
            f"SDK was not installed; run it yourself: {manual}"
        )
        return 'not installed', manual
    # npm only: the probe is npm's own fetch, so its verdict is exact for an
    # npm install and only a guess for another package manager's.
    if command[0] == 'npm':
        code = _npm_fetch_error(executable, missing[0], project_root)
        if code:
            out.warn(_fetch_error_warning(code, manual))
            return 'not installed', manual
    progress = f"Installing {', '.join(missing)}..."
    if out.json_mode:
        # stdout carries init's one JSON document, so the progress line for
        # this minutes-long step goes to stderr.
        print(progress, file=sys.stderr, flush=True)
    else:
        out.info(progress)
    # The install is the one step of init that takes minutes. A ticking clock
    # says it is still working and for how long, which a silent wait cannot
    # tell apart from a hang.
    # Animated only where an in-place redraw belongs: in JSON mode the line
    # above is the whole report, and the ticker is a no-op. The label names
    # the package manager rather than repeating the package list the line
    # above just gave in full.
    # At column 0, under the progress line above it.
    ticker = Ticker(
        enabled=not out.json_mode and progress_enabled(), indent=''
    )
    try:
        result = _run_install(
            [executable] + command[1:],
            cwd=project_root,
            ticker=ticker,
            label=command[0],
            timeout=INSTALL_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        out.warn(
            f"Failed to install the backend client SDK ({e}); run it "
            f"yourself: {manual}"
        )
        return 'not installed', manual
    if result.returncode != 0:
        # The head of the output names the error (npm: "code E404" then the
        # failing request); the tail is only a debug-log path.
        lines = [
            line.replace('npm ERR!', '').strip()
            for line in (result.stderr or result.stdout or '').splitlines()
        ]
        detail = '; '.join([line for line in lines if line][:2])
        out.warn(
            "Failed to install the backend client SDK"
            + (f" ({detail})" if detail else "")
            + f"; run it yourself: {manual}"
        )
        return 'not installed', manual
    # Close the step the ticker was counting. Without this the spinner simply
    # erases itself after minutes and the longest part of init ends with no
    # acknowledgement at all. Human mode only: JSON mode reports the outcome
    # in the returned status, which rides on init's one document.
    if ticker.enabled:
        out.info(
            f"Backend client SDK installed in {format_elapsed(ticker.elapsed)}",
            style="done",
        )
    return 'installed ' + ', '.join(missing), None


# The framework key of a Next.js app (framework.FRAMEWORK_MAP). init adds its
# adapter (framework.CONFIGURED_ADAPTERS) to package.json as a devDependency
# with the app's package manager, as create does, so the app's lock file pins
# its version (_install_nextjs_adapter).
NEXTJS = 'nextjs'


def _sets_up_nextjs_adapter(deploy_block, project_root, backend_active):
    """True when init adds the Next.js adapter for ``deploy_block``, the
    block it writes (:func:`_install_nextjs_adapter`).

    That is an npm project (a package.json in ``project_root``, where the
    adapter goes) that :func:`framework.detect_framework` reads as Next.js,
    with a block that builds an adapter's ``.amplify`` folder
    (:func:`config.builds_with_adapter`, which ``deploy`` checks before it
    offers an adapter) and is the one init resolves for the app now
    (:func:`_resolve_frontend_deploy`). So a static Next.js export, whose
    block publishes the folder the export writes, gets no install, and
    neither does a block init keeps rather than generates (one the user
    edited, or one an older init wrote that this one no longer does):
    nothing changes for that app.
    """
    if not os.path.isfile(os.path.join(project_root, 'package.json')):
        return False
    framework = detect_framework(project_root)
    return (
        framework is not None
        and framework[0] == NEXTJS
        and builds_with_adapter(deploy_block)
        and deploy_block
        == _resolve_frontend_deploy(project_root, backend_active)
    )


def _install_nextjs_adapter(project_root, out, skip_install=False):
    """Add the Next.js adapter to the project's package.json as a
    devDependency, with the package manager its lock file names, so the
    app's lock file pins its version.

    The command and the install are the ones ``create`` and ``deploy`` run
    (:func:`framework.adapter_install_commands`,
    :func:`framework.install_adapter_package`), and an adapter package.json
    already lists (:func:`framework.adapter_is_declared`) is left as it is.
    Around them is what is init's own: the registry probe, the progress line,
    the warning and the status. Returns ``(status, manual)`` as
    :func:`_install_backend_client` does; the status names the version
    package.json now records. With ``skip_install`` nothing runs and there
    is no status: ``manual`` is the command, unless the adapter is already
    declared.
    """
    if adapter_is_declared(NEXTJS, project_root):
        return (None if skip_install else 'already installed'), None
    manual = ' && '.join(
        adapter_install_commands(NEXTJS, project_root, app_dir=project_root)
    )
    if skip_install:
        return None, manual
    label = CONFIGURED_ADAPTERS[NEXTJS]['label']
    package = CONFIGURED_ADAPTERS[NEXTJS]['package']
    # Offline, the install would wait out its timeout before failing.
    registry = _unreachable_registry(project_root)
    if registry:
        out.warn(
            f"Could not reach {registry} (offline?), so the {label} adapter "
            f"was not installed; run it yourself: {manual}"
        )
        return 'not installed', manual
    progress = f"Installing {package}..."
    if out.json_mode:
        # stdout carries init's one JSON document, so the progress line goes
        # to stderr, as the client SDK's does.
        print(progress, file=sys.stderr, flush=True)
    else:
        out.info(progress)
    if not install_adapter_package(
        NEXTJS, app_dir=project_root, lockfile_root=project_root
    ):
        # install_adapter_package has written the package manager's last line
        # to stderr. pnpm 11+ writes the package to package.json and the lock
        # file and then fails the install when a dependency's build script is
        # blocked. The status says package.json already lists it; the command
        # is still the step, after the allowBuilds one, since running it again
        # once the scripts are allowed finishes the install.
        out.warn(
            f"Failed to install the {label} adapter; run it yourself: {manual}"
        )
        if adapter_is_declared(NEXTJS, project_root):
            return 'not installed (package.json lists it)', manual
        return 'not installed', manual
    spec = _get_deps(_package_json(project_root)).get(package)
    if isinstance(spec, str) and spec:
        return f'installed {package}@{spec}', None
    return f'installed {package}', None


def cmd_init(args, out, headline=None):
    """Initialize a new Amplifygen3 project.

    ``headline`` replaces the success line. ``local backend add`` runs this
    with ``--type fullstack`` to add a backend block, and "Initialized
    fullstack app" would misdescribe what the caller asked for; everything
    else about the run, including the ``data`` beneath the line, is the same.
    """
    app_type = getattr(args, 'type', None) or TYPE_FRONTEND_ONLY
    # Validate --type here (not via argparse choices) so a bad value returns a
    # structured error whose resolution names the valid shapes -- an agent (or
    # human) can self-correct in one shot instead of reading help to discover
    # them.
    if app_type not in PROJECT_TYPES:
        out.error(
            'invalid_type',
            f"Invalid --type '{app_type}'.",
            resolution='Choose one of: ' + ', '.join(PROJECT_TYPES) + '.',
        )
        # ``Output.error`` raises ``LocalCommandExit``, so this is unreachable
        # today. It is here because the abort is otherwise action-at-a-distance:
        # without it, an ``out`` whose ``error`` does not raise turns this
        # validation into a no-op and init runs on with the rejected --type,
        # writing amplify.jsonc and scaffolding a backend. Belt and braces, and
        # it costs nothing -- cmd_init's return value is unused
        # (``LocalBaseCommand`` maps the exception to the exit code).
        return
    force = getattr(args, 'force', False)
    config_path = getattr(args, 'config', None) or DEFAULT_CONFIG_FILENAME

    # A single project root, derived from the config path, is used for BOTH
    # framework detection and the local backend scaffold, so `--config
    # subdir/amplify.jsonc` keeps the config and its backend in one directory.
    project_root = os.path.dirname(config_path) or '.'

    # The active/commented mask the --type selects. amplify.jsonc always
    # carries BOTH the frontend deploy block and the backend block; --type only
    # decides which are active (uncommented) vs. commented out.
    deploy_active = app_type in (TYPE_FRONTEND_ONLY, TYPE_FULLSTACK)
    backend_active = app_type == TYPE_FULLSTACK

    # Read an existing file to preserve its name/env and any deploy/backend
    # content, so a re-run only re-applies the comment mask rather than
    # discarding the user's edits. `existing` is the active (uncommented)
    # config; `commented` recovers the content of any block currently commented
    # out, so re-enabling a block (e.g. --type frontend-only then --type
    # fullstack) keeps the user's prior values instead of regenerating them.
    # --force discards the existing content and regenerates everything from
    # scratch, which is also how a malformed existing file is recovered (the
    # read raises ConfigError).
    existing = {}
    commented = {}
    had_active_backend = False
    if exists(config_path):
        if force:
            # The content is discarded, but an active backend must not be
            # dropped silently: peek at the file to detect one.
            try:
                had_active_backend = (
                    'backend' in AmplifyConfigWriter(config_path).read()
                )
            except (ConfigError, OSError):
                pass
        else:
            # read() only converts JSON errors to ConfigError; an unreadable
            # file or a directory at config_path raises OSError from the
            # underlying open(). The second read (read_text) is likewise
            # unguarded. Catch both so a malformed OR unreadable config yields
            # a structured error
            try:
                existing = AmplifyConfigWriter(config_path).read()
                commented = _recover_commented_blocks(
                    Path(config_path).read_text(encoding='utf-8'), out
                )
            except (ConfigError, OSError) as e:
                out.error(
                    'invalid_config',
                    str(e),
                    resolution=(
                        f'Fix {config_path}, or re-run with --force '
                        'to overwrite it from scratch.'
                    ),
                )
                # Unreachable while out.error raises; see the invalid_type
                # branch. Without it, init would carry on with existing={}
                # and silently overwrite the config it could not read.
                return
            had_active_backend = 'backend' in existing

    name = (
        getattr(args, 'app', None)
        or existing.get('name')
        or os.path.basename(os.path.abspath(project_root))
    )
    env = existing.get('env') or default_env_config()
    # Precedence per block: active content, else the recovered commented
    # content, else a freshly resolved default. The deploy block additionally
    # re-runs framework detection so an init-generated placeholder (e.g. an
    # empty-dir init that predates the frontend code) is regenerated once a
    # framework appears, while a hand-edited block is preserved.
    # --type defaults to frontend-only even on a re-run. That is deliberate,
    # but it silently comments out an ACTIVE backend block, so say so: an agent
    # recovering a backend project with a bare 'init' otherwise loses the
    # backend without any signal.
    if not getattr(args, 'type', None) and had_active_backend:
        rerun = '--force --type fullstack' if force else '--type fullstack'
        out.warn(
            "--type not given, so this app is now frontend-only and its "
            f"backend block is commented out; re-run with {rerun} to "
            "keep the backend"
        )
    deploy_block = _resolve_deploy_block(
        existing, commented, project_root, out, backend_active
    )
    # A block already in the file, active or commented, is kept as written,
    # an empty one included: only a project without one gets the new block.
    if existing.get('backend') is not None:
        backend_block = existing['backend']
    elif commented.get('backend') is not None:
        backend_block = commented['backend']
    else:
        backend_block = _new_backend_block(name)

    config_status = 'updated' if exists(config_path) else 'created'
    rendered = _render_amplify_jsonc(
        name,
        env,
        deploy_block,
        backend_block,
        deploy_active,
        backend_active,
    )
    # Writing amplify.jsonc can fail (permission denied, read-only fs, disk
    # full); surface it as structured output rather than a raw traceback. Write
    # atomically (temp file + os.replace) so a failed write never truncates the
    # user's existing config -- init relies on that config to preserve prior
    # edits across re-runs.
    try:
        parent = os.path.dirname(config_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            dir=parent or '.', suffix='.amplify.jsonc.tmp'
        )
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(rendered)
            # mkstemp forces 0o600 and os.replace preserves it; restore
            # umask-respecting perms so a shareable (non-secret) amplify.jsonc
            # isn't silently tightened to owner-only on re-run.
            umask = os.umask(0o022)
            os.umask(umask)
            os.chmod(tmp_path, 0o666 & ~umask)
            os.replace(tmp_path, config_path)
        except OSError:
            # Leave the original config untouched on failure.
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise
    except OSError as e:
        out.error('write_error', f'Failed to write {config_path}: {e}')
        # Unreachable while out.error raises; see the invalid_type branch.
        # Without it, init would scaffold a backend for a config it failed to
        # write.
        return

    if config_status == 'created':
        # A new project: a port `local run` recorded for an earlier project in
        # this directory (deleted and recreated) is not this one's.
        forget_frontend_port(out, Path(project_root).resolve())

    # The framework adapters build into .amplify/ next to amplify.jsonc, and a
    # framework's own .gitignore (create-next-app's, say) does not list it, so
    # a `git add -A` after a local build would commit the whole bundle. Ignore
    # it when the deploy block just written is active and builds there.
    gitignore_path = os.path.normpath(os.path.join(project_root, '.gitignore'))
    gitignore_added = False
    if deploy_active and builds_to_amplify_directory(deploy_block):
        try:
            gitignore_added = ensure_gitignored(
                project_root, AMPLIFY_BUILD_OUTPUT_GITIGNORE_ENTRY
            )
        except OSError as e:
            out.warn(
                f'Could not add {AMPLIFY_BUILD_OUTPUT_GITIGNORE_ENTRY} to '
                f'{gitignore_path} ({e.strerror or e}); add it yourself so the '
                f'build output is not committed'
            )

    # Backend-bearing types get the local backend scaffold so `local run` can
    # boot immediately and migrations have a home. This runs AFTER amplify.jsonc
    # is committed, so a scaffold failure gets its own message -- the config was
    # written, only the scaffold is partial.
    if backend_active:
        try:
            _scaffold_local_backend(name, force, out, project_root)
        except OSError as e:
            out.error(
                'scaffold_error',
                f'Wrote {config_path}, but failed to scaffold the local backend: {e}',
            )
            # Unreachable while out.error raises; see the invalid_type branch.
            # Without it, init would run the slow SDK install and then print a
            # success banner for a backend it failed to scaffold.
            return

    # The client SDK and the Next.js adapter go in last: they are the slow,
    # network-bound steps, and a failure is only a warning since every file
    # above is already written. --skip-install leaves package.json alone, and
    # names the adapter's install command instead.
    skip_install = getattr(args, 'skip_install', False)
    sets_up_adapter = deploy_active and _sets_up_nextjs_adapter(
        deploy_block, project_root, backend_active
    )
    # pnpm refuses to run a dependency's install script unless the project
    # allows it, and fails the install, so a pnpm app gets the step create
    # prints, ahead of any install it would fail. JSON carries it as its own
    # next step, below; a terminal prints it here, before the installs and
    # their warnings, since a Next: step is one command on one line.
    pnpm_step = None
    if sets_up_adapter:
        pnpm_step = pnpm_allow_builds_step(NEXTJS, project_root)
    if pnpm_step:
        out.info(pnpm_step, json_event=False)
    sdk_status = sdk_manual = None
    if backend_active and not skip_install:
        sdk_status, sdk_manual = _install_backend_client(project_root, out)
    adapter_status = adapter_manual = None
    if sets_up_adapter:
        adapter_status, adapter_manual = _install_nextjs_adapter(
            project_root, out, skip_install
        )

    # A step that is only an instruction ("Add SQL files to migrations/") stays
    # its own step in JSON; a terminal says it in the step after it, with the
    # command to run (NextStep with no command).
    next_steps = []
    if pnpm_step:
        next_steps.append(
            NextStep(None, None, json_text=pnpm_step.rstrip('\n'))
        )
    if sdk_manual:
        # The same command the warning names: only the packages it tried.
        next_steps.append(
            NextStep('Install the backend client SDK', sdk_manual)
        )
    if adapter_manual:
        # The same command the warning names, or the one --skip-install left
        # to run, so the app still gets the devDependency its lock file pins.
        next_steps.append(
            NextStep('Install the Next.js adapter', adapter_manual)
        )
    if backend_active:
        add_sql = 'Add SQL files to migrations/'
        next_steps.append(NextStep(None, None, json_text=add_sql))
        next_steps.append(
            NextStep(
                f'{add_sql}, then start the local stack',
                _in_project(project_root, 'aws amplifygen3 local run'),
            )
        )
    static_site = (
        deploy_active
        and (deploy_block is None or deploy_block == STATIC_SITE_BUILD)
        and is_static_site(project_root)
    )
    if static_site:
        # Nothing to build: only public/ is published, by --prebuilt without a
        # backend, and by a source deploy (which carries the migrations) with one.
        put_files = (
            f'Put the files the site serves in {STATIC_SITE_DIR}/ '
            '(only that folder is published)'
        )
        next_steps.append(NextStep(None, None, json_text=put_files))
        if deploy_block is None:
            deploy = prebuilt_deploy_command(project_root)
        else:
            deploy = _in_project(project_root, 'aws amplifygen3 deploy')
        next_steps.append(NextStep(f'{put_files}, then deploy', deploy))
    elif deploy_active and not (
        deploy_block is None and has_no_app(project_root)
    ):
        # Not for a folder with no app: the warning says deploy fails until one is added.
        next_steps.append(
            NextStep(
                'Deploy to the cloud',
                _in_project(project_root, 'aws amplifygen3 deploy'),
            )
        )

    data = {
        'app': name,
        'type': app_type,
        'config': f'{config_path} ({config_status})',
        'path': os.path.abspath(project_root),
    }
    if sdk_status:
        data['client_sdk'] = sdk_status
    if adapter_status:
        data['adapter'] = adapter_status
    if gitignore_added:
        data['gitignore'] = (
            f'{gitignore_path} (added {AMPLIFY_BUILD_OUTPUT_GITIGNORE_ENTRY})'
        )
    out.success(
        headline or f"Initialized {app_type} app: {name}",
        data=data,
        next_steps=next_steps,
        # init sets the app up, so it names the agent skill, as create and a
        # deploy that creates the app do.
        footer=agent_skill_tip(),
    )


class LocalInitCommand(LocalBaseCommand):
    NAME = 'init'
    DESCRIPTION = (
        'Initialize a new Amplify app in the current directory: write '
        'an amplify.jsonc configuration file and, when the backend is active '
        '(fullstack), scaffold the local backend (migrations/ and '
        '.secrets/ directories, an '
        'amplify.local.json app file, and a gitignored local '
        'database password). When the backend is active and the directory has '
        'a package.json, also installs the backend client SDK '
        '(@aws-amplifygen3/backend-client-js, auth-js, postgrest-js and '
        'db-js) with the package manager '
        'the lock file names. For a Next.js app, whatever the --type, it '
        'also adds @aws-amplifygen3/adapter-nextjs as a devDependency with '
        'that package manager, like the other framework adapters, so the '
        'lock file pins the adapter version. A deploy block init keeps '
        'rather than generates, such as one you edited, gets no adapter. '
        'Pass --skip-install to leave package.json alone; init then prints '
        'the adapter\'s install command. amplify.jsonc always carries the '
        'full config; '
        '--type only selects which blocks are commented out. No cloud '
        'resources are created; use ``aws amplifygen3 create`` or '
        '``aws amplifygen3 deploy`` for that.'
    )
    DOC_CHOICES = {'type': PROJECT_TYPES}
    ARG_TABLE = [
        {
            'name': 'app',
            'required': False,
            'help_text': (
                'App name. If you leave it out, '
                '``aws amplifygen3 local init`` keeps the name '
                'already in amplify.jsonc. If there is none, it uses the '
                'name of the folder that holds the config file, which is '
                'the current directory unless --config points elsewhere.'
            ),
        },
        {
            'name': 'type',
            'required': False,
            # No argparse ``choices``: an invalid value is validated in
            # cmd_init instead, so it yields the amplifygen3 structured error
            # (error.kind + resolution naming the valid types) rather than
            # argparse's generic "Found invalid choice" that never lists them.
            # No argparse ``default`` either: cmd_init applies frontend-only
            # itself, and an unset value is how it tells a bare re-run (which
            # warns when it comments out an active backend) from an explicit
            # --type frontend-only.
            'help_text': (
                'Which config blocks are active in amplify.jsonc (the file '
                'always contains both). "frontend-only" (default, also on a '
                're-run of an existing app): deploy '
                'active, backend commented out. '
                '"fullstack": both active, local backend scaffolded.'
            ),
        },
        {
            'name': 'config',
            'required': False,
            'default': DEFAULT_CONFIG_FILENAME,
            'help_text': (
                'Path to the configuration file. Defaults to amplify.jsonc in '
                'the current directory.'
            ),
        },
        {
            'name': 'force',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Write amplify.jsonc again from scratch (and '
                'amplify.local.json, for a fullstack app). This discards '
                'your edits to amplify.jsonc, including backend.auth, and '
                'resets the name to --app or the folder name. Without '
                '--force, a re-run keeps the name and the env, deploy and '
                'backend settings you wrote.'
            ),
        },
        {
            'name': 'skip-install',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Leave package.json alone: do not install the backend '
                'client SDK packages (with --type fullstack) or, for a '
                'Next.js app, the Next.js adapter, whose install command '
                'init prints instead.'
            ),
        },
    ]

    OUTPUT_OPTIONS = {'defer_warnings': True}

    def _run(self, parsed_args, parsed_globals, out):
        cmd_init(parsed_args, out)
