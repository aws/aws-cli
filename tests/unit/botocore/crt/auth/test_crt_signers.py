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
import botocore.crt.auth

from tests.unit.botocore.auth.signer_cases import (
    BasePresignTest,
    BaseTestWithFixedDate,
    S3SigV4AuthCases,
    SigV4PresignCases,
    SigV4ResignCases,
)


class TestCrtS3SigV4Auth(S3SigV4AuthCases, BaseTestWithFixedDate):
    # Repeat TestS3SigV4Auth tests, but using CRT signer
    AuthClass = botocore.crt.auth.CrtS3SigV4Auth


class TestCrtSigV4Resign(SigV4ResignCases, BaseTestWithFixedDate):
    AuthClass = botocore.crt.auth.CrtSigV4Auth


class TestCrtSigV4Presign(SigV4PresignCases, BasePresignTest):
    AuthClass = botocore.crt.auth.CrtSigV4QueryAuth
