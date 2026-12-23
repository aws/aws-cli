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
"""The local backend trusts the dev server ``local run`` starts.

``local run`` in a project with a ``package.json`` boots the backend, then
starts the project's dev server on a port it plans, and tells the backend to
trust that dev server's origins. A browser app on the dev server calls the
backend cross-origin (sign-in, the session check, the Data API), so each call
is preceded by a CORS preflight the backend answers only for an origin it
trusts. The other ``local_stack`` suites run a static site, which has no dev
server, so they never exercise this hand-off.

The dev server is a few lines of Node.js (no packages to install) that serves
on the ``PORT`` ``local run`` gives it. Each test drives ``local run`` in the
background, as a developer's terminal does, and ends it with ``local stop``.
Docker (or Finch) and Node.js with npm are required: see ``local_utils.py``;
skipped unless ``AMPLIFYGEN3_LOCAL_TESTS=1``. Skipped on Windows, where
``local stop`` does not end a dev server another process started.
"""

import json
import os
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request

import pytest

from tests.integration.customizations.amplifygen3.local_utils import (
    COMMAND_TIMEOUT_SECS,
    LOCAL_TESTS_ENV,
    STACK_TIMEOUT_SECS,
    LocalProject,
    amplifygen3_command,
    http_get,
    local_env,
    poll,
    require_prerequisites,
)

pytestmark = [
    pytest.mark.local_stack,
    pytest.mark.skipif(
        os.name != 'posix',
        reason='local stop ends a dev server another process started only '
        'on POSIX',
    ),
]

# The first calls a browser app makes to the backend.
PREFLIGHT_PATHS = ('/auth/get-session', '/rest/')
# The amplify.local.json `local` keys holding the ports the stack publishes.
STACK_PORT_KEYS = ('port', 'db_port', 'gui_port', 'mail_port')
# How long `local run` gets to exit once SIGTERM reaches it.
TERMINATE_TIMEOUT_SECS = 30

DEV_SERVER_JS = """\
const http = require('http');
const port = Number(process.env.PORT);
http
  .createServer((req, res) => {
    res.writeHead(200, { 'content-type': 'text/html' });
    res.end('<!doctype html><title>dev server</title>');
  })
  .listen(port, 'localhost');
"""
PACKAGE_JSON = json.dumps(
    {
        'name': 'dev-server-origins',
        'private': True,
        'scripts': {'dev': 'node server.js'},
    }
)


def require_node():
    """Fail (not skip) an opted-in run that cannot start the dev server."""
    missing = [tool for tool in ('node', 'npm') if shutil.which(tool) is None]
    if missing:
        pytest.fail(
            f'{LOCAL_TESTS_ENV}=1 but the dev server cannot run: no '
            f'{" or ".join(missing)} on PATH',
            pytrace=False,
        )


def preflight_allowed_origin(url, origin):
    """The ``Access-Control-Allow-Origin`` the backend answers a browser's
    preflight from ``origin`` with, or None when it sends none."""
    request = urllib.request.Request(
        url,
        method='OPTIONS',
        headers={
            'Origin': origin,
            'Access-Control-Request-Method': 'POST',
            'Access-Control-Request-Headers': 'content-type',
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            headers = response.headers
    except urllib.error.HTTPError as e:
        headers = e.headers
    return headers.get('Access-Control-Allow-Origin')


class DevServerRun:
    """``local run`` with a dev server, running in the background until
    ``stop`` ends it with ``local stop``, which also stops the dev server."""

    def __init__(self, project):
        self.project = project
        self.log = tempfile.TemporaryFile(mode='w+')
        self.proc = subprocess.Popen(
            amplifygen3_command() + ['local', 'run'],
            cwd=project.dir,
            env=local_env(),
            stdin=subprocess.DEVNULL,
            stdout=self.log,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def output(self):
        self.log.seek(0)
        return self.log.read()

    def dev_server_port(self):
        """The port of the dev server ``local run`` recorded, or None."""
        server = self.project.local.get('frontend_server') or {}
        return server.get('port')

    def _serving(self):
        assert (
            self.proc.poll() is None
        ), f'local run exited early\n{self.output()}'
        port = self.dev_server_port()
        if not port or not self.project.local.get('endpoint'):
            return False
        backend = http_get(f'{self.project.endpoint}/health')[0] == 200
        dev = http_get(f'http://localhost:{port}/')[0] == 200
        return backend and dev

    def wait_serving(self):
        assert poll(
            self._serving, STACK_TIMEOUT_SECS
        ), f'the backend or the dev server never answered\n{self.output()}'
        return self.dev_server_port()

    def stop(self):
        """End the run with ``local stop``. Whatever happens, ``local run``
        is not left behind: SIGTERM, which it passes on to the dev server's
        process group, then SIGKILL."""
        try:
            self.project.cli_ok('stop')
            try:
                self.proc.wait(timeout=COMMAND_TIMEOUT_SECS)
            except subprocess.TimeoutExpired:
                pytest.fail(
                    f'local run kept running after local stop\n{self.output()}'
                )
            assert (
                self.proc.returncode == 0
            ), f'local run exited {self.proc.returncode}\n{self.output()}'
        finally:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=TERMINATE_TIMEOUT_SECS)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
            self.log.close()


@pytest.fixture
def project():
    require_prerequisites()
    require_node()
    project = LocalProject('dev-origins')
    try:
        # The package.json first, so `local init` writes the active `deploy`
        # block that makes `local run` start the dev server. --skip-install
        # keeps init from installing the client SDK, which the dev server does
        # not use.
        project.write('package.json', PACKAGE_JSON)
        project.write('server.js', DEV_SERVER_JS)
        project.cli_ok(
            'init',
            '--type',
            'fullstack',
            '--app',
            project.name,
            '--skip-install',
        )
        yield project
    finally:
        project.destroy()


def unused_port(project, port):
    """A port above ``port`` that neither the dev server nor the stack uses,
    so no origin the backend trusts, its own included, is on it."""
    used = {port} | {project.local.get(key) for key in STACK_PORT_KEYS}
    candidate = port + 1
    while candidate in used:
        candidate += 1
    return candidate


def assert_trusts_only_the_dev_server(project, port):
    trusted = [f'http://localhost:{port}', f'http://127.0.0.1:{port}']
    untrusted = f'http://localhost:{unused_port(project, port)}'
    for path in PREFLIGHT_PATHS:
        url = f'{project.endpoint}{path}'
        for origin in trusted:
            assert preflight_allowed_origin(url, origin) == origin, (
                f'the backend refused the preflight to {path} from the dev '
                f'server origin {origin}'
            )
        assert preflight_allowed_origin(url, untrusted) is None, (
            f'the backend allowed the preflight to {path} from {untrusted}, '
            'an origin no dev server it started is on'
        )


def test_backend_trusts_the_dev_server_it_starts(project):
    run = DevServerRun(project)
    try:
        port = run.wait_serving()
        assert_trusts_only_the_dev_server(project, port)
    finally:
        run.stop()


def test_backend_still_trusts_the_dev_server_after_stop_and_run(project):
    first = DevServerRun(project)
    try:
        first_port = first.wait_serving()
    finally:
        first.stop()
    # The same port, so this `local run` restarts the stopped backend with
    # the origins it was started with, rather than recreating it for new ones.
    run = DevServerRun(project)
    try:
        port = run.wait_serving()
        assert port == first_port, (
            f'the dev server moved from port {first_port} to {port}, so this '
            'run recreated the backend instead of restarting it'
        )
        assert_trusts_only_the_dev_server(project, port)
    finally:
        run.stop()
