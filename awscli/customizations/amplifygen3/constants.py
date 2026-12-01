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
"""Constants for the Amplify CLI customization.

The service's endpoint and region are not here: they are the standard ones,
from the region the user configured and the service's endpoint rule set
(``https://amplifygen3.<region>.api.aws``).
"""

# Path prefix the console is served under, e.g.
# ``us-east-2.console.aws.amazon.com/amplifygen3/home``.
CONSOLE_PATH_PREFIX = 'amplifygen3'

# The variables @aws-amplifygen3/backend-client-js's createClientFromEnv()
# reads. In the cloud Amplify injects them into each deployment's runtime
# env; ``local run`` gives the local dev server the same pair so app code
# needs no local-only config.
BACKEND_URL_ENV = 'AMPLIFY_BACKEND_URL'
BACKEND_PUBLISHABLE_KEY_ENV = 'AMPLIFY_BACKEND_PUBLISHABLE_KEY'

# The console of the region in use, with that region as ``{region}``: where the
# app, its deployments and the git connect page are. (The ``aws`` partition's
# console; the others are not served.)
CONSOLE_URL_HOST = 'https://{region}.console.aws.amazon.com'

# The service principal: the relay token's resource and the trust policy's
# principal of the roles the CLI creates.
SERVICE_PRINCIPAL = 'amplifygen3.amazonaws.com'

# The region Sign-In signs requests in.
SIGNIN_REGION = 'us-east-2'

# Where telemetry goes, unless AWS_AMPLIFY_TELEMETRY_ENDPOINT names another.
TELEMETRY_ENDPOINT = (
    'https://e6687z15c2.execute-api.us-east-1.amazonaws.com/prod/metrics'
)
