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
"""``local run`` on a project's own config: a ``backend.auth`` a customer wrote
into ``amplify.jsonc``, and the ports they pinned.

Every other local suite boots the default auth config ``local init`` writes. A
customer, a framework or a test harness then writes its own ``backend.auth``,
and a change to what ``local run`` accepts reaches all of them: so a named
config must boot, an unnamed one must boot with a warning, and an invalid one
must be refused before the running stack is touched.

The tests share the module's stack and run in file order. Docker (or Finch)
required: see ``local_utils.py``; skipped unless ``AMPLIFYGEN3_LOCAL_TESTS=1``.
"""

import json
import socket

import pytest

from tests.integration.customizations.amplifygen3.local_utils import (
    STACK_TIMEOUT_SECS,
    LocalProject,
    container_state,
    http_get,
    require_prerequisites,
)

pytestmark = pytest.mark.local_stack

NAMED_AUTH = {
    'appName': 'Acme Notes',
    'emailAndPassword': {'enabled': True, 'requireEmailVerification': True},
    'trustedOrigins': ['http://localhost:5173'],
    'platform': {'hostedUi': {'enabled': True}},
}
UNNAMED_AUTH = {'emailAndPassword': {'enabled': True}}
INVALID_AUTH = {
    'appName': 'My App: Beta',
    'emailAndPassword': {'enabled': True},
}


def free_ports(count):
    """``count`` distinct ports nothing listens on right now."""
    sockets = [socket.socket() for _ in range(count)]
    try:
        for s in sockets:
            s.bind(('127.0.0.1', 0))
        return [s.getsockname()[1] for s in sockets]
    finally:
        for s in sockets:
            s.close()


def write_backend_auth(project, auth):
    """Set ``backend.auth`` in the project's ``amplify.jsonc``, as a tool edits it."""
    path = project.dir / 'amplify.jsonc'
    document = json.loads(path.read_text())
    document['backend']['auth'] = auth
    path.write_text(json.dumps(document, indent=2))


def output(result):
    return result.stdout + result.stderr


@pytest.fixture(scope='module')
def stack():
    require_prerequisites()
    project = LocalProject('config')
    try:
        project.init_backend()
        write_backend_auth(project, NAMED_AUTH)
        project.write('index.html', '<!doctype html><title>test</title>\n')
        # `free_ports` releases its probes before `local run` binds the ports,
        # so another process can take one in between: pick fresh ones then.
        for _ in range(3):
            project.ports = free_ports(3)
            port, db_port, gui_port = project.ports
            result = project.cli(
                'run',
                '--port',
                str(port),
                '--db-port',
                str(db_port),
                '--gui-port',
                str(gui_port),
                timeout=STACK_TIMEOUT_SECS,
            )
            if (
                result.rc == 0
                or result.last_json().get('error', {}).get('kind')
                != 'port_in_use'
            ):
                break
        assert result.rc == 0, f'local run failed\n{result.describe()}'
        assert (
            project.wait_healthy()
        ), f'local gateway at {project.endpoint} never became healthy'
        yield project
    finally:
        project.destroy()


def recorded_ports(stack):
    local = stack.local
    return [local['port'], local['db_port'], local['gui_port']]


def test_run_boots_a_named_backend_auth_on_the_pinned_ports(stack):
    assert recorded_ports(stack) == stack.ports
    assert http_get(f'{stack.endpoint}/auth/health')[0] == 200


def test_an_unnamed_backend_auth_boots_with_a_warning(stack):
    write_backend_auth(stack, UNNAMED_AUTH)
    result = stack.cli_ok('run', timeout=STACK_TIMEOUT_SECS)
    assert 'appName' in output(result), result.describe()
    assert stack.wait_healthy()
    assert http_get(f'{stack.endpoint}/auth/health')[0] == 200


def test_an_invalid_backend_auth_is_refused_and_the_stack_keeps_running(stack):
    write_backend_auth(stack, INVALID_AUTH)
    result = stack.cli('run', timeout=STACK_TIMEOUT_SECS)
    assert result.rc != 0, result.describe()
    error = result.last_json()['error']
    assert error['kind'] == 'invalid_auth_config', result.describe()
    assert 'appName: ' in error['message']
    # Refused before the running stack is touched.
    assert container_state(stack.container) == 'running'
    assert http_get(f'{stack.endpoint}/health')[0] == 200
    write_backend_auth(stack, NAMED_AUTH)


def test_stop_then_run_on_the_pinned_port_keeps_every_port(stack):
    stack.cli_ok('stop')
    stack.cli_ok(
        'run', '--port', str(stack.ports[0]), timeout=STACK_TIMEOUT_SECS
    )
    assert stack.wait_healthy()
    assert recorded_ports(stack) == stack.ports


def test_a_pinned_port_in_use_is_refused_not_moved(stack):
    other = LocalProject('config-taken')
    try:
        other.init_backend()
        other.write('index.html', '<!doctype html><title>test</title>\n')
        result = other.cli(
            'run', '--port', str(stack.ports[0]), timeout=STACK_TIMEOUT_SECS
        )
        assert result.rc != 0, result.describe()
        assert result.last_json()['error']['kind'] == 'port_in_use'
        assert other.local.get('port') != stack.ports[0]
        assert container_state(stack.container) == 'running'
    finally:
        other.destroy()
