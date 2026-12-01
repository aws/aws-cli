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
"""Tests for the shared progress primitives.

Every test here drives its own clock and its own output stream, so none of
them reads the process's real time, terminal or environment.
"""

import io
import unittest
from unittest.mock import patch

from awscli.customizations.amplifygen3._progress import (
    SPINNER_FRAMES,
    TICK_INTERVAL_SECONDS,
    Ticker,
    format_elapsed,
    progress_enabled,
)


class _Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class TestFormatDuration(unittest.TestCase):
    def test_a_short_wait_keeps_a_tenth(self):
        # Whole seconds would read '0s' for the first full second, which
        # looks broken next to a moving frame.
        self.assertEqual(format_elapsed(0), '0.0s')
        self.assertEqual(format_elapsed(0.44), '0.4s')
        self.assertEqual(format_elapsed(3.42), '3.4s')
        self.assertEqual(format_elapsed(9.94), '9.9s')

    def test_a_value_that_rounds_up_to_ten_takes_the_whole_second_form(self):
        # Otherwise 9.96 reads "10.0s" and the next tick "10s": one value in
        # two forms, and a width that wobbles.
        self.assertEqual(format_elapsed(9.96), '10s')
        self.assertEqual(format_elapsed(9.94), '9.9s')

    def test_seconds_under_a_minute_are_whole(self):
        self.assertEqual(format_elapsed(10), '10s')
        self.assertEqual(format_elapsed(47.8), '47s')
        self.assertEqual(format_elapsed(59), '59s')

    def test_minutes_and_zero_padded_seconds(self):
        self.assertEqual(format_elapsed(60), '1m 00s')
        self.assertEqual(format_elapsed(72), '1m 12s')
        self.assertEqual(format_elapsed(3599), '59m 59s')

    def test_hours_and_zero_padded_minutes_drop_seconds(self):
        # Past an hour the seconds would only churn, so they are dropped.
        self.assertEqual(format_elapsed(3600), '1h 00m')
        self.assertEqual(format_elapsed(3600 + 4 * 60 + 59), '1h 04m')

    def test_a_backwards_clock_reads_zero_not_a_minus_sign(self):
        self.assertEqual(format_elapsed(-5), '0.0s')


class TestProgressEnabled(unittest.TestCase):
    """The gate: a terminal, outside CI_Mode."""

    def test_enabled_on_a_tty_outside_ci(self):
        self.assertTrue(progress_enabled(_FakeStream(tty=True), environ={}))

    def test_disabled_off_a_tty(self):
        self.assertFalse(progress_enabled(_FakeStream(tty=False), environ={}))

    def test_disabled_in_ci_even_on_a_tty(self):
        # CI logs are read after the fact, where an in-place redraw is noise.
        self.assertFalse(
            progress_enabled(_FakeStream(tty=True), environ={'CI': 'true'})
        )

    def test_a_stream_that_cannot_answer_isatty_is_treated_as_not_a_tty(self):
        # A closed stream raises ValueError from isatty; an object without
        # one raises AttributeError. Neither should break a command.
        self.assertFalse(progress_enabled(_Closed(), environ={}))
        self.assertFalse(progress_enabled(object(), environ={}))


class _FakeStream(io.StringIO):
    def __init__(self, tty):
        super().__init__()
        self._tty = tty

    def isatty(self):
        return self._tty


class _Closed(io.StringIO):
    def isatty(self):
        raise ValueError('I/O operation on closed file')


class TestTickerRendering(unittest.TestCase):
    def _ticker(self, enabled=True, clock=None):
        stream = io.StringIO()
        clock = clock or _Clock()
        return Ticker(stream, enabled=enabled, clock=clock), stream, clock

    def test_tick_redraws_one_line_in_place_with_the_elapsed_clock(self):
        ticker, stream, clock = self._ticker()
        ticker.tick('Working')
        clock.advance(72)
        ticker.tick('Working')
        written = stream.getvalue()
        self.assertNotIn('\n', written)
        frames = written.split('\r')[1:]
        self.assertEqual(len(frames), 2)
        # The ellipsis is the ticker's, not the caller's, so every ticking
        # wait in the CLI reads the same way.
        self.assertIn('Working... 0.0s', frames[0])
        self.assertIn('Working... 1m 12s', frames[1])

    def test_the_indent_is_configurable_and_reported(self):
        stream = io.StringIO()
        ticker = Ticker(stream, clock=_Clock(), indent='')
        ticker.tick('Working')
        self.assertEqual(ticker.indent, '')
        self.assertEqual(stream.getvalue().split('\r')[1][0], '|')

    def test_consecutive_ticks_advance_through_the_frame_set(self):
        ticker, stream, _ = self._ticker()
        for _ in range(len(SPINNER_FRAMES) + 1):
            ticker.tick('Working')
        frames = stream.getvalue().split('\r')[1:]
        for i, frame in enumerate(frames):
            self.assertIn(SPINNER_FRAMES[i % len(SPINNER_FRAMES)], frame)

    def test_a_shrinking_label_is_padded_so_no_stale_text_is_left(self):
        ticker, stream, _ = self._ticker()
        ticker.tick('A very long phase name')
        ticker.tick('Short')
        first, second = stream.getvalue().split('\r')[1:]
        self.assertEqual(len(second), len(first))
        self.assertTrue(second.endswith(' '))

    def test_clear_erases_the_width_drawn_and_returns_to_column_one(self):
        ticker, stream, _ = self._ticker()
        ticker.tick('Working')
        drawn = len(stream.getvalue().split('\r')[1])
        stream.truncate(0)
        stream.seek(0)
        ticker.clear()
        self.assertEqual(stream.getvalue(), '\r' + ' ' * drawn + '\r')

    def test_clear_writes_nothing_when_no_frame_was_drawn(self):
        # An error path clears unconditionally, without tracking whether a
        # tick happened.
        ticker, stream, _ = self._ticker()
        ticker.clear()
        self.assertEqual(stream.getvalue(), '')

    def test_disabled_ticker_writes_nothing_at_all(self):
        ticker, stream, _ = self._ticker(enabled=False)
        ticker.tick('Working')
        ticker.clear()
        self.assertEqual(stream.getvalue(), '')
        self.assertFalse(ticker.enabled)


