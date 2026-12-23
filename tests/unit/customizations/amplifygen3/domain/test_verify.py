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
"""Unit tests for ``DomainVerifyCommand`` (``aws amplifygen3 domain verify``)."""

import io
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.domain.verify import DomainVerifyCommand
from awscli.customizations.amplifygen3.error_category import (
    CUSTOMER_ERROR,
    SERVICE_ERROR,
)
from awscli.customizations.amplifygen3.exceptions import (
    AuthError,
    ConfigError,
    AmplifyError,
    AmplifyResourceNotFoundError,
    AmplifyServiceError,
)
from awscli.customizations.amplifygen3.telemetry.error_classifier import (
    Outcome,
    classify_outcome,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    DELETING_RC,
    GENERAL_ERROR_RC,
    IN_PROGRESS_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)


def _resp(status):
    return {'DomainName': 'www.acme.com', 'DomainStatus': status}


def _make_session():
    session = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {'Account': '1'}
    session.create_client.return_value = sts
    return session


def _make_args(
    domain='www.acme.com', watch=False, timeout='10m', app=None, config=None
):
    args = MagicMock()
    args.domain = domain
    args.watch = watch
    args.timeout = timeout
    args.app = app
    args.config = config
    return args


def _make_globals(output=None):
    pg = MagicMock()
    pg.region = 'us-east-1'
    pg.endpoint_url = None
    pg.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    pg.query = None
    pg.color = 'off'
    return pg


_DEFAULT = object()


class _FakeClock:
    """A self-contained stand-in for the ``time`` module used by ``verify``.

    Patched onto ``verify.time`` as a whole so the real ``time`` module is
    never mutated -- otherwise framework/telemetry code would consume a
    ``monotonic`` ``side_effect`` list and the watch loop could spin. When
    the supplied ``monotonic`` values are exhausted the last value is
    repeated forever (so the timeout check always eventually fires and the
    loop can never run unbounded). ``sleep`` is a no-op.
    """

    def __init__(self, monotonic_values):
        self._values = list(monotonic_values) if monotonic_values else [0.0]
        self.sleep_calls = []

    def monotonic(self):
        if len(self._values) > 1:
            return self._values.pop(0)
        return self._values[0]

    def sleep(self, seconds):
        self.sleep_calls.append(seconds)


def _run(
    args=None,
    *,
    get_result=_DEFAULT,
    get_side_effect=None,
    resolve_return='my-app',
    resolve_side_effect=None,
    creds_side_effect=None,
    monotonic_values=None,
    output=None,
):
    cmd = DomainVerifyCommand(_make_session())
    args = args or _make_args()
    fake_clock = _FakeClock(monotonic_values if monotonic_values else [0.0])
    with (
        patch(
            'awscli.customizations.amplifygen3.domain.verify.AmplifyApiClient'
        ) as api_cls,
        patch(
            'awscli.customizations.amplifygen3.domain.verify.validate_aws_credentials'
        ) as creds,
        patch(
            'awscli.customizations.amplifygen3.domain.verify._resolve_app_or_exit'
        ) as resolve,
        patch(
            'awscli.customizations.amplifygen3.domain.verify.time', fake_clock
        ),
    ):
        api = api_cls.return_value
        if get_side_effect is not None:
            api.get_domain_association.side_effect = get_side_effect
        elif get_result is _DEFAULT:
            api.get_domain_association.return_value = _resp('ACTIVE')
        else:
            api.get_domain_association.return_value = get_result

        if resolve_side_effect is not None:
            resolve.side_effect = resolve_side_effect
        else:
            resolve.return_value = resolve_return
        if creds_side_effect is not None:
            creds.side_effect = creds_side_effect

        out, err = io.StringIO(), io.StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', err):
            rc = cmd._run_main(args, _make_globals(output))
    return rc, out.getvalue(), err.getvalue(), api_cls


# ---------------------------------------------------------------------------
# Single check (no --watch) — exit-code contract
# ---------------------------------------------------------------------------


