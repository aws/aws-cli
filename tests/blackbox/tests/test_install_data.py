"""Each test runs a copy of the binary from its own install directory. A
system build's Python route runs the distribution's own CLI, which reads
none of this, so Python-route tests run on static builds only.
"""

import json
import os
import shutil
import stat
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import pytest
from localstub import AsyncHTTPTestServer

from credhelpers import CALLER_IDENTITY, credential_runtime, run_command
from harness_plugin import BUILD
from s3store import InMemoryS3, pattern_bytes, s3_runtime
from tests.blackbox.utils import xml_response

pytestmark = [pytest.mark.asyncio, pytest.mark.native_only]

STATIC_ONLY: Final = pytest.mark.skipif(
    BUILD.link_mode != "static",
    reason="a system build's Python route reads no install data",
)
ROUTER: Final = "AWS_CLI_NATIVE_ROUTER"
# A suffix no published partition names: a request to it was resolved with
# the install's partitions.
INTERNAL_SUFFIX: Final = "aws.example.internal"
BUCKET: Final = "bucket"
OBJECTS: Final = {(BUCKET, "tree/a.txt"): pattern_bytes("tree a", 100)}
LISTING: Final = ("s3", "ls", f"s3://{BUCKET}/tree/")
# The comment line a distribution's bundle carries before one of its blocks.
ISSUER: Final = (
    "# Issuer: CN=NetLock Arany (Class Gold) Főtanúsítvány\n".encode()
)
REPOSITORY: Final = Path(__file__).resolve().parents[3]
BOTOCORE: Final = REPOSITORY / "aws-cli" / "awscli" / "botocore"

# Called with the path of the run's intercept proxy CA, which each run
# issues anew, before the command starts.
Prepare = Callable[[Path], object]


@dataclass(frozen=True)
class Install:
    executable: Path

    @property
    def data(self) -> Path:
        return self.executable.parent / "aws-cli-data"

    @property
    def overrides(self) -> Path:
        return self.data / "overrides"

    def write(self, relative: str, contents: bytes | str) -> Path:
        path = self.data / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        data = contents.encode() if isinstance(contents, str) else contents
        path.write_bytes(data)
        return path

    def write_metadata(self, name: str, document: object) -> Path:
        return self.write(name, json.dumps(document))


# One copy of each binary under test, made by the first test that runs it:
# the binary is large, and every test replaces the data beside it.
_COPIES: Final[dict[str, Path]] = {}


@pytest.fixture
def executable(aws_cli: str, tmp_path_factory: pytest.TempPathFactory) -> Path:
    copy = _COPIES.get(aws_cli)
    if copy is None:
        directory = tmp_path_factory.mktemp("install") / "bin"
        directory.mkdir()
        copy = directory / Path(aws_cli).name
        shutil.copy2(aws_cli, copy)
        _COPIES[aws_cli] = copy
    return copy


@pytest.fixture
def install(executable: Path) -> Iterator[Install]:
    installed = Install(executable)
    yield installed
    shutil.rmtree(installed.data, ignore_errors=True)


def let_group_write(path: Path) -> Path:
    path.chmod(path.stat().st_mode | stat.S_IWGRP)
    return path


def partitions_with_suffix(suffix: str) -> str:
    published = (BOTOCORE / "data" / "partitions.json").read_text()
    original = '"dnsSuffix" : "amazonaws.com",'
    assert original in published
    return published.replace(original, f'"dnsSuffix" : "{suffix}",', 1)


def session_components(user_agent: str) -> list[str]:
    """`md/installer` through `md/command`; the CRT appends its own suffix
    after them on the native route."""
    parts = user_agent.split()
    start = next(
        index
        for index, part in enumerate(parts)
        if part.startswith("md/installer#")
    )
    end = next(
        index
        for index, part in enumerate(parts)
        if part.startswith("md/command#")
    )
    return parts[start : end + 1]


def expected_session_components(
    observed: list[str], installer: str, metadata: list[str]
) -> list[str]:
    """What `observed` should read: the installer, the distribution when
    the host names one, the install's components, then the rest."""
    distribution = [
        part for part in observed if part.startswith("md/distrib#")
    ]
    added = [f"md/{name}" for name in metadata]
    rest = [
        part
        for part in observed
        if part.startswith(("md/fallback#", "md/prompt#", "md/command#"))
    ]
    return [f"md/installer#{installer}", *distribution, *added, *rest]


