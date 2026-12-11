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
"""``aws amplifygen3 backend user`` -- the sign-in users of a backend branch.

``create``, ``delete``, ``edit``, ``get`` and ``list``
(:mod:`amplifygen3.user_core`, shared with
``local backend user``) call the backend's auth admin API
(:mod:`amplifygen3.auth_admin_core`), SigV4-signed with the caller's
credentials. They target a branch as ``backend publishable-key`` does:
``--app``/``--env`` (the environment's one branch) or ``--branch-arn``
(:mod:`amplifygen3.backend._auth_admin`).
"""

import shlex

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.auth_admin_core import AuthAdminClient
from awscli.customizations.amplifygen3.backend._auth_admin import (
    BRANCH_REFUSAL,
    resolve_backend,
    signature_refusal,
)
from awscli.customizations.amplifygen3.backend.utils import (
    build_branch_arg_table,
)
from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
from awscli.customizations.amplifygen3.user_core import (
    UserCreate,
    UserDelete,
    UserEdit,
    UserGet,
    UserList,
    UserTarget,
    user_subcommands,
)
from awscli.customizations.amplifygen3.var.utils import resolve_target_env

__all__ = [
    'BackendUserCommand',
    'UserCreateCommand',
    'UserDeleteCommand',
    'UserEditCommand',
    'UserGetCommand',
    'UserListCommand',
]

_ENV_HELP = (
    "Environment whose backend branch holds the users. Defaults to "
    "preview. Shorthand: -e."
)


class _BranchTarget(UserTarget):
    """A deployed branch, by ``--app``/``--env`` or ``--branch-arn``."""

    command = 'aws amplifygen3 backend user'
    where = "an environment's backend branch"

    def arg_table(self):
        return build_branch_arg_table(_ENV_HELP)

    def describe(self, parsed_args):
        if parsed_args.branch_arn:
            return parsed_args.branch_arn
        return f"environment '{resolve_target_env(parsed_args)}'"

    def connect(self, command, parsed_args, parsed_globals):
        validate_aws_credentials(command._session)
        api = AmplifyApiClient(
            command._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
        )
        url, region, label = resolve_backend(api, parsed_args)
        credentials = (
            command._session.get_credentials().get_frozen_credentials()
        )
        client = AuthAdminClient(
            credentials,
            url,
            region,
            refusal=BRANCH_REFUSAL,
            signature_refusal=signature_refusal(url),
            get_user_command=self._get_command(parsed_args),
        )
        return client, label

    def _get_command(self, parsed_args):
        """``backend user get`` for the branch this command targets."""
        if parsed_args.branch_arn:
            words = ['--branch-arn', parsed_args.branch_arn]
        else:
            words = ['--env', resolve_target_env(parsed_args)]
            if parsed_args.app:
                words = ['--app', parsed_args.app] + words
        return ' '.join(
            [f'{self.command} get'] + [shlex.quote(w) for w in words]
        )


BRANCH = _BranchTarget()


class UserCreateCommand(UserCreate):
    TARGET = BRANCH


class UserEditCommand(UserEdit):
    TARGET = BRANCH


class UserListCommand(UserList):
    TARGET = BRANCH


class UserGetCommand(UserGet):
    TARGET = BRANCH


class UserDeleteCommand(UserDelete):
    TARGET = BRANCH


class BackendUserCommand(AmplifyGroupCommand):
    NAME = 'user'
    DESCRIPTION = (
        "Manage the sign-in users of an environment's backend branch: "
        '``create`` one with a password, ``list`` them, ``get``, ``edit`` or '
        '``delete`` one by id or email. '
        'The commands call the backend\'s auth admin API, signed with your '
        'AWS credentials, which must belong to the account that owns the '
        'app. For the local stack, use ``aws amplifygen3 local backend user``.'
    )
    SUBCOMMANDS = user_subcommands(
        UserCreateCommand,
        UserDeleteCommand,
        UserEditCommand,
        UserGetCommand,
        UserListCommand,
    )
