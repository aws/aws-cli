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
# lint: allow-file imports-at-top-unless-lazy -- conftest imports this plugin in every session; harness modules (localstub, catalog) load only when a fixture or hook needs them
"""pytest plugin of the adversarial suites: options, fixtures, ledger.

tests/adversarial/conftest.py imports the hooks and fixtures from here;
another rootdir can load it with ``-p tests.adversarial.harness.plugin``.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import random
import subprocess
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from tests.adversarial.harness import REPO_ROOT
from tests.adversarial.harness.ledger import (
    DEFAULT_LEDGER,
    Outcomes,
    ledger_suggestions,
    read_ledger,
    summary_lines,
    validate_signature,
)

TIERS = ('smoke', 'targeted', 'nightly')
SIGNATURE_PROPERTY = 'adv_signature'

#: Files whose change escalates --adv-since to every protocol sample.
CORE_FILES = (
    'awscli/argparser.py',
    'awscli/argprocess.py',
    'awscli/arguments.py',
    'awscli/clidriver.py',
    'awscli/errorhandler.py',
    'awscli/formatter.py',
    'awscli/handlers.py',
    'awscli/handlers_registry.py',
    'awscli/paramfile.py',
    'awscli/shorthand.py',
    'awscli/table.py',
    'awscli/text.py',
    'awscli/botocore/endpoint.py',
    'awscli/botocore/httpsession.py',
    'awscli/botocore/parsers.py',
    'awscli/botocore/serialize.py',
    'awscli/botocore/validate.py',
)

_OPTIONS_KEY = pytest.StashKey['AdvOptions']()
_OUTCOMES_KEY = pytest.StashKey[Outcomes]()
_SUMMARY_KEY = pytest.StashKey[Any]()


@dataclass(frozen=True)
class ChangedScope:
    """What ``--adv-since REF`` touched."""

    files: tuple[str, ...]
    services: frozenset[str]
    commands: frozenset[str]
    core: bool

    def touches(self, service: str | None, top: str | None = None) -> bool:
        return (
            self.core
            or (service is not None and service in self.services)
            or (top is not None and top in self.commands)
        )


@dataclass
class AdvOptions:
    """The ``--adv-*`` options, plus selection helpers for suites."""

    tier: str = 'smoke'
    seed: int | str = 0
    sample: int | None = None
    services: frozenset[str] | None = None
    since: str | None = None
    shard: tuple[int, int] | None = None
    gate: str = 'all'
    ledger_path: Path = DEFAULT_LEDGER
    probe: bool = True
    _scope: ChangedScope | None = field(default=None, repr=False)

    @property
    def scope(self) -> ChangedScope | None:
        """The ``--adv-since`` scope (None without the option)."""
        if self.since is None:
            return None
        if self._scope is None:
            self._scope = changed_scope(self.since)
        return self._scope

    def wants(self, service: str | None, top: str | None = None) -> bool:
        """Whether the service/top-level command is selected by
        ``--adv-services`` and ``--adv-since``."""
        if self.services is not None and not (
            service in self.services or top in self.services
        ):
            return False
        scope = self.scope
        if scope is not None and not scope.touches(service, top):
            return False
        return True

    def rng(self, label: str) -> random.Random:
        from tests.adversarial.harness.valuegen import rng_for

        return rng_for(self.seed, label)

    def sample_items(
        self,
        items: Sequence[Any],
        default: int,
        *,
        label: str,
        key: Callable[[Any], str] = str,
        group: Callable[[Any], str] | None = None,
        always: Callable[[Any], bool] | None = None,
    ) -> list[Any]:
        """A stable seeded sample of ``items`` for the current tier.

        nightly: everything.  smoke/targeted: ``--adv-sample`` (or
        ``default``) items picked with ``rng(label)``, at least one per
        ``group`` (e.g. per protocol), plus every item ``always`` keeps;
        with ``--adv-since`` the items in the changed scope are all kept
        and the sample fills the rest.  Result is sorted by ``key``.
        """
        ordered = sorted(items, key=key)
        if self.tier == 'nightly' and self.sample is None:
            return ordered
        size = self.sample if self.sample is not None else default
        rng = self.rng(f'sample:{label}')
        chosen: dict[str, Any] = {}
        if always is not None:
            for item in ordered:
                if always(item):
                    chosen[key(item)] = item
        if group is not None:
            groups: dict[str, list[Any]] = {}
            for item in ordered:
                groups.setdefault(group(item), []).append(item)
            for name in sorted(groups):
                pick = rng.choice(groups[name])
                chosen.setdefault(key(pick), pick)
        remaining = [i for i in ordered if key(i) not in chosen]
        need = max(0, size - len(chosen))
        if need and remaining:
            for item in rng.sample(remaining, min(need, len(remaining))):
                chosen[key(item)] = item
        return sorted(chosen.values(), key=key)


def changed_scope(ref: str) -> ChangedScope:
    """Map ``git diff REF...HEAD`` (+ the working tree) to services."""
    files: set[str] = set()
    for args in (
        ['git', 'diff', '--name-only', f'{ref}...HEAD'],
        ['git', 'diff', '--name-only', 'HEAD'],
        ['git', 'ls-files', '--others', '--exclude-standard'],
    ):
        out = subprocess.run(
            args, cwd=REPO_ROOT, capture_output=True, text=True, check=True
        )
        files.update(line for line in out.stdout.splitlines() if line)
    services: set[str] = set()
    modules: set[str] = set()
    core = False
    for name in sorted(files):
        parts = name.split('/')
        if name.startswith('awscli/botocore/data/'):
            if len(parts) > 4:
                services.add(parts[3])
            else:
                core = True  # endpoints.json, partitions.json, ...
        elif name.startswith('awscli/customizations/') and name.endswith(
            '.py'
        ):
            # A change anywhere in a customization package selects every
            # command whose class or argument classes live in it.
            package = parts[:3] if len(parts) > 3 else [name[:-3]]
            modules.add('.'.join(package).replace('/', '.'))
        elif name in CORE_FILES:
            core = True
    commands: set[str] = set()
    if modules:
        from tests.adversarial.harness.catalog import load_catalog

        catalog = load_catalog()
        for spec in catalog.commands.values():
            owners = [spec.module] + [
                a.cls.rsplit('.', 1)[0] for a in spec.args
            ]
            if any(
                owner == m or owner.startswith(m + '.')
                for owner in owners
                for m in modules
            ):
                commands.add(spec.top)
                if spec.service:
                    services.add(spec.service)
    return ChangedScope(
        files=tuple(sorted(files)),
        services=frozenset(services),
        commands=frozenset(commands),
        core=core,
    )


def adv_options(config: pytest.Config) -> AdvOptions:
    """The session's AdvOptions (usable in pytest_generate_tests)."""
    return config.stash[_OPTIONS_KEY]


