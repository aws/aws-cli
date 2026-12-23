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
"""Shared timestamp rendering for the ``aws amplifygen3 deployment`` family.

The wire's ``CreatedAt`` / ``StartedAt`` / ``EndedAt`` fields arrive
in one of three shapes depending on the protocol layer that
deserialised the value:

* ISO-8601 string (e.g. ``'2026-04-27T12:34:56Z'``) per the Smithy
  ``date-time`` protocol-format trait.
* ``datetime`` instance (when an upstream layer eagerly
  deserialised the value).
* Numeric epoch seconds (e.g. ``1779408158.666``) -- this is what
  some Smithy timestamp shapes serialise to over JSON with
  ``epochSeconds``. Both ``int`` / ``float`` and strings that
  parse as numbers are accepted.

:func:`format_timestamp` normalises all three into
``YYYY-MM-DD HH:MM TZ`` in the host's local timezone (e.g.
``2026-04-27 05:34 PDT``) for at-a-glance readability in human
output. JSON output paths bypass this and emit the raw wire dict
so downstream tooling sees the canonical wire shape.
"""

import re
from datetime import datetime, timezone


def format_timestamp(value):
    """Render a wire timestamp value for human display.

    Output: ``YYYY-MM-DD HH:MM TZ`` in the host's local timezone
    (e.g. ``2026-04-27 05:34 PDT``). Seconds are dropped on
    purpose -- minute precision is enough at-a-glance and keeps
    table columns narrow. ``None`` and empty strings render as
    the empty string. Anything else that cannot be parsed falls
    back to ``str(value)`` so the column still renders rather
    than blanking out -- the goal is a graceful degradation, not
    an assertion.
    """
    if value is None or value == '':
        return ''
    dt = _coerce_to_datetime(value)
    if dt is None:
        return str(value)
    if dt.tzinfo is None:
        # Treat naive timestamps as UTC -- the wire is UTC by
        # contract, and assuming local would silently shift the
        # rendered value.
        dt = dt.replace(tzinfo=timezone.utc)
    # ``astimezone()`` with no argument converts to the local
    # timezone using the host's TZ database.
    local = dt.astimezone()
    return f'{local:%Y-%m-%d %H:%M} {zone_label(local)}'.rstrip()


def zone_label(local):
    """The short zone name shown after a local time, e.g. ``PDT``.

    ``%Z`` gives the abbreviation on Linux and macOS, but the full name
    on Windows (``Pacific Daylight Time``, ``Coordinated Universal
    Time``), which can be localized and is too wide for a table column.
    A name with a space or a non-ASCII character is replaced with the
    UTC offset: ``UTC``, or ``UTC-07:00``. An empty name stays empty.
    """
    name = local.strftime('%Z')
    if name.isascii() and ' ' not in name:
        return name
    offset = local.utcoffset()
    if not offset:
        return 'UTC'
    minutes = int(offset.total_seconds()) // 60
    sign = '-' if minutes < 0 else '+'
    hours, minutes = divmod(abs(minutes), 60)
    return f'UTC{sign}{hours:02d}:{minutes:02d}'


def _coerce_to_datetime(value):
    """Return a :class:`datetime` parsed from ``value`` or ``None``.

    Accepts ``datetime`` instances (returned unchanged), numeric
    epoch seconds (``int`` / ``float``), strings carrying epoch
    seconds, and ISO-8601 strings (with the ``Z`` suffix /
    explicit offset / naive form). Returns ``None`` when no shape
    applies so the caller can fall back to a raw ``str(value)``
    render.
    """
    if isinstance(value, datetime):
        return value
    if isinstance(value, bool):
        # ``bool`` is a subclass of ``int`` -- guard so a stray
        # ``True`` doesn't quietly parse as ``1970-01-01 00:00:01``.
        return None
    if isinstance(value, (int, float)):
        return _epoch_to_datetime(value)
    if isinstance(value, str):
        text = value.strip()
        # Try epoch seconds first: a fully numeric string is
        # unambiguously an epoch value, and the ISO parser would
        # reject it anyway.
        try:
            return _epoch_to_datetime(float(text))
        except ValueError:
            pass
        # ``datetime.fromisoformat`` doesn't accept the ``Z``
        # suffix until Python 3.11; replace it with the explicit
        # ``+00:00`` offset so the same code path works on the
        # project's 3.9 floor.
        if text.endswith('Z'):
            text = text[:-1] + '+00:00'
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            pass
        # Before Python 3.11, ``fromisoformat`` also rejects the form
        # PostgreSQL prints a ``timestamptz`` in (``local migration list``):
        # an hour-only offset (``+00``) and a fraction of 1-5 digits
        # (``.0067``, trailing zeros trimmed). Spell both out and retry.
        text = _PG_OFFSET.sub(r'\1:00', text)
        text = _SHORT_FRACTION.sub(
            lambda m: '.' + m.group(1).ljust(6, '0'), text
        )
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None
    return None


# A time followed by an hour-only UTC offset: ``09:14:52.006699+00``.
_PG_OFFSET = re.compile(r'(\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?[+-]\d{2})$')
# A fraction of seconds shorter than six digits, before the offset or end.
_SHORT_FRACTION = re.compile(r'\.(\d{1,5})(?=[+-]|$)')


def _epoch_to_datetime(seconds):
    """Convert epoch seconds (UTC) to a tz-aware :class:`datetime`.

    Returns ``None`` when the value is outside the platform's
    representable range (``OverflowError`` / ``OSError`` on
    extreme inputs) or otherwise unparseable -- callers fall
    back to ``str(value)`` rendering.
    """
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
