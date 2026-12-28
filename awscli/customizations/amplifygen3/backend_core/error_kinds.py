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
"""Telemetry categories and exit codes for the error kinds the ``local`` and
``db`` flows report.

The ``local`` commands and the database flows they share with ``aws amplifygen3
db`` report a failure as a *kind* (``out.error('not_running', ...)``), a stable
string agents read from the JSON output. Kinds have no exception class to pin a
category on, so this table says who each one is the fault of (see
:mod:`~awscli.customizations.amplifygen3.error_category`).

Most kinds are the customer's: a flag, a project file, their Docker or Finch,
their SQL, their network. The others:

* **CLIError** -- the CLI's own code, or the local backend image it ships,
  misbehaved: the image answered with something unusable, crashed or never
  became healthy, or the CLI could not handle a model it introspected. These
  page someone.
* **ServiceError** -- a remote service answered unusably: the image registry
  or AWS Signer.

A kind that covers both a customer and a non-customer case is listed under
its usual one, and the call site that knows better passes ``category=``
(``local run``'s config check, ``local reset``, the image checks).
``http_<status>`` kinds are split by status (:func:`http_status_category`).

A kind missing from the table is a CLI error: every kind is written in this
package, so one this table does not know is the CLI's omission. A test checks
that every kind passed to ``.error(`` is listed.

The table also gives each kind its exit code (:func:`exit_code_for_kind`), from
the AWS CLI's own return codes (``aws help return-codes``), as the other
Amplify commands use them (:mod:`~awscli.customizations.amplifygen3.exit_codes`):
252 for a flag or argument the command refused, 253 for an environment or
configuration that kept it from running, and 255 for anything else.
"""

from awscli.customizations.amplifygen3.error_category import (
    CLI_ERROR,
    CUSTOMER_ERROR,
    SERVICE_ERROR,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)

#: Kinds the CLI's own code or the local backend image is at fault for.
_CLI_KINDS = frozenset(
    {
        # The local backend image answered /mgmt/* with something unusable.
        'apply_error',
        'fetch_error',
        'seed_error',
        # The local backend image stopped, or never became healthy, at startup.
        'stack_exited',
        'timeout',
        # gen-types could not emit the model it introspected.
        'emit_failed',
    }
)

#: Kinds a remote service is at fault for.
_SERVICE_KINDS = frozenset(
    {
        # The image registry named a digest but its signatures could not be read.
        'registry_unavailable',
        # The published image's signature did not verify.
        'signature_invalid',
    }
)

#: Kinds the customer can act on: input, project files, their container
#: runtime, their SQL and migrations, their network or credentials.
_CUSTOMER_KINDS = frozenset(
    {
        # Flags and arguments.
        'confirmation_required',
        'interactive_only',
        'invalid_arguments',
        'invalid_default_schema',
        'invalid_image_version',
        'invalid_name',
        'invalid_port',
        'invalid_schema',
        'invalid_type',
        'missing_name',
        'no_sql',
        'schema_with_table',
        'unknown_diagnostic',
        'unsupported_language',
        # Project files and configuration.
        'already_exists',
        'checksum_mismatch',
        'config_not_applied',
        'file_not_found',
        'invalid_auth_config',
        'invalid_config',
        'missing_client_secret',
        'naming_error',
        'no_frontend',
        'no_timestamp_left',
        'not_initialized',
        'nothing_to_run',
        'read_error',
        'scaffold_error',
        'seed_not_found',
        'write_error',
        'write_failed',
        # The container runtime and the local stack's state.
        'connect_failed',
        'connection_error',
        'container_run_failed',
        'container_runtime_not_found',
        'destroy_failed',
        'dev_server_failed',
        'logs_failed',
        'network_create_failed',
        'not_running',
        'port_in_use',
        'ports_differ',
        'stop_failed',
        'unsupported_container_runtime',
        # Their SQL, migrations, seed data and schema.
        'dump_error',
        'duplicate_columns',
        'host_file_command',
        'inspect_error',
        'introspection_error',
        'lint_error',
        'lint_failed',
        'migration_conflict',
        'migration_failed',
        'multiple_result_sets',
        'out_of_order',
        'report_error',
        'reset_failed',
        'schema_not_found',
        'seed_failed',
        'sql_error',
        'unreadable_result',
        # The image they asked for, their network and credentials.
        'image_not_found',
        'image_revoked',
        'image_too_old',
        'pull_failed',
        'revocation_unchecked',
        'signature_unverifiable',
    }
)