def _parse_shard(value: str | None) -> tuple[int, int] | None:
    if not value:
        return None
    index, _, total = value.partition('/')
    shard = (int(index), int(total))
    if not (0 <= shard[0] < shard[1]):
        raise pytest.UsageError(f'--adv-shard {value}: need 0 <= i < n')
    return shard


def _parse_seed(value: str) -> int | str:
    try:
        return int(value)
    except ValueError:
        return value


# -- hooks ------------------------------------------------------------------
def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup('adversarial')
    group.addoption(
        '--adv-tier',
        choices=TIERS,
        default='smoke',
        help='adversarial tier (default smoke)',
    )
    group.addoption(
        '--adv-seed',
        default='0',
        help='global seed for case generation (default 0)',
    )
    group.addoption(
        '--adv-sample',
        type=int,
        default=None,
        help='sample size override for sampled suites',
    )
    group.addoption(
        '--adv-services',
        default=None,
        help='comma-separated services/top-level commands',
    )
    group.addoption(
        '--adv-since',
        default=None,
        metavar='REF',
        help='limit to services/customizations changed since '
        'REF (git diff REF...HEAD)',
    )
    group.addoption(
        '--adv-shard',
        default=None,
        metavar='I/N',
        help='run only shard I of N (0-based, by node id)',
    )
    group.addoption(
        '--adv-gate',
        choices=('all', 'new-only'),
        default='all',
        help='new-only: exit status depends only on NEW '
        'failures and stale ledger entries',
    )
    group.addoption(
        '--adv-ledger',
        default=str(DEFAULT_LEDGER),
        help='known-failure ledger path',
    )
    group.addoption(
        '--adv-no-probe',
        action='store_true',
        help='skip the startup proxy/editable-install probe',
    )


