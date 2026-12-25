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
import os
import shlex
import ssl
import tempfile
import unittest
import urllib.request
from io import StringIO
from unittest.mock import MagicMock, patch

import botocore
from botocore.exceptions import ParamValidationError

from awscli.botocore.httpsession import get_cert_path
from awscli.customizations.amplifygen3.deploy import readiness
from awscli.customizations.amplifygen3.deploy.readiness import (
    NOT_SERVING,
    READINESS_POLL_SECONDS,
    READINESS_REQUEST_TIMEOUT_SECONDS,
    READINESS_TIMEOUT_SECONDS,
    REFUSED,
    SERVING,
    backend_url,
    migrations_summary,
    opener_for,
    probe_state,
    probe_status,
    report_readiness,
    wait_until_answering,
)
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from tests.unit.customizations.amplifygen3.loopback_http import (
    LoopbackServer,
    QuietHandler,
)

_SITE = 'https://preview-x--my-app.amplify.app'
# Plain urllib with redirects off, for the loopback probes.
# The loopback servers must be reached directly, even if a proxy is set in
# the environment the module is imported in.
_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), readiness._NoRedirect
)
_HEALTH = 'https://abc.backend.example/health'


class _Server(LoopbackServer):
    """A loopback HTTP server answering each path with a fixed status."""

    def __init__(self, routes):
        hits = self.hits = []

        class Handler(QuietHandler):
            def do_GET(self):
                hits.append(self.path)
                status, location = routes.get(self.path, (404, None))
                self.send_response(status)
                if location:
                    self.send_header('Location', location)
                self.send_header('Content-Length', '0')
                self.end_headers()

        super().__init__(Handler)


class TestProbeStatus(unittest.TestCase):
    def test_reads_the_status_of_each_answer(self):
        routes = {
            '/ok': (200, None),
            '/refused': (403, None),
            '/down': (503, None),
        }
        with _Server(routes) as server:
            for path, code in (
                ('/ok', 200),
                ('/refused', 403),
                ('/down', 503),
                ('/missing', 404),
            ):
                self.assertEqual(
                    probe_status(server.base + path, 2, _OPENER), code
                )

    def test_reports_a_redirect_without_following_it(self):
        routes = {'/': (302, '/signin'), '/signin': (200, None)}
        with _Server(routes) as server:
            self.assertEqual(probe_status(server.base + '/', 2, _OPENER), 302)
        self.assertEqual(server.hits, ['/'])

    def test_no_answer_is_none(self):
        self.assertIsNone(probe_status('http://127.0.0.1:1/', 2, _OPENER))

    def test_an_unusable_url_is_none(self):
        self.assertIsNone(probe_status('not a url', 2, _OPENER))


def _ca_count(opener):
    """How many CA certificates the opener's HTTPS context trusts."""
    handlers = [
        h
        for h in opener.handlers
        if isinstance(h, urllib.request.HTTPSHandler)
    ]
    return handlers[0]._context.cert_store_stats()['x509_ca']


def _bundle_count(path):
    return ssl.create_default_context(cafile=path).cert_store_stats()[
        'x509_ca'
    ]


