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
"""Core harness of the adversarial test suites (see ../README.md)."""

from pathlib import Path

#: Root of the repository whose ``awscli`` package is under test.
REPO_ROOT = Path(__file__).resolve().parents[3]
#: Directory holding the adversarial suites.
ADVERSARIAL_ROOT = REPO_ROOT / 'tests' / 'adversarial'
