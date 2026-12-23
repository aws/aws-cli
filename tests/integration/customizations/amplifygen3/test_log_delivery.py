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
"""End-to-end tests for the logs a server-side rendered app produces, read
back with ``aws amplifygen3 logs get``.

One Next.js app per module, created and deleted with it. Its ``/ssr`` page
renders per request with ``getServerSideProps``, and writes a line naming
the ``m`` query parameter to the runtime log (``console.log``), plus an
error line (``console.error``) when ``e=1``. Every request carries a unique
marker, so each test finds its own lines and the tests run in any order.

* Server-side rendering app: both lines reach the runtime log, the default
  ``--log-type``, at their levels and with the request's id.
* Completeness: every one of a burst of requests has exactly one line in
  the runtime log and one entry in the access log. The fixture sets the
  CloudWatch access-log sampling rate to 100, so none is sampled out.

Marked ``end_to_end`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials (including IAM, since
the first deploy creates the app and its roles).
"""

import json
import shutil
import tempfile
import uuid
from collections import namedtuple

import pytest

from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    delete_app_checked,
    deploy_backend_app,
    dig,
    http_request,
    json_or_none,
    poll_until,
    random_name,
    service_env,
    write_file,
    write_minimal_nextjs_app,
)

ENVIRONMENT = 'preview'
SSR_PATH = '/ssr'
LOG_PREFIX = 'e2e-ssr-log'
SSR_PAGE = """export async function getServerSideProps({ query }) {
  const m = query.m || 'none'
  console.log(`__PREFIX__ info ${m}`)
  if (query.e === '1') console.error(`__PREFIX__ error ${m}`)
  return { props: { m } }
}

export default function Ssr({ m }) {
  return <p id="m">{`ssr:${m}`}</p>
}
""".replace('__PREFIX__', LOG_PREFIX)
# How far back each read looks; wider than any wait below.
LOOKBACK = '30m'
# How long a request's lines may take to become readable; they arrived
# in about 20 seconds in live runs.
LOG_DEADLINE_SECS = 120
# Requests in the completeness burst, and how long they may take to land.
BURST_SIZE = 20
BURST_DEADLINE_SECS = 3 * 60
POLL_SECS = 5
# A new site can take up to a minute to reach every edge location.
SITE_WAIT_SECS = 120

LogsApp = namedtuple('LogsApp', 'name site')


def new_marker():
    # Letters and digits only, so a CloudWatch filter pattern matches it as
    # a single term.
    return f'e2e{uuid.uuid4().hex[:16]}'


def request_page(site, marker, error=False):
    """GET the SSR page for ``marker``; return the HTTP status."""
    query = f'm={marker}' + ('&e=1' if error else '')
    status, _, body = http_request(f'{site}{SSR_PATH}?{query}')
    return status if f'ssr:{marker}' in body else None


def read_log(env, app, marker, log_type=None):
    """The parsed entries ``logs get`` prints that match ``marker``, and the
    ``aws()`` Result. ``log_type`` None reads the default, runtime."""
    type_flag = f'--log-type {log_type}' if log_type else ''
    p = aws(
        f'amplifygen3 logs get --app {app} --env {ENVIRONMENT} {type_flag} '
        f'--since {LOOKBACK} --filter {marker}',
        env_vars=env,
    )
    entries = []
    if p.rc == 0:
        for line in p.stdout.splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict) and marker in line:
                entries.append(entry)
    return entries, p


def runtime_markers(entries):
    """``{marker: count}`` for the burst's info lines."""
    counts = {}
    for entry in entries:
        message = entry.get('message') or ''
        if message.startswith(f'{LOG_PREFIX} info '):
            marker = message.split()[-1]
            counts[marker] = counts.get(marker, 0) + 1
    return counts


def access_markers(entries):
    """``{marker: [entry, ...]}`` for the access entries of the SSR page."""
    found = {}
    for entry in entries:
        query = entry.get('query_string') or ''
        for part in query.split('&'):
            if part.startswith('m='):
                found.setdefault(part[2:], []).append(entry)
    return found


