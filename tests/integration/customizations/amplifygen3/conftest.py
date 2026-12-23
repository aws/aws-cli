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
"""Gating for amplifygen3 end-to-end integration tests.

Tests marked ``@pytest.mark.end_to_end`` drive real service commands
(create/get/list/delete against the amplifygen3 service), so they need
live service access and credentials. They are skipped unless
``AMPLIFYGEN3_INTEG_TESTS=1`` is set.

Nothing in this repository sets that variable; the caller supplies it,
because these suites create and delete real billed resources against
whatever account the ambient credentials point at::

    AMPLIFYGEN3_INTEG_TESTS=1 pytest tests/integration/customizations/amplifygen3

Credentials and region come from the environment; ``service_env`` fills in
a default region, so the variable above is the only one required.

Which entry points reach this directory: ``scripts/ci/run-tests`` collects
``unit/`` and ``functional/`` by default and so never does, while
``scripts/ci/run-integ-tests`` does. A run of ``run-integ-tests`` without
the variable runs the local suites and skips every ``end_to_end`` suite.

The local suites are unmarked and always run: help, argument validation,
error output, and most of telemetry. Telemetry is split -- the suite that
asserts the metric for a *successful* command needs credentials and is
marked, while the rest drive a command that fails locally and still emits.

The backend suites (``test_backend_pitr.py``,
``test_publishable_key_rotation.py``) share one long-lived app with a
backend, ``BACKEND_APP`` in ``service_utils``, deployed to production. The
first run in an account creates it and nothing here deletes it: restore
needs backup history that a fresh backend lacks. It stays in the account,
billed, between runs.

Tests marked ``@pytest.mark.baseline`` are the subset the release pipeline
runs as its own validation: the ``app`` lifecycle, what ``app create``
writes, and the ``env`` and ``var`` lifecycles. They call the service and
create and delete real resources exactly like an ``end_to_end`` suite, so
they are gated the same way -- they just have a second gate,
``AMPLIFYGEN3_BASELINE_TESTS=1``, which only the release pipeline sets.
Either variable runs them, so ``AMPLIFYGEN3_INTEG_TESTS=1`` still runs
every suite in this directory. The separate marker is the point: the
pipeline opts in to these four without opting in to the long ones
(backend, firewall, network).

Tests marked ``@pytest.mark.local_stack`` drive the ``local`` commands
against a real container, so they need Docker and
credentials that can pull the image. They are skipped unless
``AMPLIFYGEN3_LOCAL_TESTS=1``, so the default suite needs no Docker. Once
opted in, a missing Docker daemon fails them rather than skipping
(``local_utils.py``).

Tests marked ``@pytest.mark.pro_plan`` need a Pro plan account, for a
Pro-only feature or more environments or backends than Basic allows. They
are skipped unless ``AMPLIFYGEN3_PRO_TESTS=1``.

Every marker is registered here rather than in the shared pyproject.toml so
this gating stays scoped to the amplifygen3 tests.
"""

import os
import shutil
import tempfile
from collections import namedtuple

import pytest

from awscli.testutils import aws
from tests.integration.customizations.amplifygen3.local_utils import (
    LOCAL_TESTS_ENV,
)
from tests.integration.customizations.amplifygen3.service_utils import (
    BACKEND_APP,
    BACKEND_APP_ENV,
    BACKEND_PAUSED_STATES,
    BACKEND_READY,
    backend_status,
    create_app,
    create_deployed_app,
    delete_app_checked,
    deploy_backend_app,
    ensure_two_successful_deployments,
    random_name,
    service_env,
    succeeded_deployment_ids,
    wait_for_backend_status,
    write_backend_project,
)

#: The shared backend app as the backend suites see it. ``resume`` is the
#: ``backend resume`` Result when the session found the backend paused and
#: resumed it, else ``None``.
BackendApp = namedtuple('BackendApp', 'name project_dir resume')


@pytest.fixture(scope='session')
def shared_app():
    """One app created once for the whole session and deleted at the end.

    Suites that need an existing app (var, integration, logs) share this
    rather than each provisioning their own. Yields the app name.
    """
    env = service_env()
    name = random_name('amplifygen3-shared')
    # Delete runs even when create fails. A failed `app create` can still
    # leave the app registered: it registers the app first,
    # then writes the config and installs the adapter, and its rollback only
    # removes the IAM roles. So the create goes inside the try, not before it
    # -- otherwise a skip on create failure would leave the app behind.
    try:
        result = create_app(env, name)
        if result.rc != 0:
            pytest.skip(f'could not create shared app: {result.stderr}')
        yield name
    finally:
        delete_app_checked(env, name)


@pytest.fixture
def use_shared_app(request, shared_app):
    """Bridge the session fixture into unittest.TestCase suites.

    unittest tests can't take fixture args, so expose the shared app name
    as ``self.shared_app_name`` via the class.
    """
    request.cls.shared_app_name = shared_app


