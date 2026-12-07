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
"""``aws amplifygen3 domain verify`` -- domain status check.

Reports a domain's status and a matching exit code:

  * ``active``    (RC 0) -- serving and ready
  * ``verifying`` (``IN_PROGRESS_RC``) -- still working toward active
  * ``deleting``  (``DELETING_RC``) -- the association is being removed
  * ``error``     (``GENERAL_ERROR_RC``) -- the domain failed
  * ``removed``   (``GENERAL_ERROR_RC``) -- a --watch observed the
    association disappear

``verifying``/``deleting`` are states, not failures, but both are still
non-zero so ``verify --watch && deploy`` won't deploy against a domain
that isn't serving yet. Use ``--output json`` to read the status without
exit-code semantics.

Without ``--watch``: one read, one status line on stdout. A domain not
in the app is a not-found condition (propagates, rendered at
``SERVICE_NOT_FOUND_RC``).

With ``--watch``: polls with backoff until a terminal status, or until
``--timeout`` elapses (``GENERAL_ERROR_RC`` -- the wait itself failed).
Transient errors are retried until the deadline. Progress goes to
stderr; the final status word goes to stdout, so the command composes
in shell pipelines.

In CI or an agent session, a ``--watch`` with no ``--timeout`` is capped
at 60 seconds (see :mod:`ci_wait`), exiting ``IN_PROGRESS_RC`` instead of
``GENERAL_ERROR_RC`` -- nothing failed, we just stopped looking.
"""

import sys
import time

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import (
    AmplifyBaseCommand,
    safe_stderr_write,
)
from awscli.customizations.amplifygen3.ci_wait import (
    CI_WAIT_CAP_SECONDS,
    announce_cap,
    build_timeout_argument,
    report_cap_reached,
    resolve_wait_timeout,
)
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    CROSS_MARK,
    IN_PROGRESS_MARK,
)
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.domain.utils import (
    _build_domain_arg,
    _build_app_config_args,
    _resolve_app_or_exit,
    parse_duration,
    status_to_word,
    validate_domain_name,
)
from awscli.customizations.amplifygen3.error_category import (
    CUSTOMER_ERROR,
    SERVICE_ERROR,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    ReportedFailure,
)
from awscli.customizations.amplifygen3.exit_codes import (
    DELETING_RC,
    GENERAL_ERROR_RC,
    IN_PROGRESS_RC,
)


# Poll cadence for ``--watch``: start small and back off to a cap.
_POLL_INITIAL_SECONDS = 2.0
_POLL_BACKOFF_FACTOR = 1.5
_POLL_MAX_SECONDS = 10.0

_DEFAULT_TIMEOUT = '10m'

# Status word -> process exit code, for the words that are not a failure.
# ``error`` raises instead (see :func:`_verification_failed`).
_WORD_EXIT_CODE = {
    'active': 0,
    'verifying': IN_PROGRESS_RC,
    'deleting': DELETING_RC,
}

#: ``DomainStatusReasonCode`` values the customer can act on: DNS records,
#: ownership proof, CAA records, the alias, or a CloudFront account limit.
#: Everything else -- ``INTERNAL_ERROR``, certificate issuance and the
#: CloudFront configuration/update/cleanup failures, and any code added
#: later -- is the service's.
_CUSTOMER_REASON_CODES = frozenset(
    {
        'CERTIFICATE_VALIDATION_TIMEOUT',
        'DNS_VALIDATION_TIMEOUT',
        'OWNERSHIP_VALIDATION_TIMEOUT',
        'NS_DELEGATION_TIMEOUT',
        'CAA_RECORD_BLOCKED',
        'ALIAS_NOT_FOUND',
        'CLOUDFRONT_LIMIT_EXCEEDED',
    }
)


def _verification_failed(response):
    """The failure for a domain the service reports in an error state.

    The status line has already been written; this only ends the command
    and tells telemetry whose failure it was.
    """
    reason_code = response.get('StatusReasonCode')
    category = (
        CUSTOMER_ERROR
        if reason_code in _CUSTOMER_REASON_CODES
        else SERVICE_ERROR
    )
    return ReportedFailure(
        GENERAL_ERROR_RC,
        reason='DomainVerificationFailed',
        category=category,
    )


