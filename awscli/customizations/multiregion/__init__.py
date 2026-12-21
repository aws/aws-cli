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

# This package is imported on every run, because awscli.handlers_registry
# reads the allowlist from it, so it imports nothing.  The option is
# registered by awscli.customizations.multiregion.register.

MULTI_REGIONS_NAME = 'multi-regions'
MULTI_REGIONS_DEST = 'multi_regions'
