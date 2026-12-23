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
import os
from unittest.mock import patch

import pytest

from awscli.customizations.amplifygen3.telemetry.config import TelemetryConfig
from awscli.customizations.amplifygen3.telemetry.transport import (
    TelemetryTransport,
)

# Environment variables that signal an agentic caller (Claude Code, Gemini
# CLI, Codex, etc.). Kept in sync with
# ``botocore.useragent._USERAGENT_AGENTIC_CALLER_ENV_VAR_MAPPINGS``.
_AGENTIC_CALLER_ENV_VARS = (
    'CLAUDECODE',
    'GEMINI_CLI',
    'CODEX_THREAD_ID',
    'KIRO_SESSION_ID',
    'OPENCODE',
    'ANTIGRAVITY_AGENT',
    'AMP_CURRENT_THREAD_ID',
    'PI_CODING_AGENT',
    'COPILOT_CLI',
    'CURSOR_AGENT',
)


@pytest.fixture(autouse=True)
def _isolate_agentic_and_ci_env():
    """Give every Amplify test a deterministic CI/agent environment.

    Amplify commands default ``CI=true`` when an agentic caller is detected
    (see ``AmplifyBaseCommand._run_main``), and that detection reads ambient
    environment variables. Without isolation the suite would behave
    differently depending on whether pytest itself was launched from an agent
    (e.g. Claude Code exports ``CLAUDECODE=1``), and the ``CI`` value set by
    one command would leak into later tests. Clear both signals before each
    test and restore the original environment afterward.
    """
    saved = {
        name: os.environ.get(name)
        for name in (*_AGENTIC_CALLER_ENV_VARS, 'CI')
    }
    for name in saved:
        os.environ.pop(name, None)
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


#: The marker a test of telemetry itself sets, to run the real
#: ``TelemetryConfig.is_enabled`` and ``TelemetryTransport._send``.
TELEMETRY_INTERNALS_MARKER = 'telemetry_internals'


def pytest_configure(config):
    config.addinivalue_line(
        'markers',
        f'{TELEMETRY_INTERNALS_MARKER}: the test exercises telemetry itself, '
        'so the suite neither turns telemetry off nor replaces the send',
    )


def _tests_telemetry(request):
    return request.node.get_closest_marker(TELEMETRY_INTERNALS_MARKER)


@pytest.fixture(autouse=True)
def _telemetry_off(request):
    """Run every Amplify test with telemetry off.

    A command run through ``_run_main`` records its metric for real unless
    the test patches ``TelemetryRecorder``, and nothing in the recorder tells
    a test from a user: telemetry is on by default, a mock session with no
    region is in the collecting partition, and the endpoint is the
    production collector. ``TelemetryConfig.is_enabled`` answering no stops
    it before anything else: no metric, no first-run ``telemetry.json`` in
    the home directory, no notice. It is patched rather than the environment
    so a test that replaces ``os.environ`` (``patch.dict(..., clear=True)``)
    cannot turn telemetry back on.
    """
    if _tests_telemetry(request):
        yield
        return
    with patch.object(TelemetryConfig, 'is_enabled', return_value=False):
        yield


@pytest.fixture(autouse=True)
def _no_telemetry_sent(request):
    """Fail a test whose command sent telemetry.

    The backstop for :func:`_telemetry_off`, for a test that gets past it
    (a recorder given a config of its own). The send is replaced for every
    Amplify test, and a test that reached it fails: patch
    ``TelemetryRecorder`` (or call ``_execute``) instead.

    The check runs after the test, not in the send: the send runs on a
    daemon thread and the recorder swallows what it raises.
    """
    if _tests_telemetry(request):
        yield
        return
    with patch.object(TelemetryTransport, '_send') as send:
        yield
    if send.called:
        pytest.fail(
            f'{request.node.nodeid} sent telemetry '
            f'({send.call_count} metric(s)); patch TelemetryRecorder or '
            'call _execute instead of _run_main',
            pytrace=False,
        )
