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
"""Shared helpers for the ``aws amplifygen3 branch`` commands.

A branch is a child of an environment, so every leaf targets one with
the same three options: ``--app``/``--config`` to resolve the app and
``--env`` to pick the environment (default ``preview``). ``get`` and
``delete`` add ``--name`` for the branch itself; without it, an
interactive session picks the branch from the environment's list.

Amplify, not the caller, names a branch, so ``--name`` takes a name the
caller read from ``branch list`` rather than one they chose. The name is
validated locally against the service's pattern first, so a
malformed one fails at 252 without a round-trip.
"""

import re
from collections import OrderedDict

from awscli.customizations.amplifygen3.env.utils import (
    PREVIEW_ENV,
    _build_app_config_args,
    _build_env_arg_table,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.multi_env import _ShortAliasArgument
from awscli.customizations.amplifygen3.prompts import pick_required_option

#: The environment whose branches a leaf reads when ``--env`` is omitted.
#: Matches every other environment-scoped command.
_ENV_HELP = (
    'Environment whose branches are targeted. Defaults to preview. '
    'Shorthand: -e.'
)

#: Mirrors the service's ``BranchName`` shape: lowercase letters,
#: digits and interior hyphens, 1-128 characters.
_BRANCH_NAME_PATTERN = re.compile(r'^[a-z0-9]([a-z0-9-]*[a-z0-9])?$')
_BRANCH_NAME_MAX_LEN = 128

#: The one branch the service refuses to delete. Named here so
#: ``branch delete`` can refuse it without a wire call.
PRODUCTION_BRANCH = 'production'


def build_branch_target_args(env_default=PREVIEW_ENV):
    """Return the ``--env`` + ``--app``/``--config`` fragment each leaf takes.

    ``env_default`` is the value ``--env`` falls back to. It stays
    ``preview`` for the leaves that always target one environment;
    ``branch list`` passes ``None`` so that ``--all`` can tell an
    explicit ``--env preview`` from an absent flag, and applies the
    fallback itself.
    """
    arg_table = _build_env_arg_table(
        help_text=_ENV_HELP,
        default=env_default,
    )
    arg_table.update(_build_app_config_args())
    return arg_table


def build_branch_name_arg(help_text):
    """Return the required ``-n``/``--name`` fragment for get and delete.

    Required, but not at the argparse layer: without it the leaf lets the
    user pick the branch (:func:`pick_branch_name`), so it is flagged for
    the docs to show [required] instead.
    """
    arg_table = OrderedDict()
    arg_table['name'] = _ShortAliasArgument(
        name='name',
        short_name='-n',
        help_text=(
            help_text + ' If omitted, the command lists the branches to '
            'pick from; in CI (CI=true) you must pass it. Shorthand: -n.'
        ),
        required=False,
    )
    arg_table['name']._DOCUMENT_AS_REQUIRED = True
    return arg_table


def pick_branch_name(api, app_name, env_name, verb, exclude=()):
    """The name of the branch to ``verb``, picked from one ``ListBranches``.

    For ``get`` and ``delete`` run without ``--name``; the caller has
    already passed :func:`require_interactive`. ``exclude`` drops branches
    the leaf would refuse anyway (``delete`` drops production).
    """
    target = f"environment '{env_name}' of app '{app_name}'"
    branches = [
        branch
        for branch in api.list_branches(app_name, env_name)
        if branch.get('BranchName') not in exclude
    ]
    if not branches:
        others = ' other than ' + ', '.join(exclude) if exclude else ''
        raise AmplifyResourceNotFoundError(
            f'No branches{others} in {target} to {verb}.'
        )
    rows = OrderedDict()
    for branch in branches:
        name = branch.get('BranchName', '')
        row = name
        if branch.get('GitBranchName'):
            row += f" (git branch {branch['GitBranchName']})"
        rows[row] = name
    return pick_required_option(
        f'Select the branch of {target} to {verb}:',
        rows,
    )


def validate_branch_name(value, flag_name='--name'):
    """Validate a branch name locally; return it stripped, or raise.

    Check order is empty -> too long -> uppercase -> leading/trailing
    hyphen -> full pattern, so the error names the most specific failing
    constraint rather than falling through to a generic pattern message.
    Uppercase is called out on its own because a caller copying a git
    branch name is the likely source of one, and the sanitized branch
    name is always lowercase.
    """
    stripped = (value or '').strip()
    if not stripped:
        raise ValidationError(f'{flag_name} must be a non-empty string.')
    if len(stripped) > _BRANCH_NAME_MAX_LEN:
        raise ValidationError(
            f'{flag_name} exceeds the {_BRANCH_NAME_MAX_LEN}-character '
            f'limit (got {len(stripped)} chars).'
        )
    if stripped.lower() != stripped:
        raise ValidationError(
            f"{flag_name} must be lowercase (got '{stripped}'). Branch "
            f"names come from Amplify, which lowercases them; run "
            f"'aws amplifygen3 branch list' to see the exact name."
        )
    if stripped.startswith('-') or stripped.endswith('-'):
        raise ValidationError(
            f"{flag_name} must not start or end with a hyphen "
            f"(got '{stripped}')."
        )
    if not _BRANCH_NAME_PATTERN.match(stripped):
        raise ValidationError(
            f"{flag_name} must contain only lowercase letters, digits, "
            f"and hyphens (got '{stripped}')."
        )
    return stripped
