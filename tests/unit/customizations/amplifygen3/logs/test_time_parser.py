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
import unittest
from datetime import datetime, timedelta, timezone

from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.logs.time_parser import (
    timestamp_to_ms,
    parse_since,
    parse_time_expression,
    validate_range,
)

# Fixed reference time: 2026-04-30 12:00:00 UTC
_NOW = datetime(2026, 4, 30, 12, 0, 0, tzinfo=timezone.utc)
_NOW_MS = int(
    (_NOW - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds() * 1000
)


class TestParseNow(unittest.TestCase):
    def test_now_returns_injected_time(self):
        result = parse_time_expression('now', now=_NOW)
        self.assertEqual(result, _NOW_MS)

    def test_now_case_insensitive(self):
        result = parse_time_expression('Now', now=_NOW)
        self.assertEqual(result, _NOW_MS)

    def test_now_with_whitespace(self):
        result = parse_time_expression('  now  ', now=_NOW)
        self.assertEqual(result, _NOW_MS)


class TestParseRelative(unittest.TestCase):
    def _expected_ms(self, **kwargs):
        dt = _NOW - timedelta(**kwargs)
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        return int((dt - epoch).total_seconds() * 1000)

    def test_30_minutes_ago(self):
        result = parse_time_expression('30 minutes ago', now=_NOW)
        self.assertEqual(result, self._expected_ms(minutes=30))

    def test_3_hours_ago(self):
        result = parse_time_expression('3 hours ago', now=_NOW)
        self.assertEqual(result, self._expected_ms(hours=3))

    def test_1_day_ago(self):
        result = parse_time_expression('1 day ago', now=_NOW)
        self.assertEqual(result, self._expected_ms(days=1))

    def test_2_weeks_ago(self):
        result = parse_time_expression('2 weeks ago', now=_NOW)
        self.assertEqual(result, self._expected_ms(weeks=2))

    def test_1_second_ago(self):
        result = parse_time_expression('1 second ago', now=_NOW)
        self.assertEqual(result, self._expected_ms(seconds=1))

    def test_45_seconds_ago(self):
        result = parse_time_expression('45 seconds ago', now=_NOW)
        self.assertEqual(result, self._expected_ms(seconds=45))

    def test_1_minute_ago_singular(self):
        result = parse_time_expression('1 minute ago', now=_NOW)
        self.assertEqual(result, self._expected_ms(minutes=1))

    def test_1_hour_ago_singular(self):
        result = parse_time_expression('1 hour ago', now=_NOW)
        self.assertEqual(result, self._expected_ms(hours=1))

    def test_1_week_ago_singular(self):
        result = parse_time_expression('1 week ago', now=_NOW)
        self.assertEqual(result, self._expected_ms(weeks=1))

    def test_case_insensitive(self):
        result = parse_time_expression('3 Hours Ago', now=_NOW)
        self.assertEqual(result, self._expected_ms(hours=3))


class TestParseYesterday(unittest.TestCase):
    def test_yesterday_returns_midnight_utc_of_previous_day(self):
        result = parse_time_expression('yesterday', now=_NOW)
        expected = datetime(2026, 4, 29, 0, 0, 0, tzinfo=timezone.utc)
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        expected_ms = int((expected - epoch).total_seconds() * 1000)
        self.assertEqual(result, expected_ms)

    def test_yesterday_case_insensitive(self):
        result = parse_time_expression('Yesterday', now=_NOW)
        expected = datetime(2026, 4, 29, 0, 0, 0, tzinfo=timezone.utc)
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        expected_ms = int((expected - epoch).total_seconds() * 1000)
        self.assertEqual(result, expected_ms)


class TestParseISO8601(unittest.TestCase):
    def test_z_suffix(self):
        result = parse_time_expression('2026-04-30T10:00:00Z')
        expected = datetime(2026, 4, 30, 10, 0, 0, tzinfo=timezone.utc)
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(
            result, int((expected - epoch).total_seconds() * 1000)
        )

    def test_offset_form(self):
        result = parse_time_expression('2026-04-30T10:00:00+05:30')
        expected = datetime(2026, 4, 30, 4, 30, 0, tzinfo=timezone.utc)
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(
            result, int((expected - epoch).total_seconds() * 1000)
        )

    def test_naive_iso_treated_as_utc(self):
        result = parse_time_expression('2026-04-30T10:00:00')
        expected = datetime(2026, 4, 30, 10, 0, 0, tzinfo=timezone.utc)
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(
            result, int((expected - epoch).total_seconds() * 1000)
        )


class TestParseInvalid(unittest.TestCase):
    def test_garbage_raises_validation_error(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_time_expression('not a time')
        self.assertIn("Could not parse time expression", str(ctx.exception))
        self.assertIn("not a time", str(ctx.exception))

    def test_empty_string_raises_validation_error(self):
        with self.assertRaises(ValidationError):
            parse_time_expression('')

    def test_negative_number_raises_validation_error(self):
        with self.assertRaises(ValidationError):
            parse_time_expression('-3 hours ago')

    def test_overflow_large_number_raises_validation_error(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_time_expression('99999999999 days ago')
        self.assertIn("Could not parse time expression", str(ctx.exception))


class TestParseSince(unittest.TestCase):
    def _expected_ms(self, **kwargs):
        dt = _NOW - timedelta(**kwargs)
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        return int((dt - epoch).total_seconds() * 1000)

    def test_30_minutes(self):
        result = parse_since('30m', now=_NOW)
        self.assertEqual(result, self._expected_ms(minutes=30))

    def test_3_hours(self):
        result = parse_since('3h', now=_NOW)
        self.assertEqual(result, self._expected_ms(hours=3))

    def test_7_days(self):
        result = parse_since('7d', now=_NOW)
        self.assertEqual(result, self._expected_ms(days=7))

    def test_1_week(self):
        result = parse_since('1w', now=_NOW)
        self.assertEqual(result, self._expected_ms(weeks=1))

    def test_45_seconds(self):
        result = parse_since('45s', now=_NOW)
        self.assertEqual(result, self._expected_ms(seconds=45))

    def test_72_hours(self):
        result = parse_since('72h', now=_NOW)
        self.assertEqual(result, self._expected_ms(hours=72))

    def test_case_insensitive_unit(self):
        result = parse_since('3H', now=_NOW)
        self.assertEqual(result, self._expected_ms(hours=3))

    def test_whitespace_between_amount_and_unit(self):
        result = parse_since('30 m', now=_NOW)
        self.assertEqual(result, self._expected_ms(minutes=30))

    def test_surrounding_whitespace(self):
        result = parse_since('  3h  ', now=_NOW)
        self.assertEqual(result, self._expected_ms(hours=3))

    def test_non_numeric_raises_validation_error(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_since('abc')
        self.assertIn("Could not parse --since value", str(ctx.exception))

    def test_unknown_unit_raises_validation_error(self):
        with self.assertRaises(ValidationError):
            parse_since('10x')

    def test_missing_unit_raises_validation_error(self):
        with self.assertRaises(ValidationError):
            parse_since('5')

    def test_empty_string_raises_validation_error(self):
        with self.assertRaises(ValidationError):
            parse_since('')


class TestValidateRange(unittest.TestCase):
    def test_valid_range_does_not_raise(self):
        validate_range(1000, 2000)

    def test_equal_raises_validation_error(self):
        with self.assertRaises(ValidationError) as ctx:
            validate_range(1000, 1000)
        self.assertIn(
            '--start-time must be before --end-time', str(ctx.exception)
        )

    def test_start_after_end_raises_validation_error(self):
        with self.assertRaises(ValidationError) as ctx:
            validate_range(2000, 1000)
        self.assertIn(
            '--start-time must be before --end-time', str(ctx.exception)
        )


class TestTimestampToMs(unittest.TestCase):
    _MS = 1777222800000  # 2026-04-26T17:00:00Z

    def test_iso_string(self):
        self.assertEqual(timestamp_to_ms('2026-04-26T17:00:00Z'), self._MS)

    def test_aware_datetime(self):
        dt = datetime(2026, 4, 26, 17, 0, tzinfo=timezone.utc)
        self.assertEqual(timestamp_to_ms(dt), self._MS)

    def test_naive_datetime_is_utc(self):
        self.assertEqual(
            timestamp_to_ms(datetime(2026, 4, 26, 17, 0)),
            self._MS,
        )

    def test_absent_or_unparseable_is_none(self):
        for value in (None, '', 'not a time', 12):
            with self.subTest(value=value):
                self.assertIsNone(timestamp_to_ms(value))


if __name__ == '__main__':
    unittest.main()
