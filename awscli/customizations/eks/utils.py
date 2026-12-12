# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
import re

from awscli.customizations.exceptions import ParamValidationError


def validate_external_id(external_id, role_arn):
    if external_id is None:
        return
    if role_arn is None:
        raise ParamValidationError("--external-id requires --role-arn.")
    # Validate against the STS AssumeRole constraints before writing kubeconfig.
    if not re.fullmatch(r'[\w+=,.@:/-]{2,1224}', external_id, re.ASCII):
        raise ParamValidationError(
            "--external-id must be 2 to 1224 characters long and contain only "
            "letters, digits, or these symbols: _+=,.@:/-"
        )
