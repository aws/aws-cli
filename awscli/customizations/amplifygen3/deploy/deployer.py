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
import shlex
import sys
import time

import colorama

from awscli.customizations.amplifygen3.output import (
    NextStep,
    format_next_steps,
    next_steps_text,
)
from awscli.customizations.amplifygen3._progress import (
    TICK_INTERVAL_SECONDS,
    Ticker,
    format_elapsed,
)
from awscli.customizations.amplifygen3.api import console_url_host
from awscli.customizations.amplifygen3.base import safe_stderr_write
from awscli.customizations.amplifygen3.constants import (
    CONSOLE_PATH_PREFIX,
)
from awscli.customizations.amplifygen3.deploy._migration_step import (
    STEP_NAMES,
    deployment_step,
    ended_epoch,
    seconds_since_start,
    timespan_seconds,
)
from awscli.customizations.amplifygen3.display import (
    HEADING_STYLE,
    SUCCESS_STYLE,
    StatusStyler,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    DeploymentFailedError,
)
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    CROSS_MARK,
    IN_PROGRESS_MARK,
)
from awscli.customizations.amplifygen3.waiter import WaitTimeout


TERMINAL_SUCCESS = {'SUCCEEDED'}
TERMINAL_FAILURE = {'FAILED', 'CANCELLED', 'EXPIRED'}
TERMINAL_STATES = TERMINAL_SUCCESS | TERMINAL_FAILURE
POLL_DELAY_SECONDS = 5
PROGRESS_TICK_SECONDS = 3
# Cadence at which the in-place spinner frame is advanced while a poll
# interval elapses, shared with every other ticking wait so they animate
# alike. Kept well below POLL_DELAY_SECONDS so the spinner animates
# smoothly between server polls.
SPINNER_INTERVAL_SECONDS = TICK_INTERVAL_SECONDS
MAX_ATTEMPTS = 360  # 30 minutes
# How each wire step (`_migration_step.STEP_NAMES`) is worded: the label the
# spinner shows while it runs, and the line left behind once it succeeds.
# Every label is backed by that step's own ``Status``, so the line never
# claims a phase the deployment is not in.
STEP_WORDING = {
    'Build': ('Building', 'Built'),
    'Migration': ('Applying migrations', 'Migrations applied'),
    'Deploy': ('Deploying', 'Deployed'),
}
QUEUED_PHASE = 'Queued'
# The fallback label: the deployment is running but no step says it owns the
# work right now (between steps, or a step the wording table does not know).
IN_PROGRESS_PHASE = 'In progress'
ALIAS_FALLBACK_NOTE = (
    'The environment (preview) URL is not available yet; showing the '
    'deployment URL instead. The environment URL is published once the '
    'first deployment finishes promoting.'
)
# Shown up front (before the deploy finishes) when the environment URL
# cannot be resolved yet -- the first deployment has no promoted
# environment alias at creation time, so the service has not published
# the URL. A placeholder is printed rather than a URL that would later
# turn out to be different (or would not resolve in DNS at all); the
# resolved URL is printed once the deployment completes.
URL_PENDING_NOTE = (
    'The deployment URL will be shown once the deployment completes.'
)
URL_PENDING_PLACEHOLDER = 'URL Pending'
# Printed with the announcement that first reveals a URL for a new
# environment. That is usually the environment URL, but it is the
# deployment domain when the alias is still unpublished and that domain
# is shown instead -- on a first deploy both hosts are equally new, so
# the warning applies to either. It is skipped only when no URL is shown
# at all (``N/A``), where there is nothing to warn about.
#
# A brand-new host is not yet served by every edge location, so for up to
# a minute after the deployment succeeds a visitor can get an error page
# (observed as an intermittent HTTP 421) from an edge that does not have
# the new host's configuration yet.
#
# The CLI says this rather than probing for it, and the reason is not
# that we lack an HTTP/2 client (awscrt has one). A 421 here comes from
# HTTP/2 connection reuse: a browser holding a connection whose TLS
# handshake named a different host on the same wildcard certificate
# sends the new host in ``:authority``, and an edge without that host's
# config rejects it. A fresh CLI process holds no such connection, so
# its probe would handshake with SNI set to the new host -- the path
# that is served correctly -- and report "ready" while warm browsers
# still fail. A probe also only covers whichever edge the developer
# resolves to, not the visitor's.
URL_PROPAGATION_NOTE = (
    'A new URL can take up to a minute to reach every edge location, so '
    'the first visitors may see intermittent errors. No action is needed.'
)
# Printed once a command has changed which deployment an environment
# serves: ``deploy`` (when its deployment takes all traffic), ``deployment
# promote``, ``deployment abort`` and ``rollback``. The routers that serve
# the environment URL each cache which deployment it maps to for a few
# seconds and refresh on their own schedule, so for a short window some
# requests still get the deployment served before.
TRAFFIC_PROPAGATION_NOTE = (
    'The change reaches all visitors in about 5 to 10 seconds.'
)
# Printed when a deployment's migrations fail while the environment serves
# another deployment. A failed migration ends the deployment before it takes
# traffic, but the database keeps what was committed: the files before the
# failing one, and any part of that file that ran its own COMMIT.
STILL_SERVING_NOTE = (
    "The {environment} environment's active deployment is still "
    '{deployment_id}. '
    'Database changes this deployment committed are not undone.'
)
# A deployment that applied migrations and then failed, for a reason other
# than a migration (a build, say): the migrations ran first and stay applied,
# so the database is ahead of the code the environment serves.
MIGRATIONS_STAY_APPLIED_NOTE = (
    'The {count} migration{plural} this deployment applied {stay} applied: the '
    'database now has the new schema. Fix the failure and deploy again; the '
    'next deploy skips {them}.'
)
STILL_SERVING_OLDER_CODE_NOTE = (
    "The {environment} environment's active deployment is still "
    '{deployment_id}, built from earlier code.'
)
# The deployment's page in the console of the region the deploy ran in.
#
# The path prefix is :data:`CONSOLE_PATH_PREFIX` and the resource collection
# is ``apps``.
_CONSOLE_PATH_TEMPLATE = (
    '/'
    + CONSOLE_PATH_PREFIX
    + '/apps/{app_name}/deployments/{environment}/{deployment_id}'
)


