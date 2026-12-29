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
"""Adversarial suites: options, fixtures and the known-failure ledger.

The suite needs Python >= 3.12 (localstub); on older interpreters nothing
under this directory is collected and an otherwise empty session exits 0.
"""

import sys

if sys.version_info < (3, 12):
    collect_ignore_glob = ['*']

    def pytest_report_header(config):
        return 'adversarial suites skipped: they need Python >= 3.12'

    def pytest_sessionfinish(session, exitstatus):
        if exitstatus == 5:  # pytest.ExitCode.NO_TESTS_COLLECTED
            session.exitstatus = 0

else:
    # Re-exported on purpose: pytest registers the fixtures and hooks it
    # finds as attributes of this conftest.
    from tests.adversarial.harness.plugin import (  # noqa: F401
        adv_catalog,
        adv_opts,
        adv_proto,
        adv_rng,
        adv_run,
        adv_sandbox,
        adv_signature,
        pytest_addoption,
        pytest_collection_modifyitems,
        pytest_configure,
        pytest_report_header,
        pytest_runtest_makereport,
        pytest_sessionfinish,
        pytest_sessionstart,
        pytest_terminal_summary,
    )
