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
"""Client construction for the other AWS services Amplify commands call
(STS, IAM, Route 53, Secrets Manager, CloudWatch Logs).

Exists so the global TLS options reach those clients too. The global TLS
verification options arrive collapsed into ``parsed_globals.verify_ssl``
(see :func:`awscli.customizations.globalargs.resolve_verify_ssl`), and a
client built without it silently ignores them.

This module imports nothing from the rest of the customization, so it is
safe to import from any module in it.
"""

import argparse

from awscli.customizations.utils import create_client_from_parsed_globals


def create_aux_client(
    session, service_name, parsed_globals=None, region_name=None
):
    """Create a client for a service other than the Amplify service.

    Routes through
    :func:`awscli.customizations.utils.create_client_from_parsed_globals`
    so the global TLS verification options are honoured, and so any
    global option added there later is picked up here for free.

    Only the TLS option is forwarded, by passing the helper a namespace
    holding just that attribute. The other two globals are deliberately
    withheld:

    * ``--endpoint-url`` names the Amplify service. Forwarding it
      would point STS, IAM, Route 53 or Secrets Manager at the Amplify
      endpoint.
    * ``--region`` loses to the caller's own ``region_name``, because these
      call sites already resolve a region deliberately
      (``resolve_sts_region``, a hosted-zone region, the log group's region).

    Withholding rather than overriding keeps the resulting
    ``create_client`` call free of a spurious ``endpoint_url=None``, so a
    caller that passes no ``parsed_globals`` produces exactly the call it
    produced before this indirection existed.
    """
    tls_only = argparse.Namespace()
    if parsed_globals is not None and 'verify_ssl' in parsed_globals:
        tls_only.verify_ssl = parsed_globals.verify_ssl
    return create_client_from_parsed_globals(
        session,
        service_name,
        tls_only,
        overrides={'region_name': region_name},
    )
