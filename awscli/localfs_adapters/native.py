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
"""Checked hand-off of the TLS file paths botocore gives to OpenSSL.

botocore never opens these files: urllib3 and the ``ssl`` module pass the
paths to OpenSSL, which opens them (again for every new connection). The
CLI can only check the paths before the hand-off, with
``LocalFS.for_native``. Under the default policy the checks never fail.
"""

import os
import sys

from awscli.localfs import get_localfs


def resolve_ca_bundle(session, verify=None):
    """Return the CA bundle path botocore will use, or ``None``.

    Mirrors ``Session.create_client`` (``verify`` then the ``ca_bundle``
    config variable, which covers ``AWS_CA_BUNDLE``) and
    ``EndpointCreator._get_verify_value`` (then ``REQUESTS_CA_BUNDLE``).
    ``verify=False`` or ``True`` without a bundle give ``None``.
    """
    if verify is None:
        verify = session.get_config_variable('ca_bundle')
    if verify is None:
        verify = os.environ.get('REQUESTS_CA_BUNDLE')
    if isinstance(verify, str) and verify.strip():
        return verify
    return None


def native_tls_paths(session, verify=None):
    """Return ``(path, write, consumer)`` for each TLS file in use."""
    paths = []
    ca_bundle = resolve_ca_bundle(session, verify)
    if ca_bundle is not None:
        paths.append((ca_bundle, False, 'OpenSSL (CA bundle)'))
    proxies_config = session.get_config_variable('proxies_config') or {}
    proxy_ca = proxies_config.get('proxy_ca_bundle')
    if proxy_ca:
        paths.append((proxy_ca, False, 'OpenSSL (proxy CA bundle)'))
    proxy_cert = proxies_config.get('proxy_client_cert')
    if isinstance(proxy_cert, (tuple, list)):
        for p in proxy_cert:
            paths.append((p, False, 'OpenSSL (proxy client certificate)'))
    elif proxy_cert:
        paths.append((proxy_cert, False, 'OpenSSL (proxy client certificate)'))
    keylog = os.environ.get('SSLKEYLOGFILE')
    if keylog and not sys.flags.ignore_environment:
        paths.append((keylog, True, 'OpenSSL (SSLKEYLOGFILE)'))
    return paths


def check_native_tls_paths(session, verify=None, localfs=None):
    """Run ``LocalFS.for_native`` on every TLS path botocore hands off.

    Call after global arguments are resolved (``verify`` is the resolved
    ``--ca-bundle`` / ``--no-verify-ssl`` value) and before the first
    client is created.

    Raises:
        PolicyViolation: a path is refused by the invocation's policy.
    """
    fs = localfs or get_localfs(session)
    for path, write, consumer in native_tls_paths(session, verify):
        fs.for_native(path, write=write, consumer=consumer)
