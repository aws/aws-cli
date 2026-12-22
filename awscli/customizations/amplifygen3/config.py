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
import json
import os
import posixpath
import sys

from awscli.customizations.amplifygen3 import _localfs
from awscli.customizations.amplifygen3.exceptions import (
    ConfigError,
    ValidationError,
)


_COMMENT_WARNING = (
    "Note: {path} contains comments that will be removed when the "
    "file is updated by the CLI."
)


def _strip_trailing_commas(text):
    """Remove trailing commas before } or ] outside string literals.

    JSONC allows a comma after the last element of an object or array
    (formatters like oxfmt emit them by default for .jsonc files), but
    json.loads rejects them. Expects comments to already be stripped.
    Only a comma whose next non-whitespace character is a closing brace
    or bracket is removed, so genuinely malformed input (e.g. ",,}")
    still fails to parse.
    """
    result = []
    i = 0
    n = len(text)
    in_string = False

    while i < n:
        ch = text[i]

        if in_string:
            if ch == '\\' and i + 1 < n:
                result.append(ch)
                result.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            result.append(ch)
            i += 1
            continue

        if ch == '"':
            in_string = True
            result.append(ch)
            i += 1
            continue

        if ch == ',':
            j = i + 1
            while j < n and text[j] in ' \t\r\n':
                j += 1
            if j < n and text[j] in '}]':
                # Trailing comma — drop it
                i += 1
                continue

        result.append(ch)
        i += 1

    return ''.join(result)


def _strip_jsonc_comments(text, strict=False):
    """Convert JSONC text to parseable JSON.

    Strips // and /* */ comments using a character-level state machine that
    tracks whether the current position is inside a JSON string literal
    (respecting \\" escape sequences) before treating // or /* as a comment
    delimiter. This prevents corrupting string values that legitimately
    contain // or /* (e.g. URLs). Trailing commas — also valid JSONC — are
    removed after comments are stripped.

    Returns a tuple of (stripped_text, had_comments). had_comments reflects
    comments only, since only comments are lost on rewrite in a way worth
    warning about.

    ``strict=True`` reads JSONC exactly as the backend's auth server and the
    service do, for a file they parse too (``amplify.jsonc``):
    trailing commas are kept, so ``json.loads`` rejects them as the backend
    would, and an
    unterminated ``/* ...`` block comment raises ``ValueError`` instead of
    discarding the rest of the document.
    """
    result = []
    i = 0
    n = len(text)
    in_string = False
    had_comments = False

    while i < n:
        ch = text[i]

        if in_string:
            if ch == '\\' and i + 1 < n:
                # Escaped character — consume both chars as-is
                result.append(ch)
                result.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            result.append(ch)
            i += 1
            continue

        # Outside a string
        if ch == '"':
            in_string = True
            result.append(ch)
            i += 1
            continue

        if ch == '/' and i + 1 < n:
            next_ch = text[i + 1]

            if next_ch == '/':
                # Single-line comment: skip until newline
                had_comments = True
                i += 2
                while i < n and text[i] != '\n':
                    i += 1
                continue

            if next_ch == '*':
                # Multi-line comment: skip until */
                had_comments = True
                i += 2
                closed = False
                while i < n:
                    if text[i] == '*' and i + 1 < n and text[i + 1] == '/':
                        i += 2
                        closed = True
                        break
                    i += 1
                if strict and not closed:
                    raise ValueError("unterminated block comment")
                continue

        result.append(ch)
        i += 1

    stripped = ''.join(result)
    if strict:
        return stripped, had_comments
    return _strip_trailing_commas(stripped), had_comments


def _json_string_literal(value):
    """Serialize ``value`` as a JSON string literal (with surrounding quotes).

    Reuses json.dumps so escaping (quotes, backslashes, control chars,
    non-ASCII) matches exactly what the full-rewrite path would emit.
    """
    return json.dumps(value)


