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
"""End-to-end tests for point-in-time restore and resume of a backend.

``backend restore-window``, ``backend restore`` and ``backend resume``,
against the session's shared backend app (``shared_backend_app``), whose
production branch is the one branch restore applies to.

A restore makes a new branch and the restore itself runs for about ten
minutes. These tests check what the command and the service report right
away -- the new branch's name, that it is listed and restoring, that
restoring the same time again returns it, that production is unchanged --
and delete the branch without waiting for the data. They do not read the
restored data back.

``backend resume`` succeeds only on a paused backend, and nothing a
customer runs pauses one. Its refusal on a running backend is always
checked; its success path is checked only in a session that found the
long-lived backend paused by the service and resumed it.

Marked ``end_to_end`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials. The tests that
restore successfully are also marked ``pro_plan``
(``AMPLIFYGEN3_PRO_TESTS=1``): the Basic plan does not support
point-in-time restore.
"""

import datetime

import pytest

from awscli.customizations.amplifygen3.exit_codes import (
    SERVICE_CONFLICT_RC,
    SERVICE_VALIDATION_RC,
)
from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    BACKEND_APP_ENV,
    BACKEND_READY,
    backend_status,
    cleanup,
    dig,
    json_or_none,
    service_env,
)

# Restore applies only to the branch named production.
PRODUCTION_BRANCH = 'production'
# Room for clock skew between this machine and the service.
CLOCK_SKEW = datetime.timedelta(minutes=5)


def parse_time(value):
    return datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))


def restored_branch_name(when):
    """The branch a restore to ``when`` creates: production-<epoch seconds>."""
    return f'{PRODUCTION_BRANCH}-{int(parse_time(when).timestamp())}'


def restore_window(env, app):
    """``(earliest, latest)`` as the service reports them; fails the caller
    when the read fails and skips it when there is no window yet."""
    p = aws(
        f'amplifygen3 backend restore-window --app {app} --output json',
        env_vars=env,
    )
    assert p.rc == 0, p.stderr
    window = json_or_none(p) or {}
    earliest = window.get('EarliestRestorableTime')
    latest = window.get('LatestRestorableTime')
    if not (earliest and latest):
        pytest.skip(f'production has no restore window yet: {window}')
    return earliest, latest


def restore(env, app, when):
    return aws(
        f'amplifygen3 backend restore --app {app} --restore-to-time {when} '
        '--output json',
        env_vars=env,
    )


def branch_names(env, app):
    p = aws(
        f'amplifygen3 branch list --app {app} --env {BACKEND_APP_ENV} '
        '--output json',
        env_vars=env,
    )
    assert p.rc == 0, p.stderr
    branches = (json_or_none(p) or {}).get('branches', [])
    return [b['BranchName'] for b in branches]


def delete_branch(env, app, name):
    cleanup(
        env,
        f'amplifygen3 branch delete --app {app} --env {BACKEND_APP_ENV} '
        f'--name {name} --yes',
        f"restored branch '{name}'",
    )