def console_url(region, app_name, environment, deployment_id):
    """The console page of a deployment, in ``region``."""
    return console_url_host(region) + _CONSOLE_PATH_TEMPLATE.format(
        app_name=app_name,
        environment=environment,
        deployment_id=deployment_id,
    )


def _logs_command(app_name, environment, deployment_id):
    """The ``logs get`` command that reads one deployment's full log.

    ``logs get --log-type deployment --deployment-id`` reads the
    deployment's stream, which holds its ``[migrate]`` lines and its build
    output, so it covers migration and build failures alike. ``--app`` and
    ``--env`` are always spelled out so the command works from any
    directory and keeps pointing at this deployment after later deploys.
    """
    return (
        f'aws amplifygen3 logs get --log-type deployment '
        f'--deployment-id {shlex.quote(deployment_id)} '
        f'--app {shlex.quote(app_name)} --env {shlex.quote(environment)}'
    )


def deployment_logs_hint(app_name, environment, deployment_id):
    """Return the "For full details" pointer a failed ``deploy`` appends to
    its error. An error gives its advice as the error's text and ``Hint:``,
    not as a next-steps section, so this stays a plain pointer."""
    return 'For full details, run:\n  ' + _logs_command(
        app_name, environment, deployment_id
    )


def deployment_logs_step(app_name, environment, deployment_id):
    """Return the next-steps section that ``deployment get`` ends a failed
    deployment's view with: the command that reads its full log."""
    return '\n'.join(
        format_next_steps(
            [
                NextStep(
                    'See the full deployment log',
                    _logs_command(app_name, environment, deployment_id),
                )
            ]
        )
    )


def note_traffic_propagation():
    """Write :data:`TRAFFIC_PROPAGATION_NOTE` to stderr.

    stderr, so ``--output json`` and ``--query`` keep one document on
    stdout. stdout is flushed first so the note follows the success line.
    """
    sys.stdout.flush()
    sys.stderr.write(TRAFFIC_PROPAGATION_NOTE + '\n')
    sys.stderr.flush()