class DomainVerifyCommand(AmplifyBaseCommand):
    NAME = 'verify'
    DESCRIPTION = (
        'Check whether a custom domain is active, meaning it is set up '
        'and serving. The command prints the domain\'s status (active, '
        'verifying, deleting, or error) and exits 0 only when it is '
        'active, so a script can rely on it. Pass --watch to keep '
        'checking until the domain is active or fails.'
    )

    def _build_arg_table(self):
        arg_table = _build_domain_arg(
            help_text='Domain to check, for example www.example.com.'
        )
        arg_table['watch'] = CustomArgument(
            name='watch',
            help_text=(
                'Keep checking until the domain is active or fails, '
                'instead of checking once. In CI or when run by an '
                f'agent, the wait stops after {CI_WAIT_CAP_SECONDS} '
                'seconds unless you pass --timeout; the command then '
                'exits non-zero and reports that the domain is still '
                'being verified.'
            ),
            action='store_true',
            default=False,
            required=False,
        )
        arg_table['timeout'] = build_timeout_argument(
            default_label=_DEFAULT_TIMEOUT,
        )
        arg_table.update(_build_app_config_args())
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        watch = parsed_args.watch
        domain = validate_domain_name(parsed_args.domain)
        # --timeout is validated for every command; only applied here.
        timeout_seconds = None
        capped = False
        explicit = None
        if watch:
            explicit = (
                parse_duration(parsed_args.timeout)
                if parsed_args.timeout is not None
                else None
            )
            timeout_seconds, capped = resolve_wait_timeout(
                explicit,
                default=parse_duration(_DEFAULT_TIMEOUT),
            )
        app_name = _resolve_app_or_exit(parsed_args)
        self._app_name = app_name
        self._parsed_globals = parsed_globals

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        if not watch:
            return self._single_check(api, app_name, domain)
        if capped:
            announce_cap('--watch', timeout_seconds)
        return self._watch(
            api,
            app_name,
            domain,
            timeout_seconds,
            capped,
            caller_deadline=explicit is not None,
        )

    def _single_check(self, api, app_name, domain):
        # A point-in-time snapshot. A not-found domain propagates as
        # AmplifyResourceNotFoundError (SERVICE_NOT_FOUND_RC) rather than
        # ``removed``, which is a --watch-only terminal.
        response = api.get_domain_association(app_name, domain)
        word = status_to_word(response.get('DomainStatus'))
        self._report(
            domain,
            word,
            response,
            _single_check_message(domain, word, response),
        )
        if word == 'error':
            raise _verification_failed(response)
        return _WORD_EXIT_CODE[word]

    def _watch(
        self,
        api,
        app_name,
        domain,
        timeout_seconds,
        capped=False,
        caller_deadline=False,
    ):
        safe_stderr_write(f'Waiting for {domain} to verify...\n')
        deadline = time.monotonic() + timeout_seconds
        interval = _POLL_INITIAL_SECONDS
        last_status = None
        last_word = 'verifying'
        # The most recent poll failure, kept so a deadline reached while
        # every poll was failing is attributed to that failure.
        last_error = None
        # The last answer, for the --output document at a deadline.
        self._last_response = None

        while True:
            try:
                response = api.get_domain_association(app_name, domain)
            except AmplifyResourceNotFoundError:
                # Disappeared mid-watch (fully deleted) -- terminal and
                # distinct from both 'deleting' and 'error'.
                safe_stderr_write(f'{domain} was removed.\n')
                self._report(domain, 'removed', None, 'removed\n')
                # Something outside this watch deleted the association.
                raise ReportedFailure(
                    GENERAL_ERROR_RC,
                    reason='DomainRemoved',
                    category=CUSTOMER_ERROR,
                )
            except AmplifyError as e:
                # Transient service/transport error -- note it and keep
                # polling rather than aborting a minutes-long watch.
                safe_stderr_write(f'  Transient error (retrying): {e}\n')
                last_error = e
                if time.monotonic() >= deadline:
                    return self._deadline_reached(
                        domain,
                        last_word,
                        timeout_seconds,
                        capped,
                        caller_deadline=caller_deadline,
                        last_error=last_error,
                    )
                time.sleep(_clamp_sleep(interval, deadline))
                interval = min(
                    interval * _POLL_BACKOFF_FACTOR, _POLL_MAX_SECONDS
                )
                continue

            status = response.get('DomainStatus')
            word = status_to_word(status)
            last_word = word
            self._last_response = response
            last_error = None
            if status != last_status:
                safe_stderr_write(f'  Status: {_humanize_status(status)}\n')
                last_status = status

            if word == 'active':
                safe_stderr_write(f'{CHECK_MARK} {domain} is active\n')
                self._report(domain, word, response, 'active\n')
                return 0
            if word == 'error':
                message = response.get('StatusMessage')
                suffix = f': {message}' if message else ''
                safe_stderr_write(
                    f'{CROSS_MARK} {domain} failed to verify{suffix}\n'
                )
                self._report(domain, word, response, 'error\n')
                raise _verification_failed(response)
            # 'verifying'/'deleting' are transitional: keep polling. A
            # deleting domain is watched through to its 404 ('removed').

            if time.monotonic() >= deadline:
                return self._deadline_reached(
                    domain,
                    last_word,
                    timeout_seconds,
                    capped,
                    caller_deadline=caller_deadline,
                )

            time.sleep(_clamp_sleep(interval, deadline))
            interval = min(interval * _POLL_BACKOFF_FACTOR, _POLL_MAX_SECONDS)

    def _report(self, domain, word, response, text):
        """Write a check's result: ``text`` on stdout, or under
        ``--output`` / ``--query`` the one document of
        :func:`_verify_document` instead."""
        if wants_structured_output(self._parsed_globals):
            self._display_structured(
                _verify_document(domain, self._app_name, word, response),
                self._parsed_globals,
            )
            return
        sys.stdout.write(text)

    def _deadline_reached(
        self,
        domain,
        last_word,
        timeout_seconds,
        capped,
        caller_deadline=False,
        last_error=None,
    ):
        """Report the end of a --watch that never reached a terminal
        status. The exit code differs by cause: an explicit --timeout
        is a failed wait (``GENERAL_ERROR_RC``); the CI/agent cap is our
        own choice to stop looking, so nothing failed (``IN_PROGRESS_RC``).
        Deliberately never 0 -- the domain genuinely isn't serving yet.

        A failed wait is attributed like every other wait (see
        :class:`~awscli.customizations.amplifygen3.waiter.WaitTimeout`): to
        the customer when they chose the deadline with ``--timeout``
        (``caller_deadline``), else to the service. A poll failure that was
        still repeating when the deadline passed (``last_error``) is
        attributed as that failure instead.
        """
        if capped:
            report_cap_reached(
                'Stopped waiting',
                timeout_seconds,
                detail=f'{domain} is still {last_word}.',
            )
            self._report(
                domain,
                last_word,
                self._last_response,
                last_word + '\n',
            )
            return IN_PROGRESS_RC
        safe_stderr_write(f'Timed out waiting for {domain} to verify.\n')
        self._report(
            domain,
            last_word,
            self._last_response,
            last_word + '\n',
        )
        if last_error is not None:
            raise ReportedFailure(GENERAL_ERROR_RC, errors=[last_error])
        raise ReportedFailure(
            GENERAL_ERROR_RC,
            reason='DomainVerificationTimedOut',
            category=CUSTOMER_ERROR if caller_deadline else SERVICE_ERROR,
        )