@pytest.mark.end_to_end
@pytest.mark.usefixtures('use_shared_backend_app')
class TestRestoreWindow(unittest.TestCase):
    """``backend restore-window`` reports the production branch's range."""

    def setUp(self):
        self.env = service_env()
        self.app = self.backend_app.name

    def test_bounds_are_ordered_and_not_in_the_future(self):
        earliest, latest = restore_window(self.env, self.app)
        now = datetime.datetime.now(datetime.timezone.utc)
        self.assertLessEqual(parse_time(earliest), parse_time(latest))
        self.assertLessEqual(parse_time(latest), now + CLOCK_SKEW)

    def test_text_output_names_both_bounds(self):
        p = aws(
            f'amplifygen3 backend restore-window --app {self.app}',
            env_vars=self.env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertIn('Earliest:', p.stdout)
        self.assertIn('Latest:', p.stdout)
        self.assertIn('backend restore --restore-to-time', p.stdout)


@pytest.fixture(scope='class')
def restored(request, shared_backend_app):
    """One restore to the latest restorable time, shared by the class.

    Stores what the tests read as ``self.restored``: the time restored to,
    the first and the repeated restore's Results, and the branch the first
    one reported. The branch is deleted afterwards whether or not it was
    the expected one.
    """
    env = service_env()
    app = shared_backend_app.name
    _, latest = restore_window(env, app)
    first = restore(env, app, latest)
    arn = dig(json_or_none(first), 'BranchArn') or ''
    name = arn.rsplit('/', 1)[-1] if arn else None
    try:
        again = restore(env, app, latest) if name else None
        request.cls.restored = {
            'when': latest,
            'first': first,
            'again': again,
            'arn': arn,
            'name': name,
        }
        yield
    finally:
        if name:
            delete_branch(env, app, name)


@pytest.mark.end_to_end
@pytest.mark.pro_plan
@pytest.mark.usefixtures('use_shared_backend_app', 'restored')
class TestRestore(unittest.TestCase):
    """``backend restore`` makes a new branch and leaves production alone."""

    def setUp(self):
        self.env = service_env()
        self.app = self.backend_app.name

    def test_restore_reports_a_branch_named_for_the_restore_time(self):
        first = self.restored['first']
        self.assertEqual(first.rc, 0, first.stderr)
        self.assertEqual(
            self.restored['name'],
            restored_branch_name(self.restored['when']),
        )
        self.assertIn(
            f'/environment/{BACKEND_APP_ENV}/branch/',
            self.restored['arn'],
        )

    def test_restoring_the_same_time_again_returns_the_same_branch(self):
        again = self.restored['again']
        self.assertIsNotNone(again, 'the first restore reported no branch')
        self.assertEqual(again.rc, 0, again.stderr)
        self.assertEqual(
            dig(json_or_none(again), 'BranchArn'),
            self.restored['arn'],
        )
        names = branch_names(self.env, self.app)
        self.assertEqual(names.count(self.restored['name']), 1, names)

    def test_the_new_branch_is_listed_and_restoring(self):
        name = self.restored['name']
        self.assertIsNotNone(name, 'the restore reported no branch')
        p = aws(
            f'amplifygen3 branch get --app {self.app} --env {BACKEND_APP_ENV} '
            f'--name {name} --output json',
            env_vars=self.env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertIn(
            dig(json_or_none(p), 'Backend', 'Status'),
            ('CREATING', 'READY'),
        )

    def test_production_is_unchanged(self):
        p = aws(
            f'amplifygen3 branch get --app {self.app} --env {BACKEND_APP_ENV} '
            f'--name {PRODUCTION_BRANCH} --output json',
            env_vars=self.env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertEqual(
            dig(json_or_none(p), 'Backend', 'Status'),
            BACKEND_READY,
        )
        # No deployment is repointed at the restored branch.
        p = aws(
            f'amplifygen3 deployment get --app {self.app} '
            f'--env {BACKEND_APP_ENV} --output json',
            env_vars=self.env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertEqual(
            dig(json_or_none(p), 'Branch', 'BranchName'),
            PRODUCTION_BRANCH,
        )


@pytest.mark.end_to_end
@pytest.mark.usefixtures('use_shared_backend_app')
class TestRestoreOutsideTheWindow(unittest.TestCase):
    """A time the window does not contain is refused and makes no branch."""

    def setUp(self):
        self.env = service_env()
        self.app = self.backend_app.name

    def test_a_time_before_the_window_is_refused(self):
        earliest, _ = restore_window(self.env, self.app)
        day_before = parse_time(earliest) - datetime.timedelta(days=1)
        before = day_before.isoformat()
        name = restored_branch_name(before)
        p = restore(self.env, self.app, before)
        if p.rc == 0:
            self.addCleanup(delete_branch, self.env, self.app, name)
        self.assertEqual(p.rc, SERVICE_VALIDATION_RC, p.stderr)
        self.assertNotIn(name, branch_names(self.env, self.app))


@pytest.mark.end_to_end
@pytest.mark.usefixtures('use_shared_backend_app')
class TestResume(unittest.TestCase):
    """``backend resume`` acts only on a paused backend."""

    def setUp(self):
        self.env = service_env()
        self.app = self.backend_app.name

    def test_resume_of_a_running_backend_is_refused(self):
        p = aws(
            f'amplifygen3 backend resume --app {self.app}',
            env_vars=self.env,
        )
        self.assertEqual(p.rc, SERVICE_CONFLICT_RC, p.stderr)
        self.assertIn('PAUSED', p.stderr)
        self.assertEqual(backend_status(self.env, self.app), BACKEND_READY)

    def test_resume_of_a_paused_backend_brings_it_back(self):
        resume = self.backend_app.resume
        if resume is None:
            self.skipTest(
                'the backend was not paused when the session started, so '
                'there was nothing to resume'
            )
        self.assertEqual(resume.rc, 0, resume.stderr)
        self.assertIn(
            (json_or_none(resume) or {}).get('Status'),
            ('RESUMING', 'PAUSING'),
        )
        # The fixture waited for READY before any test ran.
        self.assertEqual(backend_status(self.env, self.app), BACKEND_READY)


if __name__ == '__main__':
    unittest.main()