def deployment_watch_hint(app_name, environment, deployment_id, comment=None):
    """Return a "Next" pointer to ``deployment get --watch``, with ``comment``
    (why the result is not in yet) beside "Wait for the result".

    ``deployment get --watch`` waits for the deployment to finish and its
    rollout to end, exits non-zero if either fails, and then names the
    ``logs get`` command, so it is the CLI's way to learn what became of a
    deployment: one ``deploy --no-wait`` stopped waiting for, and one a
    gradual rollout still holds back (``control.rollout_watch_hint``).
    ``--app`` and ``--env`` are spelled out for the same reason as in
    :func:`_logs_command`.
    """
    why = 'Wait for the result' + (f' ({comment})' if comment else '')
    return '\n' + next_steps_text(
        [
            NextStep(
                why,
                f'aws amplifygen3 deployment get '
                f'--id {shlex.quote(deployment_id)} '
                f'--app {shlex.quote(app_name)} --env {shlex.quote(environment)} '
                f'--watch',
            )
        ]
    )


def _running_step(deployment):
    """``(name, step)`` of the worded step reporting ``IN_PROGRESS``.

    ``(None, None)`` when none does. The steps are consulted in
    :data:`STEP_NAMES` order purely so that a response with two of them
    running answers deterministically; which one is running is never
    inferred from that order. A step name newer than :data:`STEP_WORDING`
    never matches, so a raw wire name cannot reach the terminal.
    """
    for name in STEP_NAMES:
        step = deployment_step(deployment, name)
        if (step or {}).get(
            'Status'
        ) == 'IN_PROGRESS' and name in STEP_WORDING:
            return name, step
    return None, None