def _replace_top_level_string_value(text, key, new_value):
    """Replace the value of a top-level ``"key": "..."`` pair in raw JSONC.

    Scans ``text`` with a string/comment-aware state machine, tracking object
    and array nesting so only the pair at the top level of the root object
    (depth 1) is matched -- a ``"key"`` nested inside ``deploy``/``env`` or
    appearing inside a comment or another string is ignored. The matched
    string value is replaced with ``new_value`` (JSON-escaped), leaving every
    other byte -- comments, whitespace, key order, trailing commas -- intact.

    Returns the rewritten text, or ``None`` when no such top-level string pair
    is found (the caller then falls back to the full JSON rewrite). Only the
    first match is replaced; a well-formed object has at most one.
    """
    i = 0
    n = len(text)
    in_string = False
    escape = False
    # Depth counts open objects/arrays. The root object's members live at
    # depth 1; we only match a key found there.
    depth = 0
    # Byte offset where the current string literal started (its opening quote).
    string_start = -1

    def _skip_ws_and_comments(pos):
        while pos < n:
            ch = text[pos]
            if ch in ' \t\r\n':
                pos += 1
                continue
            if ch == '/' and pos + 1 < n and text[pos + 1] == '/':
                pos += 2
                while pos < n and text[pos] != '\n':
                    pos += 1
                continue
            if ch == '/' and pos + 1 < n and text[pos + 1] == '*':
                pos += 2
                while pos < n:
                    if (
                        text[pos] == '*'
                        and pos + 1 < n
                        and text[pos + 1] == '/'
                    ):
                        pos += 2
                        break
                    pos += 1
                continue
            break
        return pos

    target = f'"{key}"'
    while i < n:
        ch = text[i]

        if in_string:
            if escape:
                escape = False
            elif ch == '\\':
                escape = True
            elif ch == '"':
                in_string = False
                token = text[string_start : i + 1]
                # A top-level key: at depth 1 and equal to "<key>". Confirm
                # the next significant char is ':' so we do not treat a
                # same-named string *value* as the key.
                if depth == 1 and token == target:
                    colon = _skip_ws_and_comments(i + 1)
                    if colon < n and text[colon] == ':':
                        val_start = _skip_ws_and_comments(colon + 1)
                        if val_start < n and text[val_start] == '"':
                            # Walk to the end of the value string literal.
                            j = val_start + 1
                            val_escape = False
                            while j < n:
                                vc = text[j]
                                if val_escape:
                                    val_escape = False
                                elif vc == '\\':
                                    val_escape = True
                                elif vc == '"':
                                    break
                                j += 1
                            if j < n:
                                return (
                                    text[:val_start]
                                    + _json_string_literal(new_value)
                                    + text[j + 1 :]
                                )
                            return None
            i += 1
            continue

        if ch == '"':
            in_string = True
            string_start = i
            i += 1
            continue

        if ch == '/' and i + 1 < n and text[i + 1] == '/':
            i += 2
            while i < n and text[i] != '\n':
                i += 1
            continue

        if ch == '/' and i + 1 < n and text[i + 1] == '*':
            i += 2
            while i < n:
                if text[i] == '*' and i + 1 < n and text[i + 1] == '/':
                    i += 2
                    break
                i += 1
            continue

        if ch in '{[':
            depth += 1
        elif ch in '}]':
            depth -= 1

        i += 1

    return None


