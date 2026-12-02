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
"""Bounded waiting for ``--follow`` / ``--watch`` in CI and agent sessions.

``amplifygen3 logs get --follow`` polls CloudWatch forever, and the
``--watch`` flags on ``access-control``, ``network`` and ``domain``
block for minutes.
At a terminal that is what the user asked for: they can read the output and
press Ctrl+C. A CI job or an agent has neither the attention nor the
interrupt, so the same flags turn into a stalled pipeline or a burned agent
turn.

Rather than reject the flags outright, this module caps them. In CI or agent
mode a wait with no explicit deadline gets :data:`CI_WAIT_CAP_SECONDS`, and
the cap is announced on stderr before the wait starts and again when it
fires, so the truncation is never silent. An agent that wants the tail still
gets it, just bounded.

Three rules hold everywhere the cap is applied:

* **An explicit ``--timeout`` always wins.** Passing one is the caller
  saying how long to wait, in CI or not, so it is never overridden. It is
  also the escape hatch: ``--timeout 30m`` opts back into a long wait.
* **The cap firing is not a failure, but it is not success either.** The
  command stops early because *we* chose to, so nothing failed, and an
  explicit ``--timeout`` elapsing keeps its own harder outcome. But the
  work the caller asked about is still in flight, so a capped ``--watch``
  reports :data:`~awscli.customizations.amplifygen3.exit_codes.IN_PROGRESS_RC`
  rather than 0. Returning 0 would tell ``verify --watch && deploy`` to
  deploy against a domain that is not serving yet, which is the same
  reason ``verifying`` is a non-zero state rather than success. A capped
  ``--follow`` does return 0: tailing logs has no resource sitting
  mid-transition, and everything up to the cap was delivered.
* **CI detection is not redefined here.** It delegates to
  :func:`~awscli.customizations.amplifygen3.app.utils._is_ci_mode`, the same
  check that gates every interactive prompt in the customization. Agent
  sessions reach it through
  :func:`~awscli.customizations.amplifygen3.base._enable_ci_for_agentic_caller`,
  which defaults ``CI=true`` for a known agentic caller before any command
  body runs.
"""

import re
import time

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.base import safe_stderr_write
from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.app.utils import _is_ci_mode

#: Wall-clock ceiling applied to an uncapped ``--follow`` / ``--watch`` in
#: CI or agent mode. One minute is long enough to surface a build failure
#: or a fast status transition, short enough that a stalled pipeline or
#: agent turn is not held hostage by it.
CI_WAIT_CAP_SECONDS = 60

_DURATION_RE = re.compile(r'^(\d+)([smh])$')
_DURATION_UNIT_SECONDS = {'s': 1, 'm': 60, 'h': 3600}


def parse_duration(value):
    """Parse a ``<int>{s|m|h}`` duration string into seconds.

    Raises :class:`ValidationError` on an unparseable value, so a malformed
    ``--timeout`` is rejected locally at ``PARAM_VALIDATION_ERROR_RC``
    before any service call, like every other locally rejected parameter.

    Shared by every ``--timeout`` flag so ``30s`` / ``5m`` / ``1h`` mean the
    same thing on ``logs get``, ``access-control``, ``network`` and
    ``domain``.
    """
    match = _DURATION_RE.match((value or '').strip())
    if not match:
        raise ValidationError(
            f"--timeout must be a duration like 30s, 5m, or 1h "
            f"(got '{value}')."
        )
    amount, unit = match.group(1), match.group(2)
    return int(amount) * _DURATION_UNIT_SECONDS[unit]


def resolve_wait_timeout(
    explicit=None, default=None, environ=None, cap=CI_WAIT_CAP_SECONDS
):
    """Resolve the effective deadline for a ``--follow`` / ``--watch`` wait.

    Returns ``(timeout_seconds, capped)`` where ``timeout_seconds`` is
    ``None`` for "no deadline" and ``capped`` says whether the CI cap was
    the thing that produced it (which is what the caller reports on
    stderr).

    ``explicit`` is the caller's ``--timeout`` in seconds, or ``None`` when
    the flag was omitted. ``default`` is the deadline that applies to a
    human at a terminal, again ``None`` for unbounded. ``environ`` is
    forwarded for tests. ``cap`` is the CI/agent ceiling, for a surface
    whose output is known to arrive later than :data:`CI_WAIT_CAP_SECONDS`
    allows (``logs get --log-type database``).
    """
    if explicit is not None:
        return explicit, False
    if _is_ci_mode(environ):
        # Never lengthen a wait: a surface whose interactive default is
        # already tighter than the cap keeps its own default.
        if default is not None and default <= cap:
            return default, False
        return cap, True
    return default, False


