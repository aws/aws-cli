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
"""CLI-side aggregation of integration variables for ``aws amplifygen3 var``.

The service does not expose a dedicated
``/integration-variables`` route. The integration variable map for a
given environment is computed CLI-side by walking the env's
``IntegrationConnection``s and aggregating the effective Keys each
connected integration contributes.

This module is the single home for the ``KeyOverride or Key`` rule
shared with the existing integration-create flow
(``awscli/customizations/amplifygen3/integration/types.py`` and
``awscli/customizations/amplifygen3/integration/utils.py``). When an
integration is created with ``--prefix PREFIX``, each
catalog-declared variable is renamed to ``PREFIX_<Key>`` via
``KeyOverride``; that renamed name is what lands in the env, so the
collision detector consults the same effective name here.

If/when the service eventually adds a ``GET /apps/{A}/environments/{E}/
integration-variables`` operation, this helper collapses to a
one-call wrapper without requiring any change in the consumers
(``VariableBackend.list_integration_variables``,
``var.collisions.detect_integration_collisions``, the property tests).
"""


def compute_integration_variables(
    api_client,
    app_name,
    environment_arn,
):
    """Return the integration variable map for the given environment.

    Walks the env's ``IntegrationConnection``s and, for each connected
    integration, aggregates the effective Keys it contributes. The
    "effective key" rule is ``entry.get('KeyOverride') or entry['Key']``
    -- matching ``integration/types.py:compute_env_overrides`` and
    ``integration/utils.print_integration_detail`` so a user variable
    cannot silently clobber an integration variable that has been
    renamed via ``--prefix``.

    Args:
        api_client: an :class:`AmplifyApiClient`. Two methods are used:
            ``list_integration_connections(environment_arn=...)`` and
            ``get_integration_configuration(integration_name)``.
        app_name: the resolved app name. Currently unused
            inside this helper -- the service scopes
            ``IntegrationConnection``s by ``EnvironmentArn``, so
            ``app_name`` is encoded there. The argument is
            retained on the signature so a future dedicated service route
            (``GET /apps/{A}/environments/{E}/
            integration-variables``) can be wired in without changing
            any caller.
        environment_arn: the ``EnvironmentArn`` of the target env, in
            the shape
            ``arn:aws:amplifygen3:<region>:<account>:app/<app>/
            environment/<env>``. Forwarded verbatim to
            ``list_integration_connections`` as the
            ``environmentArn`` query filter.

    Returns:
        ``dict[str, dict]`` keyed by effective Key. Each value is a
        dict::

            {
                'Key': effective_key,
                'Value': str | None,
                'Type': str | None,
                'IntegrationName': str,
                'IntegrationId': str,
            }

        ``Value`` is the resolved value the service stamped
        into the ``IntegrationConfiguration`` (e.g. the bucket name
        for an ``aws:s3:bucket`` integration). It is ``None`` only
        when the configuration entry itself omits ``Value`` -- the
        Smithy ``EnvironmentVariableList`` output shape declares
        ``Value`` as ``@required``, so this branch covers older
        records produced before the field's introduction. Returns
        an empty dict when no integrations are connected to the
        environment. Within a single integration's
        ``EnvironmentVariables`` list, each entry's effective key is
        used independently -- mixed ``KeyOverride`` presence is
        honored per-entry. ``Type`` is the entry's ``PLAINTEXT`` or
        ``SENSITIVE`` type, or ``None`` when the entry omits it.

    Raises:
        Nothing of its own. ``AmplifyError``s from the underlying
        ``AmplifyApiClient`` calls propagate to the caller unchanged
        (the consumer in :mod:`var.backend` re-raises them; the
        leaf-command envelope renders them with their own RC).
    """
    del app_name  # see docstring
    result = {}
    connections = api_client.list_integration_connections(
        environment_arn=environment_arn,
    )
    for connection in connections:
        integration_name = connection['IntegrationName']
        configuration = api_client.get_integration_configuration(
            integration_name,
        )
        if configuration is None:
            # Race: the integration was deleted between the connection
            # listing and the configuration fetch. Skip the
            # contributed keys; the env will lose the corresponding
            # rows on the next deploy anyway.
            continue
        env_vars = configuration.get('EnvironmentVariables', []) or []
        # ``IntegrationId`` is treated as optional even though the
        # current Smithy model lists it as required: some stored
        # records pre-date the field's introduction, and the service
        # happily returns them without an ``IntegrationId`` key. We
        # carry an empty string when it's missing so the downstream
        # collision message (which only renders ``IntegrationName``)
        # keeps working without a KeyError.
        config_name = configuration['IntegrationName']
        config_id = configuration.get('IntegrationId', '')
        for entry in env_vars:
            effective = entry.get('KeyOverride') or entry['Key']
            result[effective] = {
                'Key': effective,
                'Value': entry.get('Value'),
                'Type': entry.get('Type'),
                'IntegrationName': config_name,
                'IntegrationId': config_id,
            }
    return result
