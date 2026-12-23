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
#
# Deliberately empty -- see the note in ``app/__init__.py``. Re-exporting the
# deployment commands here made importing ``deploy._timestamps`` for one
# formatter pull in the whole deploy command tree, and with it
# ``backend.db._leaf`` -> ``backend.utils``, closing an import cycle.
# ``DeploymentAbortCommand`` and ``DeploymentAuthorizeCommand`` were re-exported
# and never read through this package; ``deploy.command`` imports both from the
# modules that define them, as its subcommand table always did.
