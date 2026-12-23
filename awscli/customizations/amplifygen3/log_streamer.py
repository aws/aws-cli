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
import threading

from awscli.customizations.amplifygen3.clients import create_aux_client
from awscli.customizations.amplifygen3.display import write_utf8

# Sentinel phrases emitted by the build service at the very end of the log
# stream. The build emits exactly one of these as its final log line:
#   - "build completed successfully" on success
#   - "build failed: <error>" on failure
#
# Matching is substring + case-insensitive so trailing context (error text,
# timestamps, ANSI escapes) does not prevent the match. Once a sentinel line
# is printed, the deploy command can stop the streamer without losing logs.
_SENTINEL_PHRASES = (
    'build completed successfully',
    'build failed:',
)


def _message_contains_sentinel(message):
    lower = message.lower()
    return any(phrase in lower for phrase in _SENTINEL_PHRASES)


class LogStreamer:
    POLL_INTERVAL = 2  # seconds

    def __init__(self, session, region_name=None, parsed_globals=None):
        self._session = session
        # None leaves the region to the session (the configured one).
        self._region_name = region_name
        # Held because the client is built on the streaming thread, after
        # the command's parsed_globals is out of scope.
        self._parsed_globals = parsed_globals
        self._stop_event = threading.Event()
        self._sentinel_event = threading.Event()
        self._thread = None

    def start(self, log_group, log_stream):
        self._thread = threading.Thread(
            target=self._stream_loop,
            args=(log_group, log_stream),
            daemon=True,
        )
        self._thread.start()

    def wait_for_sentinel(self, timeout):
        """Block until the stream prints a build-terminal sentinel line or
        timeout elapses. Returns True if the sentinel was seen, False on
        timeout. Safe to call if start() was never called — returns False
        immediately once timeout elapses since no thread will ever set the
        event.
        """
        return self._sentinel_event.wait(timeout=timeout)

    def stop(self):
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _stream_loop(self, log_group, log_stream):
        cw = create_aux_client(
            self._session,
            'logs',
            self._parsed_globals,
            region_name=self._region_name,
        )
        start_time_ms = None
        while not self._stop_event.is_set():
            kwargs = {
                'logGroupName': log_group,
                'logStreamNames': [log_stream],
            }
            if start_time_ms:
                kwargs['startTime'] = start_time_ms
            try:
                resp = cw.filter_log_events(**kwargs)
                for event in resp.get('events', []):
                    message = event['message']
                    # UTF-8, whatever stdout's encoding: a build's check
                    # marks and box drawing are neither lost nor a reason to
                    # fail.
                    line = (
                        message if message.endswith('\n') else message + '\n'
                    )
                    write_utf8(line, flush=True)
                    start_time_ms = event['timestamp'] + 1
                    if _message_contains_sentinel(message):
                        self._sentinel_event.set()
            except Exception:
                pass  # non-fatal; deployment waiter continues independently
            self._stop_event.wait(self.POLL_INTERVAL)
