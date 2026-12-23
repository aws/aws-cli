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
"""In-place progress rendering for the commands that wait on something slow.

Every long wait in the CLI should say that it is still alive and how long it
has been going, so a developer can tell a slow step from a hung one. Three
pieces are shared so each site renders the same way rather than hand-rolling
its own:

* :func:`format_elapsed` -- an elapsed clock (``3.4s``, ``47s``, ``1m 12s``,
  ``1h 04m``).
  Distinct from ``local/run.py``'s ``_age_text``, which answers "how old is
  this record" to the nearest minute; this one counts a wait the user is
  sitting through, so it starts at seconds.
* :func:`progress_enabled` -- the one gate. An in-place redraw needs a
  terminal: piped into a file or a log it would leave a trail of half-erased
  frames, and CI logs are read after the fact, where a spinner is noise.
  Every animating site calls it, so they agree on when animation belongs.
* :class:`Ticker` -- a single line redrawn in place with a carriage return.

:class:`Ticker` deliberately does NOT own the wait loop. Each caller's loop
has its own shape (a subprocess to poll, an API to re-poll, a sleep schedule
to honour), and a ticker that owned a thread would have to be stopped on every
error path. Instead the caller calls :meth:`Ticker.tick` whenever it is about
to sleep and :meth:`Ticker.clear` before printing anything else.

This is the only loading animation in the CLI. ``deploy``'s wait, ``local run``'s
health poll and the ``--watch`` waits all draw through :class:`Ticker`, so a
command that is still working looks the same everywhere. A wait that has more to
say than a label (``local run`` names which parts of the stack are up) puts it in
the label.
"""

import sys
import time

__all__ = [
    'SPINNER_FRAMES',
    'Ticker',
    'format_elapsed',
    'progress_enabled',
]

#: The spinner cycle, matching the one ``deploy`` has always drawn. ASCII, but
#: do not read that as an encoding guarantee for the line as a whole: the lines
#: these frames sit beside carry ``multi_env`` CHECK_MARK and friends, so a
#: console that cannot encode those fails at them regardless.
SPINNER_FRAMES = ('|', '/', '-', '\\')

#: Leading indent for a progress line. Two spaces puts it under the step lines
#: its command already prints; a caller whose other output sits elsewhere
#: passes its own, so a spinner and the line that replaces it share a column.
DEFAULT_INDENT = '  '

#: Seconds between redraws. Fast enough to read as motion, slow enough that a
#: long wait does not spend real work on redrawing.
TICK_INTERVAL_SECONDS = 0.25


#: Below this, the clock keeps one decimal. A few seconds rendered as a whole
#: number spends most of its life reading ``0s``, which looks broken next to a
#: moving frame; a tenth is also the precision a human notices on a short step.
SUB_SECOND_PRECISION_BELOW = 10


def format_elapsed(seconds):
    """``seconds`` as a short elapsed clock.

    Under ten seconds keeps a tenth (``0.4s``, ``3.4s``); under a minute reads
    as whole seconds (``47s``); under an hour as minutes and seconds
    (``1m 12s``); and above that as hours and minutes (``1h 04m``) -- a wait
    that long is measured in minutes, and the seconds would just churn. A
    negative input (a clock that went backwards) is reported as ``0.0s``
    rather than a minus sign.

    Distinct from ``deploy/control.py``'s ``format_duration``, which pads to a
    fixed ``0m5s`` shape for an aligned rollout column; this one is a clock a
    human watches tick, so it drops the leading zero units.
    """
    seconds = max(0.0, seconds)
    # Round before choosing the form, so 9.96 reads "10s" rather than a
    # "10.0s" that the next tick turns into "10s".
    tenths = round(seconds, 1)
    if tenths < SUB_SECOND_PRECISION_BELOW:
        return f'{tenths:.1f}s'
    total = int(tenths)
    if total < 60:
        return f'{total}s'
    if total < 3600:
        return f'{total // 60}m {total % 60:02d}s'
    return f'{total // 3600}h {(total % 3600) // 60:02d}m'


