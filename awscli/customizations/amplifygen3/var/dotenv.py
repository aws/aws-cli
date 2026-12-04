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
"""Strict dotenv parser/writer for the ``aws amplifygen3 var`` family.

The dotenv format is inherently lossy and several incompatible
"extensions" exist in the wild (multi-line values, ``$VAR``
interpolation, ``export`` prefixes). The CLI implements a strict,
well-specified subset: the round-trip identity
``parse_dotenv(write_dotenv(d)) == d`` is the load-bearing property so
``amplifygen3 var download`` followed by ``amplifygen3 var upload`` is
a no-op for non-secret variables. Of those extensions only the
``export`` prefix is accepted, on input only, so a file a shell can
``source`` also parses; the writer never emits it.

Grammar::

    dotenv         := line*
    line           := blank | comment | assignment
    blank          := whitespace* '\\n'
    comment        := whitespace* '#' .* '\\n'
    assignment     := whitespace* export? KEY whitespace* '=' whitespace* VALUE whitespace* '\\n'
    export         := 'export' whitespace+   # only when KEY '=' follows
    KEY            := [A-Za-z_][A-Za-z0-9_]*
    VALUE          := bare | single_quoted | double_quoted
    bare           := [^\\n#]*           # split at unquoted '#'
    single_quoted  := \'[^\']*\'         # literal, no escapes
    double_quoted  := "([^"\\\\]|\\\\.)*"  # \\n, \\t, \\\\, \\\", \\$ escapes

Writer rules: SENSITIVE entries are emitted with an empty value
(``KEY=``) regardless of any in-memory ``Value``; integration
variables are emitted with the same line format as user Variables (no marker
bytes, no annotation).
"""

import os
import re

from awscli.customizations.amplifygen3.exceptions import (
    ConfigError,
    AmplifyError,
)


_KEY_PATTERN = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)\s*=')
# The shell's ``export KEY=VALUE``. Stripped only when an assignment
# follows, so a variable named ``export`` (``export=1``, ``export = 1``)
# and keys that merely start with it (``exportA=1``) keep their meaning.
_EXPORT_PREFIX = re.compile(r'export\s+(?=[A-Za-z_][A-Za-z0-9_]*\s*=)')
# Force double-quoted output for any value the parser would
# misinterpret if emitted bare. The single-quote case is subtle:
# a bare value starting with ``'`` (e.g. ``'abc``) would parse as
# the start of a single-quoted string literal, and a bare value
# matching ``'...'`` (e.g. ``'abc'``) would silently strip its
# delimiters on the round-trip. Including ``'`` here forces
# double-quoting for either case so parse_dotenv(write_dotenv(d))
# == d holds for every string value.
_NEEDS_QUOTING = re.compile(r'[\n"\'#\s]')


class _ParseError(Exception):
    """Internal parser error; promoted to :class:`ConfigError` with
    ``path:line_no`` context by :func:`parse_dotenv`."""


