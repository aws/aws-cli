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
"""Shared helpers for AmplifyGen3 end-to-end integration tests.

These tests exercise real service commands, so the resources they
need are either provisioned by the test itself (an app, an S3 bucket) or
supplied by a session fixture in ``conftest.py``. Fixtures that cannot be
provisioned from the CLI -- a git connection, a VPC, an identity provider
-- are not covered yet; a suite that needs one should read its identifier
from an environment variable and skip when it is absent, so the suites
stay runnable by anyone with service access without hard-coding
account-specific resources.
"""

import json
import locale
import os
import shutil
import ssl
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import warnings
from contextlib import contextmanager

import pytest

from awscli.botocore.httpsession import get_cert_path
from awscli.customizations.amplifygen3.display import displayable
from awscli.customizations.amplifygen3.exit_codes import (
    SERVICE_NOT_FOUND_RC,
    SERVICE_THROTTLED_RC,
)
from awscli.testutils import aws

# Environment the deployed-app fixtures deploy to. The app itself takes a
# fresh random name each session (see the ``shared_deployed_app`` fixture)
# and is torn down with it, so concurrent runs never share an app.
DEPLOYED_APP_ENV = 'preview'

# Matches the default ``aws()`` applies when it builds the environment
# itself. See :func:`service_env` for why we have to repeat it.
DEFAULT_REGION = 'us-east-1'

# The one app with a backend that the backend suites share. Unlike the
# deployed-app fixtures it is long-lived: created by the first run in an
# account and never deleted here, because restore needs backup history a
# fresh backend does not have yet. Runs reuse it, so two runs against one
# account at the same time share it too.
BACKEND_APP = 'amplifygen3-e2e-backend-ops'
# Restore applies only to the production environment's branch.
BACKEND_APP_ENV = 'production'
# Frozen: the reused backend records each applied migration's checksum, so
# editing this SQL breaks every later deploy. Change the schema by adding a
# migration instead.
BACKEND_MIGRATION_ID = '20261119000000_e2e_backend_ops'
BACKEND_MIGRATION_SQL = """create table if not exists e2e_ops (
  id integer primary key,
  note text not null
);
"""
BACKEND_READY = 'READY'
BACKEND_PAUSED_STATES = ('PAUSED', 'PAUSING')
# A resume or a first provision finishing; generous, checked every 20s.
BACKEND_WAIT_SECS = 20 * 60


def service_env(**overrides):
    """Build a subprocess environment for an end-to-end command.

    Starts from ``os.environ`` (the ``aws()`` helper replaces the whole
    environment) so the command runs against whatever stage/credentials
    the caller already has configured, and applies test-only defaults:

    * ``AWS_AMPLIFY_TELEMETRY`` off, so telemetry never interferes with
      the command under test.
    * ``CI=true`` so commands run headless -- no interactive prompts for
      confirmation, git owner, etc.
    * a default region: ``aws()`` applies its own only when no ``env_vars``
      are passed. Without this a shell with no region fails every command,
      and the fixtures turn that into a skip -- a green run that tested
      nothing.
    """
    env = os.environ.copy()
    env['AWS_AMPLIFY_TELEMETRY'] = '0'
    env['CI'] = 'true'
    if not env.get('AWS_DEFAULT_REGION') and not env.get('AWS_REGION'):
        env['AWS_DEFAULT_REGION'] = DEFAULT_REGION
    env.update(overrides)
    return env


def dig(data, *path):
    """Walk ``path`` through nested dicts and lists, ``None`` if absent.

    Lets a test assert on the specific field a command is supposed to have
    changed instead of substring-matching the whole payload, where a bare
    value like ``'20'`` would also match a timestamp or an account id.

    An integer step indexes a list: the firewall sampling rates live at
    ``WafLogConfigs[0].…`` (``env/edit.py``), which a dict-only walk misses.
    """
    for key in path:
        if isinstance(key, int):
            if not isinstance(data, list) or not -len(data) <= key < len(data):
                return None
            data = data[key]
            continue
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def shown(text, env=None):
    """``text`` as the CLI under test writes it to the tests' pipe.

    A pipe is written in the child's preferred encoding, and where that
    lacks a mark such as the check mark the CLI writes its ASCII fallback
    (see :mod:`awscli.customizations.amplifygen3.display`): Windows' ANSI
    code page does, so the marks there read ``OK``, ``X`` and ``->``.
    """
    env = os.environ if env is None else env
    encoding = (env.get('PYTHONIOENCODING') or '').split(':')[0]
    if not encoding:
        if env.get('PYTHONUTF8') == '1':
            encoding = 'utf-8'
        else:
            encoding = locale.getpreferredencoding(False)
    return displayable(text, encoding)


