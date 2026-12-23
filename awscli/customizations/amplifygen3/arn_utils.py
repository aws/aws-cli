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
"""Amplify ARN shape — the single source of truth for how this CLI spells an
Amplify ARN, both when parsing one the service handed us and when building one
to send back.

"""

import re

_ARN_NAMESPACE = 'amplifygen3'

# EnvironmentArn shape emitted by the Amplify service:
#   arn:aws<partition>:amplifygen3:<region>:<account>:
#     app/<app>/environment/<env>
# We extract the app and environment labels from the resource path (the
# `app/<app>/environment/<env>` portion after the 5th colon).
# Only `aws` partition at the moment. This whole module needs to be updated
# if we want to support other partitions (not expected soon).
_ENVIRONMENT_ARN_RE = re.compile(
    r'^arn:aws:'
    + _ARN_NAMESPACE
    + ':[^:]*:[^:]*:app'
    + r'/(?P<app>[^/]+)/environment/(?P<env>[^/]+)$'
)


# The backend branch ARN the key-create and token operations take:
#   app/<app>/environment/<env>/backend-branch/<branchId>_<branchName>
# The branch id is the service's (br-...), and a branch name has no underscore.
_BACKEND_BRANCH_ARN_RE = re.compile(
    r'^arn:[^:]+:amplifygen3:[^:]*:[^:]*:app/'
    r'(?P<app>[^/]+)/environment/(?P<env>[^/]+)/backend-branch/'
    r'(?P<branch_id>[A-Za-z0-9-]+)_[^/]+$'
)


def parse_backend_branch_arn(arn):
    """``(app, env, branch_id)`` of a backend branch ARN, else ``None``."""
    match = _BACKEND_BRANCH_ARN_RE.match(arn or '')
    return (match['app'], match['env'], match['branch_id']) if match else None


# The branch ARN the branch, key and user operations take:
#   app/<app>/environment/<env>/branch/<branchName>
_BRANCH_ARN_RE = re.compile(
    r'^arn:[^:]+:' + _ARN_NAMESPACE + r':(?P<region>[^:]+):[^:]*:app/'
    r'(?P<app>[^/]+)/environment/(?P<env>[^/]+)/branch/(?P<branch>[^/]+)$'
)


def parse_branch_arn(arn):
    """``(region, app, env, branch_name)`` of a branch ARN, else ``None``."""
    match = _BRANCH_ARN_RE.match(arn or '')
    if not match:
        return None
    return (match['region'], match['app'], match['env'], match['branch'])


def build_environment_arn(region, account_id, app_name, env_name):
    """Return the ``EnvironmentArn`` for an app/environment pair.

    Shape: ``arn:aws:amplifygen3:<region>:<account>:app/<a>/environment/<e>``
    -- only the ``aws`` partition.

    No URL-encoding, no case folding. Callers must strip and slash-check
    ``app_name`` and ``env_name``; under that precondition the result
    round-trips through :func:`parse_environment_arn` back to
    ``(app_name, env_name)``.
    """
    return (
        f'arn:aws:{_ARN_NAMESPACE}:{region}:{account_id}:'
        f'app/{app_name}/environment/{env_name}'
    )


def parse_environment_arn(environment_arn):
    """Return (app_name, environment_name) from an EnvironmentArn.

    Returns (None, None) if the ARN does not match the expected shape —
    the caller falls back to rendering the raw ARN so malformed payloads
    are still surfaced rather than silently dropped.
    """
    if not environment_arn:
        return (None, None)
    match = _ENVIRONMENT_ARN_RE.match(environment_arn)
    if not match:
        return (None, None)
    return (match.group('app'), match.group('env'))
