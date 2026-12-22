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

# Names are imported on first use (PEP 562), so code that only needs
# awscli.localfs.roots (the model loader) does not pay for the rest.
_EXPORTS = {
    'ArchiveLimitExceeded': 'policy',
    'Entry': 'core',
    'FileSystemPolicy': 'policy',
    'LinkAtWriteTarget': 'policy',
    'LocalFS': 'core',
    'LocalPath': 'core',
    'PathArgument': 'arguments',
    'PathKind': 'policy',
    'PathOutsideRoot': 'policy',
    'PolicyNotEnforceable': 'policy',
    'PolicyViolation': 'policy',
    'SkipKind': 'core',
    'SkipReport': 'core',
    'SkipReporting': 'policy',
    'SymlinkMode': 'policy',
    'Traversal': 'core',
    'default_internal_roots': 'roots',
    'get_localfs': 'arguments',
    'path_arg': 'arguments',
    'policy_from_environment': 'arguments',
    'symlink_args': 'arguments',
}


def __getattr__(name):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
    # Plain import statements (not importlib) so freezers such as
    # PyInstaller see the submodules.
    if module == 'arguments':
        from awscli.localfs import arguments as mod
    elif module == 'core':
        from awscli.localfs import core as mod
    elif module == 'policy':
        from awscli.localfs import policy as mod
    else:
        from awscli.localfs import roots as mod
    value = getattr(mod, name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_EXPORTS))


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
