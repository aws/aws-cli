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
import argparse
import ast
import io
import pathlib
from unittest.mock import patch

import pytest

from awscli.customizations import amplifygen3
from awscli.customizations.amplifygen3.backend.db._leaf import AmplifyOutput
from awscli.customizations.amplifygen3.backend_core import (
    db_commands_core,
    error_kinds,
)
from awscli.customizations.amplifygen3.backend_core.error_kinds import (
    category_for_kind,
    exit_code_for_kind,
    http_status_category,
    known_kind,
)
from awscli.customizations.amplifygen3.error_category import (
    CLI_ERROR,
    CUSTOMER_ERROR,
    SERVICE_ERROR,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ConfigError,
    InternalCLIError,
    UnexpectedResponseError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)

PACKAGE_DIR = pathlib.Path(amplifygen3.__file__).parent

#: Exceptions that carry a kind for a leaf's ``out.error`` as their first
#: argument.
_KIND_CARRIERS = {'LocalConnectionError', 'MigrationError'}


@pytest.mark.parametrize(
    'kind, category',
    [
        ('not_running', CUSTOMER_ERROR),
        ('sql_error', CUSTOMER_ERROR),
        ('port_in_use', CUSTOMER_ERROR),
        ('lint_error', CUSTOMER_ERROR),
        ('apply_error', CLI_ERROR),
        ('stack_exited', CLI_ERROR),
        ('emit_failed', CLI_ERROR),
        ('registry_unavailable', SERVICE_ERROR),
        ('signature_invalid', SERVICE_ERROR),
        ('http_400', CUSTOMER_ERROR),
        ('http_499', CUSTOMER_ERROR),
        ('http_500', CLI_ERROR),
        ('http_302', CLI_ERROR),
        ('http_', CLI_ERROR),
        ('http_x', CLI_ERROR),
        # A kind the table does not list is the CLI's omission.
        ('a_kind_nobody_wrote', CLI_ERROR),
        (None, CLI_ERROR),
    ],
)
def test_category_for_kind(kind, category):
    assert category_for_kind(kind) == category


@pytest.mark.parametrize(
    'status, category',
    [
        (400, CUSTOMER_ERROR),
        (404, CUSTOMER_ERROR),
        (409, CUSTOMER_ERROR),
        (500, CLI_ERROR),
        (503, CLI_ERROR),
        (200, CLI_ERROR),
        (None, CLI_ERROR),
    ],
)
def test_http_status_category(status, category):
    assert http_status_category(status) == category


def test_a_kind_is_in_one_table_only():
    tables = (
        error_kinds._CLI_KINDS,
        error_kinds._SERVICE_KINDS,
        error_kinds._CUSTOMER_KINDS,
    )
    for i, table in enumerate(tables):
        for other in tables[i + 1 :]:
            assert not table & other


@pytest.mark.parametrize(
    'kind, exit_code',
    [
        # A flag or argument, and a destructive command run without --yes
        # where it cannot ask.
        ('invalid_type', PARAM_VALIDATION_ERROR_RC),
        ('no_sql', PARAM_VALIDATION_ERROR_RC),
        ('confirmation_required', PARAM_VALIDATION_ERROR_RC),
        # The environment or configuration.
        ('not_initialized', CONFIGURATION_ERROR_RC),
        ('not_running', CONFIGURATION_ERROR_RC),
        ('container_runtime_not_found', CONFIGURATION_ERROR_RC),
        # A project file missing, unreadable or misnamed, as the cloud
        # migration list and backend seed have it.
        ('seed_not_found', CONFIGURATION_ERROR_RC),
        ('read_error', CONFIGURATION_ERROR_RC),
        ('naming_error', CONFIGURATION_ERROR_RC),
        ('file_not_found', PARAM_VALIDATION_ERROR_RC),
        # Anything else, whoever is at fault.
        ('sql_error', GENERAL_ERROR_RC),
        ('apply_error', GENERAL_ERROR_RC),
        ('registry_unavailable', GENERAL_ERROR_RC),
        ('http_404', GENERAL_ERROR_RC),
        ('a_kind_nobody_wrote', GENERAL_ERROR_RC),
        (None, GENERAL_ERROR_RC),
    ],
)
def test_exit_code_for_kind(kind, exit_code):
    assert exit_code_for_kind(kind) == exit_code


def test_only_a_customer_kind_has_a_parameter_or_configuration_code():
    # 252 and 253 say what the customer must change; a kind that is the
    # CLI's or a service's fault is never one of them.
    assert error_kinds._PARAMETER_KINDS <= error_kinds._CUSTOMER_KINDS
    assert error_kinds._CONFIGURATION_KINDS <= error_kinds._CUSTOMER_KINDS
    assert not error_kinds._PARAMETER_KINDS & error_kinds._CONFIGURATION_KINDS


def test_known_kind():
    assert known_kind('not_running')
    assert known_kind('http_404')
    assert not known_kind('http_')
    assert not known_kind('a_kind_nobody_wrote')


# --- every kind the package reports is in the table ------------------------


def _string_constants(trees):
    """Module-level ``NAME = '<str>'`` assignments across the package."""
    constants = {}
    for tree in trees:
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        constants[target.id] = node.value.value
    return constants