#: Customer kinds for a flag or argument the command refused before it did
#: anything, including a destructive one run without ``--yes`` where it
#: cannot ask: exit 252, as for the CLI's own parameter errors. The cloud
#: ``db`` leaves raise :class:`ValidationError` for these.
_PARAMETER_KINDS = frozenset(
    {
        'confirmation_required',
        'file_not_found',
        'host_file_command',
        'interactive_only',
        'invalid_arguments',
        'invalid_default_schema',
        'invalid_image_version',
        'invalid_name',
        'invalid_port',
        'invalid_schema',
        'invalid_type',
        'missing_name',
        'no_sql',
        'schema_with_table',
        'unknown_diagnostic',
        'unsupported_language',
    }
)

#: Customer kinds for an environment or configuration that keeps the command
#: from running: no project, a project file that is missing, unreadable or
#: invalid (``migrations/``, the seed file), no usable container runtime, no
#: local stack running. Exit 253, as for the CLI's own configuration errors
#: and the cloud ``migration list`` and ``backend seed``; the cloud ``db``
#: leaves raise :class:`ConfigError`. ``read_error`` is the one a ``db`` leaf
#: also reports for the ``--file`` its caller named, which exits 252 there.
_CONFIGURATION_KINDS = frozenset(
    {
        'container_runtime_not_found',
        'invalid_auth_config',
        'invalid_config',
        'missing_client_secret',
        'naming_error',
        'not_initialized',
        'not_running',
        'read_error',
        'seed_not_found',
        'unsupported_container_runtime',
    }
)

_HTTP_PREFIX = 'http_'


def http_status_category(status):
    """Category of the local backend answering with HTTP ``status``.

    A 4xx is the customer's: the backend refused their SQL, seed data or
    request. Anything else (5xx, or a status the CLI does not expect) is the
    local backend image failing, which is the CLI's.
    """
    if isinstance(status, int) and 400 <= status < 500:
        return CUSTOMER_ERROR
    return CLI_ERROR


def category_for_kind(kind):
    """The telemetry category of error ``kind``; CLIError for an unknown kind."""
    if isinstance(kind, str) and kind.startswith(_HTTP_PREFIX):
        status = kind[len(_HTTP_PREFIX) :]
        return http_status_category(int(status) if status.isdigit() else None)
    if kind in _CUSTOMER_KINDS:
        return CUSTOMER_ERROR
    if kind in _SERVICE_KINDS:
        return SERVICE_ERROR
    return CLI_ERROR


def exit_code_for_kind(kind):
    """The exit code of a command that failed with error ``kind``: 252 for a
    parameter, 253 for the environment or configuration, else 255."""
    if kind in _PARAMETER_KINDS:
        return PARAM_VALIDATION_ERROR_RC
    if kind in _CONFIGURATION_KINDS:
        return CONFIGURATION_ERROR_RC
    return GENERAL_ERROR_RC


def known_kind(kind):
    """Whether this table lists ``kind`` (an ``http_<status>`` kind counts)."""
    if isinstance(kind, str) and kind.startswith(_HTTP_PREFIX):
        return kind[len(_HTTP_PREFIX) :].isdigit()
    return kind in _CUSTOMER_KINDS | _SERVICE_KINDS | _CLI_KINDS
