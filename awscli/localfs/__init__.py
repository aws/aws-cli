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
"""Shared local file-system access for the AWS CLI.

Commands use :func:`get_localfs` and the operations on
:class:`LocalFS` instead of calling ``open``, ``os.walk``, ``shutil`` or
``zipfile`` directly, so that file-access options such as
``--no-follow-symlinks`` mean the same thing on every command.
"""

from awscli.localfs.arguments import (
    PathArgument,
    default_internal_roots,
    get_localfs,
    path_arg,
    policy_from_environment,
    symlink_args,
)
from awscli.localfs.core import (
    Entry,
    LocalFS,
    LocalPath,
    SkipKind,
    SkipReport,
    Traversal,
)
from awscli.localfs.policy import (
    ArchiveLimitExceeded,
    FileSystemPolicy,
    LinkAtWriteTarget,
    PathKind,
    PathOutsideRoot,
    PolicyNotEnforceable,
    PolicyViolation,
    SkipReporting,
    SymlinkMode,
)

__all__ = [
    'ArchiveLimitExceeded',
    'Entry',
    'FileSystemPolicy',
    'LinkAtWriteTarget',
    'LocalFS',
    'LocalPath',
    'PathArgument',
    'PathKind',
    'PathOutsideRoot',
    'PolicyNotEnforceable',
    'PolicyViolation',
    'SkipKind',
    'SkipReport',
    'SkipReporting',
    'SymlinkMode',
    'Traversal',
    'default_internal_roots',
    'get_localfs',
    'path_arg',
    'policy_from_environment',
    'symlink_args',
]