async def caller_identity(
    executable: Path,
    tmp_path: Path,
    *,
    keep_ca_bundle: bool = True,
    prepare: Prepare | None = None,
) -> tuple[bytes, int, list[tuple[str, str]]]:
    """`sts get-caller-identity`, which runs on the Python route."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    async with credential_runtime(tmp_path) as (server, env):
        env.update(
            AWS_ACCESS_KEY_ID="AKIDINSTALL",
            AWS_SECRET_ACCESS_KEY="install-secret",
            AWS_CLI_SESSION_ID_DISABLED="true",
        )
        prepare_run(env, keep_ca_bundle, prepare)
        server.set_default_response(xml_response(CALLER_IDENTITY))
        _, stderr, rc = await run_command(
            [str(executable), "sts", "get-caller-identity"],
            env,
            cwd=tmp_path,
            stdin=None,
        )
        sent = [
            (request.headers["host"], request.headers.get("user-agent", ""))
            for request in server.requests
        ]
        return stderr, rc, sent


async def native_listing(
    executable: Path,
    tmp_path: Path,
    *,
    keep_ca_bundle: bool = True,
    prepare: Prepare | None = None,
    router: str = "native",
    options: tuple[str, ...] = (),
) -> tuple[bytes, int, list[tuple[str, str]]]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    store = InMemoryS3(OBJECTS)
    async with s3_runtime(store, tmp_path) as (_, env):
        env.update({ROUTER: router, "AWS_CLI_SESSION_ID_DISABLED": "true"})
        prepare_run(env, keep_ca_bundle, prepare)
        _, stderr, rc = await run_command(
            [str(executable), *LISTING, *options],
            env,
            cwd=tmp_path,
            stdin=None,
        )
    assert store.failures == [], store.failures
    sent = [
        (
            request.wire_request.headers.get("host", ""),
            request.wire_request.headers.get("user-agent", ""),
        )
        for request in store.received
    ]
    return stderr, rc, sent


def prepare_run(
    env: dict[str, str], keep_ca_bundle: bool, prepare: Prepare | None
) -> None:
    ca_bundle = Path(env["AWS_CA_BUNDLE"])
    if prepare is not None:
        prepare(ca_bundle)
    if not keep_ca_bundle:
        del env["AWS_CA_BUNDLE"]


def version(executable: Path, cwd: Path) -> tuple[bytes, bytes, int]:
    return run_command(
        [str(executable), "--version"],
        {"PATH": os.environ.get("PATH", "")},
        cwd=cwd,
        stdin=None,
    )


def update(executable: Path, home: Path) -> tuple[bytes, bytes, int]:
    """`aws update`, which stops before it downloads anything when the
    distribution source is not one it updates."""
    return run_command(
        [str(executable), "update"],
        {"PATH": os.environ.get("PATH", ""), "HOME": str(home)},
        cwd=home,
        stdin=None,
    )


@STATIC_ONLY
@pytest.mark.parametrize("route", ["native", "python"])
async def test_both_routes_report_the_installs_source_and_components(
    install: Install, tmp_path: Path, route: str
) -> None:
    metadata = ["internal"]
    install.write_metadata(
        "metadata.json",
        {"distribution_source": "exe", "user_agent_metadata": metadata},
    )
    run = native_listing if route == "native" else caller_identity
    stderr, rc, sent = await run(install.executable, tmp_path)
    assert rc == 0, stderr
    assert sent, stderr
    for _, user_agent in sent:
        observed = session_components(user_agent)
        assert observed == expected_session_components(
            observed, "exe", metadata
        ), user_agent


@STATIC_ONLY
@pytest.mark.parametrize("route", ["native", "python"])
async def test_both_routes_trust_and_resolve_with_the_installs_replacements(
    install: Install, tmp_path: Path, route: str
) -> None:
    run = native_listing if route == "native" else caller_identity
    # The published bundle cannot verify the intercept proxy, so without
    # AWS_CA_BUNDLE a request that succeeds trusted the install's
    # replacement. The Python route shows the control fails; the native
    # client retries a failed handshake for longer than a test waits.
    if route == "python":
        stderr, rc, _ = await run(
            install.executable, tmp_path / "control", keep_ca_bundle=False
        )
        assert rc != 0, stderr
    install.write(
        "overrides/partitions.json", partitions_with_suffix(INTERNAL_SUFFIX)
    )

    def replace_bundle(proxy_ca: Path) -> None:
        # Distribution bundles name their issuers in UTF-8 between blocks,
        # which both routes skip.
        install.write("overrides/cacert.pem", ISSUER + proxy_ca.read_bytes())

    stderr, rc, sent = await run(
        install.executable,
        tmp_path / "replaced",
        keep_ca_bundle=False,
        prepare=replace_bundle,
    )
    assert rc == 0, stderr
    assert sent, stderr
    for host, _ in sent:
        assert host.endswith(f".us-east-1.{INTERNAL_SUFFIX}"), host


@STATIC_ONLY
async def test_a_configured_bundle_wins_over_the_installs(
    install: Install, tmp_path: Path
) -> None:
    # The published bundle cannot verify the intercept proxy, so only the
    # configured bundle, the proxy's, lets the request through.
    published = (BOTOCORE / "cacert.pem").read_bytes()
    install.write("overrides/cacert.pem", published)
    stderr, rc, sent = await caller_identity(
        install.executable, tmp_path / "configured"
    )
    assert (rc, bool(sent)) == (0, True), stderr
    stderr, rc, _ = await caller_identity(
        install.executable, tmp_path / "default", keep_ca_bundle=False
    )
    assert rc != 0, stderr


@STATIC_ONLY
async def test_a_replacement_only_openssl_reads_routes_to_python(
    install: Install, tmp_path: Path
) -> None:
    # The CRT's trust store takes a block labelled CERTIFICATE alone, while
    # OpenSSL also reads TRUSTED CERTIFICATE, so the listing runs on the
    # Python route, which loads the replacement as upstream would.
    def relabelled_bundle(proxy_ca: Path) -> None:
        relabelled = proxy_ca.read_bytes().replace(
            b" CERTIFICATE-----", b" TRUSTED CERTIFICATE-----"
        )
        install.write("overrides/cacert.pem", relabelled)

    stderr, rc, sent = await native_listing(
        install.executable,
        tmp_path,
        keep_ca_bundle=False,
        prepare=relabelled_bundle,
        router="auto",
    )
    assert rc == 0, stderr
    assert sent, stderr
    for _, user_agent in sent:
        assert "md/fallback#network_setting" in user_agent.split(), user_agent


@STATIC_ONLY
async def test_aws_update_refuses_the_source_install_json_names(
    install: Install, tmp_path: Path
) -> None:
    install.write_metadata(
        "install.json", {"distribution_source": "install-json"}
    )
    _, stderr, rc = await update(install.executable, tmp_path)
    assert rc != 0, stderr
    assert b"Detected distribution source: install-json." in stderr, stderr


@STATIC_ONLY
async def test_an_install_json_its_group_can_write_is_read(
    install: Install, tmp_path: Path
) -> None:
    let_group_write(
        install.write_metadata(
            "install.json", {"distribution_source": "install-json"}
        )
    )
    let_group_write(install.data)
    stderr, rc, sent = await native_listing(
        install.executable, tmp_path / "listing"
    )
    assert (rc, bool(sent)) == (0, True), stderr
    for _, user_agent in sent:
        assert "md/installer#install-json" in user_agent.split(), user_agent
    _, stderr, _ = await update(install.executable, tmp_path)
    assert b"Detected distribution source: install-json." in stderr, stderr


@STATIC_ONLY
@pytest.mark.parametrize("route", ["native", "python"])
async def test_a_bundle_its_group_can_write_is_trusted(
    install: Install, tmp_path: Path, route: str
) -> None:
    def replace_bundle(proxy_ca: Path) -> None:
        let_group_write(
            install.write("overrides/cacert.pem", proxy_ca.read_bytes())
        )
        let_group_write(install.overrides)
        let_group_write(install.data)

    run = native_listing if route == "native" else caller_identity
    stderr, rc, sent = await run(
        install.executable,
        tmp_path,
        keep_ca_bundle=False,
        prepare=replace_bundle,
    )
    assert (rc, bool(sent)) == (0, True), stderr


@pytest.mark.parametrize("route", ["native", "python"])
async def test_overrides_that_cannot_be_used_stop_the_cli_before_a_request(
    install: Install, tmp_path: Path, route: str
) -> None:
    path = install.write("overrides/partition.json", "{}")
    reason = (
        "not a file the AWS CLI reads (expected one of cacert.pem,"
        " endpoints.json, partitions.json)"
    )
    run = native_listing if route == "native" else caller_identity
    stderr, rc, sent = await run(install.executable, tmp_path)
    assert (rc, sent) == (253, []), stderr
    expected = f"the install's data cannot be used: {path}: {reason}"
    assert stderr == f"\naws: [ERROR]: {expected}\n".encode(), stderr


@pytest.mark.skipif(
    BUILD.python_payload != "system",
    reason="only a system payload refuses overrides",
)
async def test_a_system_build_refuses_a_valid_override(
    install: Install, tmp_path: Path
) -> None:
    path = install.write(
        "overrides/partitions.json",
        (BOTOCORE / "data" / "partitions.json").read_bytes(),
    )
    _, stderr, rc = await version(install.executable, tmp_path)
    assert rc == 253, stderr
    expected = (
        f"the install's data cannot be used: {path}: a system build reads no"
        " overrides"
    )
    assert stderr == f"\naws: [ERROR]: {expected}\n".encode(), stderr


@STATIC_ONLY
async def test_the_python_route_serves_a_replacement_endpoints_json(
    install: Install, tmp_path: Path
) -> None:
    # An object without partitions passes the check, and botocore's
    # resolver refuses it when the first client is created, so only a
    # served replacement fails the command.
    install.write("overrides/endpoints.json", "{}")
    stderr, rc, sent = await caller_identity(install.executable, tmp_path)
    assert (rc, sent) == (255, []), stderr
    assert b'Missing "partitions" in endpoint data' in stderr, stderr


@STATIC_ONLY
async def test_the_published_endpoints_pass_the_check(
    install: Install, tmp_path: Path
) -> None:
    install.write(
        "overrides/endpoints.json",
        (BOTOCORE / "data" / "endpoints.json").read_bytes(),
    )
    stderr, rc, sent = await caller_identity(install.executable, tmp_path)
    assert (rc, bool(sent)) == (0, True), stderr


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="on Windows the data sits beside the path the executable was "
    "started from",
)
@STATIC_ONLY
async def test_a_symlinked_executable_reads_the_data_beside_its_target(
    install: Install, tmp_path: Path
) -> None:
    install.write_metadata("metadata.json", {"distribution_source": "exe"})
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    link = elsewhere / install.executable.name
    link.symlink_to(install.executable)
    # Data beside the link, rather than the target, is not the install's.
    (elsewhere / "aws-cli-data").mkdir()
    (elsewhere / "aws-cli-data" / "metadata.json").write_text(
        json.dumps({"distribution_source": "planted"})
    )
    stdout, stderr, rc = await version(link, tmp_path)
    assert rc == 0, stderr
    assert b" exe/" in stdout, stdout


@STATIC_ONLY
async def test_debug_names_each_replacement_and_each_ignored_file(
    install: Install, tmp_path: Path
) -> None:
    partitions = install.write(
        "overrides/partitions.json",
        (BOTOCORE / "data" / "partitions.json").read_bytes(),
    )
    malformed = install.write("install.json", "{")
    stderr, rc, _ = await native_listing(
        install.executable, tmp_path, options=("--debug",)
    )
    assert rc == 0, stderr
    logged = [
        line.split(" - DEBUG - ", 1)[1]
        for line in stderr.decode().splitlines()
        if " - awscli.native.install - DEBUG - " in line
    ]
    assert logged == [
        "Install data: awscli/botocore/data/partitions.json replaced by "
        f"{partitions}",
        f"Install data: ignored {malformed}: invalid JSON: EOF while parsing "
        "an object at line 1 column 1",
    ], stderr
