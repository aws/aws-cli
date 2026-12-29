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
"""Hermetic per-test sandbox: directories, environment and guards.

Every CLI subprocess the adversarial suites start runs in an environment
built here from scratch (never ``os.environ.copy()``):

* HOME, TMPDIR, the config/credentials/boto files and the working
  directory live under ``<root>/fs`` (the *observed* tree; its before/after
  snapshot gives ``RunResult.files_written``).
* ``<root>/harness`` holds harness plumbing the CLI must not care about:
  the stub-bin directory (first on PATH; every stub records its argv), the
  ``sitecustomize.py`` guard put on PYTHONPATH, and per-run guard logs.
* The guard is a :func:`sys.addaudithook` hook loaded into every Python
  process started from the sandbox.  It refuses socket connects and name
  lookups for anything but 127.0.0.1/::1/localhost, refuses writes outside
  the sandbox root and execs of dangerous tools outside the stub-bin
  directory, and logs every such attempt plus every exec as JSON lines.
  A frozen (PyInstaller) binary ignores PYTHONPATH, so there the guard is
  absent: ``RunResult.guard_active`` is False and hermeticity rests on the
  proxy and the scrubbed environment alone.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

#: Fake credentials.  The secret doubles as the leak sentinel (H5): it is
#: never legitimately sent on the wire (SigV4 only uses a derived key), so
#: it must never appear in any output, file or request.
FAKE_ACCESS_KEY = 'AKIAADVERSARIALFAKE1'
FAKE_SECRET_KEY = 'advFakeSecretSentinel7f3c9a1e5b2d4f60QzX'
DEFAULT_REGION = 'us-east-1'

#: Tools the CLI (or its customizations) may exec.  Each gets a recording
#: stub in the stub-bin directory, which comes first on PATH.
STUB_NAMES = (
    'browser',
    'chromium',
    'docker',
    'firefox',
    'git',
    'gnome-open',
    'google-chrome',
    'kubectl',
    'node',
    'npm',
    'npx',
    'open',
    'pip',
    'pip3',
    'scp',
    'sensible-browser',
    'session-manager-plugin',
    'sftp',
    'ssh',
    'twine',
    'x-www-browser',
    'xdg-open',
)

#: Variables every run gets, before suite overrides.
PINNED_ENV = {
    'TZ': 'UTC',
    'LC_ALL': 'C.UTF-8',
    'LANG': 'C.UTF-8',
    'PYTHONHASHSEED': '0',
    'PYTHONDONTWRITEBYTECODE': '1',
    'PYTHONNOUSERSITE': '1',
    'COLUMNS': '120',
    'LINES': '40',
    'TERM': 'dumb',
    'AWS_PAGER': '',
    'AWS_MAX_ATTEMPTS': '1',
    'AWS_CLI_SESSION_ID_DISABLED': 'true',
    'AWS_EC2_METADATA_DISABLED': 'true',
    'AWS_DEFAULT_REGION': DEFAULT_REGION,
    'AWS_ACCESS_KEY_ID': FAKE_ACCESS_KEY,
    'AWS_SECRET_ACCESS_KEY': FAKE_SECRET_KEY,
    'NO_PROXY': '',
    'no_proxy': '',
}

#: Default config file: the S3 transfer client is pinned (critique #22:
#: ``auto`` depends on the host and a cross-process lock).  Suites that
#: test the CRT client write their own config.
DEFAULT_CONFIG = '[default]\ns3 =\n  preferred_transfer_client = classic\n'

_TREE_CONTENT_LIMIT = 8 * 1024 * 1024

GUARD_SOURCE = r'''
# Installed by tests/adversarial/harness/sandbox.py.  Do not edit by hand.
import os
import sys


def _adv_install_guard():
    log_path = os.environ.get('ADVGUARD_LOG')
    if not log_path:
        return
    import atexit
    import ipaddress
    import json
    import socket
    import threading

    root = os.path.realpath(os.environ.get('ADVGUARD_ROOT', '/nonexistent'))
    stub_dir = os.path.realpath(os.environ.get('ADVGUARD_STUBS', root))
    dangerous = set(
        filter(None, os.environ.get('ADVGUARD_DANGEROUS', '').split(','))
    )
    allowed_hosts = {'127.0.0.1', '::1', 'localhost', '::ffff:127.0.0.1'}
    allowed_write_prefixes = ('/dev/', '/proc/self/fd/')
    fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    tls = threading.local()

    def emit(record):
        record['pid'] = os.getpid()
        try:
            line = json.dumps(record, default=repr) + '\n'
            os.write(fd, line.encode('utf-8', 'replace'))
        except Exception:
            pass

    def text(value):
        if isinstance(value, bytes):
            return value.decode('utf-8', 'replace')
        return str(value)

    def host_allowed(host):
        if not isinstance(host, (str, bytes)):
            return True
        return text(host).strip('[]').lower() in allowed_hosts

    def is_ip_literal(host):
        try:
            ipaddress.ip_address(text(host).strip('[]'))
        except ValueError:
            return False
        return True

    def on_connect(args):
        address = args[1]
        if not isinstance(address, tuple) or not address:
            return
        if host_allowed(address[0]):
            return
        emit({
            'event': 'blocked_connect',
            'address': [text(part) for part in address[:2]],
        })
        raise ConnectionRefusedError(
            111,
            'adversarial network guard refused a connection to '
            f'{text(address[0])}',
        )

    def on_resolve(args):
        host = args[0] if args else None
        if host is None or host_allowed(host) or is_ip_literal(host):
            return
        emit({'event': 'blocked_resolve', 'host': text(host)})
        raise socket.gaierror(
            socket.EAI_NONAME,
            f'adversarial network guard refused to resolve {text(host)}',
        )

    def check_path(op, path):
        if path is None or isinstance(path, int):
            return
        try:
            name = os.fsdecode(path)
        except TypeError:
            return
        if name in ('', ':memory:') or name.startswith('file::memory:'):
            return
        absolute = os.path.realpath(os.path.abspath(name))
        if absolute == root or absolute.startswith(root + os.sep):
            return
        if absolute.startswith(allowed_write_prefixes):
            return
        emit({'event': 'outside_write', 'op': op, 'path': absolute})
        raise PermissionError(
            13, f'adversarial guard refused {op} outside the sandbox',
            absolute,
        )

    def on_open(args):
        path, mode, flags = (list(args) + [None, None, None])[:3]
        writing = isinstance(mode, str) and any(c in mode for c in 'wax+')
        write_flags = (
            os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
        )
        if isinstance(flags, int) and flags & write_flags:
            writing = True
        if writing:
            check_path('open', path)

    def on_sqlite_connect(args):
        # sqlite3.connect always opens read-write, so the event cannot
        # tell a read from a write.  The completion index shipped inside
        # the awscli package (awscli/data/ac.index) is only ever read at
        # run time (autocomplete/db.py sets journal_mode=OFF for that
        # reason); allow exactly that file and check every other path.
        path = args[0] if args else None
        module = sys.modules.get('awscli')
        if module is not None and isinstance(path, (str, bytes)):
            package = os.path.dirname(os.path.realpath(module.__file__))
            shipped = os.path.join(package, 'data', 'ac.index')
            target = os.path.realpath(os.path.abspath(os.fsdecode(path)))
            if target == shipped and os.path.isfile(target):
                return
        check_path('sqlite3.connect', path)

    def path_checker(op, *indexes):
        def check(args):
            for index in indexes:
                if index < len(args):
                    check_path(op, args[index])
        return check

    def record_exec(kind, executable, argv):
        argv = [text(a) for a in (argv or [])] if not isinstance(
            argv, (str, bytes)
        ) else [text(argv)]
        program = text(executable) if executable else (
            argv[0] if argv else ''
        )
        emit({'event': 'exec', 'kind': kind, 'program': program,
              'argv': argv})
        name = os.path.basename(program)
        if name in dangerous and os.sep in program:
            resolved = os.path.realpath(program)
            if os.path.dirname(resolved) != stub_dir:
                emit({'event': 'blocked_exec', 'program': resolved})
                raise PermissionError(
                    13, f'adversarial guard refused to exec {resolved}'
                )

    def on_popen(args):
        executable, argv = args[0], args[1]
        record_exec('subprocess.Popen', executable, argv)

    def on_os_exec(args):
        record_exec('os.exec', args[0], args[1] if len(args) > 1 else None)

    def on_spawn(args):
        record_exec('os.spawn', args[1], args[2] if len(args) > 2 else None)

    def on_posix_spawn(args):
        record_exec('os.posix_spawn', args[0], args[1])

    def on_system(args):
        record_exec('os.system', '/bin/sh', ['/bin/sh', '-c', args[0]])

    def on_browser(args):
        emit({'event': 'exec', 'kind': 'webbrowser.open', 'program':
              'webbrowser', 'argv': ['webbrowser', text(args[0])]})

    handlers = {
        'socket.connect': on_connect,
        'socket.sendto': on_connect,
        'socket.sendmsg': on_connect,
        'socket.getaddrinfo': on_resolve,
        'socket.gethostbyname': on_resolve,
        'socket.gethostbyname_ex': on_resolve,
        'open': on_open,
        'os.mkdir': path_checker('mkdir', 0),
        'os.rename': path_checker('rename', 0, 1),
        'os.remove': path_checker('remove', 0),
        'os.rmdir': path_checker('rmdir', 0),
        'os.symlink': path_checker('symlink', 1),
        'os.link': path_checker('link', 1),
        'os.chmod': path_checker('chmod', 0),
        'os.chown': path_checker('chown', 0),
        'os.truncate': path_checker('truncate', 0),
        'os.utime': path_checker('utime', 0),
        'sqlite3.connect': on_sqlite_connect,
        'subprocess.Popen': on_popen,
        'os.exec': on_os_exec,
        'os.spawn': on_spawn,
        'os.posix_spawn': on_posix_spawn,
        'os.system': on_system,
        'webbrowser.open': on_browser,
    }

    def hook(event, args):
        handler = handlers.get(event)
        if handler is None or getattr(tls, 'busy', False):
            return
        tls.busy = True
        try:
            handler(args)
        finally:
            tls.busy = False

    def final():
        module = sys.modules.get('awscli')
        emit({'event': 'awscli', 'file': getattr(module, '__file__', None)})

    emit({'event': 'guard_active', 'executable': sys.executable})
    atexit.register(final)
    sys.addaudithook(hook)


_adv_install_guard()
del _adv_install_guard
'''

_STUB_SOURCE = '''#!/bin/sh
# Recording stub installed by tests/adversarial/harness/sandbox.py.
{
  printf '%s' "$(basename "$0")"
  for arg in "$@"; do printf '\\t%s' "$arg"; done
  printf '\\n'
} >> "${ADVGUARD_STUB_LOG:-/dev/null}" 2>/dev/null
exit "${ADVGUARD_STUB_RC:-0}"
'''


@dataclass(frozen=True)
class FileEntry:
    """One entry of a tree snapshot."""

    kind: str  # 'file' | 'dir' | 'symlink' | 'unreadable'
    mode: int
    size: int
    digest: str


@dataclass(frozen=True)
class GuardLog:
    """What the guard and the stubs recorded for one run."""

    guard_active: bool
    blocked_connects: tuple[dict, ...]
    outside_writes: tuple[dict, ...]
    execs: tuple[dict, ...]
    awscli_file: str | None
    raw: tuple[dict, ...]


class Sandbox:
    """A per-test hermetic directory tree and environment factory.

    Layout under ``root``::

        fs/home        HOME (and USERPROFILE / XDG_* dirs)
        fs/tmp         TMPDIR / TMP / TEMP
        fs/work        the CLI's working directory
        fs/aws/config, fs/aws/credentials, fs/aws/boto
        harness/bin    recording stubs, first on PATH
        harness/guard  sitecustomize.py (PYTHONPATH)
        harness/logs   per-run guard and stub logs
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        self.fs = self.root / 'fs'
        self.home = self.fs / 'home'
        self.tmp = self.fs / 'tmp'
        self.work = self.fs / 'work'
        self.aws_dir = self.fs / 'aws'
        self.harness = self.root / 'harness'
        self.stub_bin = self.harness / 'bin'
        self.guard_dir = self.harness / 'guard'
        self.logs = self.harness / 'logs'
        for directory in (
            self.home,
            self.tmp,
            self.work,
            self.aws_dir,
            self.stub_bin,
            self.guard_dir,
            self.logs,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        self.config.write_text(DEFAULT_CONFIG, encoding='utf-8')
        self.credentials.write_text('', encoding='utf-8')
        self.boto.write_text('', encoding='utf-8')
        (self.guard_dir / 'sitecustomize.py').write_text(
            GUARD_SOURCE, encoding='utf-8'
        )
        for name in STUB_NAMES:
            stub = self.stub_bin / name
            stub.write_text(_STUB_SOURCE, encoding='utf-8')
            stub.chmod(0o755)
        self._run_index = 0

    # -- files --------------------------------------------------------
    @property
    def config(self) -> Path:
        return self.aws_dir / 'config'

    @property
    def credentials(self) -> Path:
        return self.aws_dir / 'credentials'

    @property
    def boto(self) -> Path:
        return self.aws_dir / 'boto'

    def write(
        self, relative: str, content: str | bytes, *, mode: int | None = None
    ) -> Path:
        """Write a file under ``fs/`` (creating parents); returns its path.

        Large or binary mutation payloads go through here and are passed
        to the CLI as ``file://`` / ``fileb://`` paths.
        """
        path = self.fs / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode('utf-8') if isinstance(content, str) else content
        path.write_bytes(data)
        if mode is not None:
            path.chmod(mode)
        return path

    def write_config(self, text: str) -> Path:
        self.config.write_text(text, encoding='utf-8')
        return self.config

    def write_credentials(self, text: str) -> Path:
        self.credentials.write_text(text, encoding='utf-8')
        return self.credentials

    # -- environment --------------------------------------------------
    def next_run_logs(self) -> tuple[Path, Path]:
        self._run_index += 1
        guard = self.logs / f'guard-{self._run_index}.jsonl'
        stubs = self.logs / f'stubs-{self._run_index}.log'
        for path in (guard, stubs):
            path.write_bytes(b'')
        return guard, stubs

    def env(
        self,
        *,
        proxy_url: str | None,
        ca_bundle: str | None,
        guard_log: Path,
        stub_log: Path,
        command_dir: str | None = None,
        overrides: Mapping[str, str | None] | None = None,
    ) -> dict[str, str]:
        """The child environment, built from scratch.

        ``overrides`` layer on top; a value of None removes the variable
        (e.g. ``{'AWS_ACCESS_KEY_ID': None}`` for a no-credentials case).
        """
        path_entries = [str(self.stub_bin)]
        if command_dir:
            path_entries.append(command_dir)
        path_entries.extend(['/usr/bin', '/bin'])
        env = dict(PINNED_ENV)
        env.update(
            PATH=os.pathsep.join(path_entries),
            HOME=str(self.home),
            TMPDIR=str(self.tmp),
            TMP=str(self.tmp),
            TEMP=str(self.tmp),
            XDG_CONFIG_HOME=str(self.home / '.config'),
            XDG_CACHE_HOME=str(self.home / '.cache'),
            XDG_DATA_HOME=str(self.home / '.local' / 'share'),
            AWS_CONFIG_FILE=str(self.config),
            AWS_SHARED_CREDENTIALS_FILE=str(self.credentials),
            BOTO_CONFIG=str(self.boto),
            BROWSER=str(self.stub_bin / 'browser'),
            PYTHONPATH=str(self.guard_dir),
            ADVGUARD_LOG=str(guard_log),
            ADVGUARD_STUB_LOG=str(stub_log),
            ADVGUARD_ROOT=str(self.root),
            ADVGUARD_STUBS=str(self.stub_bin),
            ADVGUARD_DANGEROUS=','.join(STUB_NAMES),
        )
        if sys.platform == 'win32':
            env['USERPROFILE'] = str(self.home)
            env['SYSTEMROOT'] = os.environ.get('SYSTEMROOT', r'C:\Windows')
        if proxy_url:
            for name in (
                'HTTPS_PROXY',
                'HTTP_PROXY',
                'https_proxy',
                'http_proxy',
            ):
                env[name] = proxy_url
        if ca_bundle:
            env['AWS_CA_BUNDLE'] = ca_bundle
        for key, value in (overrides or {}).items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = str(value)
        return env

    # -- observation --------------------------------------------------
    def snapshot(self) -> dict[str, FileEntry]:
        """Every entry under ``fs/`` keyed by its relative POSIX path."""
        tree: dict[str, FileEntry] = {}
        pending = [self.fs]
        while pending:
            directory = pending.pop()
            try:
                children = sorted(directory.iterdir())
            except OSError:
                continue
            for path in children:
                relative = path.relative_to(self.fs).as_posix()
                tree[relative] = _entry(path, pending)
        return dict(sorted(tree.items()))

    def changes(
        self, before: Mapping[str, FileEntry], after: Mapping[str, FileEntry]
    ) -> dict[str, FileEntry | None]:
        """Entries created or changed (new entry) or removed (None)."""
        changed: dict[str, FileEntry | None] = {
            path: entry
            for path, entry in after.items()
            if before.get(path) != entry
        }
        changed.update({path: None for path in before if path not in after})
        return dict(sorted(changed.items()))

    def read_guard_log(self, guard_log: Path, stub_log: Path) -> GuardLog:
        records: list[dict] = []
        try:
            lines = guard_log.read_text('utf-8', 'replace').splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                records.append(json.loads(line))
            except ValueError:
                continue
        execs = [r for r in records if r.get('event') == 'exec']
        try:
            stub_lines = stub_log.read_text('utf-8', 'replace').splitlines()
        except OSError:
            stub_lines = []
        for line in stub_lines:
            parts = line.split('\t')
            execs.append(
                {
                    'event': 'exec',
                    'kind': 'stub',
                    'program': parts[0],
                    'argv': parts,
                }
            )
        blocked = [
            r
            for r in records
            if r.get('event') in ('blocked_connect', 'blocked_resolve')
        ]
        outside = [r for r in records if r.get('event') == 'outside_write']
        awscli_files = [
            r.get('file') for r in records if r.get('event') == 'awscli'
        ]
        return GuardLog(
            guard_active=any(
                r.get('event') == 'guard_active' for r in records
            ),
            blocked_connects=tuple(blocked),
            outside_writes=tuple(outside),
            execs=tuple(execs),
            awscli_file=next((f for f in awscli_files if f), None),
            raw=tuple(records),
        )


def _entry(path: Path, pending: list[Path]) -> FileEntry:
    try:
        info = path.lstat()
    except OSError:
        return FileEntry('unreadable', 0, 0, '')
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISLNK(info.st_mode):
        target = os.readlink(path)
        return FileEntry('symlink', mode, 0, target)
    if stat.S_ISDIR(info.st_mode):
        if os.access(path, os.R_OK | os.X_OK):
            pending.append(path)
            return FileEntry('dir', mode, 0, '')
        return FileEntry('unreadable', mode, 0, '')
    if not stat.S_ISREG(info.st_mode):
        return FileEntry('special', mode, 0, '')
    if info.st_size > _TREE_CONTENT_LIMIT:
        # Too big to hash on every run: size and mtime stand in.
        return FileEntry(
            'file', mode, info.st_size, f'mtime:{info.st_mtime_ns}'
        )
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return FileEntry('unreadable', mode, info.st_size, '')
    return FileEntry('file', mode, info.st_size, digest)
