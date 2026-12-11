# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import ast
import os

import awscli.customizations.credential_daemon.storage as storage

STORAGE_DIR = os.path.dirname(storage.__file__)
SSO_PACKAGE = 'awscli.customizations.sso'


def _sso_imports(path):
    with open(path, encoding='utf-8') as f:
        tree = ast.parse(f.read(), path)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            names = [node.module or '']
        else:
            continue
        for name in names:
            if name == SSO_PACKAGE or name.startswith(f'{SSO_PACKAGE}.'):
                found.append(f'{path}:{node.lineno}: {name}')
    return found


def test_storage_never_imports_sso():
    # The storage decision is the same for every command, and an SSO
    # sign-in passes its own facts and rules in (sso.facts, sso.rules), so
    # the storage code knows nothing of SSO groups.
    found = []
    for name in sorted(os.listdir(STORAGE_DIR)):
        if name.endswith('.py'):
            found.extend(_sso_imports(os.path.join(STORAGE_DIR, name)))
    assert found == []
