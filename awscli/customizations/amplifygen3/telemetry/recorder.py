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
import platform
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

import awscli
from awscli.customizations.amplifygen3.constants import TELEMETRY_ENDPOINT
from awscli.customizations.amplifygen3.telemetry.cicd import (
    detect_execution_environment,
)
from awscli.customizations.amplifygen3.telemetry.config import TelemetryConfig
from awscli.customizations.amplifygen3.telemetry.error_classifier import (
    classify_outcome,
)
from awscli.customizations.amplifygen3.telemetry.error_location import (
    error_location,
)
from awscli.customizations.amplifygen3.telemetry.metric import Metric
from awscli.customizations.amplifygen3.telemetry.notice import (
    print_first_run_notice,
)
from awscli.customizations.amplifygen3.telemetry.partition import (
    is_telemetry_partition,
)
from awscli.customizations.amplifygen3.telemetry.transport import (
    TelemetryTransport,
)

_ENDPOINT_ENV_VAR = 'AWS_AMPLIFY_TELEMETRY_ENDPOINT'


def _resolve_endpoint() -> str:
    """The env var override wins; otherwise the service's collector."""
    return os.environ.get(_ENDPOINT_ENV_VAR) or TELEMETRY_ENDPOINT


def _resolve_ca_bundle(session, parsed_globals):
    """Pick the CA bundle the way the CLI does for AWS calls.

    ``--ca-bundle`` wins (it lands in ``verify_ssl`` as a path; ``False``
    for --no-verify-ssl is ignored, telemetry always verifies), then the
    session's ``ca_bundle`` (AWS_CA_BUNDLE, the profile).
    """
    verify = getattr(parsed_globals, 'verify_ssl', None)
    if isinstance(verify, str):
        return verify
    try:
        return session.get_config_variable('ca_bundle')
    except Exception:
        return None


class TelemetryRecorder:
    def __init__(self):
        self._enabled = False
        self._command_name = None
        self._start_time = None
        self._session_id = str(uuid.uuid4())
        self._ca_bundle = None

    def start(
        self, command_name: str, session, parsed_globals=None
    ) -> None:
        """Begin measuring a command, unless this invocation is exempt.

        Both gates must pass to emit, so their order does not change the
        outcome -- only the work done to reach it. The enablement check reads
        environment variables and an already-loaded dict, so it goes first and
        anyone who has opted out pays nothing for the partition lookup.

        ``session`` is required rather than optional: it is what the partition
        is read from, and a default would let a caller skip the check by
        omission.
        """
        try:
            config = TelemetryConfig.get_instance()
            if not config.is_enabled():
                return
            if not is_telemetry_partition(session):
                return
            # First enabled run: create telemetry.json and tell the user what
            # is collected and how to opt out, before anything is sent.
            if config.initialize():
                print_first_run_notice(config.config_path)
            self._enabled = True
            self._command_name = command_name
            self._ca_bundle = _resolve_ca_bundle(session, parsed_globals)
            self._start_time = time.monotonic()
        except Exception:
            pass

    def record(
        self,
        exit_code: int,
        exception: Optional[BaseException] = None,
        aws_region: Optional[str] = None,
        api_calls: Optional[dict] = None,
    ) -> None:
        try:
            if not self._enabled:
                return

            duration_ms = (time.monotonic() - self._start_time) * 1000
            outcome = classify_outcome(exit_code, exception)
            # Only a failure has a location worth sending: a cancel's
            # traceback is wherever the user pressed Ctrl-C.
            location = (
                error_location(exception)
                if outcome.error_category is not None
                else None
            )
            execution_environment = detect_execution_environment()

            config = TelemetryConfig.get_instance()
            metric = Metric(
                command_name=self._command_name,
                session_id=self._session_id,
                installation_id=config.installation_id,
                request_id=str(uuid.uuid4()),
                duration_ms=duration_ms,
                exit_code=exit_code,
                exit_reason=outcome.exit_reason,
                error_category=outcome.error_category,
                execution_environment=execution_environment,
                python_version=platform.python_version(),
                cli_version=awscli.__version__,
                os_platform=platform.platform(),
                timestamp=datetime.now(timezone.utc).strftime(
                    '%Y-%m-%dT%H:%M:%S.%f'
                )[:-3]
                + 'Z',
                aws_region=aws_region or '',
                api_calls=api_calls or {},
                error_location=location,
            )

            transport = TelemetryTransport(
                endpoint_url=_resolve_endpoint(), ca_bundle=self._ca_bundle
            )
            transport.emit(metric)
        except Exception:
            pass