def pytest_configure(config: pytest.Config) -> None:
    for marker in (
        'adversarial: adversarial blackbox suites',
        'adv_signature(sig): stable case signature for the ledger',
        'adv_tiers(*tiers): run only in these --adv-tier values',
        'adv_input: input mutation suite',
        'adv_output: output/response suite',
        'adv_error: error response suite',
        'adv_network: network fault suite',
        'adv_env: environment/config suite',
        'adv_slow: slow adversarial case',
        'adv_inprocess: in-process (not blackbox) case',
    ):
        config.addinivalue_line('markers', marker)
    services = config.getoption('--adv-services', None)
    config.stash[_OPTIONS_KEY] = AdvOptions(
        tier=config.getoption('--adv-tier', 'smoke'),
        seed=_parse_seed(config.getoption('--adv-seed', '0')),
        sample=config.getoption('--adv-sample', None),
        services=(
            frozenset(s.strip() for s in services.split(',') if s.strip())
            if services
            else None
        ),
        since=config.getoption('--adv-since', None),
        shard=_parse_shard(config.getoption('--adv-shard', None)),
        gate=config.getoption('--adv-gate', 'all'),
        ledger_path=Path(config.getoption('--adv-ledger', DEFAULT_LEDGER)),
        probe=not config.getoption('--adv-no-probe', False),
    )
    if config.pluginmanager.has_plugin('adversarial-ledger-recorder'):
        return
    outcomes = Outcomes()
    config.stash[_OUTCOMES_KEY] = outcomes
    config.pluginmanager.register(
        _LedgerRecorder(outcomes), 'adversarial-ledger-recorder'
    )


def pytest_report_header(config: pytest.Config) -> list[str]:
    options = adv_options(config)
    from tests.adversarial.harness.runner import aws_command

    services = sorted(options.services) if options.services else None
    return [
        f'adversarial: tier={options.tier} seed={options.seed} '
        f'sample={options.sample} services={services} '
        f'since={options.since} shard={options.shard} gate={options.gate}',
        f'adversarial: command={" ".join(aws_command())}',
    ]


def pytest_sessionstart(session: pytest.Session) -> None:
    config = session.config
    if hasattr(config, 'workerinput'):
        return
    options = adv_options(config)
    _check_editable()
    if options.probe:
        _probe(config)


def _check_editable() -> None:
    import awscli

    location = Path(awscli.__file__).resolve()
    if REPO_ROOT not in location.parents:
        pytest.exit(
            f'awscli is imported from {location}, not from {REPO_ROOT}: '
            'install the worktree editable (pip install -e .)',
            returncode=3,
        )


def _probe(config: pytest.Config) -> None:
    """The proxy probe of tests/blackbox/conftest.py, in the sandbox.

    The CLI must route its traffic through the proxy, the guard must load
    and the CLI must import awscli from this worktree.
    """
    import tempfile

    from tests.adversarial.harness.runner import Reply, aws_command, run
    from tests.adversarial.harness.sandbox import Sandbox

    with tempfile.TemporaryDirectory(prefix='adv-probe-') as tmp:
        result = run(
            ['s3', 'ls'],
            sandbox=Sandbox(Path(tmp)),
            replies=Reply(
                {'Error': {'Code': 'AccessDenied', 'Message': 'probe'}},
                status=403,
            ),
            timeout=60,
        )
    problems = []
    if not result.raw_requests:
        problems.append('no request reached the proxy (HTTPS_PROXY ignored)')
    if result.blocked_connects:
        problems.append(f'blocked connects: {result.blocked_connects}')
    if os.environ.get('AWS_TEST_COMMAND') is None:
        if not result.guard_active:
            problems.append('the sitecustomize network guard did not load')
        elif (
            result.awscli_file
            and REPO_ROOT not in Path(result.awscli_file).resolve().parents
        ):
            problems.append(
                f'the CLI imported awscli from {result.awscli_file}, not '
                f'from {REPO_ROOT}'
            )
    if problems:
        pytest.exit(
            f'adversarial probe failed for {aws_command()}: '
            + '; '.join(problems)
            + '\n'
            + result.describe(),
            returncode=3,
        )


