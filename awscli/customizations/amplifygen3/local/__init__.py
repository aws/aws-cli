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
"""``aws amplifygen3 local`` -- local development stack commands.

The local (no-endpoint) commands (``init``, ``run``, ``stop``, ``destroy``,
``status``, ``logs``). These drive a single all-in-one local backend Docker
container that serves the gateway,
Postgres, and auth subsystems locally so an Amplify app can be developed without touching the cloud service.
"""
