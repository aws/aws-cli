# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Profile rules and a client for the credential daemon.

A profile with ``credential_daemon = <name>`` gets its credentials from
the daemon credential with that name, and from nowhere else.

The credential daemon speaks JSON-RPC 2.0 over a local Unix socket, one JSON
object per line. Credentials are addressed by name. Import what you need
from the submodules: ``client``, ``config``, ``discovery``, ``transport``
and the others. Nothing is imported here.
"""
