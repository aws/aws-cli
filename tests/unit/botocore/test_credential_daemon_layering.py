# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""botocore's credential daemon code stays free of the CLI, so it can move
to botocore as it is: nothing under awscli/botocore imports the CLI, and
the credential daemon code names no CLI command. The CLI adds its commands
to the provider's errors (awscli.customizations.credential_daemon.advice)."""

import ast
import os
import re

import pytest

import awscli

BOTOCORE_DIR = os.path.join(os.path.dirname(awscli.__file__), 'botocore')
PACKAGE_DIR = os.path.join(BOTOCORE_DIR, 'credential_daemon')
# A CLI command, or the CLI's own name for itself in the daemon's tags.
CLI_COMMAND = re.compile(r'\baws\s+(login|logout|sso|configure)\b|aws-cli\b')


def _python_files(top):
    for dirpath, dirnames, filenames in os.walk(top):
        dirnames[:] = [d for d in dirnames if d not in ('data', 'vendored')]
        for name in sorted(filenames):
            if name.endswith('.py'):
                yield os.path.join(dirpath, name)


def _cli_imports(path):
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
            top = name.split('.')
            if top[0] == 'awscli' and top[1:2] != ['botocore']:
                found.append(f'{path}:{node.lineno}: {name}')
    return found


def _daemon_lines(path):
    """The lines of ``path`` that are credential daemon code: all of a
    module in the credential daemon package or tokens.py, and in
    credentials.py and exceptions.py, the classes and functions named for
    the credential daemon."""
    with open(path, encoding='utf-8') as f:
        source = f.read()
    lines = source.splitlines()
    if os.path.dirname(path) == PACKAGE_DIR or path.endswith('tokens.py'):
        return list(enumerate(lines, 1))
    tree = ast.parse(source, path)
    picked = []
    for node in tree.body:
        name = getattr(node, 'name', '')
        if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and (
            'CredentialDaemon' in name or 'credential_daemon' in name
        ):
            start = node.lineno
            if node.decorator_list:
                start = node.decorator_list[0].lineno
            picked.extend(
                (n, lines[n - 1]) for n in range(start, node.end_lineno + 1)
            )
    return picked


def _daemon_strings(path, line_numbers):
    """The string constants on those lines: implicitly joined strings, such
    as a message split over two lines, are one constant."""
    with open(path, encoding='utf-8') as f:
        tree = ast.parse(f.read(), path)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.lineno in line_numbers
        ):
            yield node.lineno, ' '.join(node.value.split())


def test_botocore_never_imports_the_cli():
    found = []
    for path in _python_files(BOTOCORE_DIR):
        found.extend(_cli_imports(path))
    assert found == []


@pytest.mark.parametrize(
    'path',
    [
        *_python_files(PACKAGE_DIR),
        os.path.join(BOTOCORE_DIR, 'credentials.py'),
        os.path.join(BOTOCORE_DIR, 'exceptions.py'),
        os.path.join(BOTOCORE_DIR, 'tokens.py'),
    ],
    ids=lambda path: os.path.relpath(path, BOTOCORE_DIR),
)
def test_credential_daemon_code_names_no_cli_command(path):
    lines = _daemon_lines(path)
    # Comments, and strings on one line.
    found = [
        f'{n}: {line.strip()}' for n, line in lines if CLI_COMMAND.search(line)
    ]
    # Strings split over lines.
    found += [
        f'{n}: {text}'
        for n, text in _daemon_strings(path, {n for n, _ in lines})
        if CLI_COMMAND.search(text)
    ]
    assert found == []


def test_the_command_check_finds_a_command():
    # Guards the pattern: these lines are what the CLI says, not botocore.
    assert CLI_COMMAND.search("Run 'aws sso login --profile dev'.")
    assert CLI_COMMAND.search('tagged created-by=aws-cli')
    assert not CLI_COMMAND.search('the AWS CLI and the SDKs')