def parse_dotenv(path):
    """Parse a dotenv file at *path* into an ordered ``dict[str, str]``.

    Insertion order is preserved (the result is a plain ``dict``;
    Python 3.7+ dicts preserve insertion order). For duplicate keys
    the last assignment wins, but the key keeps its first-seen
    position so iteration order matches the file's first-occurrence
    order.

    Raises :class:`ConfigError` if the file does not exist, is
    unreadable, or contains a malformed line. Malformed-line errors
    include ``path:line_no`` so the user can locate the offending
    line.
    """
    if not os.path.isfile(path):
        raise ConfigError(f"Dotenv file not found: {path}")
    try:
        with open(path, 'r', encoding='utf-8') as f:
            text = f.read()
    except OSError as exc:
        raise ConfigError(f"Failed to read dotenv file {path}: {exc}")
    except UnicodeDecodeError as exc:
        # UnicodeDecodeError is a subclass of ValueError (not
        # OSError), so it bypasses the OSError handler above.
        # Catch it explicitly so an invalid-UTF-8 dotenv file
        # surfaces as a user-friendly ConfigError rather than a
        # raw traceback.
        raise ConfigError(
            f"Failed to read dotenv file {path}: "
            f"file is not valid UTF-8 ({exc.reason} at byte "
            f"{exc.start})"
        )

    result = {}
    # Split on ``\n`` only. ``open()`` has already turned ``\r\n`` and a lone
    # ``\r`` into ``\n``. ``str.splitlines()`` would also break the line at
    # U+2028, U+2029, U+0085, ``\v``, ``\f`` and the ``\x1c``-``\x1e`` separators,
    # which the writer leaves raw inside a quoted value (``\s`` makes it quote
    # them), so the value would be cut in two and fail as an unclosed quote.
    # Other dotenv parsers also end a line at a newline only.
    for line_no, line in enumerate(text.split('\n'), start=1):
        stripped = line.lstrip()
        if not stripped or stripped.startswith('#'):
            continue
        try:
            key, value = _parse_assignment(stripped)
        except _ParseError as exc:
            raise ConfigError(f"Failed to parse {path}:{line_no}: {exc}")
        result[key] = value
    return result


def write_dotenv(path, variables):
    """Write *variables* to the dotenv file at *path*.

    *variables* may be either:

    * a list of variable dicts (the natural shape returned by
      :class:`VariableBackend.list_variables`), each with the keys
      ``Key``, ``Value``, ``Type`` and an optional ``Comment``; or
    * a plain ``dict[str, str]`` mapping Key to Value, treated as
      PLAINTEXT entries (used by the round-trip property test).

    Entries whose ``Type == 'SENSITIVE'`` are emitted with an empty
    value (``KEY=``) regardless of the in-memory ``Value``. No marker
    bytes (``#`` comment lines or annotations) are emitted for
    integration variables -- every key is written using the same line
    format.

    Raises :class:`AmplifyError` if the file cannot be written.
    """
    entries = _coerce_to_entries(variables)
    lines = [_format_line(key, value) for key, value in entries]
    content = '\n'.join(lines)
    if content:
        content += '\n'
    try:
        # Create with 0o600 so the dotenv file is not readable by other
        # users on the same machine, matching how the CLI writes the
        # shared credentials file. The mode arg to os.open only applies
        # when it creates the file, so fchmod the descriptor before
        # writing to also tighten a pre-existing (possibly world-readable)
        # file. Doing it before f.write avoids a TOCTOU window in which
        # the secret content would be readable by other local users.
        # O_BINARY (Windows only) stops the C runtime turning "\n" into
        # "\r\n" under the text layer.
        flags = (
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_BINARY', 0)
        )
        fd = os.open(path, flags, 0o600)
        # The raw fd is not owned by a file object until os.fdopen
        # succeeds, so close it explicitly if fchmod or fdopen raises;
        # otherwise the descriptor leaks. os.fchmod is POSIX-only; on
        # Windows the os.open mode arg sets the read-only bit at creation
        # and there is no fd-based equivalent.
        try:
            if hasattr(os, 'fchmod'):
                os.fchmod(fd, 0o600)
            # newline='' keeps "\n" line endings on Windows too, so the
            # file is the same on every platform.
            f = os.fdopen(fd, 'w', encoding='utf-8', newline='')
        except OSError:
            os.close(fd)
            raise
        with f:
            f.write(content)
    except OSError as exc:
        raise AmplifyError(f"Failed to write dotenv file {path}: {exc}")


def _coerce_to_entries(variables):
    """Normalize the input into a list of ``(key, value)`` pairs.

    Sensitive entries always project to an empty value; PLAINTEXT
    entries with ``Value=None`` also project to ``''`` (matching
    :func:`mask_value`'s display semantics).
    """
    if isinstance(variables, dict):
        return [
            (key, value if value is not None else '')
            for key, value in variables.items()
        ]
    entries = []
    for variable in variables:
        key = variable['Key']
        if variable.get('Type') == 'SENSITIVE':
            entries.append((key, ''))
            continue
        value = variable.get('Value')
        if value is None:
            value = ''
        entries.append((key, value))
    return entries