def random_name(prefix='amplifygen3-integ'):
    """A unique resource name safe to create and delete in a test."""
    return f'{prefix}-{uuid.uuid4().hex[:12]}'


def create_app(env, name):
    """Create an app via the local asset source and return the
    ``aws()`` Result so the caller decides how to assert.

    ``app create`` resolves the local source from the working directory
    and writes ``amplify.jsonc`` there, so this runs in a throwaway temp
    dir and restores the previous cwd afterwards.
    """
    prev_cwd = os.getcwd()
    tmp = tempfile.mkdtemp()
    os.chdir(tmp)
    try:
        return aws(f'amplifygen3 app create --name {name}', env_vars=env)
    finally:
        os.chdir(prev_cwd)
        shutil.rmtree(tmp, ignore_errors=True)


def delete_app(env, name):
    """Delete an app with headless confirmation; return the Result.

    Deleting an absent app exits 0, so this is safe in cleanup either way.
    Prefer :func:`delete_app_checked`, which retries and reports.
    """
    return aws(
        f'amplifygen3 app delete --app {name} --yes',
        env_vars=env,
    )


def delete_app_checked(env, name, attempts=5, delay=2):
    """Delete an app via :func:`cleanup`: retry while throttled, warn if not.

    ``tolerate`` is empty because ``app delete`` of an absent app exits 0.
    """
    return cleanup(
        env,
        f'amplifygen3 app delete --app {name} --yes',
        f"app '{name}'",
        tolerate=(),
        attempts=attempts,
        delay=delay,
    )


def cleanup(
    env,
    command,
    describe,
    tolerate=(SERVICE_NOT_FOUND_RC,),
    attempts=5,
    delay=2,
):
    """Run a teardown command, retrying while throttled. Never fails a test.

    The retry is the point: a full run earns a 429, which arrives as
    ``SERVICE_THROTTLED_RC`` (246) and is retryable. An un-retried delete that
    lost that race was the real source of leaked ``amplifygen3-*`` resources.

    Anything still non-zero is warned about, not raised -- a teardown problem
    is not a failure of the behaviour under test, and the service has
    transient-but-not-throttled states not worth enumerating. pytest surfaces
    warnings in its end-of-run summary.

    ``tolerate`` lists expected codes: the commands disagree about "already
    gone", with ``env delete``, ``domain remove`` and ``integration
    disconnect`` reporting 249 while ``app delete`` and ``integration delete``
    exit 0.
    """
    accepted = (0,) + tuple(tolerate)
    wait = delay
    p = None
    for attempt in range(1, attempts + 1):
        p = aws(command, env_vars=env)
        if p.rc in accepted or p.rc != SERVICE_THROTTLED_RC:
            break
        if attempt < attempts:
            time.sleep(wait)
            wait *= 2
    if p.rc not in accepted:
        warnings.warn(
            f'teardown of {describe} returned rc={p.rc}; it may still be in '
            f'the account.\ncommand: {command}\nstderr: {p.stderr}',
            stacklevel=2,
        )
    return p


def create_s3_bucket(env, name):
    """Create a real S3 bucket for an integration fixture; return the
    Result. ``s3 mb`` picks up the region from the environment and handles
    the LocationConstraint quirk for us."""
    return aws(f's3 mb s3://{name}', env_vars=env)


def delete_s3_bucket(env, name):
    """Empty and delete an S3 bucket; return the Result. ``--force``
    removes any objects first. Best-effort for cleanup use."""
    return aws(f's3 rb s3://{name} --force', env_vars=env)


def delete_s3_bucket_checked(env, name, attempts=4, delay=2):
    """Delete a bucket, retrying any failure, and warn if it never worked.

    ``s3 rb`` is not an amplifygen3 command, so there is no
    ``SERVICE_THROTTLED_RC`` to key on -- any non-zero rc is retried. Still
    warned rather than raised, as in :func:`cleanup`.
    """
    wait = delay
    p = None
    for attempt in range(1, attempts + 1):
        p = delete_s3_bucket(env, name)
        if p.rc == 0:
            return p
        if attempt < attempts:
            time.sleep(wait)
            wait *= 2
    warnings.warn(
        f"teardown of bucket '{name}' returned rc={p.rc}; it may still be in "
        f'the account.\nstderr: {p.stderr}',
        stacklevel=2,
    )
    return p


# --- deployed-app fixture helpers ----------------------------------------

# Names the project on disk only, so it is unrelated to the app name.
_NEXTJS_PACKAGE_JSON = {
    'name': 'amplifygen3-e2e-app',
    'version': '0.0.0',
    'private': True,
    'scripts': {'build': 'next build'},
    'dependencies': {
        'next': '16.2.0',
        'react': '19.2.0',
        'react-dom': '19.2.0',
    },
}
_NEXTJS_INDEX = 'export default function Home() {\n  return null\n}\n'
# The Amplify opennext-adapter requires a next.config.js at the app root
# ("next.config.js not found. Please make sure you are running this command
# inside a Next.js app.") -- a minimal empty config satisfies it.
_NEXTJS_CONFIG = (
    "/** @type {import('next').NextConfig} */\nmodule.exports = {}\n"
)


