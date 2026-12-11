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
"""Helpers for the ``local_stack`` suites: a real ``local`` stack under Docker,
or under Finch with ``AWS_AMPLIFY_CONTAINER_RUNTIME=finch`` (``runtime_cli``).

These suites run ``aws amplifygen3 local ...`` against a live ``amplify-local``
container, so they need a container runtime and credentials that can pull the
image. ``conftest.py`` skips them unless ``AMPLIFYGEN3_LOCAL_TESTS=1``; once
opted in, a missing prerequisite FAILS the suite rather than skipping it, so
an opted-in run cannot pass having tested nothing.

The CLI is this checkout's unless ``AMPLIFYGEN3_CLI`` names another, so a runner can test the
build a customer installs. The image is the one ``local run`` resolves for the caller (the pinned release
by default). A runner testing another build sets ``AWS_AMPLIFY_LOCAL_IMAGE``
(``local/run.py`` ``LOCAL_IMAGE_OVERRIDE``), which the CLI reads from the
environment.

The gateway port is read back from ``amplify.local.json``, never assumed:
``local run`` binds the first free port at or above 3000, so a hardcoded port
would talk to another stack on a busy machine.
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest

import awscli
from awscli.customizations.amplifygen3.local._config import (
    LOCAL_PUBLISHABLE_KEY,
)
from awscli.customizations.amplifygen3.local._runtime import (
    DEFAULT_RUNTIME,
    RUNTIME_ENV_VAR,
    RUNTIMES,
    ports_outlive_containers,
)
from awscli.customizations.amplifygen3.local._shared import (
    stack_container_name,
)

LOCAL_TESTS_ENV = 'AMPLIFYGEN3_LOCAL_TESTS'
# The CLI under test; see amplifygen3_command.
CLI_ENV = 'AMPLIFYGEN3_CLI'

CONFIG_FILENAME = 'amplify.local.json'

# A cold `local run` pulls the image and boots Postgres, the gateway and the
# auth server; generous so a slow first pull is not read as a failure.
STACK_TIMEOUT_SECS = 600
COMMAND_TIMEOUT_SECS = 180
HEALTH_TIMEOUT_SECS = 180
# PostgREST refreshes its schema cache after DDL, so a new table is briefly
# invisible to /rest.
TABLE_TIMEOUT_SECS = 60
POLL_INTERVAL_SECS = 1


class CliResult:
    def __init__(self, rc, stdout, stderr):
        self.rc = rc
        self.stdout = stdout
        self.stderr = stderr

    def last_json(self):
        """The last JSON object the CLI printed (stdout, then stderr)."""
        lines = self.stdout.splitlines() + self.stderr.splitlines()
        for line in reversed(lines):
            line = line.strip()
            if not line.startswith('{'):
                continue
            try:
                return json.loads(line)
            except ValueError:
                continue
        raise AssertionError(
            f'no JSON object in CLI output\nstdout: {self.stdout[-2000:]}\n'
            f'stderr: {self.stderr[-2000:]}'
        )

    def describe(self):
        return (
            f'rc={self.rc}\nstdout: {self.stdout[-2000:]}\n'
            f'stderr: {self.stderr[-2000:]}'
        )


def _uses_imported_awscli():
    """True when neither override names the CLI, so it is ``python -m awscli``."""
    return not (
        os.environ.get(CLI_ENV, '').strip()
        or os.environ.get('AWS_TEST_COMMAND')
    )


def amplifygen3_command():
    """argv prefix for the CLI under test, up to and including ``amplifygen3``.

    ``AMPLIFYGEN3_CLI`` when set; else ``AWS_TEST_COMMAND amplifygen3``,
    as ``awscli.testutils.aws`` honors it; else ``python -m awscli`` with
    this interpreter, on the ``awscli`` these tests import (``local_env``).
    Not ``testutils.get_aws_cmd``: it falls back to the first ``aws`` on PATH,
    which may be another install or a binary this interpreter cannot run.
    """
    override = os.environ.get(CLI_ENV, '').strip()
    if override:
        return _split_command(override)
    aws = os.environ.get('AWS_TEST_COMMAND')
    if aws:
        return _split_command(aws) + ['amplifygen3']
    return [sys.executable, '-m', 'awscli', 'amplifygen3']


def _split_command(command):
    """``command`` as an argv list. On Windows a backslash is a path
    separator, not an escape, so POSIX splitting would mangle
    ``C:\\venv\\Scripts\\python.exe``; a double-quoted word keeps its
    spaces and loses its quotes."""
    if os.name != 'nt':
        return shlex.split(command)
    return [
        word[1:-1] if len(word) > 1 and word[0] == word[-1] == '"' else word
        for word in shlex.split(command, posix=False)
    ]


def local_env():
    env = os.environ.copy()
    if _uses_imported_awscli():
        # The child runs in a temp project dir, so without this `-m awscli`
        # would find an installed awscli (if any), not the one under test. An
        # overriding CLI keeps its own: this would shadow it.
        awscli_root = str(Path(awscli.__file__).resolve().parent.parent)
        env['PYTHONPATH'] = os.pathsep.join(
            filter(None, [awscli_root, env.get('PYTHONPATH')])
        )
    env['AWS_AMPLIFY_TELEMETRY'] = '0'
    env['CI'] = 'true'
    if not env.get('AWS_DEFAULT_REGION') and not env.get('AWS_REGION'):
        env['AWS_DEFAULT_REGION'] = 'us-east-1'
    return env


def in_terminal(argv):
    """``argv`` run under ``script``, so it gets a pseudo-terminal: what a
    command that refuses a pipe (``local db connect``) needs. stdin still
    feeds it, through the terminal."""
    if sys.platform == 'darwin':
        return ['script', '-q', '/dev/null'] + list(argv)
    return ['script', '-qec', shlex.join(argv), '/dev/null']


def run_amplifygen3(
    cwd, args, timeout=COMMAND_TIMEOUT_SECS, input=None, terminal=False
):
    """Run ``aws amplifygen3 <args>`` in ``cwd``. stdout is a pipe, and a
    ``local`` command prints text there, as it does to a person: pass
    ``--output json`` (or ``--query``) to get JSON. ``terminal``
    (``in_terminal``) runs it under a pseudo-terminal. ``input`` is its
    stdin (a password, psql's script); without it stdin is inherited."""
    argv = amplifygen3_command() + list(args)
    proc = subprocess.run(
        in_terminal(argv) if terminal else argv,
        cwd=cwd,
        env=local_env(),
        input=input,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return CliResult(proc.returncode, proc.stdout, proc.stderr)


def run_in(cwd, args, **kwargs):
    """Run ``aws amplifygen3 local <args>`` in ``cwd`` (``run_amplifygen3``)."""
    return run_amplifygen3(cwd, ['local'] + list(args), **kwargs)


def runtime_cli():
    """The container CLI the ``local`` commands under test use: the runtime
    ``AWS_AMPLIFY_CONTAINER_RUNTIME`` names (it reaches the CLI through
    ``local_env``), else Docker."""
    name = (os.environ.get(RUNTIME_ENV_VAR) or DEFAULT_RUNTIME).strip().lower()
    return RUNTIMES[name].binary


def runtime(*args, timeout=60):
    proc = subprocess.run(
        [runtime_cli()] + list(args),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return CliResult(proc.returncode, proc.stdout, proc.stderr)


def container_state(name):
    """The runtime's state for ``name`` (``running``, ``exited``...), None if absent."""
    result = runtime('inspect', '-f', '{{.State.Status}}', name)
    return result.stdout.strip() if result.rc == 0 else None


def stop_removes_the_container():
    """Whether `local stop` removes the stopped stack container, keeping its logs:
    Finch in its VM keeps a stopped container's ports until it is removed
    (stop.py `_remove_stopped_stack`)."""
    return ports_outlive_containers()


def volume_exists(name):
    return runtime('volume', 'inspect', name).rc == 0


def prerequisite_missing():
    """Why a local stack cannot run here, or None when it can."""
    cli = runtime_cli()
    if shutil.which(cli) is None:
        return f'no {cli} executable on PATH'
    if runtime('info', '--format', '{{.ServerVersion}}', timeout=15).rc != 0:
        return f'no reachable container engine (`{cli} info` failed)'
    return None


def require_prerequisites():
    """Fail (not skip) an opted-in run that cannot reach Docker."""
    missing = prerequisite_missing()
    if missing:
        pytest.fail(
            f'{LOCAL_TESTS_ENV}=1 but the local stack cannot run: {missing}',
            pytrace=False,
        )


def http_get(url, headers=None, timeout=5):
    """``(status, body)`` for a GET, or ``(None, error)`` when unreachable."""
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8', 'replace')
    except (urllib.error.URLError, OSError) as e:
        return None, str(e)


def poll(predicate, timeout):
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_INTERVAL_SECS)


class LocalProject:
    """A scaffolded project in a temp dir, and the stack ``local run`` starts
    there. The project name prefixes the container and volumes, so it is
    unique per run and two runs can share a Docker host."""

    def __init__(self, prefix):
        self.name = f'{prefix}-{uuid.uuid4().hex[:8]}'
        self.dir = Path(tempfile.mkdtemp(prefix='amplifygen3-local-'))

    def cli(self, *args, timeout=COMMAND_TIMEOUT_SECS, **kwargs):
        return run_in(self.dir, args, timeout=timeout, **kwargs)

    def cli_ok(self, *args, timeout=COMMAND_TIMEOUT_SECS, **kwargs):
        result = self.cli(*args, timeout=timeout, **kwargs)
        assert (
            result.rc == 0
        ), f'local {" ".join(args)} failed\n{result.describe()}'
        return result

    def init_backend(self):
        # `fullstack`: the shape with a local backend.
        return self.cli_ok('init', '--type', 'fullstack', '--app', self.name)

    def run_backend(self):
        # The app is a static site (an index.html, no package.json), which has no dev server, so
        # `local run` starts only the backend.
        index = self.dir / 'index.html'
        if not index.exists():
            index.write_text('<!doctype html><title>test</title>\n')
        return self.cli_ok(
            'run', '--output', 'json', timeout=STACK_TIMEOUT_SECS
        )

    def write(self, relative, text):
        path = self.dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def config(self):
        path = self.dir / CONFIG_FILENAME
        return json.loads(path.read_text()) if path.exists() else {}

    def db_password(self):
        """The local database password ``local init`` wrote for the project."""
        return (self.dir / '.secrets' / 'db_password').read_text().strip()

    @property
    def local(self):
        return self.config().get('local') or {}

    @property
    def endpoint(self):
        endpoint = self.local.get('endpoint')
        assert endpoint, f'no local.endpoint in {CONFIG_FILENAME}'
        return endpoint.rstrip('/')

    @property
    def container(self):
        name = self.config()["project"]["name"]
        return stack_container_name(name)

    @property
    def data_volume(self):
        return f'{self.container}_data'

    def wait_healthy(self, timeout=HEALTH_TIMEOUT_SECS):
        url = f'{self.endpoint}/health'
        return poll(lambda: http_get(url)[0] == 200, timeout)

    def rest(self, path):
        """GET ``/rest/<path>`` with the local publishable key (anon)."""
        return http_get(
            f'{self.endpoint}/rest/{path}',
            headers={'apikey': LOCAL_PUBLISHABLE_KEY},
        )

    def wait_for_table(self, table, timeout=TABLE_TIMEOUT_SECS):
        return poll(
            lambda: self.rest(f'{table}?select=*&limit=1')[0] == 200, timeout
        )

    def query(self, sql):
        """Rows ``local db query`` returns for ``sql``."""
        result = self.cli_ok('db', 'query', sql, '--output', 'json')
        return json.loads(result.stdout)

    def migration_ledger(self):
        status, body = http_get(f'{self.endpoint}/mgmt/migrations')
        assert status == 200, f'/mgmt/migrations answered {status}: {body}'
        return [row['name'] for row in json.loads(body)]

    def destroy(self):
        """Best-effort teardown: never raises, so cleanup cannot fail a run."""
        try:
            self.cli('destroy', '--yes')
        except Exception:
            pass
        shutil.rmtree(self.dir, ignore_errors=True)
