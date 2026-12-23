# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
"""Tests for the wire timestamp parser behind ``format_timestamp``."""

import unittest
from datetime import datetime, timedelta, timezone, tzinfo

from awscli.customizations.amplifygen3.deploy._timestamps import (
    _coerce_to_datetime,
    zone_label,
)


class TestPostgresTimestamps(unittest.TestCase):
    """The ``timestamptz`` text ``local migration list`` gets, on every
    supported Python (``fromisoformat`` rejects it before 3.11)."""

    def test_hour_only_offset_and_short_fractions_parse(self):
        cases = {
            '2026-11-17 09:14:52.006699+00': 6699,
            '2026-11-17 09:14:52.0067+00': 6700,
            '2026-11-17 09:14:52.5+00': 500000,
            '2026-11-17 09:14:52+00': 0,
        }
        for text, micro in cases.items():
            with self.subTest(text=text):
                self.assertEqual(
                    _coerce_to_datetime(text),
                    datetime(
                        2026, 11, 17, 9, 14, 52, micro, tzinfo=timezone.utc
                    ),
                )

    def test_a_date_alone_is_not_read_as_an_offset(self):
        self.assertEqual(
            _coerce_to_datetime('2026-11-17'),
            datetime(2026, 11, 17),
        )

    def test_unparseable_text_is_still_none(self):
        self.assertIsNone(_coerce_to_datetime('T0'))


def _at(hours, name, minutes=0):
    zone = timezone(timedelta(hours=hours, minutes=minutes), name)
    return datetime(2026, 4, 27, 12, 34, tzinfo=zone)


class TestZoneLabel(unittest.TestCase):
    """The zone after a rendered time is an abbreviation on every OS."""

    def test_an_abbreviation_is_kept(self):
        self.assertEqual(zone_label(_at(-7, 'PDT')), 'PDT')
        self.assertEqual(zone_label(_at(0, 'UTC')), 'UTC')
        self.assertEqual(zone_label(_at(5, '+05')), '+05')

    def test_a_windows_zone_name_becomes_the_utc_offset(self):
        cases = {
            _at(0, 'Coordinated Universal Time'): 'UTC',
            _at(-7, 'Pacific Daylight Time'): 'UTC-07:00',
            _at(5, 'India Standard Time', minutes=30): 'UTC+05:30',
            _at(-3, 'Newfoundland Standard Time', minutes=-30): 'UTC-03:30',
        }
        for local, label in cases.items():
            with self.subTest(label=label):
                self.assertEqual(zone_label(local), label)

    def test_a_localized_name_becomes_the_utc_offset(self):
        self.assertEqual(
            zone_label(_at(2, 'Mitteleuropäische Sommerzeit')), 'UTC+02:00'
        )

    def test_an_empty_name_stays_empty(self):
        self.assertEqual(
            zone_label(datetime(2026, 4, 27, tzinfo=_Unnamed())), ''
        )


class _Unnamed(tzinfo):
    """A zone with no name, as some platforms report the local one."""

    def utcoffset(self, dt):
        return timedelta(hours=1)

    def tzname(self, dt):
        return ''

    def dst(self, dt):
        return timedelta(0)