def write_minimal_nextjs_app(root):
    """Write a minimal Next.js project so the service runs a real
    build (the ``next`` dependency drives framework detection)."""
    os.makedirs(os.path.join(root, 'pages'), exist_ok=True)
    with open(os.path.join(root, 'package.json'), 'w') as f:
        json.dump(_NEXTJS_PACKAGE_JSON, f)
    with open(os.path.join(root, 'next.config.js'), 'w') as f:
        f.write(_NEXTJS_CONFIG)
    with open(os.path.join(root, 'pages', 'index.js'), 'w') as f:
        f.write(_NEXTJS_INDEX)


@contextmanager
def _in_nextjs_project():
    """Run the body with the cwd inside a throwaway Next.js project.

    ``deploy`` resolves the app source from the working directory, so every
    deploy needs one of these.
    """
    prev_cwd = os.getcwd()
    tmp = tempfile.mkdtemp()
    write_minimal_nextjs_app(tmp)
    os.chdir(tmp)
    try:
        yield
    finally:
        os.chdir(prev_cwd)
        shutil.rmtree(tmp, ignore_errors=True)


def succeeded_deployment_ids(env, name, environment=None):
    """Return the ids of every SUCCEEDED deployment, in the order listed.

    No ordering is promised. To find which deployment an environment actually
    serves, ask: ``deployment get`` without ``--id`` resolves the leader alias.
    """
    p = aws(
        f'amplifygen3 deployment list --app {name} '
        f'--env {environment or DEPLOYED_APP_ENV} --output json',
        env_vars=env,
    )
    if p.rc != 0:
        return []
    try:
        data = json.loads(p.stdout or '{}')
    except ValueError:
        return []
    deployments = data.get('deployments', []) if isinstance(data, dict) else []
    return [
        d['DeploymentId']
        for d in deployments
        if d.get('Status') == 'SUCCEEDED' and d.get('DeploymentId')
    ]


def create_deployed_app(env, name, attempts=8, delay=15):
    """Create ``name`` and deploy it; return the app name.

    The caller owns the teardown -- see the ``shared_deployed_app`` fixture,
    which deletes the app even when this skips, because ``app create``
    registers the app before the deploy is attempted.

    The deploy is retried while the service reports it cannot assume
    the role: ``app create`` makes that role moments earlier and IAM has
    not always propagated. If create or deploy can't complete, the test is
    skipped rather than failed.
    """
    with _in_nextjs_project():
        r = aws(f'amplifygen3 app create --name {name}', env_vars=env)
        if r.rc != 0:
            pytest.skip(f'could not create shared deployed app: {r.stderr}')
        dp = None
        for _ in range(attempts):
            dp = aws(
                f'amplifygen3 deploy --app {name} --env {DEPLOYED_APP_ENV}',
                env_vars=env,
            )
            if dp.rc == 0 or 'cannot be assumed' not in dp.stderr:
                break
            time.sleep(delay)
        if dp is None or dp.rc != 0:
            pytest.skip(
                'could not deploy shared app: '
                f'{dp.stderr if dp else "no result"}'
            )
    return name


@contextmanager
def in_directory(path):
    """Run the body with ``path`` as the cwd, restoring the previous one."""
    prev_cwd = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(prev_cwd)


def json_or_none(result):
    """The JSON document ``result`` printed, or ``None`` if it printed none."""
    try:
        return json.loads(result.stdout or '')
    except ValueError:
        return None


def write_fullstack_project(env, root, name):
    """Scaffold ``root`` as a fullstack project for app ``name``.

    A minimal Next.js site and ``local init --type fullstack`` for the
    backend block, leaving ``migrations/`` empty for the caller.
    ``--skip-install`` because the site imports none of the client SDK.
    Fails the caller when init fails.
    """
    write_minimal_nextjs_app(root)
    with in_directory(root):
        p = aws(
            'amplifygen3 local init --type fullstack '
            f'--app {name} --skip-install',
            env_vars=env,
        )
    if p.rc != 0:
        pytest.fail(f'local init --type fullstack failed: {p.stderr}')