class TestSingleCheck(unittest.TestCase):
    def test_active_rc0(self):
        rc, out, _, _ = _run(get_result=_resp('ACTIVE'))
        self.assertEqual(rc, 0)
        self.assertEqual(out, '\u2713 www.acme.com is active\n')

    def test_error_is_a_failure(self):
        rc, out, _, _ = _run(get_result=_resp('CREATE_FAILED'))
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(out, '\u2717 www.acme.com failed to verify\n')

    def test_error_includes_status_message(self):
        rc, out, _, _ = _run(
            get_result={
                'DomainName': 'www.acme.com',
                'DomainStatus': 'CREATE_FAILED',
                'StatusMessage': 'Certificate validation timed out',
            }
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(
            out,
            '\u2717 www.acme.com failed to verify: '
            'Certificate validation timed out\n',
        )

    def test_verifying_is_a_state_not_a_usage_error(self):
        # A domain still working toward active is healthy: it reports the
        # in-progress state code, not 2 ("invalid command line").
        rc, out, _, _ = _run(get_result=_resp('PENDING_DNS_VALIDATION'))
        self.assertEqual(rc, IN_PROGRESS_RC)
        self.assertEqual(
            out,
            '\u2192 Verifying\n'
            '  www.acme.com is still verifying '
            '(status: Pending dns validation).\n',
        )

    def test_deleting_is_a_state(self):
        # A deletion in progress was asked for, so it is a state rather
        # than a failure -- and distinct from ``verifying``.
        rc, out, _, _ = _run(get_result=_resp('DELETING'))
        self.assertEqual(rc, DELETING_RC)
        self.assertEqual(
            out,
            '\u2192 Deleting\n  www.acme.com is being removed from the app.\n',
        )

    def test_state_codes_are_non_zero(self):
        # The whole point of a non-zero state: ``verify && deploy`` must
        # not deploy against a domain that is not serving yet.
        for status in ('PENDING_DNS_VALIDATION', 'DELETING'):
            with self.subTest(status=status):
                rc, _, _, _ = _run(get_result=_resp(status))
                self.assertNotEqual(rc, 0)

    def test_message_only_on_stdout(self):
        rc, out, err, _ = _run(get_result=_resp('ACTIVE'))
        self.assertEqual(out, '\u2713 www.acme.com is active\n')
        self.assertEqual(err, '')


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


class TestValidation(unittest.TestCase):
    def test_invalid_domain_rc2(self):
        rc, _, err, api_cls = _run(_make_args(domain='bad domain'))
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('not a valid domain name', err)
        api_cls.assert_not_called()

    def test_bad_timeout_with_watch_rc2(self):
        rc, _, err, api_cls = _run(_make_args(watch=True, timeout='soon'))
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--timeout must be a duration', err)
        api_cls.assert_not_called()

    def test_bad_timeout_without_watch_still_rejected(self):
        # --timeout only takes effect with --watch, but a malformed value is
        # a locally-rejectable parameter and fails at 252 either way.
        rc, _, err, api_cls = _run(
            _make_args(watch=False, timeout='soon'),
            get_result=_resp('ACTIVE'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--timeout must be a duration', err)
        api_cls.assert_not_called()

    def test_valid_timeout_without_watch_ignored(self):
        # A well-formed but inapplicable value is still discarded: only the
        # syntax check is unconditional.
        rc, out, err, _ = _run(
            _make_args(watch=False, timeout='30s'),
            get_result=_resp('ACTIVE'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, '\u2713 www.acme.com is active\n')
        self.assertEqual(err, '')

    def test_app_unresolved_rc2(self):
        rc, _, _, _ = _run(
            resolve_side_effect=ConfigError('Could not resolve app name.')
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)


# ---------------------------------------------------------------------------
# --watch poll loop
# ---------------------------------------------------------------------------


class TestWatch(unittest.TestCase):
    def test_reaches_active_rc0(self):
        rc, out, err, api_cls = _run(
            _make_args(watch=True, timeout='5m'),
            get_side_effect=[_resp('PROVISIONING'), _resp('ACTIVE')],
            monotonic_values=[0.0, 1.0, 2.0, 3.0],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, 'active\n')
        self.assertIn('is active', err)
        self.assertEqual(
            api_cls.return_value.get_domain_association.call_count, 2
        )

    def test_reaches_error_is_a_failure(self):
        rc, out, err, _ = _run(
            _make_args(watch=True, timeout='5m'),
            get_side_effect=[_resp('UPDATE_FAILED')],
            monotonic_values=[0.0, 1.0],
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(out, 'error\n')

    def test_deleting_polls_through_to_removed(self):
        # DELETING is transitional under --watch: keep polling until the
        # domain is fully removed (404 -> removed), not terminal at DELETING.
        rc, out, err, api_cls = _run(
            _make_args(watch=True, timeout='5m'),
            get_side_effect=[
                _resp('DELETING'),
                AmplifyResourceNotFoundError(
                    "Domain 'www.acme.com' not found in app 'my-app'."
                ),
            ],
            monotonic_values=[0.0, 1.0, 2.0, 3.0],
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(out, 'removed\n')
        self.assertIn('Deleting', err)  # progress shown
        self.assertIn('was removed', err)  # terminal
        self.assertEqual(
            api_cls.return_value.get_domain_association.call_count, 2
        )

    def test_timeout_is_a_failure_not_a_state(self):
        # deadline = monotonic()#1 (0.0) + 30s; the loop's timeout check then
        # sees a monotonic well past the deadline and gives up. The word on
        # stdout is still ``verifying``, but the wait we were asked to
        # perform did not finish, so the code is a failure rather than
        # IN_PROGRESS_RC.
        rc, out, err, _ = _run(
            _make_args(watch=True, timeout='30s'),
            get_result=_resp('CREATING'),
            monotonic_values=[0.0] + [1000.0] * 20,
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertNotEqual(rc, IN_PROGRESS_RC)
        self.assertEqual(out, 'verifying\n')
        self.assertIn('Timed out', err)

    def test_timeout_while_deleting_reports_deleting(self):
        # If --watch times out while the domain is still DELETING, the final
        # word is the last observed status word (``deleting``), not verifying.
        rc, out, err, _ = _run(
            _make_args(watch=True, timeout='30s'),
            get_result=_resp('DELETING'),
            monotonic_values=[0.0] + [1000.0] * 20,
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(out, 'deleting\n')
        self.assertIn('Timed out', err)

    def test_removed_404_terminal(self):
        rc, out, err, _ = _run(
            _make_args(watch=True, timeout='5m'),
            get_side_effect=AmplifyResourceNotFoundError(
                "Domain 'www.acme.com' not found in app 'my-app'."
            ),
            monotonic_values=[0.0, 1.0],
        )
        # A mid-watch removal is terminal and a failure: it reports
        # ``removed`` (distinct from ``error``); stderr carries the detail.
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(out, 'removed\n')
        self.assertIn('was removed', err)

    def test_transient_error_retries_then_succeeds(self):
        # A non-404 AmplifyError mid-watch is transient: note it and keep
        # polling rather than aborting; the next poll reaches active.
        rc, out, err, api_cls = _run(
            _make_args(watch=True, timeout='5m'),
            get_side_effect=[
                AmplifyError('Throttled: slow down'),
                _resp('ACTIVE'),
            ],
            monotonic_values=[0.0, 1.0, 2.0, 3.0],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, 'active\n')
        self.assertIn('Transient error (retrying)', err)
        self.assertEqual(
            api_cls.return_value.get_domain_association.call_count, 2
        )

    def test_persistent_transient_error_times_out(self):
        # If the transient error never clears, the watch times out (it does
        # not abort early) and reports the word ``verifying`` with the
        # timeout failure code.
        rc, out, err, _ = _run(
            _make_args(watch=True, timeout='30s'),
            get_side_effect=AmplifyError('Throttled: x'),
            monotonic_values=[0.0] + [1000.0] * 20,
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(out, 'verifying\n')
        self.assertIn('Timed out', err)

    def test_progress_on_stderr_only(self):
        rc, out, err, _ = _run(
            _make_args(watch=True, timeout='5m'),
            get_side_effect=[_resp('ACTIVE')],
            monotonic_values=[0.0, 1.0],
        )
        self.assertEqual(out, 'active\n')
        self.assertIn('Waiting for www.acme.com', err)


# ---------------------------------------------------------------------------
# Service errors
# ---------------------------------------------------------------------------


class TestCpErrors(unittest.TestCase):
    def test_not_found_single_check(self):
        rc, out, err, _ = _run(
            get_side_effect=AmplifyResourceNotFoundError(
                "Domain 'www.acme.com' not found in app 'my-app'."
            )
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        # A single check on a domain not in the app is a not-found
        # condition: message on stderr at SERVICE_NOT_FOUND_RC, and NO
        # stdout word (``removed`` is a --watch-only terminal for an
        # observed deletion).
        self.assertEqual(out, '')
        self.assertIn('not found in app', err)

    def test_throttle_surfaced(self):
        rc, _, err, _ = _run(get_side_effect=AmplifyError('Throttled: x'))
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Throttled', err)

    def test_auth_failure_no_wire_call(self):
        rc, _, _, api_cls = _run(creds_side_effect=AuthError('nope'))
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        api_cls.return_value.get_domain_association.assert_not_called()


class TestNoLocalMutations(unittest.TestCase):
    def test_no_amplify_jsonc_write(self):
        with patch(
            'awscli.customizations.amplifygen3.config.AmplifyConfigWriter.write'
        ) as mock_write:
            _run(get_result=_resp('ACTIVE'))
        mock_write.assert_not_called()


def _outcome(args, **run_kwargs):
    """Run the command; return its exit code and the telemetry outcome."""
    with patch(
        'awscli.customizations.amplifygen3.base.TelemetryRecorder'
    ) as recorder_cls:
        rc, _, _, _ = _run(args, **run_kwargs)
    exit_code, exception = recorder_cls.return_value.record.call_args[0]
    return rc, classify_outcome(exit_code, exception)


def _failed(reason_code):
    response = _resp('CREATE_FAILED')
    if reason_code is not None:
        response['StatusReasonCode'] = reason_code
    return response


class TestFailureAttribution(unittest.TestCase):
    """Who telemetry blames for each way a verify fails."""

    def test_an_error_state_is_attributed_by_its_reason_code(self):
        cases = {
            'DNS_VALIDATION_TIMEOUT': CUSTOMER_ERROR,
            'CAA_RECORD_BLOCKED': CUSTOMER_ERROR,
            'CLOUDFRONT_LIMIT_EXCEEDED': CUSTOMER_ERROR,
            'CERTIFICATE_ISSUANCE_FAILED': SERVICE_ERROR,
            'INTERNAL_ERROR': SERVICE_ERROR,
            'A_CODE_ADDED_LATER': SERVICE_ERROR,
            None: SERVICE_ERROR,
        }
        for watch in (False, True):
            for reason_code, category in cases.items():
                with self.subTest(watch=watch, reason_code=reason_code):
                    rc, outcome = _outcome(
                        _make_args(watch=watch, timeout='5m'),
                        get_result=_failed(reason_code),
                        monotonic_values=[0.0, 1.0],
                    )
                    self.assertEqual(rc, GENERAL_ERROR_RC)
                    self.assertEqual(
                        outcome,
                        Outcome('DomainVerificationFailed', category),
                    )

    def test_a_domain_removed_mid_watch_is_the_customers(self):
        rc, outcome = _outcome(
            _make_args(watch=True, timeout='5m'),
            get_side_effect=AmplifyResourceNotFoundError('gone'),
            monotonic_values=[0.0, 1.0],
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(outcome, Outcome('DomainRemoved', CUSTOMER_ERROR))

    def test_a_timeout_while_every_poll_failed_is_that_failure(self):
        rc, outcome = _outcome(
            _make_args(watch=True, timeout='30s'),
            get_side_effect=AmplifyServiceError('internal'),
            monotonic_values=[0.0] + [1000.0] * 20,
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(
            outcome,
            Outcome('Amplify/AmplifyServiceError', SERVICE_ERROR),
        )

    def test_still_verifying_on_a_single_check_is_not_a_failure(self):
        rc, outcome = _outcome(_make_args(), get_result=_resp('CREATING'))
        self.assertEqual(rc, IN_PROGRESS_RC)
        self.assertEqual(outcome, Outcome('InProgress', None))


if __name__ == '__main__':
    unittest.main()


class TestStructuredOutput(unittest.TestCase):
    """``--output`` / ``--query`` print one document with the status word
    instead of the text result; the exit code is the text mode's."""

    def test_active_check_is_one_document(self):
        rc, out, _, _ = _run(get_result=_resp('ACTIVE'), output='json')
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(out),
            {
                'DomainName': 'www.acme.com',
                'AppName': 'my-app',
                'Status': 'active',
                'DomainStatus': 'ACTIVE',
            },
        )

    def test_verifying_check_keeps_its_exit_code(self):
        text_rc, _, _, _ = _run(get_result=_resp('PENDING_DNS_VALIDATION'))
        rc, out, _, _ = _run(
            get_result=_resp('PENDING_DNS_VALIDATION'),
            output='json',
        )
        self.assertEqual(rc, text_rc)
        self.assertEqual(json.loads(out)['Status'], 'verifying')

    def test_failed_check_carries_the_reason(self):
        response = dict(
            _resp('CREATE_FAILED'),
            StatusReasonCode='DNS_VALIDATION_TIMEOUT',
            StatusMessage='The DNS records were not found.',
        )
        rc, out, _, _ = _run(get_result=response, output='json')
        self.assertNotEqual(rc, 0)
        document = json.loads(out)
        self.assertEqual(document['Status'], 'error')
        self.assertEqual(
            document['StatusReasonCode'],
            'DNS_VALIDATION_TIMEOUT',
        )
        self.assertEqual(
            document['StatusMessage'],
            'The DNS records were not found.',
        )

    def test_watch_ends_with_one_document(self):
        rc, out, err, _ = _run(
            _make_args(watch=True),
            get_result=_resp('ACTIVE'),
            output='json',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)['Status'], 'active')
        # Progress stays on stderr, as in text mode.
        self.assertIn('Waiting for www.acme.com to verify', err)

    def test_watch_removed_is_a_document_without_service_fields(self):
        rc, out, _, _ = _run(
            _make_args(watch=True),
            get_side_effect=AmplifyResourceNotFoundError('gone'),
            output='json',
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(
            json.loads(out),
            {
                'DomainName': 'www.acme.com',
                'AppName': 'my-app',
                'Status': 'removed',
            },
        )
