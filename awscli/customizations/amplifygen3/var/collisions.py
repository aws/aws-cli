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
"""Integration variable collision detection for ``aws amplifygen3 var``.

Single home for the conflict-detection rule consumed by ``set``. The
helpers are pure functions over the integration-variable map produced
by
:func:`awscli.customizations.amplifygen3.var.backend.VariableBackend.\
list_integration_variables` and the keys the user is attempting to
write -- they have no I/O and no awareness of which subcommand called
them, so a collision can be tested directly without spinning up a full
``BasicCommand`` invocation.
"""

from collections import OrderedDict

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceConflictError,
)


def detect_integration_collisions(integration_variables, requested_keys):
    """Return the subset of ``requested_keys`` that collide with an
    integration variable, mapped to the contributing integration's
    metadata.

    Args:
        integration_variables: dict keyed by Key, returned by
            :meth:`VariableBackend.list_integration_variables`. Each
            value is a dict containing ``IntegrationName`` and
            ``IntegrationId``.
        requested_keys: iterable of Keys the user is attempting to
            write (single key for ``set``, parsed key list for
            ``upload``).

    Returns:
        ``OrderedDict[Key -> {'IntegrationName', 'IntegrationId'}]``
        preserving the iteration order of ``requested_keys``. Returns
        an empty :class:`OrderedDict` when there is no collision.

    The result is order-preserving so the caller can render a
    deterministic error message listing each conflicting Key
    alongside its contributing integration.
    """
    result = OrderedDict()
    for key in requested_keys:
        if key in integration_variables:
            entry = integration_variables[key]
            result[key] = {
                'IntegrationName': entry['IntegrationName'],
                'IntegrationId': entry['IntegrationId'],
            }
    return result


def raise_collision_error(collisions, subcommand_name):
    """Raise an :class:`AmplifyResourceConflictError` describing the
    collision set.

    For ``set`` (single key, single contributing integration) the
    message is::

        Key '{key}' is contributed by integration
        '{integration_name}' and cannot be overridden. Update the
        value through the integration owner.

    For ``upload`` (multi-key informational use) the message is
    multi-line: a header, one indented line per collision, and a
    trailing hint pointing the user at the integration owner.
    ``upload`` does not raise this error -- it silently skips
    integration-contributed Keys -- but the multi-key formatter
    is kept for diagnostic callers.
    """
    if not collisions:
        return
    if subcommand_name == 'set':
        key, entry = next(iter(collisions.items()))
        raise AmplifyResourceConflictError(
            f"Key '{key}' is contributed by integration "
            f"'{entry['IntegrationName']}' and cannot be overridden. "
            f"Update the value through the integration owner."
        )
    lines = [
        'Cannot upload: the following keys are contributed by integrations.'
    ]
    for key, entry in collisions.items():
        lines.append(
            f"  {key}: contributed by integration '{entry['IntegrationName']}'"
        )
    lines.append(
        'These keys are owned by the integration and cannot be overridden.'
    )
    raise AmplifyResourceConflictError('\n'.join(lines))