class TestOpenerFor(unittest.TestCase):
    def setUp(self):
        # One CA no system store can stand in for: the first certificate of
        # the CLI's bundled cacert.pem, alone in its own file.
        bundled = os.path.join(
            os.path.dirname(botocore.__file__), 'cacert.pem'
        )
        with open(bundled) as f:
            pem = f.read()
        end = '-----END CERTIFICATE-----'
        first = pem[pem.index('-----BEGIN CERTIFICATE-----') : pem.index(end)]
        tmp = tempfile.NamedTemporaryFile(
            'w',
            suffix='.pem',
            delete=False,
        )
        with tmp:
            tmp.write(first + end + '\n')
        self.addCleanup(os.unlink, tmp.name)
        self.one_ca = tmp.name

    def test_trusts_exactly_the_configured_ca_bundle(self):
        self.assertEqual(_ca_count(opener_for(self.one_ca)), 1)

    def test_no_ca_bundle_trusts_the_cli_bundle(self):
        # Not the interpreter's default store, which can be empty.
        expected = _bundle_count(get_cert_path(True))
        self.assertEqual(_ca_count(opener_for(None)), expected)
        self.assertEqual(_ca_count(opener_for('')), expected)

    def test_an_unreadable_ca_bundle_falls_back_to_the_cli_bundle(self):
        self.assertEqual(
            _ca_count(opener_for('/no/such/ca.pem')),
            _bundle_count(get_cert_path(True)),
        )

    def test_the_ca_bundle_opener_still_reports_redirects(self):
        routes = {'/': (302, '/signin'), '/signin': (200, None)}
        with _Server(routes) as server:
            code = probe_status(server.base + '/', 2, opener_for(self.one_ca))
        self.assertEqual(code, 302)
        self.assertEqual(server.hits, ['/'])


class TestProbeState(unittest.TestCase):
    def test_states(self):
        for code, state in (
            (200, SERVING),
            (204, SERVING),
            (302, SERVING),
            (401, REFUSED),
            (403, REFUSED),
            (404, NOT_SERVING),
            (421, NOT_SERVING),
            (502, NOT_SERVING),
            (None, NOT_SERVING),
        ):
            self.assertEqual(probe_state(code), state, code)


class _Clock:
    """A fake monotonic clock: each probe costs ``probe_cost`` seconds, cut
    to its timeout unless ``outlasts_timeout`` (a DNS lookup the request
    timeout does not bound), and each sleep exactly what was asked."""

    def __init__(self, answers, probe_cost=0.5, outlasts_timeout=False):
        self.t = 1000.0
        self.answers = {url: list(codes) for url, codes in answers.items()}
        self.probe_cost = probe_cost
        self.outlasts_timeout = outlasts_timeout
        self.probes = []
        self.timeouts = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds

    def probe(self, url, timeout):
        self.probes.append(url)
        self.timeouts.append(timeout)
        self.t += (
            self.probe_cost
            if self.outlasts_timeout
            else min(self.probe_cost, timeout)
        )
        codes = self.answers[url]
        return codes.pop(0) if len(codes) > 1 else codes[0]


class TestWaitUntilAnswering(unittest.TestCase):
    def _wait(self, clock, urls, on_wait=None):
        return wait_until_answering(
            urls,
            clock.probe,
            on_wait=on_wait,
            _sleep=clock.sleep,
            _now=clock.now,
        )

    def test_stops_as_soon_as_every_url_answers(self):
        clock = _Clock({_SITE: [200], _HEALTH: [200]})
        results = self._wait(clock, [_HEALTH, _SITE])
        self.assertEqual(clock.probes, [_HEALTH, _SITE])
        self.assertEqual(
            results[_SITE],
            {
                'Url': _SITE,
                'Status': SERVING,
                'HttpStatus': 200,
                'WaitedSeconds': 1,
            },
        )

    def test_retries_until_the_url_answers(self):
        clock = _Clock({_SITE: [421, 502, 200]})
        waits = []
        results = self._wait(clock, [_SITE], on_wait=waits.append)
        self.assertEqual(clock.probes, [_SITE] * 3)
        self.assertEqual(results[_SITE]['Status'], SERVING)
        # Announced once, before the first wait, with the last answer.
        self.assertEqual(len(waits), 1)
        self.assertEqual(waits[0][0]['HttpStatus'], 421)

    def test_an_answered_url_is_not_probed_again(self):
        clock = _Clock({_HEALTH: [200], _SITE: [502, 403]})
        results = self._wait(clock, [_HEALTH, _SITE])
        self.assertEqual(clock.probes, [_HEALTH, _SITE, _SITE])
        self.assertEqual(results[_SITE]['Status'], REFUSED)

    def test_gives_up_at_the_bound_with_the_last_answer(self):
        clock = _Clock({_SITE: [502]})
        start = clock.t
        results = self._wait(clock, [_SITE])
        self.assertEqual(results[_SITE]['Status'], NOT_SERVING)
        self.assertEqual(results[_SITE]['HttpStatus'], 502)
        self.assertLessEqual(clock.t - start, READINESS_TIMEOUT_SECONDS)
        self.assertGreaterEqual(
            clock.t - start,
            READINESS_TIMEOUT_SECONDS - READINESS_POLL_SECONDS,
        )

    def test_a_slow_probe_never_carries_the_wait_past_the_bound(self):
        clock = _Clock({_SITE: [None]}, probe_cost=10)
        start = clock.t
        self._wait(clock, [_SITE])
        self.assertLessEqual(clock.t - start, READINESS_TIMEOUT_SECONDS)
        self.assertEqual(
            max(clock.timeouts), READINESS_REQUEST_TIMEOUT_SECONDS
        )

    def test_every_url_is_probed_at_least_once(self):
        # The health probe hangs past the whole bound; the site still gets
        # its one probe.
        clock = _Clock(
            {_HEALTH: [None], _SITE: [200]},
            probe_cost=READINESS_TIMEOUT_SECONDS + 5,
            outlasts_timeout=True,
        )
        results = self._wait(clock, [_HEALTH, _SITE])
        self.assertEqual(clock.probes, [_HEALTH, _SITE])
        self.assertEqual(results[_SITE]['Status'], SERVING)
        self.assertEqual(results[_HEALTH]['Status'], NOT_SERVING)

    def test_no_urls_probes_nothing(self):
        clock = _Clock({})
        self.assertEqual(self._wait(clock, []), {})


