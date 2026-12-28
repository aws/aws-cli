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
"""``aws amplifygen3 local backend user`` -- the sign-in users of the local stack.

The local twin of ``backend user``: the same ``create``, ``delete``,
``edit``, ``get`` and ``list`` (:mod:`amplifygen3.user_core`), against the endpoint
``local run`` recorded in amplify.local.json. The calls are signed with
placeholder credentials, since the local gateway admits any SigV4-signed
request as ``service_role``. No AWS call is made and no AWS credentials are
read.

Unlike the other local leaves, which print through the local ``Output``,
these are plain ``AmplifyBaseCommand`` leaves, as their
cloud twins are, so both targets give the same ``--output json`` documents
and exit codes.
"""

from botocore.credentials import Credentials

from awscli.customizations.amplifygen3.auth_admin_core import AuthAdminClient
from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
from awscli.customizations.amplifygen3.exceptions import ConfigError
from awscli.customizations.amplifygen3.local import _config
from awscli.customizations.amplifygen3.user_core import (
    UserCreate,
    UserDelete,
    UserEdit,
    UserGet,
    UserList,
    UserTarget,
    user_subcommands,
)

__all__ = [
    'LocalBackendUserCommand',
    'LocalUserCreateCommand',
    'LocalUserDeleteCommand',
    'LocalUserEditCommand',
    'LocalUserGetCommand',
    'LocalUserListCommand',
]

# A local gateway refuses a signed request only from a page on another
# origin, which this is not, so a refusal most likely means the endpoint is
# not this stack's gateway.
_LOCAL_REFUSAL = (
    'The local stack refused the signed request.',
    "Check that amplify.local.json's endpoint is the stack's: "
    "'aws amplifygen3 local status'",
)


class _LocalStackTarget(UserTarget):
    """The local stack this project's ``local run`` started."""

    command = 'aws amplifygen3 local backend user'
    where = 'the local stack'

    def arg_table(self):
        return {}

    def connect(self, command, parsed_args, parsed_globals):
        endpoint = _config.local_endpoint()
        if endpoint is None:
            raise ConfigError(
                _config.NOT_RUNNING_MESSAGE,
                hint=_config.NOT_RUNNING_RESOLUTION,
                code='NOT_RUNNING',
            )
        client = AuthAdminClient(
            Credentials(
                _config.LOCAL_SIGNING_ACCESS_KEY,
                _config.LOCAL_SIGNING_SECRET_KEY,
            ),
            endpoint,
            _config.LOCAL_SIGNING_REGION,
            refusal=_LOCAL_REFUSAL,
            unreachable_hint=_config.LOCAL_STATUS_HINT,
            get_user_command=f'{self.command} get',
        )
        return client, f'{self.where} at {endpoint}'


LOCAL_STACK = _LocalStackTarget()


class LocalUserCreateCommand(UserCreate):
    TARGET = LOCAL_STACK


class LocalUserEditCommand(UserEdit):
    TARGET = LOCAL_STACK


class LocalUserListCommand(UserList):
    TARGET = LOCAL_STACK


class LocalUserGetCommand(UserGet):
    TARGET = LOCAL_STACK


class LocalUserDeleteCommand(UserDelete):
    TARGET = LOCAL_STACK


class LocalBackendUserCommand(AmplifyGroupCommand):
    NAME = 'user'
    DESCRIPTION = (
        'Manage the sign-in users of the local stack: ``create`` one with a '
        'password, ``list`` them, ``get``, ``edit`` or ``delete`` one by id '
        'or email. The commands call the local '
        "backend's auth admin API, signed with placeholder credentials (the "
        'local stack checks only that a request is signed), so they need no '
        'AWS credentials. For a cloud environment, use '
        '``aws amplifygen3 backend user``.'
    )
    SUBCOMMANDS = user_subcommands(
        LocalUserCreateCommand,
        LocalUserDeleteCommand,
        LocalUserEditCommand,
        LocalUserGetCommand,
        LocalUserListCommand,
    )
