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
import time

from botocore.exceptions import BotoCoreError, ClientError

from awscli.customizations.amplifygen3.clients import create_aux_client
from awscli.customizations.amplifygen3.exceptions import (
    NetworkError,
    translate_client_error,
)

_MAX_RETRIES = 5
_INITIAL_BACKOFF = 1.0
_MAX_BACKOFF = 16.0
_FOLLOW_BASE_INTERVAL = 2.0
_FOLLOW_MAX_INTERVAL = 60.0
# How far back each --follow check re-reads before the newest printed
# line, so a line that reaches CloudWatch after a newer one is still
# printed. A line later than this is missed.
_FOLLOW_LATE_WINDOW_MS = 15_000
_THROTTLE_CODES = frozenset(
    {'Throttling', 'ThrottlingException', 'TooManyRequestsException'}
)
# CloudWatch Logs creates this stream in the destination log group when a
# log delivery is created, and writes one event to it saying permissions
# are set correctly. That event is not a log record, so it is never
# yielded.
_DELIVERY_VALIDATION_STREAM = (
    'log_stream_created_by_aws_to_validate_log_delivery_subscriptions'
)


def _is_throttle(error):
    code = error.response.get('Error', {}).get('Code', '')
    return code in _THROTTLE_CODES


def _to_event(event):
    out = {
        'timestamp': event.get('timestamp', 0),
        'message': event.get('message', ''),
    }
    if 'eventId' in event:
        out['eventId'] = event['eventId']
    return out


