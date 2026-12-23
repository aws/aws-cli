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
"""Which variables the backend settings in amplify.jsonc reference.

``backend.auth`` takes a secret only as a ``${env:NAME}`` reference, and the
backend alone reads it, so the variable belongs in scope ``BACKEND``. A
variable stored with the default scope ``ALL`` also reaches the build and
the runtime. ``var set`` uses this to say so right after it writes one.

The CLI can see only amplify.jsonc, not what the app's own code reads, so
what it reports is that the backend settings reference the name, never that
nothing else does.
"""

import re

from awscli.customizations.amplifygen3.config import AmplifyConfigWriter
from awscli.customizations.amplifygen3.exceptions import AmplifyError

CONFIG_FILENAME = 'amplify.jsonc'

_REFERENCE = re.compile(r'\$\{env:([A-Za-z_][A-Za-z0-9_]*)\}')


def read_config(path=CONFIG_FILENAME):
    """The parsed amplify.jsonc, or None when there is none to read.

    A missing or unreadable file only means no reference is known: the
    warning is advice, so it never fails the command it rides on.
    """
    try:
        return AmplifyConfigWriter(path).read()
    except (OSError, ValueError, AmplifyError):
        return None


def _collect(node, found):
    if isinstance(node, str):
        found.update(_REFERENCE.findall(node))
    elif isinstance(node, dict):
        for value in node.values():
            _collect(value, found)
    elif isinstance(node, list):
        for value in node:
            _collect(value, found)


def backend_references(config_data, environment):
    """The names ``${env:NAME}`` that the backend settings for ``environment`` reference.

    The root ``backend`` block applies to every environment, and
    ``env.<environment>.backend`` adds to it for that one. Both count: the
    service reads the environment's block first, and whether it then also
    reads the root's is not something this can tell.
    """
    found = set()
    if not isinstance(config_data, dict):
        return found
    _collect(config_data.get('backend'), found)
    environments = config_data.get('env')
    block = (
        environments.get(environment)
        if isinstance(environments, dict)
        else None
    )
    if isinstance(block, dict):
        _collect(block.get('backend'), found)
    return found


def _join(names):
    return (
        names[0]
        if len(names) == 1
        else ', '.join(names[:-1]) + ' and ' + names[-1]
    )


def backend_only_warning(key, environments, sensitive):
    """The warning for ``key``, stored with scope ALL in ``environments`` though the backend references it."""
    where = _join(environments)
    # A secret's value is prompted for; a plain variable's is an argument
    # that ``var set`` requires, so the command must show where it goes.
    value = '' if sensitive else ' <value>'
    flags = ' --secret' if sensitive else ''
    flags += ''.join(f' --env {name}' for name in environments)
    return (
        f'Warning: {key} is referenced by the backend settings in {CONFIG_FILENAME}, but it is stored '
        f'with scope ALL in {where}, so the build and the runtime receive it too. If your app code '
        f'does not read it, send it to the backend only:\n'
        f'  aws amplifygen3 var set {key}{value} --scope BACKEND{flags}\n'
    )
