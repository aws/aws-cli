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
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Metric:
    command_name: str
    session_id: str
    installation_id: str
    request_id: str
    duration_ms: float
    exit_code: int
    exit_reason: str
    error_category: Optional[str]
    execution_environment: str
    python_version: str
    cli_version: str
    os_platform: str
    timestamp: str
    aws_region: str
    api_calls: dict
    # Where in the CLI's code a failed command's error came from
    # (telemetry/error_location.py). None when there is no failure or no
    # traceback to read it from.
    error_location: Optional[str] = None

    def to_dict(self) -> dict:
        payload = {
            'commandName': self.command_name,
            'sessionId': self.session_id,
            'installationId': self.installation_id,
            'requestId': self.request_id,
            'durationMs': self.duration_ms,
            'exitCode': self.exit_code,
            'exitReason': self.exit_reason,
            'executionEnvironment': self.execution_environment,
            'pythonVersion': self.python_version,
            'cliVersion': self.cli_version,
            'osPlatform': self.os_platform,
            'timestamp': self.timestamp,
            'awsRegion': self.aws_region,
            'apiCalls': self.api_calls,
        }
        # Omitted rather than sent as null when the command did not fail:
        # the collector's request model types the field as a string and
        # would reject the whole payload for a null.
        if self.error_category is not None:
            payload['errorCategory'] = self.error_category
        # Omitted for the same reason.
        if self.error_location is not None:
            payload['errorLocation'] = self.error_location
        return payload
