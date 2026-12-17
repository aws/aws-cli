# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
"""Best-effort detection of the model used by an agentic caller.

The agentic *harness* (Claude Code, Kiro, ...) is detected in botocore from
well known environment variables. Harnesses do not export the model they are
running, so this module looks it up from the harness' own local session
state, keyed by the session id the harness exports to child processes.

Every function here is side-effect free, read-only, bounded in cost, and
never raises. Only a normalized model identifier (for example
``claude-opus-5-5``) is ever returned; no other file content is used.
"""

import glob
import json
import os
import re

MAX_MODEL_ID_LENGTH = 64
# Only the tail of a transcript is read so the cost is bounded regardless
# of how long the agent session is. A larger tail is read only when the
# small one has no usable entry, e.g. when the last entry is a large tool
# call that does not fit in the small tail.
TRANSCRIPT_TAIL_BYTES = 64 * 1024
MAX_TRANSCRIPT_TAIL_BYTES = 1024 * 1024
MAX_JSON_FILE_BYTES = 2 * 1024 * 1024
MAX_KIRO_V3_SESSION_FILES = 256
MAX_ANCESTOR_DEPTH = 8
MAX_CMDLINE_BYTES = 64 * 1024

_UUID_RE = re.compile(r'^[0-9a-fA-F-]{36}$')
_BEDROCK_GEO_PREFIX_RE = re.compile(
    r'^(?:global|us|eu|apac|jp|au|ca|us-gov)\.'
)
_PROVIDER_PREFIX_RE = re.compile(r'^anthropic\.')
_BRACKET_SUFFIX_RE = re.compile(r'\[[^\]]*\]$')
_BEDROCK_VERSION_SUFFIX_RE = re.compile(r'-v\d+(?::\d+)?$')
_DISALLOWED_CHARS_RE = re.compile(r'[^a-z0-9._-]')
_UNKNOWN_MODELS = ('', '<synthetic>')
# Claude Code model aliases, resolved through the ANTHROPIC_DEFAULT_*_MODEL
# variables Claude Code passes to child processes.
_CLAUDE_CODE_ALIASES = ('opus', 'sonnet', 'haiku', 'fable')


def detect_agent_model(environ, home, parent_pid=None, proc_root='/proc'):
    """Return the normalized model id of the calling agent, or ``None``.

    :param environ: Mapping of environment variables (e.g. ``os.environ``).
    :param home: The user's home directory.
    :param parent_pid: Pid of the parent process, defaults to
        ``os.getppid()``.
    :param proc_root: Location of procfs. Only used where procfs exists
        (Linux), to read the harness' ``--model`` flag.

    Nothing is read from disk unless a supported harness is detected.
    """
    try:
        if parent_pid is None:
            parent_pid = os.getppid()
        is_claude_code = environ.get('CLAUDECODE') == '1'
        is_kiro = bool(environ.get('KIRO_SESSION_ID'))
        if is_claude_code and is_kiro:
            # One harness was started from the other's shell, so both export
            # their variables. Report the model of the closest one.
            is_claude_code = _closest_harness(parent_pid, proc_root) != 'kiro'
        if is_claude_code:
            return normalize_model_id(
                _detect_claude_code_model(environ, home, parent_pid, proc_root)
            )
        if is_kiro:
            return normalize_model_id(
                _detect_kiro_model(environ, home, parent_pid, proc_root)
            )
    except Exception:
        pass
    return None


def normalize_model_id(raw):
    """Normalize a model id so values are consistent across providers.

    Bedrock inference profile ids (``global.anthropic.claude-opus-5-5``)
    and first party ids (``claude-opus-5-5``) both become
    ``claude-opus-5-5``. ARNs are reduced to their final path segment so
    account ids are never reported.
    """
    if not isinstance(raw, str):
        return None
    value = raw.strip().lower()
    if value in _UNKNOWN_MODELS:
        return None
    if value.startswith('arn:'):
        value = value.rsplit('/', 1)[-1]
    value = _BEDROCK_GEO_PREFIX_RE.sub('', value)
    value = _PROVIDER_PREFIX_RE.sub('', value)
    value = _BRACKET_SUFFIX_RE.sub('', value)
    value = _BEDROCK_VERSION_SUFFIX_RE.sub('', value)
    value = _DISALLOWED_CHARS_RE.sub('', value)[:MAX_MODEL_ID_LENGTH]
    return value.strip('.-_') or None


# Claude Code


def _detect_claude_code_model(environ, home, parent_pid, proc_root):
    # The transcript reflects the model actually in use, including /model
    # switches and organization overrides. Before the first model call of a
    # session (e.g. a "!" shell command typed first) it has no entry yet, so
    # fall back to how the session was configured: the --model flag takes
    # precedence over ANTHROPIC_MODEL, as it does in Claude Code itself.
    model = (
        _model_from_claude_code_transcript(environ, home)
        or _harness_model_flag(parent_pid, proc_root, 'claude')[0]
        or environ.get('ANTHROPIC_MODEL')
    )
    return _resolve_claude_code_alias(environ, model)