class AmplifyConfigWriter:
    """Reads and writes amplify.jsonc configuration files.

    Supports JSONC (JSON with Comments) on read via a string-aware comment
    stripper; trailing commas are also accepted. Writes always produce plain
    JSON — comments are never added by the CLI.

    update_name() edits the top-level ``name`` value in place in the raw text,
    so it preserves comments and layout; it only falls back to a
    comment-stripping rewrite (with the one-time warning) when the value
    cannot be located for a targeted edit. update_build() and update_env()
    still rewrite the whole document, so when they modify an existing file
    that contains comments a one-time warning is printed to sys.stdout because
    the comments will be lost after the rewrite.
    """

    def __init__(self, config_path='amplify.jsonc', localfs=None):
        self._config_path = config_path
        self._fs = localfs if localfs is not None else _localfs.localfs()

    def _read_raw(self):
        return _localfs.read_text(
            self._fs, self._config_path, encoding='utf-8'
        )

    def read(self):
        """Parse the config file and return its contents as a dict.

        Strips JSONC comments before parsing. Returns {} if the file does
        not exist. Raises ConfigError if the file contains invalid JSON, or
        JSON that is not an object.
        """
        if not self._fs.exists(self._config_path):
            return {}
        raw = self._read_raw()
        stripped, _ = _strip_jsonc_comments(raw)
        return self._parse(stripped)

    def _parse(self, stripped):
        """Parse comment-stripped config text into its top-level object.

        Raises ``ConfigError`` for invalid JSON, and for valid JSON that is
        not an object (a top-level array, string or number): every caller
        reads it as a dict, so either would otherwise fail further on as an
        unexpected ``AttributeError`` rather than the customer's config error.
        """
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError as e:
            raise ConfigError(
                f'{self._config_path} contains invalid JSON: {e}'
            ) from e
        if not isinstance(data, dict):
            raise ConfigError(
                f'{self._config_path} must contain a JSON object, got '
                f'{json_type_name(data)}.',
                hint='Wrap the settings in braces: { "name": "my-app", ... }.',
            )
        return data

    def write(self, data):
        """Serialize data to JSON and write to the config file.

        Creates parent directories if needed. Does not write comments.
        """
        parent = os.path.dirname(self._config_path)
        if parent:
            self._fs.makedirs(parent)
        # amplify.jsonc holds only non-sensitive app config (name,
        # region, environment blocks) and is meant to be committed, so
        # create it with an explicit, non-restrictive mode rather than
        # leaving it implicit. Secrets never land here -- those go through
        # the dotenv writer, which is locked to 0o600. os.open still honors
        # a stricter umask, so we never loosen a file the user tightened.
        with _localfs.open_write(
            self._fs,
            self._config_path,
            binary=False,
            encoding='utf-8',
            atomic=False,
            mode=0o644,
        ) as f:
            json.dump(data, f, indent=2)
            f.write('\n')

    def update_name(self, new_name):
        """Update only the top-level 'name' field in the existing config file.

        Preferred path is an in-place text edit of just the ``name`` value, so
        comments, formatting, and key order survive -- important because
        ``create`` calls this on an existing file that may hold commented-out
        sections (e.g. a disabled ``deploy`` block).

        Invalid JSON raises ``ConfigError`` as elsewhere. When the top-level
        ``name`` can't be located as a plain string (unusual shape, or no
        ``name`` key), it falls back to the full JSON rewrite -- which strips
        comments -- printing the one-time comment-loss warning first.
        """
        if not self._fs.exists(self._config_path):
            self.write({'name': new_name})
            return

        raw = self._read_raw()

        stripped, had_comments = _strip_jsonc_comments(raw)
        data = self._parse(stripped)

        # Preferred: replace only the top-level name value in the raw text so
        # comments and layout survive. Only attempt this when the existing
        # top-level value is a string (the shape we know how to edit safely).
        if isinstance(data.get('name'), str):
            replaced = _replace_top_level_string_value(raw, 'name', new_name)
            if replaced is not None:
                _localfs.write_text(
                    self._fs,
                    self._config_path,
                    replaced,
                    encoding='utf-8',
                    atomic=False,
                )
                return

        # Fallback: full JSON rewrite (loses comments). Warn if the source
        # had comments so the behavior matches the other update_* methods.
        if had_comments:
            sys.stdout.write(
                _COMMENT_WARNING.format(path=self._config_path) + '\n'
            )
        data['name'] = new_name
        self.write(data)

    def update_build(self, build_config):
        """Merge build_config into the config file under the 'deploy' key.

        If a 'deploy' key already exists the file is left unchanged. If the
        file contains comments they will be stripped in the rewrite; a warning
        is printed beforehand.
        """
        if self._fs.exists(self._config_path):
            raw = self._read_raw()
            stripped, had_comments = _strip_jsonc_comments(raw)
            data = self._parse(stripped)
        else:
            data = {}
            had_comments = False

        if 'deploy' in data:
            return

        if had_comments:
            sys.stdout.write(
                _COMMENT_WARNING.format(path=self._config_path) + '\n'
            )
        data['deploy'] = build_config
        self.write(data)

    def update_env(self, env_config):
        """Merge env_config into the config file under the 'env' key.

        If an 'env' key already exists the file is left unchanged — the user's
        customizations (added environments, integrations) are preserved. If
        the file contains comments they will be stripped in the rewrite; a
        warning is printed beforehand.
        """
        if self._fs.exists(self._config_path):
            raw = self._read_raw()
            stripped, had_comments = _strip_jsonc_comments(raw)
            data = self._parse(stripped)
        else:
            data = {}
            had_comments = False

        if 'env' in data:
            return

        if had_comments:
            sys.stdout.write(
                _COMMENT_WARNING.format(path=self._config_path) + '\n'
            )
        data['env'] = env_config
        self.write(data)


def backend_request(backend_section):
    """App-level ``Backend`` request for an amplify.jsonc ``backend`` section.

    None when there is no section (a frontend-only app), else ``{}``: "add a
    backend with its defaults". The section's contents are never forwarded:
    the app-level shape carries only where the migrations live, while the
    settings customers write in the section (``auth``, ``database``) are
    per-environment and are read out of the deployed ``amplify.jsonc`` by the
    service on each deployment. Forwarding them fails client-side
    parameter validation (``Unknown parameter in Backend: "auth"``), since the
    app-level shape has no member for either.
    """
    if backend_section is None:
        return None
    return {}