def _call_name(node):
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return getattr(func, 'id', None)


def _reported_kinds(trees, constants):
    """``(kind, where)`` for each kind written as a literal or a constant:
    the first argument of ``.error(kind, message, ...)`` and of the
    exceptions that carry one, a ``*kind=`` keyword, and what a
    ``*_kind`` function returns."""
    for path, tree in trees.items():
        where = path.relative_to(PACKAGE_DIR)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = _call_name(node)
                first = node.args[0] if node.args else None
                if (name == 'error' and len(node.args) >= 2) or (
                    name in _KIND_CARRIERS
                ):
                    if isinstance(first, ast.Constant):
                        yield first.value, f'{where}:{node.lineno}'
                    elif isinstance(first, ast.Name) and first.id.isupper():
                        yield constants[first.id], f'{where}:{node.lineno}'
                for keyword in node.keywords:
                    if (
                        keyword.arg
                        and keyword.arg.endswith('_kind')
                        and isinstance(keyword.value, ast.Constant)
                    ):
                        yield keyword.value.value, f'{where}:{node.lineno}'
            elif isinstance(node, ast.FunctionDef) and node.name.endswith(
                '_kind'
            ):
                for ret in ast.walk(node):
                    if isinstance(ret, ast.Return):
                        for value in _returned_strings(ret.value):
                            yield value, f'{where}:{ret.lineno}'


def _returned_strings(node):
    """The whole strings an expression returns: a literal, or either branch
    of a conditional. An f-string (``f'http_{code}'``) is the table's
    ``http_<status>`` rule, not a kind of its own."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value
    elif isinstance(node, ast.IfExp):
        yield from _returned_strings(node.body)
        yield from _returned_strings(node.orelse)


def _package_trees():
    return {
        path: ast.parse(path.read_text(encoding='utf-8'))
        for path in sorted(PACKAGE_DIR.rglob('*.py'))
    }


def test_every_reported_kind_has_a_category():
    """A new kind must be given a category deliberately: one missing from
    the table is counted as a CLI error, which pages someone."""
    trees = _package_trees()
    constants = _string_constants(trees.values())
    kinds = list(_reported_kinds(trees, constants))
    # The scan finds the kinds it is meant to (it is not vacuous).
    found = {kind for kind, _ in kinds}
    assert {
        'not_running',
        'port_in_use',
        'migration_failed',
        'out_of_order',
        'apply_error',
        'container_runtime_not_found',
    } <= found
    missing = sorted(
        f'{kind} ({where})' for kind, where in kinds if not known_kind(kind)
    )
    assert missing == []


# --- the cloud db leaves raise the class their kind's code or category names


def _cloud_out():
    return AmplifyOutput(
        argparse.Namespace(output=None, query=None),
        display=lambda data: None,
    )


@pytest.mark.parametrize(
    'kind, category, error_cls, exit_code',
    [
        ('no_sql', None, ValidationError, PARAM_VALIDATION_ERROR_RC),
        (
            'container_runtime_not_found',
            None,
            ConfigError,
            CONFIGURATION_ERROR_RC,
        ),
        ('sql_error', None, AmplifyError, GENERAL_ERROR_RC),
        ('emit_failed', None, InternalCLIError, GENERAL_ERROR_RC),
        (
            'registry_unavailable',
            None,
            UnexpectedResponseError,
            GENERAL_ERROR_RC,
        ),
        # A call site that knows better names the category.
        ('sql_error', CLI_ERROR, InternalCLIError, GENERAL_ERROR_RC),
        # An invocation or environment error stays one, whatever else is said.
        ('no_sql', CLI_ERROR, ValidationError, PARAM_VALIDATION_ERROR_RC),
        ('not_running', CLI_ERROR, ConfigError, CONFIGURATION_ERROR_RC),
    ],
)
def test_cloud_db_error_class(kind, category, error_cls, exit_code):
    with pytest.raises(AmplifyError) as raised:
        _cloud_out().error(
            kind, 'boom', resolution='fix it', category=category
        )
    assert type(raised.value) is error_cls
    assert raised.value.exit_code == exit_code
    assert raised.value.code == kind.upper()
    assert raised.value.hint == 'fix it'


def test_an_unreadable_sql_file_is_a_parameter_locally_and_in_the_cloud(
    tmp_path,
):
    """``--file`` names the file, so not reading it is a parameter error
    (252), on both edges, where read_error is otherwise a project file's."""
    args = argparse.Namespace(sql=None, file=str(tmp_path))  # a directory
    local = Output(json_mode=True)
    with patch('sys.stderr', io.StringIO()):
        with pytest.raises(LocalCommandExit) as raised:
            db_commands_core._resolve_sql(args, local)
    assert (raised.value.kind, raised.value.code) == (
        'read_error',
        PARAM_VALIDATION_ERROR_RC,
    )
    with pytest.raises(ValidationError) as raised:
        db_commands_core._resolve_sql(args, _cloud_out())
    assert raised.value.code == 'READ_ERROR'
    assert raised.value.exit_code == PARAM_VALIDATION_ERROR_RC