class TestTickerSleepFor(unittest.TestCase):
    """``sleep_for`` keeps the caller's schedule, just in tick-sized slices."""

    def test_disabled_sleeps_once_for_the_whole_delay(self):
        clock = _Clock()
        ticker = Ticker(io.StringIO(), enabled=False, clock=clock)
        with patch(
            'awscli.customizations.amplifygen3._progress.time.sleep'
        ) as slept:
            ticker.sleep_for('Working', 3)
        self.assertEqual([c.args[0] for c in slept.call_args_list], [3])

    def test_enabled_slices_the_delay_but_sleeps_the_same_total(self):
        clock = _Clock()
        stream = io.StringIO()
        ticker = Ticker(stream, enabled=True, clock=clock)

        def fake_sleep(seconds):
            clock.advance(seconds)

        with patch(
            'awscli.customizations.amplifygen3._progress.time.sleep',
            side_effect=fake_sleep,
        ) as slept:
            ticker.sleep_for('Working', 1.0)
        slices = [c.args[0] for c in slept.call_args_list]
        self.assertAlmostEqual(sum(slices), 1.0, places=6)
        self.assertTrue(all(s <= TICK_INTERVAL_SECONDS for s in slices))
        # It drew a frame for each slice, so the line kept moving.
        self.assertGreater(len(stream.getvalue().split('\r')) - 1, 1)

    def test_a_zero_delay_still_draws_one_frame_and_does_not_sleep(self):
        clock = _Clock()
        stream = io.StringIO()
        ticker = Ticker(stream, enabled=True, clock=clock)
        with patch(
            'awscli.customizations.amplifygen3._progress.time.sleep'
        ) as slept:
            ticker.sleep_for('Working', 0)
        slept.assert_not_called()
        self.assertIn('Working', stream.getvalue())


class TestTickerWait(unittest.TestCase):
    def test_returns_the_truthy_done_value_and_clears_the_line(self):
        clock = _Clock()
        stream = io.StringIO()
        ticker = Ticker(stream, enabled=True, clock=clock)
        answers = iter([False, False, True])
        with patch(
            'awscli.customizations.amplifygen3._progress.time.sleep',
            side_effect=lambda s: clock.advance(s),
        ):
            self.assertTrue(ticker.wait('Working', lambda: next(answers)))
        self.assertTrue(stream.getvalue().endswith('\r'))

    def test_a_wait_already_done_never_sleeps(self):
        ticker = Ticker(io.StringIO(), enabled=True, clock=_Clock())
        with patch(
            'awscli.customizations.amplifygen3._progress.time.sleep'
        ) as slept:
            self.assertTrue(ticker.wait('Working', lambda: True))
        slept.assert_not_called()

    def test_returns_the_falsey_value_on_timeout_so_the_caller_can_tell(self):
        clock = _Clock()
        ticker = Ticker(io.StringIO(), enabled=True, clock=clock)
        with patch(
            'awscli.customizations.amplifygen3._progress.time.sleep',
            side_effect=lambda s: clock.advance(s),
        ):
            self.assertFalse(
                ticker.wait('Working', lambda: False, timeout=1.0)
            )
        self.assertGreaterEqual(clock.now, 1.0)

    def test_the_line_is_cleared_even_when_the_predicate_raises(self):
        # A failure message must never be printed over a spinner frame.
        stream = io.StringIO()
        ticker = Ticker(stream, enabled=True, clock=_Clock())
        ticker.tick('Working')
        with self.assertRaises(RuntimeError):
            ticker.wait('Working', _raise)
        self.assertTrue(stream.getvalue().endswith('\r'))


def _raise():
    raise RuntimeError('probe failed')


if __name__ == '__main__':
    unittest.main()


class TestOneLoadingAnimation(unittest.TestCase):
    """Every wait draws through Ticker, so a command that is still working looks
    the same everywhere. A second hand-rolled renderer shows up as a carriage
    return written outside this module (or as the old wave)."""

    def test_nothing_redraws_a_line_but_the_ticker(self):
        import pathlib
        import re

        import awscli.customizations.amplifygen3 as pkg

        root = pathlib.Path(pkg.__file__).parent
        # '\r' + line, f"\r{frame}...", "\r\033[K": how a line is redrawn in place.
        # (config.py's b'\r\n' is a line ending, not a redraw.)
        redraw = re.compile(
            r"""['"]\\r['"]\s*\+|\\r\{|\\r\\033|SPINNER_WAVE|[▁▂▃▄▅▆▇█]"""
        )
        found = []
        for path in sorted(root.rglob('*.py')):
            if path.name == '_progress.py':
                continue
            for number, line in enumerate(
                path.read_text(encoding='utf-8').splitlines(), 1
            ):
                if not line.lstrip().startswith('#') and redraw.search(line):
                    found.append(
                        f'{path.relative_to(root)}:{number}: {line.strip()}'
                    )
        self.assertEqual(found, [], '\n'.join(found))