def _resolve_claude_code_alias(environ, model):
    if not model:
        return model
    alias = _BRACKET_SUFFIX_RE.sub('', model.strip().lower())
    if alias in _CLAUDE_CODE_ALIASES:
        return environ.get(f'ANTHROPIC_DEFAULT_{alias.upper()}_MODEL') or alias
    return model


def _model_from_claude_code_transcript(environ, home):
    session_id = environ.get('CLAUDE_CODE_SESSION_ID', '')
    if not _UUID_RE.match(session_id):
        return None
    config_dir = environ.get('CLAUDE_CONFIG_DIR') or os.path.join(
        home, '.claude'
    )
    pattern = os.path.join(
        glob.escape(config_dir), 'projects', '*', f'{session_id}.jsonl'
    )
    for path in glob.iglob(pattern):
        for max_bytes in (TRANSCRIPT_TAIL_BYTES, MAX_TRANSCRIPT_TAIL_BYTES):
            try:
                lines = _read_tail_lines(path, max_bytes)
            except OSError:
                break
            model = _model_from_transcript_lines(lines)
            if model:
                return model
            if max_bytes >= _file_size(path):
                break
    return None


def _model_from_transcript_lines(lines):
    # Claude Code writes an "api-request" entry before every model call, so
    # it reflects the model in use while a tool (like the AWS CLI) runs,
    # including /model switches. Older versions only have "assistant"
    # entries, which are used as a fallback.
    assistant_model = None
    for line in reversed(lines):
        if b'"api-request"' in line:
            entry = _loads_dict(line)
            if entry.get('type') == 'api-request':
                model = _get_str(entry, 'params', 'model')
                if model:
                    return model
        elif assistant_model is None and b'"assistant"' in line:
            entry = _loads_dict(line)
            if entry.get('type') == 'assistant':
                model = _get_str(entry, 'message', 'model')
                if model not in _UNKNOWN_MODELS:
                    assistant_model = model
    return assistant_model


# Kiro


def _detect_kiro_model(environ, home, parent_pid, proc_root):
    # The V2 engine exports a bare uuid, the V3 engine "sess_<uuid>".
    session_id = environ['KIRO_SESSION_ID']
    if session_id.startswith('sess_'):
        session_id = session_id[len('sess_') :]
    if not _UUID_RE.match(session_id):
        return None
    kiro_home = environ.get('KIRO_HOME', '')
    if not os.path.isabs(kiro_home):
        kiro_home = os.path.join(home, '.kiro')
    flag, harness_pid = _harness_model_flag(parent_pid, proc_root, 'kiro')
    # V2 saves the model to its session file on /model and at the end of a
    # turn. It is missing in a new session and stale when a session is
    # resumed with a different --model, until something rewrites the file,
    # so the file only wins over --model once written by this process.
    model, mtime = _model_from_kiro_cli_session(kiro_home, session_id)
    if model and flag:
        started = _process_start_time(harness_pid, proc_root)
        if started is None or mtime < started:
            model = None
    # V3 records the model when the session is created and on every
    # change, and keeps it (ignoring --model) when a session is resumed.
    # Sessions on Kiro's default model record nothing in V2; that default
    # is "auto" unless configured otherwise.
    return (
        model
        or _model_from_kiro_v3_session(kiro_home, session_id)
        or flag
        or _model_from_kiro_settings(kiro_home)
        or 'auto'
    )


def _model_from_kiro_cli_session(kiro_home, session_id):
    # kiro-cli V2 stores each chat as sessions/cli/<KIRO_SESSION_ID>.json.
    # Returns the model and the file's modification time.
    path = os.path.join(kiro_home, 'sessions', 'cli', f'{session_id}.json')
    session = _load_json_file(path)
    if not session:
        return None, None
    model = _get_str(
        session, 'session_state', 'rts_model_state', 'model_info', 'model_id'
    ) or _get_str(
        session,
        'session_state',
        'conversation_metadata',
        'last_context_usage',
        'model_id',
    )
    try:
        return model, os.path.getmtime(path)
    except OSError:
        return None, None


def _model_from_kiro_v3_session(kiro_home, session_id):
    # The Kiro V3 engine stores sessions/<cwd hash>/sess_<id>/session.json.
    sessions_dir = glob.escape(os.path.join(kiro_home, 'sessions'))
    direct = os.path.join(
        sessions_dir, '*', f'sess_{session_id}', 'session.json'
    )
    for path in glob.iglob(direct):
        model = _get_str(_load_json_file(path), 'modelId')
        if model:
            return model
    # Otherwise look for a sub-session whose root is this session.
    pattern = os.path.join(sessions_dir, '*', 'sess_*', 'session.json')
    ids = (session_id, f'sess_{session_id}')
    best = None
    for index, path in enumerate(glob.iglob(pattern)):
        if index >= MAX_KIRO_V3_SESSION_FILES:
            break
        session = _load_json_file(path)
        if not (
            session.get('rootConversationId') == session_id
            or session.get('id') in ids
        ):
            continue
        model = _get_str(session, 'modelId')
        if not model:
            continue
        rank = (
            not session.get('parentSessionId'),
            str(session.get('lastModifiedAt', '')),
        )
        if best is None or rank > best[0]:
            best = (rank, model)
    return best[1] if best else None


