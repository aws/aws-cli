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
"""Run a deployed backend's Postgres client (psql, pg_dump) in the local backend image.

The cloud ``db`` commands, ``backend seed`` and ``backend gen-types`` run their
client in a one-shot container from the local backend image, so the host needs
Docker or Finch and no PostgreSQL client. (The ``local db`` commands run the
same clients in the running local stack's container; a cloud command has no
stack to run them in.)
The image ships the clients of the server's Postgres major and the OS trust
store the connection's ``sslrootcert=system`` verifies against.

This module is the cloud edge's only way into the container runtime and the
image, so ``backend/`` never imports ``local/``. The container receives the
deployed branch's database password, so it runs only an image the user chose or this
machine verified (:func:`container_client`):

* ``AWS_AMPLIFY_PSQL_IMAGE``, set in the user's own environment, as is;
* else the image ``local run`` recorded in amplify.local.json, only when this
  machine verified that digest (``local/_image.py`` ``verified_here``) and has it;
* else the one ``local run`` would start, resolved, signature-verified and
  pulled by its own code (``local/run.py`` ``pull_backend_image``).

The runtime is ``local/_runtime.py``'s (``AWS_AMPLIFY_CONTAINER_RUNTIME`` or
``"containerRuntime"``, Docker by default). The container uses its default
network: it reaches the backend's public endpoint. Nothing is mounted, so psql's file commands act inside
the container (:func:`host_file_command`).
"""

import os
import re
import types
from collections.abc import Sequence
from typing import NamedTuple, Optional

from awscli.customizations.amplifygen3.base import safe_stderr_write
from awscli.customizations.amplifygen3.exceptions import (
    ConfigError,
    InternalCLIError,
)
from awscli.customizations.amplifygen3.local import _db as local_db
from awscli.customizations.amplifygen3.local import _image
from awscli.customizations.amplifygen3.local import _runtime

__all__ = [
    'IMAGE_OVERRIDE_ENV',
    'ContainerClient',
    'RuntimeHelpMixin',
    'container_client',
    'host_file_command',
]

#: Fills ``{runtime}`` in a cloud command's help with the runtime this
#: module runs the clients in, as the local commands' help does.
RuntimeHelpMixin = _runtime.RuntimeHelpMixin

# The variable that names another image for the clients (an image whose
# entrypoint is not used: each command runs `--entrypoint psql|pg_dump`).
IMAGE_OVERRIDE_ENV = 'AWS_AMPLIFY_PSQL_IMAGE'
IMAGE_OVERRIDE = os.environ.get(IMAGE_OVERRIDE_ENV)


class ContainerClient(NamedTuple):
    """``program`` (``psql`` or ``pg_dump``) in ``image``, run with ``cli``.

    ``local_only``: the image is already in the local store (verified, or just
    pulled), so the runtime must not pull it again from wherever it names.
    """

    cli: str
    image: str
    program: str
    local_only: bool = False

    def argv(self, env_names: Sequence[str], tty=False):
        """The ``run`` argv prefix: the client's own arguments follow it.

        Each of ``env_names`` is forwarded by NAME (``-e NAME``), so its value
        (the database password among them) stays in the environment and never reaches
        any argv. ``-i`` passes standard input to the client; ``tty`` asks for
        ``-it``, for an interactive shell.
        """
        forwarded = [arg for name in env_names for arg in ('-e', name)]
        return [
            self.cli,
            'run',
            '--rm',
            '-it' if tty else '-i',
            *(['--pull', 'never'] if self.local_only else []),
            *forwarded,
            '--entrypoint',
            self.program,
            self.image,
        ]


class _NotesToStderr:
    """Wraps a leaf's ``out`` while the image is resolved: its notes go to
    stderr, so a result on stdout (a dump, a table) stays the result.
    ``host_client`` is appended to an error's resolution: a failed pull can
    be worked around with a host client."""

    def __init__(self, out, host_client=None):
        self._out = out
        self._host_client = host_client

    @property
    def json_mode(self):
        # `run._pull_image` decides by it whether to capture the runtime's output.
        return getattr(self._out, 'json_mode', False)

    def info(self, message, data=None, **_human_only):
        # `local run`'s terminal-only options (show_data, style, ...) do not
        # apply to a note on stderr.
        if not self.json_mode:
            safe_stderr_write(f'{message}\n')

    def warn(self, message):
        self._out.warn(message)

    def error(self, kind, message, resolution=None, **kwargs):
        if self._host_client:
            resolution = ' '.join(
                filter(None, (resolution, self._host_client))
            )
        self._out.error(kind, message, resolution=resolution, **kwargs)


def _runtime_missing_hint(program, flag, minimum, env_var=None):
    """The resolution for a missing or stopped runtime: start or install it, or
    another runtime this machine has; or name a host client with ``flag``, or
    with ``env_var``, which a deploy's lint reads (``deploy`` has no
    ``flag``: pass None)."""
    rt = _runtime.container_runtime()
    start = _runtime.runtime_unavailable_resolution(
        f'Start {rt.display_name}, which runs {program}. {rt.install_hint}'
    )
    return f'{start}. {_host_client_hint(program, flag, minimum, env_var)}'


def _host_client_hint(program, flag, minimum, env_var=None):
    """The sentence that offers a host ``program`` in place of the image.

    ``flag`` None is a command with no such flag (a deploy's lint): the
    variable alone.
    """
    if flag is None:
        return f'Or set {env_var} to a {program} {minimum}+ on this machine.'
    named = f'{flag} (or {env_var})' if env_var else flag
    return f'Or pass {named} with a {program} {minimum}+ on this machine.'