def announce_cap(flag, timeout_seconds=CI_WAIT_CAP_SECONDS, stream_write=None):
    """Tell the user, before the wait starts, that it is being capped.

    Written to stderr so it never contaminates the log stream or the
    machine-readable output on stdout.
    """
    write = stream_write or safe_stderr_write
    write(
        f'CI or agent environment detected: {flag} is capped at '
        f'{timeout_seconds}s. Pass --timeout to change it.\n'
    )


def report_cap_reached(
    what, timeout_seconds=CI_WAIT_CAP_SECONDS, detail=None, stream_write=None
):
    """Report that the cap fired, so the truncation is never silent.

    ``what`` names the thing that was cut short ("Stopped following logs",
    "Stopped waiting"). ``detail`` carries the state the caller should act
    on, typically the last observed status. The caller returns 0 after
    this: see the module docstring on why the cap is not a failure.
    """
    write = stream_write or safe_stderr_write
    message = f'{what} after {timeout_seconds}s (CI or agent cap).'
    if detail:
        message += f' {detail}'
    write(message + ' Re-run to continue.\n')


def bounded_watch(
    wait,
    explicit=None,
    default=None,
    flag='--watch',
    label=None,
    stream_write=None,
):
    """Run a single ``--watch`` poll with the CI/agent cap applied.

    ``wait`` is a one-arg callable taking the resolved timeout in seconds,
    normally a lambda closing over
    :func:`~awscli.customizations.amplifygen3.waiter.wait_for_status`. Returns the
    waiter's response, or ``None`` when the cap ended the wait before a
    terminal status.

    Convenience wrapper over :func:`watch_budget` for the single-resource
    commands (``network create/edit``). Commands whose ``--env`` repeats
    must use :func:`watch_budget` directly so N environments share one
    deadline instead of getting N of them.
    """
    budget = watch_budget(
        explicit=explicit,
        default=default,
        flag=flag,
        stream_write=stream_write,
    )
    return budget(wait, label=label)


def watch_budget(
    explicit=None,
    default=None,
    flag='--watch',
    stream_write=None,
    _now=time.monotonic,
):
    """Return a reusable ``watch(wait, label)`` sharing ONE deadline.

    The three surfaces that take ``--watch`` (``access-control``,
    ``network``, ``domain``) go through this so the cap, the announcement
    and the stderr wording are defined once.

    The single deadline is the point. ``access-control enable --watch``
    accepts a repeatable ``--env``, so resolving a fresh timeout per
    environment would let the cap multiply into exactly the long block it
    exists to prevent: five environments would mean five minutes. Each call
    instead gets whatever is left of the shared budget, the cap is
    announced once, and a call made after the budget is spent does not poll
    at all.

    Each call returns the waiter's response, or ``None`` when the cap ended
    that wait. The returned callable also carries ``capped_out``, set once
    any wait is cut short, so a command can report
    :data:`~awscli.customizations.amplifygen3.exit_codes.IN_PROGRESS_RC` instead
    of 0 without tracking it itself.

    Only a cap-imposed deadline is swallowed. When the caller passed
    ``--timeout`` the :class:`~awscli.customizations.amplifygen3.waiter.WaitTimeout`
    propagates and keeps its existing hard-error behavior, because there the
    caller asked for a deadline to be enforced; it is marked as the caller's
    deadline, so telemetry attributes it to the customer. A real failure
    status is an ``OperationFailedError`` and propagates either way, so
    nothing hides a genuine ``ENABLE_FAILED``.
    """
    # Imported here rather than at module scope: waiter does not import this
    # module today, and a top-level import would couple the two for every
    # caller that only wants parse_duration.
    from awscli.customizations.amplifygen3.waiter import WaitTimeout

    timeout_seconds, capped = resolve_wait_timeout(explicit, default)
    if capped:
        announce_cap(flag, timeout_seconds, stream_write=stream_write)
    # The deadline starts on the first wait, not here: the cap bounds how
    # long we spend waiting, not how long the command has been running, so
    # work done between building the budget and the first poll (the create
    # or update call itself) must not eat into it.
    state = {'deadline': None}

    def watch(wait, label=None):
        if not capped:
            try:
                return wait(timeout_seconds)
            except WaitTimeout as e:
                # The customer chose this deadline with --timeout, so the
                # wait ran out on them; on the default one it ran out on
                # the service (see WaitTimeout).
                if explicit is not None:
                    raise e.with_caller_deadline()
                raise
        if state['deadline'] is None:
            state['deadline'] = _now() + timeout_seconds
            remaining = timeout_seconds
        else:
            # Clamped because (t0 + cap) - t0 is not always exactly cap in
            # floating point: on a coarse clock that has not ticked since the
            # first wait (Windows before Python 3.13), the subtraction can
            # land a few ULPs above the cap and hand out more than the budget.
            remaining = min(timeout_seconds, state['deadline'] - _now())
        if remaining <= 0:
            # Budget already spent by an earlier environment. Polling with
            # a non-positive timeout would still make one wasted call.
            watch.capped_out = True
            _report_still_waiting(
                label,
                timeout_seconds,
                None,
                stream_write,
            )
            return None
        try:
            return wait(remaining)
        except WaitTimeout as e:
            watch.capped_out = True
            _report_still_waiting(
                label,
                timeout_seconds,
                e.last_status,
                stream_write,
            )
            return None

    watch.capped_out = False
    return watch


