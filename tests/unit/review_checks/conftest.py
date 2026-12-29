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
import os
import sys

# The review_checks package lives in <repo>/scripts, which is not on the
# path when tests run.  Append it so nothing there shadows other modules.
_SCRIPTS_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), *[os.pardir] * 3, 'scripts'
)
_SCRIPTS_DIR = os.path.normpath(_SCRIPTS_DIR)
if os.path.isdir(os.path.join(_SCRIPTS_DIR, 'review_checks')):
    if _SCRIPTS_DIR not in sys.path:
        sys.path.append(_SCRIPTS_DIR)
else:
    # The source distribution ships tests/ but not scripts/.
    collect_ignore_glob = ['test_*.py']