def progress_enabled(stream=None, environ=None):
    """Whether this process should animate progress on ``stream``.

    True only on a terminal outside CI mode. ``environ`` is accepted so a test
    can pass its own mapping instead of mutating the process environment
    (a unit test never asserts on process-global state).
    """
    # Imported here, not at module scope: app.utils imports widely across the
    # feature, and this module is imported by low-level leaves that must not
    # pull that graph in.
    from awscli.customizations.amplifygen3.app.utils import _is_ci_mode

    stream = sys.stdout if stream is None else stream
    try:
        if not stream.isatty():
            return False
    except (AttributeError, ValueError):
        # A stream with no isatty, or one already closed.
        return False
    return not _is_ci_mode(environ)


class Ticker:
    """One line of progress, redrawn in place.

    Writes ``\\r<indent><frame> <label>... <elapsed>`` with no trailing
    newline, so successive ticks overwrite one another instead of scrolling.
    Each line is padded to the widest one drawn so a label that shrinks cannot
    leave stale characters behind.

    The ellipsis is added here rather than by each caller, so every ticking
    wait in the CLI reads the same way and a label is never left looking like
    a truncated sentence with a number after it.

    When ``enabled`` is false every method is a no-op, so a caller writes the
    same code for a terminal and for a pipe.
    """

    def __init__(
        self,
        stream=None,
        *,
        enabled=True,
        clock=time.monotonic,
        indent=DEFAULT_INDENT,
    ):
        # None means whatever sys.stdout is when a frame is drawn.
        self._stream = stream
        self._enabled = enabled
        # Injected so a test can assert on an exact rendered duration rather
        # than race the wall clock.
        self._clock = clock
        self._indent = indent
        self._started = clock()
        self._frame = 0
        self._width = 0

    @property
    def _out(self):
        return sys.stdout if self._stream is None else self._stream

    @property
    def indent(self):
        """The leading indent, so a caller's own lines can share the column."""
        return self._indent

    @property
    def enabled(self):
        """Whether this ticker draws anything.

        For the caller that prints a static line instead when it does not,
        so a pipe or a CI log still says what is being waited on.
        """
        return self._enabled

    @property
    def elapsed(self):
        """Seconds since this ticker was created."""
        return self._clock() - self._started

    def tick(self, label, elapsed=None):
        """Redraw the line as ``label`` plus the elapsed clock.

        ``elapsed`` (seconds) is for a wait whose clock is not this ticker's own,
        such as ``deploy``'s, which restarts at each phase.
        """
        if not self._enabled:
            return
        frame = SPINNER_FRAMES[self._frame % len(SPINNER_FRAMES)]
        self._frame += 1
        seconds = self.elapsed if elapsed is None else elapsed
        line = f'{self._indent}{frame} {label}... {format_elapsed(seconds)}'
        self._width = max(self._width, len(line))
        self._out.write('\r' + line.ljust(self._width))
        self._out.flush()

    def clear(self):
        """Erase the line so whatever prints next starts clean.

        Safe to call when nothing was drawn, so an error path can clear
        unconditionally without tracking whether a tick happened.
        """
        if not self._enabled or not self._width:
            return
        self._out.write('\r' + ' ' * self._width + '\r')
        self._out.flush()

    def sleep_for(self, label, seconds):
        """Sleep ``seconds``, ticking ``label`` as it passes.

        Replaces a plain ``time.sleep`` in a wait that already has its own
        schedule to keep (a backoff, a poll interval): the total slept is
        the same, it is just spent in tick-sized slices so the line keeps
        moving. With the ticker disabled it is exactly one ``time.sleep``.
        """
        if not self._enabled:
            time.sleep(max(0.0, seconds))
            return
        deadline = self._clock() + max(0.0, seconds)
        while True:
            self.tick(label)
            remaining = deadline - self._clock()
            if remaining <= 0:
                return
            time.sleep(min(TICK_INTERVAL_SECONDS, remaining))

    def wait(self, label, is_done, timeout=None):
        """Tick ``label`` until ``is_done()`` is truthy or ``timeout`` passes.

        For a wait whose only signal is "not finished yet" -- a subprocess
        to poll. Returns ``is_done()``'s last value, so a caller
        distinguishes "finished" from "timed out" by that value rather than
        by a second check. Always clears the line, including on an
        exception, so a failure message is never printed over a frame.
        """
        try:
            while True:
                done = is_done()
                if done:
                    return done
                if timeout is not None and self.elapsed >= timeout:
                    return done
                self.sleep_for(label, TICK_INTERVAL_SECONDS)
        finally:
            self.clear()