@pytest.fixture(scope='session')
def shared_deployed_app():
    """One deployed app created once for the whole session, deleted at the end.

    Every deploy-dependent suite shares it, so the slow deploy happens once
    per run rather than once per suite. The name is random per session, so
    concurrent runs get their own app instead of racing for a shared one.
    Yields the app name.
    """
    env = service_env()
    name = random_name('amplifygen3-e2e-deployed')
    # Delete runs even when create or deploy fails, for the reason spelled
    # out in `shared_app`: `app create` registers the app first, so a skip
    # inside `create_deployed_app` would otherwise leave it behind.
    try:
        yield create_deployed_app(env, name)
    finally:
        delete_app_checked(env, name)


@pytest.fixture
def use_shared_deployed_app(request, shared_deployed_app):
    """Expose the shared deployed app name as ``self.deployed_app_name``."""
    request.cls.deployed_app_name = shared_deployed_app


@pytest.fixture(scope='session')
def shared_app_with_two_deployments(shared_deployed_app):
    """The shared deployed app, guaranteed to have two SUCCEEDED deployments.

    ``promote`` and ``rollback`` need a second deployment to move between.
    Depends on ``shared_deployed_app`` so the two fixtures share one app and
    one teardown, leaving the second deploy as the only extra work.
    Returns ``(app_name, ids)``.
    """
    ids = ensure_two_successful_deployments(service_env(), shared_deployed_app)
    return shared_deployed_app, ids


@pytest.fixture
def use_two_deployments(request, shared_app_with_two_deployments):
    """Expose the pair as ``self.deployed_app_name`` / ``self.deployment_ids``."""
    app, ids = shared_app_with_two_deployments
    request.cls.deployed_app_name = app
    request.cls.deployment_ids = ids


@pytest.fixture(scope='session')
def shared_backend_app():
    """The long-lived app with a backend, ready on its production branch.

    Never deleted (see ``BACKEND_APP`` in ``service_utils``). Each session
    scaffolds the project afresh, for suites that deploy again, and brings
    the backend to READY:

    * an idle backend the service paused is resumed with ``backend
      resume``, which is the only way that command's success path can be
      reached, since nothing a customer runs pauses one;
    * production is deployed only when it has no succeeded deployment,
      which creates the app and its backend on the first run in an account.

    Skips, like the other app fixtures, when the backend cannot be brought
    to READY. Yields a :class:`BackendApp`.
    """
    env = service_env()
    project_dir = tempfile.mkdtemp(prefix=f'{BACKEND_APP}-')
    try:
        write_backend_project(env, project_dir)
        resume = None
        status = backend_status(env)
        if status == 'PAUSING':
            status = wait_for_backend_status(env, ('PAUSED',))
        if status in BACKEND_PAUSED_STATES:
            resume = aws(
                f'amplifygen3 backend resume --app {BACKEND_APP} '
                '--output json',
                env_vars=env,
            )
            if resume.rc != 0:
                pytest.skip(f'could not resume the backend: {resume.stderr}')
        if not succeeded_deployment_ids(env, BACKEND_APP, BACKEND_APP_ENV):
            p = deploy_backend_app(env, project_dir)
            if p.rc != 0:
                pytest.skip(f'could not deploy the backend app: {p.stderr}')
        status = wait_for_backend_status(env, (BACKEND_READY,))
        if status != BACKEND_READY:
            pytest.skip(f'the backend did not reach READY (status: {status})')
        yield BackendApp(BACKEND_APP, project_dir, resume)
    finally:
        shutil.rmtree(project_dir, ignore_errors=True)


@pytest.fixture
def use_shared_backend_app(request, shared_backend_app):
    """Expose the shared backend app as ``self.backend_app``."""
    request.cls.backend_app = shared_backend_app


# marker -> (opt-in env vars, what the tests need). Any one of a marker's
# variables set to 1 runs its tests, which is what lets ``baseline`` run both
# for the release pipeline, which sets only AMPLIFYGEN3_BASELINE_TESTS, and
# for a developer running the whole suite with AMPLIFYGEN3_INTEG_TESTS.
GATED_MARKERS = {
    'end_to_end': (
        ('AMPLIFYGEN3_INTEG_TESTS',),
        'live service access and credentials',
    ),
    'baseline': (
        ('AMPLIFYGEN3_INTEG_TESTS', 'AMPLIFYGEN3_BASELINE_TESTS'),
        'live service access and credentials',
    ),
    'local_stack': (
        (LOCAL_TESTS_ENV,),
        'Docker and credentials that can pull the amplify-local image',
    ),
    'pro_plan': (
        ('AMPLIFYGEN3_PRO_TESTS',),
        'an account on the Pro plan',
    ),
}


def _gates(env_vars):
    """``A=1``, or ``A=1 or B=1`` for a marker with more than one gate."""
    return ' or '.join(f'{name}=1' for name in env_vars)


def pytest_configure(config):
    for marker, (env_vars, needs) in GATED_MARKERS.items():
        config.addinivalue_line(
            'markers',
            f'{marker}: requires {needs}; runs only when {_gates(env_vars)}',
        )


def pytest_collection_modifyitems(config, items):
    for marker, (env_vars, needs) in GATED_MARKERS.items():
        if any(os.environ.get(name) == '1' for name in env_vars):
            continue
        skip = pytest.mark.skip(
            reason=(
                f'{marker} test: needs {needs}; set {_gates(env_vars)} to run'
            ),
        )
        for item in items:
            if marker in item.keywords:
                item.add_marker(skip)