class TestMigrationsSummary(unittest.TestCase):
    def test_several_applied_names_the_newest(self):
        self.assertEqual(
            migrations_summary(
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': [
                        '20261102000000_b.sql',
                        '20261101000000_a.sql',
                    ],
                    'SkippedMigrationNames': ['20261001000000_base.sql'],
                }
            ),
            '2 migrations applied (newest 20261102000000_b), '
            '1 already applied',
        )

    def test_one_applied(self):
        self.assertEqual(
            migrations_summary(
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': ['20261101000000_a.sql'],
                }
            ),
            '1 migration applied (20261101000000_a)',
        )

    def test_nothing_new(self):
        self.assertEqual(
            migrations_summary(
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': [],
                    'SkippedMigrationNames': ['a.sql', 'b.sql'],
                }
            ),
            'no new migrations, 2 already applied',
        )

    def test_a_step_with_nothing_to_apply(self):
        # A migration step with nothing to apply is SUCCEEDED with an empty
        # AppliedMigrationNames.
        self.assertEqual(
            migrations_summary(
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': [],
                    'SkippedMigrationNames': [],
                }
            ),
            'no migrations to apply',
        )

    def test_no_run_reported(self):
        self.assertEqual(migrations_summary(None), 'no migration run reported')

    def test_an_unexpected_status_is_named(self):
        self.assertEqual(
            migrations_summary({'Status': 'IN_PROGRESS'}),
            'no migrations to apply (migration run IN_PROGRESS)',
        )


class TestBackendUrl(unittest.TestCase):
    def test_reads_the_injected_variable(self):
        self.assertEqual(
            backend_url(
                {
                    'EnvironmentVariables': [
                        {'Key': 'OTHER', 'Value': 'x', 'Type': 'PLAINTEXT'},
                        {
                            'Key': 'AMPLIFY_BACKEND_URL',
                            'Value': 'https://b',
                            'Type': 'PLAINTEXT',
                        },
                    ]
                }
            ),
            'https://b',
        )

    def test_a_sensitive_value_is_unknown(self):
        self.assertIsNone(
            backend_url(
                {
                    'EnvironmentVariables': [
                        {'Key': 'AMPLIFY_BACKEND_URL', 'Type': 'SENSITIVE'},
                    ]
                }
            )
        )

    def test_no_variables(self):
        self.assertIsNone(backend_url({}))


