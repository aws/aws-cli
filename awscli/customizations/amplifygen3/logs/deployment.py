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
import sys

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
)


def resolve_deployment_by_id(api_client, app_name, deployment_id, env):
    """Fetch a specific deployment by ID.

    Raises AmplifyResourceNotFoundError if not found.
    """
    deployment = api_client.get_deployment(app_name, env, deployment_id)
    if deployment is None:
        raise AmplifyResourceNotFoundError(
            f"Deployment '{deployment_id}' not found for app '{app_name}'."
        )
    return [deployment]


def _created_at_key(deployment):
    """Sort key for a deployment's ``CreatedAt``, tolerating absence.

    The wire type varies with the protocol layer (a ``datetime`` or an
    ISO-8601 string), so values are only ever compared with each other --
    never against a literal default, which would raise on a cross-type
    comparison. A record carrying no timestamp sorts below every record
    that has one.
    """
    created_at = deployment.get('CreatedAt')
    return (created_at is not None, created_at)


def resolve_deployment_latest(api_client, app_name, env):
    """Return the single most-recently-created deployment for the
    environment: picks the highest ``CreatedAt`` regardless of status,
    so an in-progress or failed deployment is returned when it's the
    newest (what makes ``logs get`` show the build you just started).
    Raises AmplifyResourceNotFoundError if no deployments exist.
    """
    deployments = api_client.list_deployments(app_name, environment=env)
    if not deployments:
        raise AmplifyResourceNotFoundError(
            f"No deployments found for app '{app_name}' "
            f"in environment '{env}'."
        )
    return [max(deployments, key=_created_at_key)]


def resolve_deployment_active(api_client, app_name, env):
    """Return the active deployment(s) for the environment, via the
    ENVIRONMENT-type alias's ``RoutingConfig``. When traffic is split
    across multiple deployments (weighted routing), all active
    deployments are returned so the caller can stream logs from each.

    Raises AmplifyResourceNotFoundError if no ENVIRONMENT-type alias
    exists, the alias has no routing config, or none of the
    referenced deployments can be fetched.
    """
    try:
        aliases = api_client.list_aliases(app_name, env)
    except AmplifyResourceNotFoundError as e:
        raise e.with_message(
            f"App '{app_name}' or environment '{env}' not found. "
            f"Ensure the app has been deployed at least once."
        )

    # The ENVIRONMENT-type alias always points at the active traffic.
    env_alias = next(
        (a for a in aliases if a.get('Type') == 'ENVIRONMENT'),
        None,
    )
    if env_alias is None:
        raise AmplifyResourceNotFoundError(
            f"No active environment alias found for app '{app_name}' "
            f"in environment '{env}'. "
            f"Ensure the environment has been deployed at least once."
        )

    routing_config = env_alias.get('RoutingConfig') or []
    if not routing_config:
        raise AmplifyResourceNotFoundError(
            f"Active alias for app '{app_name}' / environment "
            f"'{env}' has no routing config. No active deployment found."
        )

    # Fetch each deployment referenced by the alias routing config.
    deployments = []
    for entry in routing_config:
        dep_id = entry.get('DeploymentId')
        if not dep_id:
            continue
        deployment = api_client.get_deployment(app_name, env, dep_id)
        if deployment is not None:
            deployments.append(deployment)

    if not deployments:
        raise AmplifyResourceNotFoundError(
            f"Could not resolve any active deployments for app "
            f"'{app_name}' in environment '{env}'."
        )

    return deployments


def check_environment_mismatch(deployment, requested_env):
    """Warn if the deployment's environment differs from the requested
    one, and return the deployment's actual environment for use in
    downstream resolution (log group, etc.) -- the return value is
    what picks the log group, so a mismatch must not be silently
    swallowed. An absent/empty ``EnvironmentName`` falls back to the
    requested environment rather than reporting a mismatch against ``''``.
    """
    actual_env = deployment.get('EnvironmentName') or requested_env
    if actual_env != requested_env:
        deployment_id = deployment.get('DeploymentId', 'unknown')
        sys.stderr.write(
            f"Warning: Deployment {deployment_id} belongs to environment "
            f"{actual_env}, not {requested_env}. "
            f"Showing logs for {actual_env}.\n"
        )
    return actual_env
