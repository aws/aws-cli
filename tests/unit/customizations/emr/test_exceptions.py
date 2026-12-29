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
from awscli.customizations.emr import exceptions


def test_unknown_iam_endpoint_error_message():
    e = exceptions.UnknownIAMEndpointError(region='us-west-2')
    assert str(e) == (
        'IAM endpoint not known for region: us-west-2. '
        'Specify the iam-endpoint using the --iam-endpoint option.'
    )


def test_old_unknown_iam_endpoint_name_is_alias():
    assert (
        exceptions.UnknownIamEndpointError
        is exceptions.UnknownIAMEndpointError
    )