def _format_line(key, value):
    if value == '':
        return f"{key}="
    if _NEEDS_QUOTING.search(value):
        # Escape order matters: ``\\`` must come first so the
        # subsequent escapes don't double-escape the backslashes
        # they introduce. ``\r`` must be escaped explicitly even
        # though the writer is opened in text mode, because text
        # mode on POSIX writes ``\r`` literally and the reader's
        # universal-newline handling would then translate it to
        # ``\n`` on the round-trip (or, worse, ``str.splitlines()``
        # would split mid-value). Encoding ``\r`` as ``\\r`` keeps
        # the on-disk byte stream free of any line-terminator
        # codepoint inside a value.
        escaped = (
            value.replace('\\', '\\\\')
            .replace('"', '\\"')
            .replace('\n', '\\n')
            .replace('\r', '\\r')
            .replace('\t', '\\t')
        )
        return f'{key}="{escaped}"'
    return f"{key}={value}"


def _parse_assignment(line):
    """Parse a single non-comment, non-blank line into ``(key, value)``.

    *line* must already have leading whitespace stripped. Raises
    :class:`_ParseError` on any malformed input.
    """
    export = _EXPORT_PREFIX.match(line)
    match = _KEY_PATTERN.match(line, export.end() if export else 0)
    if not match:
        raise _ParseError(f"expected 'KEY=VALUE', got {line!r}")
    key = match.group(1)
    rest = line[match.end() :].lstrip()
    if not rest:
        return key, ''

    first = rest[0]
    if first == "'":
        end = rest.find("'", 1)
        if end == -1:
            raise _ParseError("unclosed single quote")
        value = rest[1:end]
        _ensure_only_trailing_comment(rest[end + 1 :])
        return key, value
    if first == '"':
        value, consumed = _decode_double_quoted(rest)
        _ensure_only_trailing_comment(rest[consumed:])
        return key, value
    return key, _strip_bare_value(rest)


def _decode_double_quoted(rest):
    """Decode a double-quoted value starting at ``rest[0] == '"'``.

    Returns ``(decoded_value, consumed_chars)`` where ``consumed_chars``
    is the index immediately after the closing quote.
    """
    chars = []
    i = 1
    while i < len(rest):
        c = rest[i]
        if c == '\\':
            if i + 1 >= len(rest):
                raise _ParseError("unfinished escape sequence")
            nxt = rest[i + 1]
            if nxt == 'n':
                chars.append('\n')
            elif nxt == 'r':
                chars.append('\r')
            elif nxt == 't':
                chars.append('\t')
            elif nxt == '\\':
                chars.append('\\')
            elif nxt == '"':
                chars.append('"')
            elif nxt == '$':
                chars.append('$')
            else:
                chars.append(nxt)
            i += 2
            continue
        if c == '"':
            return ''.join(chars), i + 1
        chars.append(c)
        i += 1
    raise _ParseError("unclosed double quote")


def _strip_bare_value(rest):
    """Return the bare value, stripped of trailing comments and
    whitespace. ``rest`` is the post-``=`` content, lstripped."""
    hash_idx = rest.find('#')
    if hash_idx == -1:
        return rest.rstrip()
    return rest[:hash_idx].rstrip()


def _ensure_only_trailing_comment(trailing):
    """Reject any non-whitespace, non-comment content after a quoted
    value. Allows ``KEY="value"   # trailing comment`` but rejects
    ``KEY="value"oops``."""
    s = trailing.strip()
    if s and not s.startswith('#'):
        raise _ParseError(f"unexpected content after quoted value: {s!r}")
