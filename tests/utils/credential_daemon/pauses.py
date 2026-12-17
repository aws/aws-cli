# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import threading
import time

from tests.utils.credential_daemon.timeouts import SCRIPTED_CALL_TIMEOUT

# How often the watch thread wakes. A pause is the time between two
# wake-ups, less this.
TICK = 0.1
# Shorter pauses aren't reported: a busy runner has them all the time.
REPORTED = 1.0

# Bound now: the thread outlives the test that starts it, and a later
# test that patches time.monotonic must not feed it.
_monotonic = time.monotonic


class PauseWatch:
    """A thread that notes the longest time the process didn't run it."""

    def __init__(self, tick=TICK, reported=REPORTED):
        self._tick = tick
        self._reported = reported
        self._lock = threading.Lock()
        self._thread = None
        self._stopped = threading.Event()
        self._longest = 0.0
        self._last = _monotonic()

    def reset(self):
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name='pause-watch', daemon=True
                )
                self._thread.start()
            self._longest = 0.0
            self._last = _monotonic()

    def stop(self):
        # Final: a later reset doesn't start the thread again.
        self._stopped.set()
        if self._thread is not None:
            self._thread.join(SCRIPTED_CALL_TIMEOUT)

    def longest(self):
        """The longest pause since ``reset``, in seconds."""
        with self._lock:
            return max(self._longest, self._late(_monotonic()))

    def describe(self):
        longest = self.longest()
        if longest < self._reported:
            return (
                'The test process was never kept from running for '
                f'{self._reported:g} s or more during this test.'
            )
        return (
            f'The test process was kept from running for {longest:.1f} s '
            'during this test: a stopped or overloaded runner, or a long '
            'call holding the GIL.'
        )

    def _late(self, now):
        return max(0.0, now - self._last - self._tick)

    def _run(self):
        while not self._stopped.wait(self._tick):
            now = _monotonic()
            with self._lock:
                self._longest = max(self._longest, self._late(now))
                self._last = now