def _report_still_waiting(label, timeout_seconds, status, stream_write):
    detail = f'{label or "The operation"} is still in progress'
    if status:
        detail += f' (last status: {status})'
    report_cap_reached(
        'Stopped waiting',
        timeout_seconds,
        detail=detail + '.',
        stream_write=stream_write,
    )


def build_timeout_argument(flag='--watch', default_label=None):
    """Build the ``--timeout`` :class:`CustomArgument` shared by the
    ``--watch`` surfaces.

    Declared once so the help text describing the cap cannot drift between
    ``access-control``, ``network`` and ``logs``. ``default`` is ``None``
    rather than a duration string: that is how
    :func:`resolve_wait_timeout` tells "the caller asked for this long"
    apart from "nobody said, so the cap applies".
    """
    interactive = default_label or 'no limit'
    return CustomArgument(
        name='timeout',
        help_text=(
            f'How long {flag} waits before it stops, for example 30s, '
            f'5m, or 1h. Defaults to {interactive} in a terminal and '
            f'{CI_WAIT_CAP_SECONDS}s in CI or when run by an agent. Has '
            f'no effect without {flag}.'
        ),
        default=None,
        required=False,
    )


def explicit_timeout_seconds(parsed_args):
    """Parse ``--timeout`` off ``parsed_args``, or ``None`` when omitted.

    The value is already known to be well formed by the time a watch path
    calls this: :func:`validate_timeout_argument` runs before any command
    body. This re-parses rather than threading the seconds through, so each
    surface keeps reading its own argument.
    """
    value = getattr(parsed_args, 'timeout', None)
    if value is None:
        return None
    return parse_duration(value)


def validate_timeout_argument(parsed_args):
    """Reject a malformed ``--timeout`` before the command body runs.

    ``--timeout`` only takes *effect* alongside ``--follow`` / ``--watch``,
    but it is *validated* unconditionally. Parsing it lazily on the wait
    path meant ``logs get --timeout bogus`` without ``--follow`` exited 0
    with the bad value silently accepted, so a caller who fat-fingered the
    unit (``--timeout 30`` rather than ``30s``) got a success and no bound.
    Rejecting eagerly keeps a locally-detectable bad parameter at
    ``PARAM_VALIDATION_ERROR_RC`` whether or not the flag that consumes it
    was passed, which is how every other malformed parameter behaves.

    Ignoring a well-formed but inapplicable value is still fine, and that
    is what the "applies to ``--follow``/``--watch`` only" help text
    describes: the value is discarded, never the syntax check.

    Called for every Amplify command from the shared envelope, so it only
    acts on a value argparse actually produced: ``str`` for a supplied
    ``--timeout``, ``None`` when omitted or when the command declares no
    such argument. Anything else is not a parsed argument (a test double
    standing in for ``parsed_args``) and is left to the wait path, which
    is where it was already being handled.
    """
    value = getattr(parsed_args, 'timeout', None)
    if isinstance(value, str):
        parse_duration(value)
