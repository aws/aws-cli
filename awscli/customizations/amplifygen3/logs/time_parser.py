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
import re
from datetime import datetime, timedelta, timezone

from awscli.customizations.amplifygen3.exceptions import ValidationError

_RELATIVE_PATTERN = re.compile(
    r'^(\d+)\s+' r'(seconds?|minutes?|hours?|days?|weeks?)' r'\s+ago$',
    re.IGNORECASE,
)

_UNIT_MAP = {
    'second': 'seconds',
    'seconds': 'seconds',
    'minute': 'minutes',
    'minutes': 'minutes',
    'hour': 'hours',
    'hours': 'hours',
    'day': 'days',
    'days': 'days',
    'week': 'weeks',
    'weeks': 'weeks',
}

_SINCE_PATTERN = re.compile(r'^(\d+)\s*([smhdw])$', re.IGNORECASE)
_SINCE_UNIT_MAP = {
    's': 'seconds',
    'm': 'minutes',
    'h': 'hours',
    'd': 'days',
    'w': 'weeks',
}


def _now_utc(now=None):
    if now is not None:
        return now
    return datetime.now(timezone.utc)


def _dt_to_ms(dt):
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return int((dt - epoch).total_seconds() * 1000)


def parse_time_expression(expr, now=None):
    """Parse a time expression into UTC milliseconds since epoch.

    Supported formats:
      - "now"
      - "N {unit} ago" (e.g., "3 hours ago", "30 minutes ago")
      - "yesterday" (midnight UTC of the previous day)
      - ISO-8601 timestamp (e.g., "2026-04-30T12:00:00Z")
    """
    expr = expr.strip()
    current = _now_utc(now)

    if expr.lower() == 'now':
        return _dt_to_ms(current)

    if expr.lower() == 'yesterday':
        midnight = current.replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        ) - timedelta(days=1)
        return _dt_to_ms(midnight)

    match = _RELATIVE_PATTERN.match(expr)
    if match:
        try:
            amount = int(match.group(1))
            unit = _UNIT_MAP[match.group(2).lower()]
            delta = timedelta(**{unit: amount})
            return _dt_to_ms(current - delta)
        except OverflowError:
            raise ValidationError(f"Could not parse time expression: '{expr}'")

    try:
        from dateutil.parser import isoparse

        dt = isoparse(expr)
        return _dt_to_ms(dt)
    except (ValueError, OverflowError):
        pass

    raise ValidationError(f"Could not parse time expression: '{expr}'")


def parse_since(expr, now=None):
    """Parse a compact duration (e.g. '30m', '3h', '7d') into UTC ms since
    epoch, computed as (now - duration). Units: s, m, h, d, w."""
    expr = expr.strip()
    match = _SINCE_PATTERN.match(expr)
    if not match:
        raise ValidationError(
            f"Could not parse --since value: '{expr}'. "
            f"Use a duration like 30m, 3h, 7d."
        )
    amount = int(match.group(1))
    unit = _SINCE_UNIT_MAP[match.group(2).lower()]
    current = _now_utc(now)
    try:
        return _dt_to_ms(current - timedelta(**{unit: amount}))
    except OverflowError:
        raise ValidationError(f"Could not parse --since value: '{expr}'.")


def timestamp_to_ms(value):
    """Convert an API timestamp to UTC ms since epoch, or ``None``.

    The wire type varies with the protocol layer: a ``datetime`` or an
    ISO-8601 string. Anything else, or an unparseable string, is ``None``.
    """
    if isinstance(value, datetime):
        return _dt_to_ms(value)
    if isinstance(value, str):
        from dateutil.parser import isoparse

        try:
            return _dt_to_ms(isoparse(value))
        except (ValueError, OverflowError):
            return None
    return None


def validate_range(start_ms, end_ms):
    """Validate that start is strictly before end."""
    if start_ms >= end_ms:
        raise ValidationError('--start-time must be before --end-time.')
