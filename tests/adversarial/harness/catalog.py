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
"""The one canonical command catalog (fuzzing, API surface, ledger).

Definition of what is included (critique #4): every entry reachable from
``create_clidriver()``'s top-level command table, recursively through
``subcommand_table``/command tables, *including* hidden (``_UNDOCUMENTED``)
commands and arguments, deprecated operations, waiters, lazy commands
(resolved) and customizations.  Argument tables are taken after the
``before-building-argument-table-parser.<lineage>`` event is emitted with
``args=[]`` so call-time arguments (ecs express gateway, emr, ...) are in.
Aliases from ``~/.aws/cli/alias`` are not (the build HOME is empty).

The walk runs in hermetic subprocesses (fresh HOME, empty config files,
network guard), one fresh driver per top-level command, in parallel.  The
result is sorted, written as JSON to the cache keyed by a hash of every
``awscli/**/*.py`` file, the botocore data tree (path/size/mtime), the lock
files, this harness and the Python version.

Library API::

    cat = load_catalog()
    for op in cat.iter_operations(services={'ec2'}): ...
    cat.get('ec2 describe-instances').arg('instance-ids').type

CLI::

    python -m tests.adversarial.harness.catalog --dump PATH [--rebuild]
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tests.adversarial.harness import REPO_ROOT
from tests.adversarial.harness.sandbox import Sandbox
from tests.adversarial.harness.wire import ServiceInfo

SCHEMA_VERSION = 1
_WORKER = Path(__file__).with_name('_catalog_worker.py')
_HARNESS_SOURCES = (Path(__file__), _WORKER)

#: Commands that must never run with a *valid* baseline outside stubs:
#: they exec tools, open browsers, start local servers, self-update or
#: write outside the CLI's own files.  Suites skip them for generic
#: baseline fuzzing and cover them with dedicated, stubbed tests only.
#: Every entry is verified to exist by ``verify_denylist`` (self-check).
DENYLIST: dict[str, str] = {
    'amplifygen3': 'spawns node/npm/docker/git, starts dev servers',
    'cli-dev wizard-dev': 'interactive wizard development command',
    'codeartifact login': 'writes ~/.npmrc/~/.pypirc and runs npm/pip/twine',
    'configure agent-toolkit': 'detects and rewrites AI agent configs',
    'configure mfa-login': 'interactive MFA prompt',
    'configure sso': 'interactive wizard, opens a browser',
    'configure sso-session': 'interactive wizard',
    'configure wizard': 'interactive wizard',
    'deploy install': 'installs the CodeDeploy agent on this host',
    'deploy uninstall': 'uninstalls the CodeDeploy agent from this host',
    'ec2-instance-connect open-tunnel': 'opens a local listening tunnel',
    'ec2-instance-connect ssh': 'execs ssh',
    'ecs execute-command': 'execs session-manager-plugin',
    'eks update-kubeconfig': 'rewrites ~/.kube/config',
    'emr get': 'execs scp',
    'emr put': 'execs scp',
    'emr socks': 'execs ssh with a SOCKS listener',
    'emr ssh': 'execs ssh',
    'history': 'reads/writes the local history database',
    'lightsail push-container-image': 'execs docker',
    'login': 'opens a browser and a localhost callback server',
    'logout': 'removes cached login tokens',
    'signup': 'opens a browser for account signup',
    'sso login': 'opens a browser / device authorization polling',
    'sso logout': 'removes the SSO token cache',
    'ssm start-session': 'execs session-manager-plugin',
    'update': 'self-update of the installation',
}


@dataclass(frozen=True)
class ArgSpec:
    name: str
    cli_name: str
    type: str
    cls: str
    source: str  # 'model' | 'customization'
    required: bool = False
    nargs: str | None = None
    positional: bool = False
    choices: tuple[str, ...] | None = None
    default: Any = None
    hidden: bool = False
    group: str | None = None
    action: str | None = None
    dest: str | None = None
    member: str | None = None  # input-shape member (serialized name)
    shape_name: str | None = None
    shape_type: str | None = None
    enum: tuple[str, ...] | None = None
    location: str | None = None  # uri|querystring|header|headers|body|payload
    wire_name: str | None = None
    shorthand: bool = False  # structure/list/map arg accepts shorthand
    no_paramfile: bool = False
    doc_required: bool = False  # hidden alias documented as required

    @classmethod
    def from_record(cls, record: dict) -> ArgSpec:
        shape = record.get('shape') or {}
        choices = record.get('choices')
        enum = shape.get('enum')
        return cls(
            name=record['name'],
            cli_name=str(record.get('cli_name') or ''),
            type=str(record.get('type') or ''),
            cls=record.get('class', ''),
            source=record.get('source', 'customization'),
            required=bool(record.get('required', False)),
            nargs=record.get('nargs'),
            positional=bool(record.get('positional', False)),
            choices=tuple(choices) if choices is not None else None,
            default=record.get('default'),
            hidden=bool(record.get('hidden', False)),
            group=record.get('group'),
            action=record.get('action'),
            dest=record.get('dest'),
            member=record.get('member'),
            shape_name=shape.get('name'),
            shape_type=shape.get('type'),
            enum=tuple(enum) if enum is not None else None,
            location=record.get('location'),
            wire_name=record.get('wire_name'),
            shorthand=bool(record.get('shorthand', False)),
            no_paramfile=bool(record.get('no_paramfile', False)),
            doc_required=bool(record.get('doc_required', False)),
        )

    @property
    def is_boolean_flag(self) -> bool:
        return self.action in ('store_true', 'store_false') or (
            self.type == 'boolean' and self.nargs is None
        )


@dataclass(frozen=True)
class CommandSpec:
    path: str
    kind: str  # service|operation|waiter|wait|custom|other|error
    origin: str  # model|customization|unknown
    cls: str = ''
    module: str = ''
    service: str | None = None
    protocol: str | None = None
    api: str | None = None
    hidden: bool = False
    deprecated: bool = False
    lazy: bool = False
    paginated: bool = False
    streaming: tuple[str, ...] = ()
    args: tuple[ArgSpec, ...] = ()
    children: tuple[str, ...] = ()
    error: str | None = None
    _by_name: dict = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_record(cls, record: dict) -> CommandSpec:
        args = tuple(ArgSpec.from_record(a) for a in record.get('args', ()))
        return cls(
            path=record['path'],
            kind=record['kind'],
            origin=record.get('origin', 'unknown'),
            cls=record.get('class', ''),
            module=record.get('module', ''),
            service=record.get('service'),
            protocol=record.get('protocol'),
            api=record.get('api'),
            hidden=bool(record.get('hidden', False)),
            deprecated=bool(record.get('deprecated', False)),
            lazy=bool(record.get('lazy', False)),
            paginated=bool(record.get('paginated', False)),
            streaming=tuple(record.get('streaming', ())),
            args=args,
            children=tuple(record.get('children', ())),
            error=record.get('error'),
            _by_name={a.name: a for a in args},
        )

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self.path.split(' '))

    @property
    def top(self) -> str:
        return self.names[0]

    @property
    def argv(self) -> list[str]:
        """The command words (``['ec2', 'describe-instances']``)."""
        return list(self.names)

    def arg(self, name: str) -> ArgSpec:
        return self._by_name[name.removeprefix('--')]

    def has_arg(self, name: str) -> bool:
        return name.removeprefix('--') in self._by_name

    @property
    def required_args(self) -> tuple[ArgSpec, ...]:
        return tuple(a for a in self.args if a.required)

    @property
    def denylisted(self) -> bool:
        return is_denylisted(self.path)

    @property
    def is_leaf(self) -> bool:
        return not self.children


class Catalog:
    def __init__(self, data: dict) -> None:
        self.key: str = data['key']
        self.python: str = data['python']
        self.build_seconds: float = data.get('build_seconds', 0.0)
        self.commands: dict[str, CommandSpec] = {
            r['path']: CommandSpec.from_record(r) for r in data['commands']
        }
        self.global_args: tuple[ArgSpec, ...] = tuple(
            ArgSpec.from_record(a) for a in data['globals']
        )
        self.service_index: dict[str, ServiceInfo] = {
            s['name']: ServiceInfo(
                name=s['name'],
                endpoint_prefix=s['endpoint_prefix'],
                signing_name=s['signing_name'],
                protocol=s['protocol'],
                target_prefix=s.get('target_prefix'),
            )
            for s in data['services']
        }
        self.services_raw: dict[str, dict] = {
            s['name']: s for s in data['services']
        }
        self.command_to_service: dict[str, str] = {
            spec.top: spec.service
            for spec in self.commands.values()
            if spec.kind == 'service' and spec.service
        }
        self.loaded_from_cache: bool = data.get('_from_cache', False)

    def __len__(self) -> int:
        return len(self.commands)

    def get(self, path: str | Iterable[str]) -> CommandSpec:
        key = path if isinstance(path, str) else ' '.join(path)
        return self.commands[key]

    def iter_commands(
        self,
        kinds: Iterable[str] | None = None,
        *,
        services: Iterable[str] | None = None,
        include_hidden: bool = True,
        include_denylisted: bool = True,
    ) -> Iterator[CommandSpec]:
        """Every command in sorted path order, optionally filtered.

        ``services`` matches either the botocore service name or the
        top-level command name.
        """
        kinds = set(kinds) if kinds is not None else None
        services = set(services) if services is not None else None
        for path in sorted(self.commands):
            spec = self.commands[path]
            if kinds is not None and spec.kind not in kinds:
                continue
            if services is not None and not (
                spec.top in services or (spec.service in services)
            ):
                continue
            if not include_hidden and spec.hidden:
                continue
            if not include_denylisted and spec.denylisted:
                continue
            yield spec

    def iter_operations(self, **filters: Any) -> Iterator[CommandSpec]:
        """Model-backed leaf commands (operations and waiter states)."""
        return self.iter_commands(('operation', 'waiter'), **filters)

    def iter_custom(self, **filters: Any) -> Iterator[CommandSpec]:
        """Customization commands (BasicCommand subclasses and others)."""
        return self.iter_commands(('custom', 'wait', 'other'), **filters)

    def protocols(self) -> dict[str, list[CommandSpec]]:
        result: dict[str, list[CommandSpec]] = {}
        for spec in self.iter_operations():
            result.setdefault(spec.protocol or '?', []).append(spec)
        return result

    def errors(self) -> list[CommandSpec]:
        return [c for c in self.commands.values() if c.kind == 'error']


def is_denylisted(path: str) -> bool:
    words = path.split(' ')
    return any(
        ' '.join(words[:length]) in DENYLIST
        for length in range(1, len(words) + 1)
    )


def verify_denylist(catalog: Catalog) -> list[str]:
    """Denylist entries that do not exist in the catalog (should be [])."""
    return sorted(p for p in DENYLIST if p not in catalog.commands)


# -- cache key ----------------------------------------------------------
#: Non-Python trees the CLI reads while building its command tree.  Their
#: files are stat-hashed into the cache key: the wizard specs, for
#: example, are listed with os.listdir to make ``<svc> wizard <name>``
#: subcommands, so adding one must invalidate the cached catalog.
DATA_DIRS = (
    'awscli/botocore/data',
    'awscli/data',
    'awscli/customizations/wizard/wizards',
)


def cache_key() -> str:
    digest = hashlib.sha256()
    digest.update(f'schema={SCHEMA_VERSION}\n'.encode())
    digest.update(f'python={sys.version}\n'.encode())
    digest.update(f'platform={sys.platform}\n'.encode())
    awscli_root = REPO_ROOT / 'awscli'
    for path in sorted(awscli_root.rglob('*.py')):
        digest.update(path.relative_to(REPO_ROOT).as_posix().encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    for directory in (REPO_ROOT / rel for rel in DATA_DIRS):
        for path in sorted(directory.rglob('*')):
            if path.is_file():
                info = path.stat()
                digest.update(
                    f'{path.relative_to(REPO_ROOT).as_posix()}:'
                    f'{info.st_size}:{info.st_mtime_ns}\n'.encode()
                )
    for path in sorted(REPO_ROOT.glob('requirements*.txt')):
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    for path in _HARNESS_SOURCES:
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:24]


def cache_dir() -> Path:
    override = os.environ.get('ADV_CATALOG_CACHE')
    if override:
        return Path(override)
    return REPO_ROOT / '.pytest_cache' / 'adversarial'


# -- build ----------------------------------------------------------------
def _top_level_names(python: str, env: dict[str, str]) -> list[str]:
    code = (
        'import json\n'
        'from awscli.clidriver import create_clidriver\n'
        'print(json.dumps(sorted(create_clidriver()._get_command_table())))\n'
    )
    out = subprocess.run(
        [python, '-c', code],
        env=env,
        capture_output=True,
        check=True,
        timeout=300,
        cwd=env['HOME'],
    )
    return json.loads(out.stdout)


def build_catalog(
    workers: int | None = None,
    *,
    source_root: Path | None = None,
    only: Iterable[str] | None = None,
) -> dict:
    """Walk the CLI in hermetic subprocesses; returns the raw catalog.

    ``source_root`` walks another source tree (e.g. a ``git archive`` of a
    base ref for ``scripts/surface/compare.py``) instead of the installed
    one; it is put first on PYTHONPATH and the worker refuses to run if
    ``awscli`` resolves anywhere else.  ``only`` limits the walk to those
    top-level commands (the global argument table is always included).
    Neither is ever cached by ``load_raw``.
    """
    started = time.monotonic()
    python = sys.executable
    workers = workers or max(1, min(8, os.cpu_count() or 1))
    with tempfile.TemporaryDirectory(prefix='adv-catalog-') as tmp:
        sandbox = Sandbox(Path(tmp))
        guard, stubs = sandbox.next_run_logs()
        env = sandbox.env(
            proxy_url=None, ca_bundle=None, guard_log=guard, stub_log=stubs
        )
        env['HOME'] = str(sandbox.home)
        if source_root is not None:
            env['PYTHONPATH'] = os.pathsep.join(
                [str(source_root), env['PYTHONPATH']]
            )
            env['ADV_CATALOG_SOURCE_ROOT'] = str(source_root)
        names = _top_level_names(python, env)
        if only is not None:
            wanted = set(only)
            names = [name for name in names if name in wanted]
        chunks: list[list[str]] = [[] for _ in range(workers)]
        # Interleave so the big services spread over the workers.
        for index, name in enumerate(names):
            chunks[index % workers].append(name)
        chunks[0].insert(0, '')  # '' = the global argument table
        procs = [
            subprocess.Popen(
                [python, str(_WORKER), *chunk],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(sandbox.work),
            )
            for chunk in chunks
            if chunk
        ]
        commands: list[dict] = []
        services: list[dict] = []
        globals_: list[dict] = []
        failures = []
        for proc in procs:
            stdout, stderr = proc.communicate(timeout=900)
            if proc.returncode != 0:
                failures.append(stderr.decode('utf-8', 'replace')[-4000:])
                continue
            part = json.loads(stdout)
            commands.extend(part['commands'])
            services.extend(part['services'])
            globals_ = globals_ or part['globals']
        if failures:
            raise RuntimeError(
                'catalog worker failed:\n' + '\n---\n'.join(failures)
            )
        log = sandbox.read_guard_log(guard, stubs)
        if log.blocked_connects or log.outside_writes:
            raise RuntimeError(
                'catalog build tried to reach the network or write outside '
                f'its sandbox: {log.blocked_connects} {log.outside_writes}'
            )
    commands.sort(key=lambda r: r['path'])
    services.sort(key=lambda s: s['name'])
    return {
        'schema': SCHEMA_VERSION,
        'python': sys.version.split()[0],
        'commands': commands,
        'services': services,
        'globals': globals_,
        'build_seconds': round(time.monotonic() - started, 2),
    }


def _ignore_pytest_cache(directory: Path) -> None:
    """Keep ``.pytest_cache`` out of ``git status``.

    pytest writes ``.pytest_cache/.gitignore`` only when its own cache
    provider creates the directory; the CI scripts run with ``-p
    no:cacheprovider``, so the harness may be first and must write it.
    """
    cache_root = REPO_ROOT / '.pytest_cache'
    if cache_root not in (directory, *directory.parents):
        return
    ignore = cache_root / '.gitignore'
    if not ignore.exists():
        with contextlib.suppress(OSError):
            ignore.write_text(
                '# Created by pytest automatically.\n*\n', encoding='utf-8'
            )


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ignore_pytest_cache(path.parent)
    with open(path, 'a+') as handle:
        try:
            import fcntl
        except ImportError:  # pragma: no cover - Windows
            yield
            return
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def catalog_path(key: str | None = None) -> Path:
    return cache_dir() / f'catalog-{key or cache_key()}.json'


def load_raw(rebuild: bool = False) -> dict:
    key = cache_key()
    path = catalog_path(key)
    # One xdist worker builds; the others wait on the lock, then read.
    with _locked(cache_dir() / 'catalog.lock'):
        if path.exists() and not rebuild:
            data = json.loads(path.read_text('utf-8'))
            data['_from_cache'] = True
            return data
        data = build_catalog()
        data['key'] = key
        tmp = path.with_suffix(f'.tmp{os.getpid()}')
        tmp.write_text(
            json.dumps(data, sort_keys=True, separators=(',', ':')), 'utf-8'
        )
        os.replace(tmp, path)
        for stale in path.parent.glob('catalog-*.json'):
            if stale != path:
                with contextlib.suppress(OSError):
                    stale.unlink()
        return data


@functools.cache
def load_catalog() -> Catalog:
    """The catalog for the current tree (cached on disk and in memory)."""
    return Catalog(load_raw())


def dump(path: Path, data: dict) -> None:
    """Deterministic, human-diffable dump (no timing fields)."""
    stable = {k: v for k, v in data.items() if not k.startswith('_')}
    stable.pop('build_seconds', None)
    path.write_text(
        json.dumps(stable, sort_keys=True, indent=1) + '\n', 'utf-8'
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--dump', type=Path, help='write the catalog JSON')
    parser.add_argument('--rebuild', action='store_true')
    args = parser.parse_args(argv)
    started = time.monotonic()
    data = load_raw(rebuild=args.rebuild)
    catalog = Catalog(data)
    elapsed = time.monotonic() - started
    kinds: dict[str, int] = {}
    for spec in catalog.commands.values():
        kinds[spec.kind] = kinds.get(spec.kind, 0) + 1
    nargs = sum(len(c.args) for c in catalog.commands.values())
    print(
        f'catalog {catalog.key}: {len(catalog)} commands {kinds}, '
        f'{nargs} args, {len(catalog.service_index)} services; '
        f'build {data.get("build_seconds")}s, this call {elapsed:.2f}s '
        f'({"cache" if data.get("_from_cache") else "built"})'
    )
    missing = verify_denylist(catalog)
    if missing:
        print(f'denylist entries missing from the tree: {missing}')
    if args.dump:
        dump(args.dump, data)
        print(f'wrote {args.dump}')
    return 1 if missing else 0


if __name__ == '__main__':
    sys.exit(main())
