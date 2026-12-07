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
"""``local migration apply`` relays the stack's out-of-order refusal.

A migration file whose name sorts before an applied one is refused by the
local gateway; the CLI must fail, relay the refusal, and stop there, applying
neither it nor a later file. Docker required: see ``local_utils.py``; skipped
unless ``AMPLIFYGEN3_LOCAL_TESTS=1``.
"""

import pytest

from tests.integration.customizations.amplifygen3.local_utils import (
    LocalProject,
    require_prerequisites,
)

pytestmark = pytest.mark.local_stack

APPLIED = '20261030180000_b'
EARLIER = '20261030170000_a'
LATER = '20261030190000_c'


@pytest.fixture(scope='module')
def stack():
    require_prerequisites()
    project = LocalProject('migration-order')
    try:
        project.init_backend()
        project.run_backend()
        assert (
            project.wait_healthy()
        ), f'local gateway at {project.endpoint} never became healthy'
        yield project
    finally:
        project.destroy()


def table_sql(name):
    return f'CREATE TABLE public.{name} (id int PRIMARY KEY);\n'


def test_apply_refuses_an_earlier_file_and_applies_nothing_after_it(stack):
    stack.write(f'migrations/{APPLIED}.sql', table_sql('t_b'))
    stack.cli_ok('migration', 'apply')
    assert APPLIED in stack.migration_ledger()

    stack.write(f'migrations/{EARLIER}.sql', table_sql('t_a'))
    stack.write(f'migrations/{LATER}.sql', table_sql('t_c'))
    result = stack.cli('migration', 'apply')
    assert result.rc != 0, result.describe()
    output = result.stdout + result.stderr
    assert (
        f"migration '{EARLIER}' is out of order" in output
    ), result.describe()
    ledger = stack.migration_ledger()
    assert EARLIER not in ledger
    assert LATER not in ledger