def _runtime_cli(program, flag, minimum, env_var=None):
    """The runtime's path, once it is installed and its engine answers."""
    try:
        cli = _runtime.runtime_path()
    except _runtime.UnsupportedRuntimeError as e:
        raise ConfigError(
            str(e),
            code=_runtime.RUNTIME_UNSUPPORTED.upper(),
            hint=_runtime.unsupported_runtime_resolution(),
        ) from e
    if not cli or not _runtime.runtime_answers_info():
        raise ConfigError(
            f'{_runtime.runtime_name()} is not running or not installed. '
            f'The deployed database commands run {program} in a container.',
            code=_runtime.RUNTIME_NOT_FOUND.upper(),
            hint=_runtime_missing_hint(program, flag, minimum, env_var),
        )
    return cli


def _verified_recorded_image():
    """The image ``local run`` recorded for this project, when this machine
    verified that digest; else None.

    amplify.local.json is committed, so a reference in it alone could make
    the CLI hand the token to any image a repository names. Only a digest
    in this user's verified record (which no project file can write) runs.
    The cost: that record keeps one digest per tag, so once ``current`` moves
    on, or the check is older than ``_image.OFFLINE_MAX_AGE_SECS``, an image
    ``local run`` started earlier is pulled again (a deploy's lint skips).
    """
    image = local_db.recorded_project_image()
    return image if image is not None and _image.verified_here(image) else None


def container_client(
    program, flag, minimum, session, out=None, pull=True, env_var=None
):
    """A :class:`ContainerClient` for ``program``, or None.

    The image is :data:`IMAGE_OVERRIDE_ENV`'s as is, else the verified record
    when the local store has it, else (with ``pull``) the release ``local run``
    would start, verified and pulled as it does it, reporting through ``out``.
    Without ``pull`` and with neither, returns None. ``flag``, ``env_var`` and
    ``minimum`` name the host client a missing runtime's hint offers instead.
    """
    override = IMAGE_OVERRIDE
    if override:
        # The user's own choice: the runtime pulls it if missing.
        return ContainerClient(
            _runtime_cli(program, flag, minimum, env_var),
            override,
            program,
        )
    recorded = _verified_recorded_image()
    if recorded is None and not pull:
        return None
    cli = _runtime_cli(program, flag, minimum, env_var)
    from awscli.customizations.amplifygen3.local import run

    if recorded is not None and run._image_exists(recorded):
        return ContainerClient(cli, recorded, program, local_only=True)
    if not pull:
        return None
    if out is None:
        raise ValueError('container_client needs `out` to pull the image')
    image = run.pull_backend_image(
        types.SimpleNamespace(session=session),
        _NotesToStderr(
            out, _host_client_hint(program, flag, minimum, env_var)
        ),
    )[0]
    if image is None:
        # pull_backend_image reports every failure through ``out.error``,
        # which raises, so returning no image is that contract broken.
        raise InternalCLIError('Could not resolve the local backend image.')
    return ContainerClient(cli, image, program, local_only=True)


# psql meta-commands that read or write a file (or run a program) by name.
# Nothing is mounted, so in the container they would act on its own throwaway
# filesystem, not this machine's.
_FILE_COMMANDS = frozenset(
    (
        'i',
        'include',
        'ir',
        'include_relative',
        'w',
        'write',
    )
)
_FILE_WHEN_ARG = frozenset(('o', 'out', 'g', 'gx'))
_COPY_STDIO = frozenset(('stdin', 'stdout', 'pstdin', 'pstdout'))
_META = re.compile(r'\\([A-Za-z_]+)(.*)', re.S)


def _skip_parenthesized(text):
    """``text`` past the balanced ``(...)`` it starts with (quotes respected)."""
    depth, quote = 0, None
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = None
        elif ch in '\'"':
            quote = ch
        elif ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
            if depth == 0:
                return text[i + 1 :]
    return ''


def _copy_target(args):
    """``(direction, target)`` of ``\\copy <args>``, both lowercased: ``from``
    or ``to``, and a file name, ``program`` or one of :data:`_COPY_STDIO`;
    None if unparsed."""
    rest = args.lstrip()
    if rest.startswith('('):
        rest = _skip_parenthesized(rest)
    else:
        name = re.match(r'(?:"[^"]*"|[^\s(])+\s*(?:\([^)]*\))?', rest)
        rest = rest[name.end() :] if name else rest
    target = re.match(r'\s*(from|to)\s+(\'[^\']*\'|"[^"]*"|\S+)', rest, re.I)
    if not target:
        return None
    return target.group(1).lower(), target.group(2).strip('\'"').lower()


def host_file_command(sql) -> Optional[str]:
    """The psql meta-command in ``sql`` that names a file or program, or None.

    ``psql -c`` runs a string that starts with a backslash as one meta-command,
    so only that leading command is read: ``\\copy`` to or from a file or
    program, ``\\i``/``\\ir``, ``\\w``, and ``\\o``/``\\g`` with an argument.
    ``\\copy ... from stdin`` / ``to stdout`` pass: standard input reaches the
    container. A ``\\copy`` comes back as ``\\copy ... from`` or ``... to``.
    """
    meta = _META.match(sql.lstrip())
    if not meta:
        return None
    name, args = meta.group(1).lower(), meta.group(2).strip()
    if name in _FILE_COMMANDS or (name in _FILE_WHEN_ARG and args):
        return f'\\{name}'
    if name == 'copy':
        copy = _copy_target(args)
        if copy is not None and copy[1] not in _COPY_STDIO:
            return f'\\copy ... {copy[0]}'
    return None