def pytest_collection_modifyitems(
    session: pytest.Session, config: pytest.Config, items: list[pytest.Item]
) -> None:
    options = adv_options(config)
    keep: list[pytest.Item] = []
    deselected: list[pytest.Item] = []
    for item in items:
        if not _is_adversarial(item):
            keep.append(item)
            continue
        item.add_marker(pytest.mark.adversarial)
        tiers = item.get_closest_marker('adv_tiers')
        if tiers is not None and options.tier not in tiers.args:
            deselected.append(item)
            continue
        if options.shard is not None:
            index, total = options.shard
            digest = hashlib.sha256(item.nodeid.encode()).digest()
            if int.from_bytes(digest[:4], 'big') % total != index:
                deselected.append(item)
                continue
        keep.append(item)
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = keep


def _is_adversarial(item: pytest.Item) -> bool:
    path = Path(str(item.path)).resolve()
    adversarial_root = Path(__file__).resolve().parents[1]
    return (
        adversarial_root in path.parents
        or item.get_closest_marker('adv_signature') is not None
    )


def signature_of(item: pytest.Item) -> str:
    for name, value in item.user_properties:
        if name == SIGNATURE_PROPERTY:
            return str(value)
    marker = item.get_closest_marker('adv_signature')
    if marker is not None and marker.args:
        return validate_signature(str(marker.args[0]))
    return item.nodeid


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: Any):
    report = yield
    if not any(n == SIGNATURE_PROPERTY for n, _ in report.user_properties):
        report.user_properties.append((SIGNATURE_PROPERTY, signature_of(item)))
    return report


class _LedgerRecorder:
    """Collects per-signature outcomes (controller side under xdist)."""

    def __init__(self, outcomes: Outcomes) -> None:
        self.outcomes = outcomes

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        signature = None
        for name, value in report.user_properties:
            if name == SIGNATURE_PROPERTY:
                signature = str(value)
        if signature is None:
            return
        if report.failed:
            self.outcomes.record(signature, report.nodeid, ok=False)
        elif report.when == 'call' and report.passed:
            self.outcomes.record(signature, report.nodeid, ok=True)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    config = session.config
    if hasattr(config, 'workerinput'):
        return
    options = adv_options(config)
    outcomes = config.stash[_OUTCOMES_KEY]
    try:
        entries = read_ledger(options.ledger_path)
    except ValueError as error:
        config.stash[_SUMMARY_KEY] = (None, [f'ledger error: {error}'])
        session.exitstatus = pytest.ExitCode.USAGE_ERROR
        return
    summary = outcomes.summarize(entries)
    lines = summary_lines(summary, entries, outcomes)
    if summary.new:
        lines.append('ledger lines for the new failures:')
        lines.append(ledger_suggestions(summary.new[:50]))
    config.stash[_SUMMARY_KEY] = (summary, lines)
    if options.gate == 'new-only' and exitstatus in (
        pytest.ExitCode.OK,
        pytest.ExitCode.TESTS_FAILED,
    ):
        session.exitstatus = (
            pytest.ExitCode.OK
            if summary.gate_ok
            else pytest.ExitCode.TESTS_FAILED
        )