def _verify_document(domain, app_name, word, response):
    """The ``--output`` / ``--query`` form of a check's result.

    ``Status`` is the word the text output ends with (``active``,
    ``verifying``, ``deleting``, ``error``, or ``removed`` under
    ``--watch``); the service's ``DomainStatus``, ``StatusReasonCode``
    and ``StatusMessage`` follow when it sent them. The exit code is the
    same as in text mode, so a script can rely on either.
    """
    document = {
        'DomainName': domain,
        'AppName': app_name,
        'Status': word,
    }
    for key in ('DomainStatus', 'StatusReasonCode', 'StatusMessage'):
        if (response or {}).get(key):
            document[key] = response[key]
    return document


def _single_check_message(domain, word, response):
    """Return the stdout text for a non-``--watch`` check, marker-prefixed
    the same way ``--watch`` marks its terminal states.
    """
    if word == 'active':
        return f'{CHECK_MARK} {domain} is active\n'
    if word == 'error':
        message = response.get('StatusMessage')
        suffix = f': {message}' if message else ''
        return f'{CROSS_MARK} {domain} failed to verify{suffix}\n'
    if word == 'deleting':
        return (
            f'{IN_PROGRESS_MARK} Deleting\n'
            f'  {domain} is being removed from the app.\n'
        )
    # word == 'verifying'
    status = _humanize_status(response.get('DomainStatus'))
    return (
        f'{IN_PROGRESS_MARK} Verifying\n'
        f'  {domain} is still verifying (status: {status}).\n'
    )


def _clamp_sleep(interval, deadline):
    """Return ``interval`` shortened so the sleep can't run past
    ``deadline`` -- backoff could otherwise carry a watch well past a
    reported timeout. Never negative, which ``time.sleep`` rejects.
    """
    return max(0.0, min(interval, deadline - time.monotonic()))


def _humanize_status(status):
    """Render a status enum as a human phrase, e.g.
    ``PENDING_DNS_VALIDATION`` -> ``Pending dns validation``.
    """
    if not status:
        return '-'
    return status.replace('_', ' ').capitalize()