class CloudWatchLogRetriever:
    """Fetches log events from CloudWatch Logs via FilterLogEvents.

    Supports both one-shot iteration (iter_events) and continuous
    tailing (follow).
    """

    def __init__(self, session, target, region_name=None, parsed_globals=None):
        self._client = create_aux_client(
            session,
            'logs',
            parsed_globals,
            region_name=region_name,
        )
        self._target = target

    @property
    def log_group(self):
        return self._target.log_group

    @property
    def region(self):
        return self._client.meta.region_name

    def log_group_exists(self):
        """Whether the target's log group exists: ``True`` or ``False``, or
        ``None`` when CloudWatch Logs can't be asked."""
        kwargs = {'logGroupNamePrefix': self.log_group}
        try:
            while True:
                resp = self._client.describe_log_groups(**kwargs)
                if any(
                    group.get('logGroupName') == self.log_group
                    for group in resp.get('logGroups', [])
                ):
                    return True
                if not resp.get('nextToken'):
                    return False
                kwargs['nextToken'] = resp['nextToken']
        except (BotoCoreError, ClientError):
            return None

    def _filter_log_events(self, **kwargs):
        """Call FilterLogEvents, minus the delivery-validation event.

        Both :meth:`iter_events` and :meth:`follow` read through here, so
        the one-shot read and the tail drop the same events.
        """
        resp = self._client.filter_log_events(**kwargs)
        kept = [
            event
            for event in resp.get('events', [])
            if event.get('logStreamName') != _DELIVERY_VALIDATION_STREAM
        ]
        return {**resp, 'events': kept}

    def _build_kwargs(self, start_ms, end_ms=None, filter_expr=None):
        kwargs = {
            'logGroupName': self._target.log_group,
            'startTime': start_ms,
        }
        log_stream = getattr(self._target, 'log_stream', None)
        prefix = getattr(self._target, 'log_stream_prefix', None)
        # FilterLogEvents rejects logStreamNames together with a prefix.
        if log_stream:
            kwargs['logStreamNames'] = [log_stream]
        elif prefix:
            kwargs['logStreamNamePrefix'] = prefix
        if end_ms is not None:
            kwargs['endTime'] = end_ms
        if filter_expr is not None:
            kwargs['filterPattern'] = filter_expr
        return kwargs

    def iter_events(self, start_ms, end_ms, filter_expr=None):
        """Yield all events in the [start_ms, end_ms] window.

        Paginates via nextToken. Retries on throttling with exponential
        backoff up to _MAX_RETRIES times.
        """
        kwargs = self._build_kwargs(start_ms, end_ms, filter_expr)
        while True:
            resp = self._call_with_retry(kwargs)
            for event in resp.get('events', []):
                yield _to_event(event)
            next_token = resp.get('nextToken')
            if not next_token:
                break
            kwargs['nextToken'] = next_token

    def follow(
        self,
        last_event_ms,
        filter_expr=None,
        poll_interval=_FOLLOW_BASE_INTERVAL,
        deadline=None,
        _now=time.monotonic,
        floor_ms=None,
        seen_ids=None,
    ):
        """Generator that yields new events until ``deadline``, else
        forever. ``last_event_ms`` is the newest timestamp already
        printed. Each poll reads with no endTime from
        ``_FOLLOW_LATE_WINDOW_MS`` before the newest printed timestamp,
        but never before ``floor_ms`` (default ``last_event_ms + 1``),
        and skips event ids already yielded. A line that reaches
        CloudWatch after a newer one is therefore still yielded, once,
        if it is at most that window older. Each poll drains all
        paginated results before sleeping, so events beyond the first
        page are not dropped.

        ``seen_ids`` maps the event ids the caller already printed to
        their timestamps, so the first poll does not repeat them.

        ``deadline`` is an absolute :func:`time.monotonic` value after
        which the generator stops -- how the CI/agent cap bounds an
        otherwise endless tail (see
        :mod:`awscli.customizations.amplifygen3.ci_wait`); ``None``
        keeps it unbounded for a human at a terminal. The deadline is
        checked before each poll, each sleep, and between pages, so
        neither an expired deadline nor an endlessly-paginating stream
        can carry the tail past the bound -- a page already drained is
        still yielded, since the cap truncates the tail rather than
        dropping a line already in hand.

        Terminates when the caller stops iterating (KeyboardInterrupt
        handled outside), or when ``deadline`` passes.
        """
        if floor_ms is None:
            floor_ms = last_event_ms + 1
        seen = dict(seen_ids or {})
        current_interval = poll_interval
        while deadline is None or _now() < deadline:
            start_ms = max(floor_ms, last_event_ms - _FOLLOW_LATE_WINDOW_MS)
            self._prune_seen(seen, start_ms)
            kwargs = self._build_kwargs(start_ms, filter_expr=filter_expr)
            got_events = False
            try:
                while True:
                    resp = self._filter_log_events(**kwargs)
                    for event in resp.get('events', []):
                        event_id = event.get('eventId')
                        if event_id is not None:
                            if event_id in seen:
                                continue
                            seen[event_id] = event.get('timestamp', 0)
                        got_events = True
                        yield _to_event(event)
                        ts = event.get('timestamp', 0)
                        if ts > last_event_ms:
                            last_event_ms = ts
                    next_token = resp.get('nextToken')
                    if not next_token:
                        break
                    # The deadline binds pagination too: an endlessly
                    # paginating stream must not carry the tail past
                    # the bound announced on stderr.
                    if deadline is not None and _now() >= deadline:
                        return
                    kwargs['nextToken'] = next_token
            except ClientError as e:
                if _is_throttle(e):
                    current_interval = min(
                        current_interval * 2,
                        _FOLLOW_MAX_INTERVAL,
                    )
                    if (
                        deadline is not None
                        and _now() + current_interval >= deadline
                    ):
                        return
                    time.sleep(current_interval)
                    continue
                raise translate_client_error(e) from e

            if got_events:
                current_interval = poll_interval
            # Sleeping past the deadline would hold the caller for up to a
            # full interval after the cap should have released it.
            if deadline is not None and _now() + current_interval >= deadline:
                return
            time.sleep(current_interval)

    @staticmethod
    def _prune_seen(seen, cutoff_ms):
        """Drop ids older than ``cutoff_ms``: the next read starts
        there, so they cannot come back."""
        for event_id in [i for i, ts in seen.items() if ts < cutoff_ms]:
            del seen[event_id]

    def _call_with_retry(self, kwargs):
        backoff = _INITIAL_BACKOFF
        for attempt in range(_MAX_RETRIES):
            try:
                return self._filter_log_events(**kwargs)
            except ClientError as e:
                if _is_throttle(e) and attempt < _MAX_RETRIES - 1:
                    time.sleep(backoff)
                    backoff = min(backoff * 2, _MAX_BACKOFF)
                    continue
                if _is_throttle(e):
                    raise NetworkError(
                        'CloudWatch throttling: max retries exceeded.'
                    ) from e
                raise translate_client_error(e) from e
        raise NetworkError('CloudWatch: max retries exceeded.')