def pytest_terminal_summary(
    terminalreporter: Any, exitstatus: int, config: pytest.Config
) -> None:
    if hasattr(config, 'workerinput'):
        return
    summary = config.stash.get(_SUMMARY_KEY, None)
    if summary is None:
        return
    terminalreporter.write_sep('=', 'adversarial ledger')
    for line in summary[1]:
        terminalreporter.write_line(line)


# -- fixtures ---------------------------------------------------------------
@pytest.fixture(scope='session')
def adv_opts(pytestconfig: pytest.Config) -> AdvOptions:
    """The session's :class:`AdvOptions`."""
    return adv_options(pytestconfig)


@pytest.fixture(scope='session')
def adv_catalog():
    """The canonical :class:`catalog.Catalog`."""
    from tests.adversarial.harness.catalog import load_catalog

    return load_catalog()


@pytest.fixture(scope='session')
def adv_proto():
    """The shared :class:`wire.WireProtocol` (hermetic model loader)."""
    from tests.adversarial.harness.runner import default_protocol

    return default_protocol()


@pytest.fixture
def adv_sandbox(tmp_path: Path):
    """A fresh :class:`sandbox.Sandbox` under the test's tmp_path."""
    from tests.adversarial.harness.sandbox import Sandbox

    return Sandbox(tmp_path / 'sandbox')


@pytest.fixture
def adv_signature(request: pytest.FixtureRequest) -> Callable[[str], str]:
    """Call with the case's stable signature to key it in the ledger."""

    def set_signature(signature: str) -> str:
        validate_signature(signature)
        props = request.node.user_properties
        props[:] = [p for p in props if p[0] != SIGNATURE_PROPERTY]
        props.append((SIGNATURE_PROPERTY, signature))
        return signature

    return set_signature


@pytest.fixture
def adv_rng(request: pytest.FixtureRequest, adv_opts: AdvOptions):
    """``random.Random`` seeded from (--adv-seed, node id)."""
    return adv_opts.rng(request.node.nodeid)


class AdvRunner:
    """The ``adv_run`` fixture: ``adv_run(argv, **run_kwargs)``.

    Defaults ``sandbox`` to the test's sandbox, ``seed`` to --adv-seed and
    ``case_id`` to the node id; every result is kept in ``.results``.
    """

    def __init__(self, sandbox: Any, seed: int | str, case_id: str) -> None:
        self.sandbox = sandbox
        self.seed = seed
        self.case_id = case_id
        self.results: list[Any] = []

    def __call__(self, argv: Iterable[str], **kwargs: Any):
        from tests.adversarial.harness.runner import run

        kwargs.setdefault('sandbox', self.sandbox)
        kwargs.setdefault('seed', self.seed)
        kwargs.setdefault('case_id', self.case_id)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            result = run(list(argv), **kwargs)
        else:
            raise RuntimeError(
                'adv_run is synchronous; use `await adv_run.arun(...)` in '
                'async tests'
            )
        self.results.append(result)
        return result

    async def arun(self, argv: Iterable[str], **kwargs: Any):
        from tests.adversarial.harness.runner import arun

        kwargs.setdefault('sandbox', self.sandbox)
        kwargs.setdefault('seed', self.seed)
        kwargs.setdefault('case_id', self.case_id)
        result = await arun(list(argv), **kwargs)
        self.results.append(result)
        return result


@pytest.fixture
def adv_run(request: pytest.FixtureRequest, adv_sandbox, adv_opts):
    """Run the CLI hermetically: ``result = adv_run(['ec2', ...])``."""
    return AdvRunner(adv_sandbox, adv_opts.seed, request.node.nodeid)


__all__ = [
    'AdvOptions',
    'AdvRunner',
    'ChangedScope',
    'adv_catalog',
    'adv_options',
    'adv_opts',
    'adv_proto',
    'adv_rng',
    'adv_run',
    'adv_sandbox',
    'adv_signature',
    'changed_scope',
    'pytest_addoption',
    'pytest_collection_modifyitems',
    'pytest_configure',
    'pytest_report_header',
    'pytest_runtest_makereport',
    'pytest_sessionfinish',
    'pytest_sessionstart',
    'pytest_terminal_summary',
]