def _harness_model_flag(pid, proc_root, harness_prefix):
    # Walk up the process tree (procfs only) to the harness process and take
    # the value of its --model flag. Nothing else from the command line is
    # used. A harness may run as a chain of wrapper processes, so all of
    # them are checked, but the walk stops at the first non-harness process
    # above them so the flag of an unrelated outer session (e.g. one agent
    # started from another agent's shell) is never used.
    # Returns the flag value and the pid of the process that has it.
    seen_harness = False
    for _ in range(MAX_ANCESTOR_DEPTH):
        if not isinstance(pid, int) or pid <= 1:
            break
        proc_dir = os.path.join(proc_root, str(pid))
        args = _read_proc_cmdline(proc_dir)
        if args and os.path.basename(args[0]).startswith(harness_prefix):
            seen_harness = True
            for index, arg in enumerate(args):
                if arg == '--model' and index + 1 < len(args):
                    return args[index + 1], pid
                if arg.startswith('--model='):
                    return arg[len('--model=') :], pid
        elif seen_harness:
            break
        pid = _read_proc_stat_fields(proc_dir)[1]
    return None, None


def _closest_harness(pid, proc_root):
    # Name of the nearest ancestor that is a known harness (procfs only).
    for _ in range(MAX_ANCESTOR_DEPTH):
        if not isinstance(pid, int) or pid <= 1:
            break
        proc_dir = os.path.join(proc_root, str(pid))
        args = _read_proc_cmdline(proc_dir)
        name = os.path.basename(args[0]) if args else ''
        for harness in ('claude', 'kiro'):
            if name.startswith(harness):
                return harness
        pid = _read_proc_stat_fields(proc_dir)[1]
    return None


def _read_proc_cmdline(proc_dir):
    try:
        with open(os.path.join(proc_dir, 'cmdline'), 'rb') as f:
            data = f.read(MAX_CMDLINE_BYTES)
    except OSError:
        return []
    return [arg.decode('utf-8', 'replace') for arg in data.split(b'\0')]


def _read_proc_stat_fields(proc_dir):
    # Returns the fields of /proc/<pid>/stat after the command name, i.e.
    # starting at field 3, padded with None to at least 20 entries. The
    # command name in field 2 may contain spaces, so parse after its closing
    # parenthesis: "<pid> (<comm>) <state> <ppid> ... <starttime> ...".
    fields = []
    try:
        with open(os.path.join(proc_dir, 'stat'), 'rb') as f:
            data = f.read(4096)
        if b')' in data:
            fields = [
                int(v) if v.isdigit() else None
                for v in data.rsplit(b')', 1)[1].split()
            ]
    except OSError:
        pass
    return fields + [None] * (20 - len(fields))


def _process_start_time(pid, proc_root):
    # Start time of a process in seconds since the epoch: field 22 of
    # /proc/<pid>/stat is clock ticks after boot, /proc/stat has the boot
    # time ("btime").
    try:
        ticks = _read_proc_stat_fields(os.path.join(proc_root, str(pid)))[19]
        with open(os.path.join(proc_root, 'stat'), 'rb') as f:
            for line in f.read(65536).splitlines():
                if line.startswith(b'btime '):
                    return int(line.split()[1]) + ticks / _clock_ticks()
    except (OSError, TypeError, ValueError, IndexError):
        pass
    return None


def _clock_ticks():
    try:
        return os.sysconf('SC_CLK_TCK')
    except (AttributeError, ValueError, OSError):
        return 100


def _model_from_kiro_settings(kiro_home):
    # Configured default only; used when the session has no model recorded.
    settings = _load_json_file(os.path.join(kiro_home, 'settings', 'cli.json'))
    return _get_str(settings, 'chat.defaultModel')


# Helpers


def _read_tail_lines(path, max_bytes):
    with open(path, 'rb') as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        start = max(0, size - max_bytes)
        f.seek(start)
        data = f.read(max_bytes)
    lines = data.splitlines()
    if start > 0 and lines:
        # The first line is most likely partial.
        lines = lines[1:]
    return lines


def _file_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _load_json_file(path):
    try:
        if os.path.getsize(path) > MAX_JSON_FILE_BYTES:
            return {}
        with open(path, 'rb') as f:
            data = json.loads(f.read())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _loads_dict(line):
    try:
        data = json.loads(line)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _get_str(data, *keys):
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data if isinstance(data, str) else None