def resolve_backend_config(config_path):
    """Return the app-level ``Backend`` to send, or None.

    An app is created with a backend only when ``config_path`` already exists
    and its parsed ``amplify.jsonc`` carries a top-level ``backend`` key. When
    the file is absent or has no ``backend`` key, None is returned and the app
    is frontend-only (no ``Backend`` sent). A commented-out ``backend``
    block is stripped before parsing by the reader and so does not count as
    present.

    Presence of the key is the whole signal (see :func:`backend_request`).
    """
    if not _localfs.localfs().exists(config_path):
        return None
    data = AmplifyConfigWriter(config_path).read()
    return backend_request(data.get('backend'))


def default_env_config():
    """Return the default environment block written to new amplify.jsonc files.

    Currently hardcoded to production + preview as empty objects. Users add
    an ``integrations`` array under each environment when they connect or
    create integrations; seeding an empty array would suggest the local
    file is the source of truth for integrations, which it is not.

    Future work: derive the environment names from the environments created
    server-side by ``CreateApp``.
    """
    return {
        'production': {},
        'preview': {},
    }


#: The folder the framework adapters write a build to
#: (``framework.OUTPUT_DIRECTORIES``): next to amplify.jsonc, or for a Nitro
#: server inside the folder its framework's build writes.
AMPLIFY_BUILD_OUTPUT_DIRECTORY = '.amplify'

#: The .gitignore line that keeps that build output out of git. Anchored, so
#: it names only the folder next to the .gitignore: another folder that is
#: also called .amplify (a monorepo package's, say) is left as it was.
AMPLIFY_BUILD_OUTPUT_GITIGNORE_ENTRY = (
    '/' + AMPLIFY_BUILD_OUTPUT_DIRECTORY + '/'
)


#: The amplify.jsonc ``deploy`` keys forwarded into the app's BuildConfig.
#: Each one, when present, must be a string: the service model types them
#: so, and an explicit ``null`` replaces the CLI's default rather than
#: falling back to it.
_DEPLOY_STRING_KEYS = (
    'install',
    'build',
    'output_directory',
    'root_directory',
)


def validate_deploy_block(deploy_block, config_path):
    """Reject an amplify.jsonc ``deploy`` block the BuildConfig cannot take.

    The block is sent to ``CreateApp``, with any missing build settings
    filled in by ``framework.complete_build_config``. So a wrong shape
    must fail here, as the customer's ``ValidationError``, before any IAM
    role or app exists -- not later as a botocore type error, which would
    read as a CLI defect. ``None`` (no block) is accepted.
    """
    if deploy_block is None:
        return
    if not isinstance(deploy_block, dict):
        raise ValidationError(
            f"'deploy' in {config_path} must be an object, got "
            f'{type(deploy_block).__name__}.'
        )
    for key in _DEPLOY_STRING_KEYS:
        if key not in deploy_block:
            continue
        value = deploy_block[key]
        if isinstance(value, str):
            continue
        hint = None
        if isinstance(value, list) and key in ('install', 'build'):
            hint = (
                "Join the commands into one string, for example "
                '"npm run a && npm run b".'
            )
        raise ValidationError(
            f"'deploy.{key}' in {config_path} must be a string, got "
            f'{json_type_name(value)}.',
            hint=hint,
        )


def json_type_name(value):
    """The JSON name of *value*'s type, as the customer wrote it."""
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'a boolean'
    if isinstance(value, (int, float)):
        return 'a number'
    if isinstance(value, list):
        return 'an array'
    if isinstance(value, dict):
        return 'an object'
    if isinstance(value, str):
        return 'a string'
    return type(value).__name__


def builds_to_amplify_directory(deploy_block):
    """True when *deploy_block*, an amplify.jsonc ``deploy`` block, builds
    into the adapters' ``.amplify`` folder next to the config file.

    ``.amplify``, ``.amplify/`` and ``./.amplify`` all name it; a nested
    or absolute path does not.
    """
    if not isinstance(deploy_block, dict):
        return False
    output_directory = deploy_block.get('output_directory')
    if not isinstance(output_directory, str) or not output_directory:
        return False
    normalized = posixpath.normpath(output_directory.replace(os.sep, '/'))
    return normalized == AMPLIFY_BUILD_OUTPUT_DIRECTORY