class TestReportReadiness(unittest.TestCase):
    _DEPLOYMENT = {
        'DeploymentId': 'd-1',
        'Status': 'SUCCEEDED',
        'Steps': {
            'Migration': {
                'Status': 'SUCCEEDED',
                'AppliedMigrationNames': ['20261101000000_a.sql'],
            }
        },
        'EnvironmentVariables': [
            {
                'Key': 'AMPLIFY_BACKEND_URL',
                'Value': 'https://abc.backend.example/',
                'Type': 'PLAINTEXT',
            },
        ],
    }

    # What GetDeployment returns for a deployment of an app the service made
    # without a backend: no AMPLIFY_BACKEND_URL to probe, and no migration
    # step, because nothing ran one.
    _DEPLOYMENT_WITHOUT_BACKEND = {
        'DeploymentId': 'd-1',
        'Status': 'SUCCEEDED',
        'EnvironmentVariables': [],
    }

    def _report(
        self,
        answers,
        *,
        has_backend=True,
        status='READY',
        visit_url=_SITE,
        get_app_error=None,
        deployment=None,
    ):
        api = MagicMock()
        if get_app_error is not None:
            api.get_app.side_effect = get_app_error
        elif status is None:
            # An app with no backend at all: GetApp succeeds and the Backend
            # member is absent, which is not the same as a read that failed.
            api.get_app.return_value = {'AppName': 'my-app'}
        else:
            api.get_app.return_value = {
                'AppName': 'my-app',
                'Backend': {'Status': status},
            }
        clock = _Clock(answers)
        with patch('sys.stdout', new_callable=StringIO) as out:
            block = report_readiness(
                api,
                'my-app',
                'preview',
                self._DEPLOYMENT if deployment is None else deployment,
                visit_url=visit_url,
                has_backend=has_backend,
                _probe=clock.probe,
                _sleep=clock.sleep,
                _now=clock.now,
            )
        return block, out.getvalue(), api, clock

    def test_a_url_that_never_answers_is_a_bounded_note(self):
        block, out, _, _ = self._report({_HEALTH: [200], _SITE: [502]})
        self.assertIn(
            f'→ Waiting up to {READINESS_TIMEOUT_SECONDS}s for '
            f'{_SITE} to answer\n',
            out,
        )
        self.assertIn(
            f'… {_SITE} did not answer within '
            f'{READINESS_TIMEOUT_SECONDS}s (last: HTTP 502). The deployment '
            'succeeded; check the URL before you share it. The app\'s own '
            "errors: 'aws amplifygen3 logs get --app my-app --env preview'\n",
            out,
        )
        self.assertEqual(block['Site']['Status'], NOT_SERVING)

    def test_a_url_that_gives_no_response_says_to_check_it_by_hand(self):
        # Nothing came back, so the app's logs have no error to show: the
        # reader is sent to the URL itself, not to ``logs get``.
        block, out, _, _ = self._report({_HEALTH: [200], _SITE: [None]})
        self.assertIn(
            f'… {_SITE} did not answer within '
            f'{READINESS_TIMEOUT_SECONDS}s (last: no answer). The deployment '
            'succeeded; check the URL yourself before you share it, in a '
            f'browser or with: curl -I {_SITE}\n',
            out,
        )
        self.assertNotIn('logs get', out)
        self.assertEqual(block['Site']['Status'], NOT_SERVING)
        self.assertIsNone(block['Site']['HttpStatus'])

    def test_a_status_that_came_back_still_points_at_the_logs(self):
        for code in (500, 502, 503, 404):
            with self.subTest(code):
                _, out, _, _ = self._report({_HEALTH: [200], _SITE: [code]})
                self.assertIn(f'(last: HTTP {code})', out)
                self.assertIn(
                    "The app's own errors: 'aws amplifygen3 logs get "
                    "--app my-app --env preview'",
                    out,
                )
                self.assertNotIn('curl', out)

    def test_the_curl_command_quotes_a_url_the_shell_would_split(self):
        url = 'https://preview-x--my-app.amplify.app/a?b=1&c=2'
        _, out, _, _ = self._report(
            {_HEALTH: [200], url: [None]}, visit_url=url
        )
        # Pasted into a shell as printed, the URL stays one argument.
        self.assertIn(f"with: curl -I {shlex.quote(url)}\n", out)
        self.assertEqual(shlex.split(out.splitlines()[-1])[-1], url)

    def test_a_backend_health_probe_with_no_response_is_unchanged(self):
        # Only the site line changed: /health keeps its text, with no hint.
        block, out, _, _ = self._report({_HEALTH: [None], _SITE: [200]})
        self.assertIn(
            f'/health did not answer within {READINESS_TIMEOUT_SECONDS}s '
            '(last: no answer)\n',
            out,
        )
        self.assertNotIn('curl', out)
        self.assertNotIn('logs get', out)
        self.assertIsNone(block['Backend']['Health']['HttpStatus'])

    def test_a_url_that_answers_late_says_after_how_long(self):
        _, out, _, _ = self._report({_HEALTH: [200], _SITE: [421, 421, 200]})
        self.assertRegex(out, rf'✓ {_SITE} answers 200 after \d+s\n')

    def test_an_unhealthy_backend_is_not_marked_done(self):
        block, out, _, _ = self._report({_HEALTH: [503], _SITE: [200]})
        self.assertIn(
            '… Backend READY: 1 migration applied (20261101000000_a); '
            f'/health did not answer within {READINESS_TIMEOUT_SECONDS}s '
            '(last: HTTP 503)\n',
            out,
        )
        self.assertEqual(block['Backend']['Health']['Status'], NOT_SERVING)

    def test_a_backend_that_is_not_ready_is_not_marked_done(self):
        _, out, _, _ = self._report(
            {_HEALTH: [200], _SITE: [200]},
            status='PAUSED',
        )
        self.assertIn('… Backend PAUSED: 1 migration applied', out)

    def test_the_backend_line_names_the_branch_the_deployment_ran_on(self):
        deployment = dict(
            self._DEPLOYMENT,
            Branch={
                'BranchName': 'source-upload',
                'BranchArn': (
                    'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/'
                    'environment/preview/branch/source-upload'
                ),
            },
        )
        with patch.object(self, '_DEPLOYMENT', deployment):
            _, out, _, _ = self._report({_HEALTH: [200], _SITE: [200]})
        self.assertIn(
            '✓ Backend READY on branch source-upload: 1 migration applied',
            out,
        )

    def test_no_branch_reported_leaves_the_line_unchanged(self):
        _, out, _, _ = self._report({_HEALTH: [200], _SITE: [200]})
        self.assertIn('✓ Backend READY: 1 migration applied', out)

    def test_probes_health_under_the_backend_url(self):
        _, _, _, clock = self._report({_HEALTH: [200], _SITE: [200]})
        # The trailing slash of the injected URL is not doubled.
        self.assertEqual(clock.probes, [_HEALTH, _SITE])

    def test_frontend_only_reads_no_backend_status(self):
        block, out, api, clock = self._report(
            {_SITE: [200]},
            has_backend=False,
        )
        api.get_app.assert_not_called()
        self.assertEqual(clock.probes, [_SITE])
        self.assertEqual(out, f'✓ {_SITE} answers 200\n')
        self.assertIsNone(block['Backend'])

    def test_no_visit_url_probes_only_the_backend(self):
        block, out, _, clock = self._report({_HEALTH: [200]}, visit_url=None)
        self.assertEqual(clock.probes, [_HEALTH])
        self.assertIsNone(block['Site'])
        self.assertTrue(out.startswith('✓ Backend READY'))

    def test_a_failed_status_read_is_named(self):
        block, out, _, _ = self._report(
            {_HEALTH: [200], _SITE: [200]},
            get_app_error=AmplifyError('Rate exceeded'),
        )
        self.assertIn('… Backend status unknown (Rate exceeded): ', out)
        self.assertIsNone(block['Backend']['Status'])

    def test_an_app_the_service_made_without_a_backend_says_so(self):
        # amplify.jsonc declared a backend (has_backend), but GetApp reports
        # none and the read did not fail. That is not "unknown".
        block, out, _, clock = self._report(
            {_SITE: [200]},
            status=None,
            deployment=self._DEPLOYMENT_WITHOUT_BACKEND,
        )
        self.assertIn(
            '… This app has no backend, though amplify.jsonc declares one: '
            'the deployment is frontend only.\n',
            out,
        )
        self.assertNotIn('unknown', out)
        # Nothing to wait for: there is no backend URL to probe, so the
        # readiness check must not spend its budget on one.
        self.assertEqual(clock.probes, [_SITE])
        self.assertNotIn(f'{READINESS_TIMEOUT_SECONDS}s', out)
        self.assertIsNone(block['Backend']['Status'])

    # The two None statuses have to stay distinguishable.
    def test_no_backend_and_an_unreadable_status_read_differently(self):
        _, absent, _, _ = self._report(
            {_SITE: [200]},
            status=None,
            deployment=self._DEPLOYMENT_WITHOUT_BACKEND,
        )
        _, unreadable, _, _ = self._report(
            {_HEALTH: [200], _SITE: [200]},
            get_app_error=AmplifyError('Rate exceeded'),
        )
        self.assertIn('has no backend', absent)
        self.assertNotIn('has no backend', unreadable)
        self.assertIn('status unknown', unreadable)
        self.assertNotIn('status unknown', absent)

    def test_a_bare_host_is_probed_over_https(self):
        _, out, _, clock = self._report(
            {'https://d-1--my-app.amplify.app': [200]},
            has_backend=False,
            visit_url='d-1--my-app.amplify.app',
        )
        self.assertEqual(clock.probes, ['https://d-1--my-app.amplify.app'])
        self.assertIn('https://d-1--my-app.amplify.app answers 200', out)

    def test_a_botocore_error_reading_the_status_is_named(self):
        block, out, _, _ = self._report(
            {_HEALTH: [200], _SITE: [200]},
            get_app_error=ParamValidationError(report='bad app name'),
        )
        self.assertIn('… Backend status unknown (Parameter validation', out)
        self.assertIsNone(block['Backend']['Status'])

    def test_an_unexpected_error_stops_the_check_and_not_the_command(self):
        def broken(url, timeout):
            raise RuntimeError('boom')

        with patch('sys.stdout', new_callable=StringIO) as out:
            block = report_readiness(
                MagicMock(),
                'my-app',
                'preview',
                self._DEPLOYMENT,
                visit_url=_SITE,
                has_backend=False,
                _probe=broken,
            )
        self.assertIsNone(block)
        self.assertIn(
            '… Readiness check failed (boom). The deployment succeeded.\n',
            out.getvalue(),
        )

    def test_ctrl_c_stops_the_check_and_not_the_command(self):
        api = MagicMock()
        api.get_app.return_value = {'Backend': {'Status': 'READY'}}

        def interrupted(url, timeout):
            raise KeyboardInterrupt

        with patch('sys.stdout', new_callable=StringIO) as out:
            block = report_readiness(
                api,
                'my-app',
                'preview',
                self._DEPLOYMENT,
                visit_url=_SITE,
                has_backend=True,
                _probe=interrupted,
            )
        self.assertIsNone(block)
        self.assertIn(
            '… Readiness check stopped. The deployment succeeded.\n',
            out.getvalue(),
        )

    def test_the_block_is_what_json_reports(self):
        block, _, _, _ = self._report({_HEALTH: [200], _SITE: [200]})
        self.assertEqual(set(block), {'Backend', 'Site'})
        self.assertEqual(block['Backend']['Status'], 'READY')
        self.assertEqual(block['Backend']['Health']['Url'], _HEALTH)
        self.assertEqual(block['Site']['Url'], _SITE)


if __name__ == '__main__':
    unittest.main()