def write_file(root, relative_path, text):
    path = os.path.join(root, relative_path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write(text)


def write_backend_project(env, root, name=BACKEND_APP):
    """Scaffold ``root`` as the project the shared backend app deploys:
    :func:`write_fullstack_project` plus the frozen migration."""
    write_fullstack_project(env, root, name)
    write_file(
        root,
        f'migrations/{BACKEND_MIGRATION_ID}.sql',
        BACKEND_MIGRATION_SQL,
    )


def deploy_backend_app(
    env,
    root,
    name=BACKEND_APP,
    environment=BACKEND_APP_ENV,
    extra='',
    attempts=4,
    delay=15,
):
    """Deploy the project in ``root`` to ``environment`` of app ``name``.

    ``extra`` carries flags such as ``--create-publishable-key``. Retried,
    as in :func:`create_deployed_app`, while the service reports it cannot
    assume the app's role yet. Returns the last ``aws()`` Result, whose
    stdout is the deployment as JSON.
    """
    p = None
    with in_directory(root):
        for _ in range(attempts):
            p = aws(
                f'amplifygen3 deploy --app {name} --env {environment} '
                f'--output json {extra}',
                env_vars=env,
            )
            if p.rc == 0 or 'cannot be assumed' not in p.stderr:
                break
            time.sleep(delay)
    return p


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Return a redirect as the response instead of following it."""

    def redirect_request(self, *args, **kwargs):
        return None


def http_request(
    url,
    method='GET',
    headers=None,
    timeout=15,
    data=None,
    follow_redirects=True,
):
    """``(status, headers, body)`` for one request, headers lower-cased.

    ``status`` is ``None`` when no response came back at all. An HTTP error
    status is returned rather than raised, so callers assert on it. With
    ``follow_redirects`` False a redirect is returned as it is, so its
    status and ``location`` can be checked.
    """
    request = urllib.request.Request(
        url,
        method=method,
        headers=headers or {},
        data=data,
    )
    # Verify against the CA bundle the CLI itself uses (AWS_CA_BUNDLE, else
    # the bundled one): the interpreter's own store can be empty, as with a
    # python.org build on macOS.
    context = ssl.create_default_context(
        cafile=os.environ.get('AWS_CA_BUNDLE') or get_cert_path(True),
    )
    handlers = [urllib.request.HTTPSHandler(context=context)]
    if not follow_redirects:
        handlers.append(_NoRedirect())
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(request, timeout=timeout) as response:
            return (
                response.status,
                {k.lower(): v for k, v in response.headers.items()},
                response.read().decode('utf-8', 'replace'),
            )
    except urllib.error.HTTPError as e:
        return (
            e.code,
            {k.lower(): v for k, v in e.headers.items()},
            e.read().decode('utf-8', 'replace'),
        )
    except (urllib.error.URLError, OSError):
        return None, {}, ''


def poll_until(read, done, timeout, interval=5):
    """Call ``read()`` until ``done(value)`` or ``timeout`` seconds pass;
    return the last value either way."""
    deadline = time.monotonic() + timeout
    value = read()
    while not done(value) and time.monotonic() < deadline:
        time.sleep(interval)
        value = read()
    return value


def backend_status(env, name=BACKEND_APP):
    """The app's ``Backend.Status`` from ``app get``, or ``None`` when the app
    or its backend does not exist (or could not be read)."""
    p = aws(f'amplifygen3 app get --app {name} --output json', env_vars=env)
    if p.rc != 0:
        return None
    return dig(json_or_none(p), 'App', 'Backend', 'Status')


def wait_for_backend_status(
    env, wanted, name=BACKEND_APP, timeout=BACKEND_WAIT_SECS, interval=20
):
    """Poll :func:`backend_status` until it is one of ``wanted``; return the
    last status seen, which is not in ``wanted`` on a timeout."""
    deadline = time.monotonic() + timeout
    status = backend_status(env, name)
    while status not in wanted and time.monotonic() < deadline:
        time.sleep(interval)
        status = backend_status(env, name)
    return status


def ensure_two_successful_deployments(env, name):
    """Give ``name`` a second SUCCEEDED deployment; return every id.

    ``promote`` and ``rollback`` need somewhere to move the environment *to*,
    which a single deployment cannot provide. Takes an already-deployed app
    so the second deploy is the only extra work.

    Skips rather than fails when the extra deploy cannot be completed,
    matching the rest of the deploy-dependent fixtures.
    """
    ids = succeeded_deployment_ids(env, name)
    if len(ids) >= 2:
        return ids

    with _in_nextjs_project():
        p = aws(
            f'amplifygen3 deploy --app {name} --env {DEPLOYED_APP_ENV}',
            env_vars=env,
        )

    if p.rc != 0:
        pytest.skip(
            f'could not create a second deployment to promote between: '
            f'{p.stderr}'
        )
    ids = succeeded_deployment_ids(env, name)
    if len(ids) < 2:
        pytest.skip(
            'app still has fewer than two SUCCEEDED deployments after '
            'deploying'
        )
    return ids