def builds_with_adapter(deploy_block):
    """True when *deploy_block* builds an adapter's ``.amplify`` folder:
    the one next to the config file (:func:`builds_to_amplify_directory`),
    or one inside the folder a framework's own build writes, where the
    Node.js adapter packages a Nitro server (``.output/.amplify``).

    A relative path whose last part is ``.amplify``; an absolute path, or
    one that leaves the config file's folder, does not count.
    """
    if not isinstance(deploy_block, dict):
        return False
    output_directory = deploy_block.get('output_directory')
    if not isinstance(output_directory, str) or not output_directory:
        return False
    if os.path.isabs(output_directory):
        return False
    normalized = posixpath.normpath(output_directory.replace(os.sep, '/'))
    if normalized.startswith(('/', '../')) or normalized == '..':
        return False
    return posixpath.basename(normalized) == AMPLIFY_BUILD_OUTPUT_DIRECTORY


def ensure_gitignored(directory, entry):
    """Make sure ``<directory>/.gitignore`` ignores the folder *entry* names.

    *entry* is a folder line such as ``/.amplify/``. The file is created when
    there is none, and *entry* is appended when no line handles the folder
    yet. Returns True when the line was written, False when the file was left
    alone.

    The file is left alone when a line already ignores the folder or its
    contents (``.amplify``, ``/.amplify/``, ``.amplify/*``, ``**/.amplify``,
    ...), or un-ignores it or something in it (``!.amplify/``,
    ``!.amplify/keep``): that project manages the folder itself, and a rule
    appended after a negation would override it. Lines are compared the way
    git reads them: trailing spaces are dropped, leading ones are not
    (``  .amplify/`` does not ignore the folder). Comments and lines that
    only mention the folder elsewhere (``apps/.amplify/``) do not count. The
    file's existing bytes are kept as they are; the entry follows the file's
    line ending, after a final newline when the file lacks one.

    Raises OSError when the file cannot be read or written.
    """
    path = os.path.join(directory or os.curdir, '.gitignore')
    name = entry.strip('/')
    ignoring = (
        {name, name + '/', '/' + name, '/' + name + '/'}
        | {
            base + glob
            for base in (name + '/', '/' + name + '/')
            for glob in ('*', '**')
        }
        | {'**/' + name, '**/' + name + '/'}
    )
    existing = b''
    fs = _localfs.localfs()
    if fs.exists(path):
        existing = _localfs.read_bytes(fs, path)
        text = existing.decode('utf-8-sig', errors='replace')
        for line in text.splitlines():
            pattern = line.rstrip(' ')
            if pattern in ignoring or _unignores(pattern, name):
                return False
    newline = b'\r\n' if b'\r\n' in existing else b'\n'
    separator = b'' if not existing or existing.endswith(b'\n') else newline
    with _localfs.open_write(fs, path, binary=True, append=True) as f:
        f.write(separator + entry.encode('utf-8') + newline)
    return True


def _unignores(pattern, name):
    """True when gitignore *pattern* re-includes folder *name* or a path in it."""
    if not pattern.startswith('!'):
        return False
    path = pattern[1:]
    if path.startswith('**/'):
        path = path[3:]
    path = path.lstrip('/')
    return path in (name, name + '/') or path.startswith(name + '/')


def lacks_frontend_build(config):
    """Whether *config* (a parsed amplify.jsonc) declares a backend and no
    frontend build: a ``backend`` block and no non-empty ``deploy`` block. A
    legacy ``build`` block counts as a build."""
    if not isinstance(config, dict) or config.get('backend') is None:
        return False
    return not (config.get('deploy') or config.get('build'))


def refuse_missing_frontend(config_path, prebuilt_ok=True):
    """Raise: an app with a ``backend`` block and no ``deploy`` block. Every app
    needs a web frontend.

    Called before anything is created, written or uploaded. ``prebuilt_ok``
    names ``--prebuilt <dir>`` as a way out, for a command that takes it.
    """
    alternatives = (
        f"uncomment or add a 'deploy' block in {config_path} (the build "
        "that produces your site)"
    )
    if prebuilt_ok:
        alternatives += ', or deploy a built site with --prebuilt <dir>'
    raise ValidationError(
        f"{config_path} has a 'backend' block and no (or an empty) 'deploy' "
        "block: every app needs a web frontend, so nothing was created or "
        'deployed.',
        hint=f'To deploy it with a frontend, {alternatives}.',
        code='FRONTEND_REQUIRED',
    )
