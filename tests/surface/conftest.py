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
"""Public-surface generator and classifier tests.

The extraction reuses the adversarial harness catalog and sandbox, which
import localstub (Python >= 3.12); on older interpreters nothing here is
collected (a platform limit, not a hidden failure).
"""

import sys

if sys.version_info < (3, 12):
    collect_ignore_glob = ['*']
else:
    import pytest

    from tests.surface import surface

    #: Top-level commands the generated-surface tests extract (enough for
    #: every record kind: model, customization, waiters, goldens).
    SMALL = ('configure', 'ec2', 's3', 's3api', 'sts')

    @pytest.fixture(scope='session')
    def small_surface():
        # Cached by tree like the full surface: one xdist worker extracts,
        # the others wait on the lock and read.
        return surface.load(only=SMALL)