class AmplifyDeployer:
    #: The URL the last summary told the user to visit, or ``None`` when it
    #: showed none (the pending placeholder, or ``N/A``). ``deploy`` probes
    #: this one, so the URL checked is the URL printed.
    visit_url = None
    #: The environment leader alias's name, once a lookup found one, so
    #: ``deploy`` can read the rollout state without listing aliases again.
    leader_alias_name = None

    def __init__(
        self, api_client, progress_ticker_enabled=False, *, status_style=None
    ):
        self._api = api_client
        self._progress_ticker_enabled = progress_ticker_enabled
        self._status = status_style or StatusStyler()
        # Draws the spinner line. Always on: whether to draw at all is
        # `progress_ticker_enabled`, which the poll loop checks.
        self._ticker = Ticker(enabled=True)
        # The phase the spinner is counting, and when it started. Reset on
        # every phase change, so the elapsed time shown is the CURRENT
        # phase's rather than the whole wait's -- "Applying migrations 8s"
        # says the migrations have been going 8 seconds, not that the deploy
        # is 8 seconds old.
        self._phase = None
        self._phase_started = time.monotonic()
        # When the wait began, for the generic phase's clock. Set here so it
        # is never unset, and reset by :meth:`wait_for_deployment` so it
        # measures the wait rather than however long the caller spent
        # between constructing this and starting to poll.
        self._wait_started = time.monotonic()
        # Steps already announced as finished, so each is reported once
        # however many polls see it done.
        self._steps_announced = set()
        # True once a ``GetAlias`` that SUCCEEDED has reported that this
        # environment has no published URL yet -- a genuine first
        # deploy. Read by the terminal announcement to decide whether it
        # is the first sighting of the URL.
        #
        # Deliberately NOT set when the lookup fails: "could not check"
        # is not "not published", and a repeat deploy whose up-front
        # lookup merely throttled must not be told its URL is new.
        # See :data:`URL_PROPAGATION_NOTE`.
        self._environment_url_unpublished = False

    @property
    def environment_url_is_new(self):
        """True on a first deploy, whose URL gets
        :data:`URL_PROPAGATION_NOTE` instead of
        :data:`TRAFFIC_PROPAGATION_NOTE`: no earlier deployment served it."""
        return self._environment_url_unpublished

    def wait_for_deployment(
        self,
        app_name,
        deployment_id,
        environment,
        announce_url=True,
    ):
        last_status = None
        last_tick = time.monotonic()
        spinner_active = False
        self._wait_started = time.monotonic()
        self._phase_started = self._wait_started
        for _ in range(MAX_ATTEMPTS):
            try:
                resp = self._api.get_deployment(
                    app_name, environment, deployment_id
                )
            except AmplifyError as e:
                # A failed poll means only that watching failed: the
                # deployment keeps running on the service. A retryable
                # error (a throttled or 5xx read) is retried on the next
                # poll, as ``deployment get --watch`` does, so one
                # throttled read cannot end the wait with an error that
                # reads as a failed deploy. Any other error still ends it.
                if not e.retryable:
                    raise
                if spinner_active:
                    self._clear_spinner_line()
                    spinner_active = False
                safe_stderr_write(f'  Transient error (retrying): {e}\n')
                time.sleep(POLL_DELAY_SECONDS)
                continue
            status = resp.get('Status')
            # Each finished step leaves a permanent line behind, so the work
            # done and its timing stay on screen while the spinner counts the
            # next step. NOT gated on the ticker: these are plain
            # newline-terminated lines, and a CI log or a piped transcript is
            # where a per-step timing breakdown is worth the most.
            #
            # A terminal status prints after them: the poll that first sees
            # SUCCEEDED is usually the one that first sees the last step
            # finish, and "Deployment succeeded!" must close the list. Any
            # other status prints before them, so a log that first sees the
            # deployment already past a step still opens with its status.
            done_lines = self._finished_step_lines(resp)
            status_line_due = status != last_status
            if spinner_active and (done_lines or status_line_due):
                # Erase the spinner line before any newline-terminated
                # output so the two don't collide.
                self._clear_spinner_line()
                spinner_active = False
            if status_line_due and status not in TERMINAL_STATES:
                self._print_status(status, resp)
            for done_line in done_lines:
                self._status.write(done_line + '\n')
            if status_line_due and status in TERMINAL_STATES:
                self._print_status(status, resp)
            last_status = status
            self._note_phase(status, resp)
            if status in TERMINAL_STATES:
                return self._handle_terminal(
                    resp,
                    app_name,
                    environment,
                    announce_url=announce_url,
                )
            sleep_until = time.monotonic() + POLL_DELAY_SECONDS
            while time.monotonic() < sleep_until:
                if self._progress_ticker_enabled:
                    now = time.monotonic()
                    if (
                        now - last_tick >= SPINNER_INTERVAL_SECONDS
                        or not spinner_active
                    ):
                        self._render_spinner(status, resp)
                        spinner_active = True
                        last_tick = now
                remaining = sleep_until - time.monotonic()
                if self._progress_ticker_enabled:
                    time.sleep(
                        min(SPINNER_INTERVAL_SECONDS, max(0.0, remaining))
                    )
                else:
                    time.sleep(max(0.0, remaining))
        # Erase any active spinner line before surfacing the timeout
        # error so the last frame doesn't collide with the message.
        if spinner_active:
            self._clear_spinner_line()
        # The deployment was accepted and never reached a terminal state.
        raise WaitTimeout(
            'Deployment timed out after 30 minutes. '
            'Check the Amplify console for status.',
        )

    @staticmethod
    def _phase_of(status, deployment=None):
        """The phase label for a deployment sitting at ``status``.

        Read from the steps ``GetDeployment`` already returns, so no label
        outruns the data: the step reporting itself ``IN_PROGRESS`` names the
        phase (:func:`_running_step`).

        Falls back to :data:`IN_PROGRESS_PHASE` when the deployment is
        running but no step claims the work -- between steps, or a step name
        newer than :data:`STEP_WORDING`.
        """
        # The running step wins over the top-level Status: the service can
        # keep a deployment QUEUED while its migration step runs.
        name, _ = _running_step(deployment)
        if name:
            return STEP_WORDING[name][0]
        return QUEUED_PHASE if status == 'QUEUED' else IN_PROGRESS_PHASE

    def _note_phase(self, status, deployment):
        """Record the phase ``deployment`` is now in, restarting its clock.

        A phase change restarts :attr:`_phase_started` so the spinner's
        number belongs to the phase it is labelling. For a step, the clock
        starts at the step's own ``StartedAt`` rather than at the poll that
        first saw it, so it does not under-report by up to a poll interval.
        The generic phase is excluded from that reset by
        :meth:`_phase_elapsed`, which is what stops the clock jumping
        backwards between steps.
        """
        phase = self._phase_of(status, deployment)
        if phase == self._phase:
            return
        self._phase = phase
        self._phase_started = time.monotonic()
        _, step = _running_step(deployment)
        running_for = seconds_since_start(step, time.time())
        if running_for is not None:
            self._phase_started -= running_for

    def _phase_elapsed(self):
        """Seconds to show beside the current phase label.

        A named step's clock counts that step. The generic
        :data:`IN_PROGRESS_PHASE` counts the whole wait instead: it is
        reached BETWEEN steps, and restarting the clock there would show the
        number dropping from "1m 04s" back to "0.4s", which reads as the
        deploy having restarted -- a worse signal than the vague label.
        """
        started = (
            self._wait_started
            if self._phase == IN_PROGRESS_PHASE
            else self._phase_started
        )
        return time.monotonic() - started

    def _finished_step_lines(self, deployment):
        """Permanent lines for steps that have succeeded since the last poll.

        Each step is announced once. When several land in one poll they print
        in the order they ended (``EndedAt``), so the list reads as it
        happened whatever order the service runs its steps in. Only a
        SUCCEEDED step is announced: a failed one
        terminalizes the deployment and :meth:`_print_status` reports it with
        its ``StatusReasonCode``, so a "done" line beside that would
        contradict the failure.

        Because the duration comes from the step's own timestamps rather
        than from watching it, a step that starts and finishes between two
        polls is still reported correctly.
        """
        finished = []
        for name in STEP_NAMES:
            if name in self._steps_announced or name not in STEP_WORDING:
                continue
            step = deployment_step(deployment, name)
            if (step or {}).get('Status') != 'SUCCEEDED':
                continue
            self._steps_announced.add(name)
            finished.append((name, step))
        # A step without an EndedAt keeps its STEP_NAMES place after the
        # stamped ones: sorted() is stable.
        finished.sort(key=lambda item: ended_epoch(item[1]) or float('inf'))
        return [self._step_done_line(name, step) for name, step in finished]

    def _step_done_line(self, name, step):
        """The one-line announcement for a finished ``step``."""
        # Only the migration step has a result beyond "it finished": how many
        # files it applied and how many it found already applied. A step that
        # found nothing to do says so rather than reporting "(0 applied)",
        # which is every redeploy of an unchanged schema.
        headline = STEP_WORDING[name][1]
        counts = ''
        if name == 'Migration':
            applied = len(step.get('AppliedMigrationNames') or ())
            skipped = len(step.get('SkippedMigrationNames') or ())
            if not applied and not skipped:
                headline = 'No migrations to apply'
            else:
                parts = [f'{applied} applied']
                if skipped:
                    parts.append(f'{skipped} skipped')
                counts = f' ({", ".join(parts)})'
        check = self._status.style(CHECK_MARK, SUCCESS_STYLE)
        line = f'  {check} {headline}'
        elapsed = timespan_seconds(step)
        if elapsed is not None:
            line += f' in {format_elapsed(elapsed)}'
        return line + counts

    def _render_spinner(self, status, deployment=None):
        """Redraw the progress line in place (a :class:`~._progress.Ticker`).

        The label names the phase (:meth:`_phase_of`) and the clock counts
        it (:meth:`_phase_elapsed`), so a wait that looks identical frame to
        frame still shows it is making progress. Only reached when the
        progress ticker is enabled (TTY, non-CI).
        """
        # The poll loop records the phase. A caller that renders without it
        # (a bare status) still gets the right label.
        label = self._phase or self._phase_of(status, deployment)
        self._ticker.tick(label, elapsed=self._phase_elapsed())

    def _clear_spinner_line(self):
        """Erase the current spinner line so following output starts clean."""
        self._ticker.clear()

    def _print_status(self, status, deployment=None):
        if self._progress_ticker_enabled and status in (
            'QUEUED',
            'IN_PROGRESS',
        ):
            return
        check = self._status.style(CHECK_MARK, SUCCESS_STYLE)
        cross = self._status.style(CROSS_MARK, colorama.Fore.RED)
        messages = {
            'QUEUED': f'  {IN_PROGRESS_MARK} Queued...',
            'IN_PROGRESS': f'  {IN_PROGRESS_MARK} In progress...',
            'SUCCEEDED': f'  {check} Deployment succeeded!',
            'FAILED': f'  {cross} Deployment failed.',
            'CANCELLED': f'  {cross} Deployment cancelled.',
            'EXPIRED': f'  {cross} Deployment expired.',
        }
        line = messages.get(status, f'  {status}')
        # On a failed terminal state, surface the machine-readable
        # StatusReasonCode (e.g. BUILD_FAILED) alongside the status line
        # when the service provided one.
        if status in TERMINAL_FAILURE and deployment:
            reason_code = deployment.get('StatusReasonCode')
            if reason_code:
                line += f' (StatusReasonCode: {reason_code})'
        # How long the deployment took, on whichever terminal state ended it
        # -- including a failure, where the duration distinguishes one
        # rejected up front from one that died late in its build. Last on the
        # line so it reads the same whatever precedes it.
        if status in TERMINAL_STATES:
            elapsed = self._deployment_elapsed(deployment)
            if elapsed is not None:
                line += f' ({format_elapsed(elapsed)})'
        self._status.write(line + '\n')

    def _deployment_elapsed(self, deployment):
        """How long the deployment ran, in seconds, or ``None`` to say nothing.

        Prefers the service's own ``StartedAt``/``EndedAt``, so the number is
        the deployment's real duration rather than the slice of it this
        process watched -- which matters for ``deployment get --watch``
        attaching partway through, and for a deployment that finished before
        the first poll.

        Falls back to this process's wait window, but only once that window
        is at least one :data:`POLL_DELAY_SECONDS` long: below that the
        window says nothing except "it was already done when we looked", and
        printing it would read as a deployment that took no time at all.
        """
        elapsed = timespan_seconds(deployment)
        if elapsed is not None:
            return elapsed
        watched = time.monotonic() - self._wait_started
        return watched if watched >= POLL_DELAY_SECONDS else None

    def print_deployment_summary(
        self,
        deployment,
        app_name,
        environment,
        pending_ok=False,
    ):
        """Print the leader/alias URL and deployment details to stdout.

        Resolves the user-facing URL via :meth:`_resolve_success_url`
        (the environment alias/leader URL, or the deployment DomainName
        on alias-lookup failure) and prints a summary block. Any fallback
        rationale is written to stderr.

        Returns ``True`` when the URL printed is the final one and
        ``False`` when it can still change. Callers use the return value
        to decide whether the URL still needs to be announced after the
        deployment completes.

        ``pending_ok`` marks the up-front (pre-completion) call. It has
        two effects, both aimed at never showing a URL that a later
        announcement would contradict:

        * A provisional URL (``is_final`` false -- the environment alias
          is not published yet) is withheld in favor of the
          :data:`URL_PENDING_PLACEHOLDER`, so the only URL the user is
          given is the one that actually serves their app.
        * When no URL is available at all, the same placeholder is used
          instead of a misleading ``N/A``.

        When ``False`` (the terminal announcement, by which point the
        environment URL should exist) the best available URL is printed,
        falling back to ``N/A`` as a last resort.

        That terminal announcement also carries
        :data:`URL_PROPAGATION_NOTE`, but only once a *successful*
        ``GetAlias`` has established that the environment had no
        published URL -- a genuine first deploy, where the host may not
        be served by every edge yet. A repeat deploy prints no such note,
        including one whose up-front lookup merely failed: "could not
        check" is not "not published", so a throttled lookup must not
        make an old URL look new.

        The note accompanies whichever URL the announcement shows -- the
        environment URL, or the deployment-domain fallback when the alias
        is still unpublished -- because on a first deploy both hosts are
        new. It is gated on a URL being shown rather than on that URL
        being final, so only the ``N/A`` case is silent.
        """
        url, note, is_final = self._resolve_success_url(
            deployment, app_name, environment
        )
        deployment_id = deployment.get('DeploymentId') or ''
        console_link = console_url(
            self._api.region_name,
            app_name,
            environment,
            deployment_id,
        )
        header = f'DeploymentID {deployment_id} created'
        if environment:
            header += f' in Environment {environment}'
        header = self._status.style(header + '!', HEADING_STYLE)
        resolved = url is not None and is_final
        if url and (is_final or not pending_ok):
            visit = url
        elif pending_ok:
            visit = URL_PENDING_PLACEHOLDER
            note = URL_PENDING_NOTE
        else:
            visit = 'N/A'
        self.visit_url = url if visit == url else None
        self._status.write(
            f'\n{header}\n  Visit:    {visit}\n  Monitor:  {console_link}\n'
        )
        notes = [note] if note else []
        if not pending_ok and url and self._environment_url_unpublished:
            notes.append(URL_PROPAGATION_NOTE)
        if notes:
            sys.stderr.write(''.join(f'{line}\n' for line in notes))
            sys.stderr.flush()
        return resolved

    def _handle_terminal(
        self,
        deployment,
        app_name,
        environment,
        announce_url=True,
    ):
        status = deployment.get('Status')
        if status in TERMINAL_SUCCESS:
            if announce_url:
                self.print_deployment_summary(
                    deployment, app_name, environment
                )
            return deployment
        reason = deployment.get('StatusReason', 'Unknown error')
        reason_code = deployment.get('StatusReasonCode')
        applied = (deployment_step(deployment, 'Migration') or {}).get(
            'AppliedMigrationNames'
        ) or ()
        if reason_code != 'MIGRATION_FAILED' and applied:
            self._note_migrations_stay_applied(
                len(applied),
                app_name,
                environment,
                deployment.get('DeploymentId'),
            )
        elif reason_code == 'MIGRATION_FAILED':
            serving = self._serving_deployment_id(
                app_name,
                environment,
                deployment.get('DeploymentId'),
            )
            if serving:
                sys.stdout.write(
                    '  '
                    + STILL_SERVING_NOTE.format(
                        environment=environment,
                        deployment_id=serving,
                    )
                    + '\n'
                )
                sys.stdout.flush()
        message = f'Deployment {status.lower()}: {reason}'
        if reason_code:
            message += f' (StatusReasonCode: {reason_code})'
        raise DeploymentFailedError(message, reason_code=reason_code)

    def _note_migrations_stay_applied(
        self, count, app_name, environment, failed_id
    ):
        """Say that ``count`` migrations a failed deployment applied stay
        applied, and which deployment the environment still serves when one
        can be told (a first deploy has none)."""
        note = MIGRATIONS_STAY_APPLIED_NOTE.format(
            count=count,
            plural='' if count == 1 else 's',
            stay='stays' if count == 1 else 'stay',
            them='it' if count == 1 else 'them',
        )
        serving = self._serving_deployment_id(app_name, environment, failed_id)
        if serving:
            note += ' ' + STILL_SERVING_OLDER_CODE_NOTE.format(
                environment=environment, deployment_id=serving
            )
        sys.stdout.write('  ' + note + '\n')
        sys.stdout.flush()

    def _serving_deployment_id(self, app_name, environment, failed_id):
        """The deployment the environment's leader alias routes to, read
        now, or ``None`` when that cannot be told.

        The alias is the one the up-front URL lookup found
        (:attr:`leader_alias_name`). A first deploy has none, and a lookup
        that failed left none, so both are ``None``, as are a failed read, an
        alias that routes nothing or ``failed_id``, and one whose rollout is
        in progress: its ``RoutingConfig`` names only the stable deployment
        while the canary already takes a share.
        """
        # Imported here, as deploy/control.py imports this module.
        from awscli.customizations.amplifygen3.deploy.control import (
            read_leader_alias,
            routed_deployment_id,
        )

        # Any error, reading or parsing, only drops the note: it must not
        # replace the failure.
        try:
            alias = (
                read_leader_alias(
                    self._api,
                    app_name,
                    environment,
                    self.leader_alias_name,
                )
                or {}
            )
            rollout = alias.get('GradualRolloutState') or {}
            if rollout.get('Status') == 'IN_PROGRESS':
                return None
            serving = routed_deployment_id(alias.get('RoutingConfig'))
        except Exception:  # noqa: BLE001
            return None
        return serving if serving != failed_id else None

    def _resolve_success_url(self, deployment, app_name, environment):
        """Pick the user-facing URL printed on the SUCCEEDED branch.

        Returns ``(url, optional_stderr_note, is_final)``.

        Only URLs published by the service are ever returned. The CLI used
        to construct ``https://<env>.<app>.<stage domain>`` locally
        whenever the alias lookup came up empty, but that host does not
        match the URL the service actually publishes and does not resolve
        in DNS, so a deploy could print one URL up front and a different,
        working one on completion.

        * Alias published -> the service ``GetAlias.Url``. Final.
        * Alias not published yet, or the lookup failed -> the
          deployment-scoped ``DomainName`` (with ``ALIAS_FALLBACK_NOTE``)
          when the service has published one, else ``None``. NOT final:
          the environment URL appears once promotion completes, so the
          caller re-resolves after the deployment finishes.
        * Defense in depth -> when the environment is missing (the
          ``--env`` argparse default of ``preview`` should normally
          prevent this) no alias can be looked up, so ``DomainName`` is
          used with ``ALIAS_FALLBACK_NOTE``; ``url`` is ``None`` only when
          ``DomainName`` is also absent.

        ``is_final`` tells the caller whether the URL can still change:
        :meth:`print_deployment_summary` uses it to avoid printing a
        provisional URL up front that would be superseded by a different
        one on completion.

        The deploy already SUCCEEDED on the server side, so this method
        MUST NOT re-raise on any ``GetAlias`` outcome.
        """
        domain_fallback = deployment.get('DomainName') or None
        if not environment:
            # Defense-in-depth: ``--env`` defaults to ``preview`` in the
            # argparse table, so this branch should not normally fire.
            # With no environment name there is no alias to look up, so
            # fall back to DomainName with the fallback note. Final: no
            # later lookup would fare any better.
            return domain_fallback, ALIAS_FALLBACK_NOTE, True
        try:
            # Resolve the leader alias by TYPE (Type == 'ENVIRONMENT')
            # rather than by name, so custom environments (whose alias is
            # named ``env-<name>``) resolve correctly too.
            alias = self._api.get_environment_alias(app_name, environment)
        except AmplifyError:
            # Covers AmplifyResourceNotFoundError (environment missing) and
            # BadRequestException / AccessDeniedException /
            # TooManyRequestsException / InternalFailureException, all of
            # which bubble up from list_aliases as AmplifyError. The deploy
            # already SUCCEEDED on the server side -- never re-raise here.
            # A transient failure may succeed on the post-completion
            # re-resolve, so this is not final. It also does NOT mean the
            # environment URL is unpublished, so it must not arm
            # :data:`URL_PROPAGATION_NOTE` -- see
            # ``_environment_url_unpublished``.
            return self._alias_pending_url(domain_fallback)
        self.leader_alias_name = (alias or {}).get('AliasName')

        # ``alias`` is None when the environment has no leader alias yet
        # -- the normal first-deploy case, where the alias is published
        # only after promotion completes. The same applies when the alias
        # exists but ``Url`` is unset (it's optional in the smithy
        # contract).
        url = (alias or {}).get('Url')
        if not url:
            # The lookup SUCCEEDED and reported no published URL, so this
            # is a genuine first deploy rather than a check that could
            # not run. Only this branch arms
            # :data:`URL_PROPAGATION_NOTE` -- the ``except`` above
            # deliberately does not.
            self._environment_url_unpublished = True
            return self._alias_pending_url(domain_fallback)
        return url, None, True

    @staticmethod
    def _alias_pending_url(domain_fallback):
        """Result for "the environment URL is not published yet".

        Falls back to the deployment-scoped ``DomainName`` when the
        service has published one -- a real, resolving host, unlike the
        locally constructed URL this replaced -- and explains the
        substitution on stderr. The note is omitted when there is no
        ``DomainName`` either, since there is then nothing to explain.
        """
        note = ALIAS_FALLBACK_NOTE if domain_fallback else None
        return domain_fallback, note, False
