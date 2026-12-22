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
import json
import logging
import threading
from typing import Optional

import urllib3
from botocore.httpsession import get_cert_path

from awscli.customizations.amplifygen3 import _localfs
from awscli.customizations.amplifygen3.telemetry.metric import Metric

LOG = logging.getLogger(__name__)


class TelemetryTransport:
    CONNECT_TIMEOUT: float = 2.0
    READ_TIMEOUT: float = 0.15
    MAX_PAYLOAD_BYTES: int = 10240

    def __init__(
        self,
        endpoint_url: Optional[str] = None,
        ca_bundle: Optional[str] = None,
    ):
        self._endpoint_url = endpoint_url
        # Use the session's ca_bundle, else the bundle the CLI ships
        self._ca_certs = get_cert_path(ca_bundle or True)
        # Checked hand-off: urllib3 hands the CA file to OpenSSL. No session
        # reaches the transport, so the default policy applies.
        if self._ca_certs:
            self._ca_certs = _localfs.localfs().for_native(
                self._ca_certs, consumer='OpenSSL'
            )

    def emit(self, metric: Metric) -> None:
        if self._endpoint_url is None:
            return

        try:
            payload = json.dumps({'metrics': [metric.to_dict()]}).encode(
                'utf-8'
            )
        except (TypeError, ValueError):
            return

        if len(payload) > self.MAX_PAYLOAD_BYTES:
            LOG.debug(
                'Telemetry payload of %d bytes exceeds the %d byte limit; '
                'not sending it.',
                len(payload),
                self.MAX_PAYLOAD_BYTES,
            )
            return

        LOG.debug(
            'Sending telemetry to %s: %s',
            self._endpoint_url,
            payload.decode('utf-8'),
        )

        thread = threading.Thread(
            target=self._send,
            args=(payload,),
            daemon=True,
        )
        thread.start()
        thread.join(timeout=0.2)

    def _send(self, payload: bytes) -> None:
        try:
            http = urllib3.PoolManager(
                cert_reqs='CERT_REQUIRED',
                ca_certs=self._ca_certs,
                timeout=urllib3.Timeout(
                    connect=self.CONNECT_TIMEOUT,
                    read=self.READ_TIMEOUT,
                ),
            )
            http.request(
                'POST',
                self._endpoint_url,
                body=payload,
                headers={'Content-Type': 'application/json'},
            )
        except Exception as e:
            LOG.debug('Failed to send telemetry: %s', e)
