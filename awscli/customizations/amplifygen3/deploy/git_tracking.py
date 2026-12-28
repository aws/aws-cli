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
"""A warning for a production deploy that does not come from the tracked branch.

An environment that tracks a git branch builds the commits pushed to it.
``deploy`` does not: it uploads the files in the current directory, whatever
branch they are on and whether or not they are committed. For a production
environment that is easy to do by accident, so the deploy says so when the
working tree is not what the environment tracks: on another branch, or with
uncommitted changes.

It is advice, never a gate. Anything the check cannot read (the environment,
git itself) means it says nothing, and the deploy goes on.
"""

import sys

from awscli.customizations.amplifygen3.env.utils import _app_tracks_git
from awscli.customizations.amplifygen3.git import (
    production_branch_from_patterns,
    working_tree_state,
)

#: ``EnvironmentType`` of the environment a production deploy goes to.
_PRODUCTION = 'PRODUCTION'


def git_tracking_warning(environment_name, environment, working_tree):
    """The warning text for a deploy of this working tree, or None.

    ``environment`` is the ``GetEnvironment`` response and ``working_tree``
    what :func:`~awscli.customizations.amplifygen3.git.working_tree_state`
    returned. None when nothing is amiss: the environment tracks no branch,
    the tree is unknown, or it is clean and on the tracked branch.
    """
    git_source = ((environment or {}).get('SourceConfig') or {}).get(
        'GitSource'
    ) or {}
    patterns = git_source.get('BranchMatchPatterns') or []
    if not patterns or working_tree is None:
        return None
    branch, changes = working_tree
    # One literal branch is what production normally tracks. Patterns that
    # name no single branch cannot be compared with the local one.
    tracked = production_branch_from_patterns(patterns)
    details = []
    if tracked is not None and branch != tracked:
        details.append(
            f"on branch '{branch}', not '{tracked}'"
            if branch
            else f"not on branch '{tracked}' (detached HEAD)"
        )
    if changes:
        plural = '' if changes == 1 else 's'
        details.append(f'{changes} uncommitted change{plural}')
    if not details:
        return None
    tracking = (
        f"branch '{tracked}'"
        if tracked is not None
        else 'branches ' + ', '.join(f"'{pattern}'" for pattern in patterns)
    )
    return (
        f"Warning: environment '{environment_name}' tracks {tracking} via "
        'git; this deploy uses your local working-tree files '
        f'({"; ".join(details)}).\n'
    )


def warn_if_git_tracked(api, app_name, app_dict, environment_name):
    """Write the warning to stderr when it applies.

    Reads the environment only for an app connected to a repository, and looks
    at the local working tree only for a production environment that tracks a
    branch, so every other deploy pays for nothing.
    """
    try:
        if not _app_tracks_git(app_dict):
            return
        environment = api.get_environment(app_name, environment_name)
        if (environment or {}).get('Type') != _PRODUCTION:
            return
        message = git_tracking_warning(
            environment_name, environment, working_tree_state()
        )
    except Exception:
        # Advice, never a gate: whatever goes wrong while reading the app, the
        # environment or git (an API error, git output that cannot be decoded),
        # the deploy goes on without the warning.
        return
    if message:
        sys.stderr.write(message)
        sys.stderr.flush()