@pytest.fixture(scope='module')
def logs_app():
    """The module's app: deployed, serving ``/ssr``, with every request
    delivered to the CloudWatch access log."""
    env = service_env()
    name = random_name('amplifygen3-e2e-logs')
    root = tempfile.mkdtemp(prefix=f'{name}-')
    try:
        write_minimal_nextjs_app(root)
        write_file(root, 'pages/ssr.js', SSR_PAGE)
        deploy = deploy_backend_app(env, root, name, environment=ENVIRONMENT)
        if deploy.rc != 0:
            pytest.skip(f'could not deploy the logs app: {deploy.stderr}')
        site = dig(json_or_none(deploy), 'Readiness', 'Site', 'Url')
        edit = aws(
            f'amplifygen3 logs-config edit --app {name} --env {ENVIRONMENT} '
            '--access-log-cwl-sampling-rate 100',
            env_vars=env,
        )
        if edit.rc != 0:
            pytest.skip(f'could not turn on access logs: {edit.stderr}')
        warm = poll_until(
            lambda: request_page(site, 'warmup'),
            lambda status: status == 200,
            SITE_WAIT_SECS,
        )
        if warm != 200:
            pytest.skip(f'{site}{SSR_PATH} never answered 200 ({warm})')
        yield LogsApp(name, site)
    finally:
        delete_app_checked(env, name)
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope='class')
def use_logs_app(request, logs_app):
    request.cls.app = logs_app


@pytest.mark.end_to_end
@pytest.mark.usefixtures('use_logs_app')
class TestServerSideRenderingLogs(unittest.TestCase):
    """What a server-side rendered page writes is in the runtime log."""

    def test_the_pages_log_lines_reach_the_runtime_log(self):
        env, marker = service_env(), new_marker()
        self.assertEqual(request_page(self.app.site, marker, error=True), 200)
        want = {f'{LOG_PREFIX} info {marker}', f'{LOG_PREFIX} error {marker}'}
        # No --log-type: runtime is the default.
        entries, p = poll_until(
            lambda: read_log(env, self.app.name, marker),
            lambda found: want <= {e.get('message') for e in found[0]},
            LOG_DEADLINE_SECS,
            interval=POLL_SECS,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        by_message = {e.get('message'): e for e in entries}
        info = by_message.get(f'{LOG_PREFIX} info {marker}')
        error = by_message.get(f'{LOG_PREFIX} error {marker}')
        self.assertIsNotNone(info, entries)
        self.assertIsNotNone(error, entries)
        self.assertEqual(info.get('level'), 'INFO', info)
        self.assertEqual(error.get('level'), 'ERROR', error)
        # Both came from one request, and say which.
        self.assertTrue(info.get('requestId'), info)
        self.assertEqual(info.get('requestId'), error.get('requestId'))


@pytest.mark.end_to_end
@pytest.mark.usefixtures('use_logs_app')
class TestLogCompleteness(unittest.TestCase):
    """Every request of a burst is logged, once, in both logs."""

    def test_every_request_has_one_runtime_line_and_one_access_entry(self):
        env = service_env()
        burst = new_marker()
        markers = [f'{burst}x{n}' for n in range(BURST_SIZE)]
        statuses = [request_page(self.app.site, m) for m in markers]
        self.assertEqual(statuses, [200] * BURST_SIZE)

        def read_both():
            runtime, _ = read_log(env, self.app.name, burst, 'runtime')
            access, _ = read_log(env, self.app.name, burst, 'access')
            return runtime_markers(runtime), access_markers(access)

        def all_in(found):
            runtime, access = found
            return all(m in runtime and m in access for m in markers)

        runtime, access = poll_until(
            read_both,
            all_in,
            BURST_DEADLINE_SECS,
            interval=15,
        )
        self.assertEqual(
            {m: runtime.get(m, 0) for m in markers},
            dict.fromkeys(markers, 1),
            'runtime lines per request',
        )
        self.assertEqual(
            {m: len(access.get(m, [])) for m in markers},
            dict.fromkeys(markers, 1),
            'access entries per request',
        )
        for marker in markers:
            entry = access[marker][0]
            self.assertEqual(
                (entry.get('path'), entry.get('status_code')),
                (SSR_PATH, 200),
                entry,
            )


if __name__ == '__main__':
    unittest.main()
