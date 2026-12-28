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
"""Container runtime selection for ``aws amplifygen3 local``.

Every local command shells out to a Docker-compatible container CLI. Which one
is configuration, not code: the ``AWS_AMPLIFY_CONTAINER_RUNTIME`` env var wins,
then ``"containerRuntime"`` in amplify.local.json, else :data:`DEFAULT_RUNTIME`.
Only runtimes registered in :data:`RUNTIMES` are accepted: Docker and Finch.
"""

import os
import platform
import re
import subprocess
from typing import NamedTuple

from awscli.customizations.amplifygen3.exit_codes import CONFIGURATION_ERROR_RC
from awscli.customizations.amplifygen3.local._config import load_config
from awscli.customizations.amplifygen3.path_lookup import (
    find_on_path,
    not_found,
)

RUNTIME_ENV_VAR = "AWS_AMPLIFY_CONTAINER_RUNTIME"
RUNTIME_CONFIG_KEY = "containerRuntime"
DEFAULT_RUNTIME = "docker"

# Error kinds for `--json` callers. Runtime-neutral so a script's branch on them
# survives a runtime switch.
RUNTIME_NOT_FOUND = "container_runtime_not_found"
RUNTIME_RUN_FAILED = "container_run_failed"
# A start refused because a host port the container publishes is held, or no free
# one was found.
PORT_IN_USE = "port_in_use"
RUNTIME_UNSUPPORTED = "unsupported_container_runtime"
# A start refused because the runtime could not create the stack's network.
NETWORK_CREATE_FAILED = "network_create_failed"

# How long a runtime gets to answer `info` before it counts as not running.
INFO_TIMEOUT_SECONDS = 10
# What lets `sudo` ask for a password with no terminal: an askpass helper, which it
# runs only with a display.
_ASKPASS_ENV = ("DISPLAY", "SUDO_ASKPASS")


class ContainerRuntime(NamedTuple):
    # Value accepted by the env var / config key.
    name: str
    # Executable looked up on PATH and invoked for every container operation.
    binary: str
    # Human-readable name used in messages.
    display_name: str
    # Where to get it.
    install_url: str
    # How to start it once installed, as a clause that follows "then" or "To use it,".
    start_hint: str
    # Whether the host ports a removed container published can stay held for a few
    # seconds where the runtime runs in a VM (not on Linux): Finch's VM keeps
    # forwarding them.
    vm_forwards_ports_late: bool = False

    @property
    def install_hint(self):
        """How to get and start it, when it is the configured runtime."""
        return f"Install {self.display_name} ({self.install_url}), then {self.start_hint}"


RUNTIMES = {
    "docker": ContainerRuntime(
        name="docker",
        binary="docker",
        display_name="Docker",
        install_url="https://docs.docker.com/get-docker/",
        start_hint="start Docker Desktop, or the Docker daemon on Linux",
    ),
    # Finch (nerdctl on containerd) runs in a Lima VM on macOS and in WSL2 on
    # Windows, and on the host itself on Linux.
    "finch": ContainerRuntime(
        name="finch",
        binary="finch",
        display_name="Finch",
        install_url="https://runfinch.com/docs/getting-started/installation/",
        start_hint=(
            "start its VM with `finch vm start` (macOS, Windows). On Linux Finch runs "
            "as root, so the `finch` on PATH must run it with `sudo -E`: the "
            "environment carries the database password to the containers"
        ),
        vm_forwards_ports_late=True,
    ),
}


class UnsupportedRuntimeError(ValueError):
    pass


def container_runtime():
    """The configured :class:`ContainerRuntime`.

    Raises :class:`UnsupportedRuntimeError` for a value not in :data:`RUNTIMES`
    rather than silently falling back, so a typo is not mistaken for Docker.
    """
    name = os.environ.get(RUNTIME_ENV_VAR)
    if not name:
        config = load_config()
        # A valid but non-object amplify.local.json (e.g. a JSON array) has no keys.
        name = (
            config.get(RUNTIME_CONFIG_KEY)
            if isinstance(config, dict)
            else None
        )
    if not isinstance(name, str) or not name.strip():
        name = DEFAULT_RUNTIME
    key = name.strip().lower()
    try:
        return RUNTIMES[key]
    except KeyError:
        raise UnsupportedRuntimeError(
            f"Unsupported container runtime {name!r} (from {RUNTIME_ENV_VAR} or "
            f'"{RUNTIME_CONFIG_KEY}" in amplify.local.json). Supported: '
            f"{', '.join(sorted(RUNTIMES))}"
        )


def require_runtime(out):
    """Resolve the configured runtime up front, turning a bad value into a
    structured ``out.error`` (which raises ``LocalCommandExit``) instead of an
    :class:`UnsupportedRuntimeError` escaping mid-command. Call it first in
    every command that touches the runtime."""
    try:
        return container_runtime()
    except UnsupportedRuntimeError as e:
        out.error(
            RUNTIME_UNSUPPORTED,
            str(e),
            resolution=unsupported_runtime_resolution(),
        )


def unsupported_runtime_resolution():
    """The resolution for an :class:`UnsupportedRuntimeError`."""
    return (
        f"Unset {RUNTIME_ENV_VAR} / \"{RUNTIME_CONFIG_KEY}\" or set it to one of: "
        f"{', '.join(sorted(RUNTIMES))}"
    )


def runtime_cli():
    """Full path to put at argv[0] of a container command. Raises
    :class:`FileNotFoundError` when the runtime is not on PATH."""
    rt = container_runtime()
    path = runtime_path(rt)
    if path is None:
        raise not_found(rt.binary)
    return path


def runtime_command():
    """The runtime's command name, for messages that tell the user what to run."""
    return container_runtime().binary


def runtime_path(rt=None):
    """Full path to the executable of `rt` (default: the configured runtime), or
    None when it is not on PATH. Never one in the current folder
    (:func:`amplifygen3.path_lookup.find_on_path`)."""
    return find_on_path((rt or container_runtime()).binary)


# A line of `info` stderr that says why it failed: logrus-style `level=fatal`
# / `level=error` (Finch, nerdctl), `FATA[...]` / `ERRO[...]`, or one that starts
# with "Error" or "Fatal" (Docker).
_ERROR_LINE = re.compile(
    r"level=(?:fatal|error)\b|\b(?:FATA|ERRO)\[|^(?:error|fatal)\b", re.I
)


class InfoProbe(NamedTuple):
    """What asking a runtime `info` found."""

    installed: bool
    # When it is installed and does not answer: the stderr line of `info` that
    # says why (:data:`_ERROR_LINE`, else its first line), or why it could not run.
    reason: str = ""

    @property
    def answers(self):
        return self.installed and not self.reason


def probe_info(rt=None):
    """Ask `rt` (default: the configured runtime) `info`: an :class:`InfoProbe`.

    Only the configured runtime may prompt, as a `finch` that wraps `sudo` does for
    its password. Any other runtime gets no terminal, no stdin and no askpass route
    (:data:`_ASKPASS_ENV`), so it fails rather than ask on behalf of a runtime the
    user did not pick."""
    configured = container_runtime()
    rt = rt or configured
    detached = rt.name != configured.name
    cli = runtime_path(rt)
    if not cli:
        return InfoProbe(installed=False)
    no_prompt = (
        {
            "stdin": subprocess.DEVNULL,
            "start_new_session": True,
            "env": {
                k: v for k, v in os.environ.items() if k not in _ASKPASS_ENV
            },
        }
        if detached
        else {}
    )
    try:
        result = subprocess.run(
            [cli, "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=INFO_TIMEOUT_SECONDS,
            **no_prompt,
        )
    except subprocess.TimeoutExpired:
        return InfoProbe(
            True, f"it did not answer within {INFO_TIMEOUT_SECONDS} seconds"
        )
    except OSError as e:
        return InfoProbe(True, str(e))
    if result.returncode == 0:
        return InfoProbe(installed=True)
    lines = [
        line.strip()
        for line in (result.stderr or "").splitlines()
        if line.strip()
    ]
    if not lines:
        return InfoProbe(True, f"it exited with status {result.returncode}")
    # A runtime can warn before it says why it failed (Finch run without root on
    # Linux warns about its config file first), so quote the error line.
    failure = next(
        (line for line in lines if _ERROR_LINE.search(line)), lines[0]
    )
    return InfoProbe(True, failure)


def runtime_answers_info(rt=None):
    """Whether `rt` (default: the configured runtime) is on PATH and answers `info`
    (:func:`probe_info`)."""
    return probe_info(rt).answers


def runtime_name():
    """Display name of the configured runtime, for messages."""
    return container_runtime().display_name


def runtime_missing_message():
    return f"{runtime_name()} is not installed or not on PATH."


def runtime_not_running_message(reason):
    """The message for an installed runtime whose `info` failed with `reason`."""
    rt = container_runtime()
    return f"{rt.display_name} is installed but not running: `{rt.binary} info` failed: {reason}"


def _fail_not_installed(out, for_stack):
    out.error(
        RUNTIME_NOT_FOUND,
        runtime_missing_message(),
        resolution=runtime_missing_resolution()
        if for_stack
        else runtime_unavailable_resolution(),
    )


def require_runtime_installed(out, *, for_stack):
    """Fail with :data:`RUNTIME_NOT_FOUND` unless the configured runtime is on PATH.
    ``for_stack`` is True for a command that acts on the project's stack (see
    :func:`runtime_missing_resolution`), False for one that starts containers."""
    if not runtime_path():
        _fail_not_installed(out, for_stack)


def require_runtime_answers(
    out, *, for_stack, down_kind=RUNTIME_NOT_FOUND, data=None
):
    """Fail unless the configured runtime is on PATH and answers `info`, saying which
    of the two it is not.

    Not on PATH is :data:`RUNTIME_NOT_FOUND`. Not answering is `down_kind`: the kind
    the command reports when a runtime call fails, which scripts branch on, with
    `data` beside it. Either exits 253, the environment's code, whatever
    `down_kind` exits with for its other causes. ``for_stack`` is as for :func:`require_runtime_installed`. A
    command that acts on a stack calls it only once a runtime call failed and the
    runtime could not say why, or its stack does not read as running, so a stack
    that answers pays no probe."""
    probe = probe_info()
    if probe.answers:
        return
    if not probe.installed:
        _fail_not_installed(out, for_stack)
    rt = container_runtime()
    # `info` also fails for a running daemon this user cannot reach; the quoted
    # line says which.
    start = (
        f"To use {rt.display_name}, {rt.start_hint}. If it is running, check that "
        "this user can reach it"
    )
    out.error(
        down_kind,
        runtime_not_running_message(probe.reason),
        resolution=_with_other_runtime(start, for_stack=for_stack),
        data=data,
        exit_code=CONFIGURATION_ERROR_RC,
    )


def runtime_missing_resolution():
    """The resolution for `stop`, `logs`, `destroy` and `local db`, which act on the
    project's stack when the configured runtime is not on PATH. The stack runs on
    whichever runtime started it, so another runtime on PATH is offered only for a
    stack it started."""
    return _with_other_runtime(
        f"Install {runtime_name()} or ensure it's on PATH", for_stack=True
    )


def runtime_unavailable_resolution(base=None):
    """The resolution for a command that starts a container (`local run`, the
    deployed `db` commands) when the configured runtime is missing or does not answer
    `info`: ``base`` (default: its ``install_hint``), then another registered runtime
    to use instead."""
    return _with_other_runtime(
        base or container_runtime().install_hint, for_stack=False
    )


def _with_other_runtime(base, for_stack):
    """``base``, then another registered runtime: the switch to it when it is on
    PATH, with how to start it when its own `info` fails too (which can take up to
    :data:`INFO_TIMEOUT_SECONDS`), else where to get it. ``for_stack`` words the
    offer for a stack that may run on either one; it offers none to install."""
    current = container_runtime()
    others = [RUNTIMES[key] for key in sorted(RUNTIMES) if key != current.name]
    offers = []
    for rt in others:
        switch = _switch_to(rt)
        use = (
            f"if this project's stack runs on {rt.display_name}"
            if for_stack
            else "to use it instead"
        )
        if not runtime_path(rt):
            if not for_stack:
                offers.append(
                    f"Or install {rt.display_name} ({rt.install_url}) and re-run with {switch}"
                )
            continue
        if runtime_answers_info(rt):
            offers.append(
                f"{rt.display_name} is running: {use}, re-run with {switch}"
            )
        else:
            offers.append(
                f"{rt.display_name} is installed but `{rt.binary} info` failed: {use}, "
                f"{rt.start_hint}. Then re-run with {switch}"
            )
    return ". ".join([base.rstrip(".")] + offers)


def _switch_to(rt):
    """How to select `rt`. The env var is read before amplify.local.json
    (:func:`container_runtime`), so while it is set only the env var switches."""
    switch = f"{RUNTIME_ENV_VAR}={rt.name}"
    if os.environ.get(RUNTIME_ENV_VAR):
        return switch
    return f'{switch}, or set "{RUNTIME_CONFIG_KEY}": "{rt.name}" in amplify.local.json'


def ports_outlive_containers():
    """Whether a removed container's host ports can still look held for a few
    seconds (`ContainerRuntime.vm_forwards_ports_late`, where the runtime is in a VM)."""
    return (
        container_runtime().vm_forwards_ports_late
        and platform.system() != "Linux"
    )


def stale_port_hint(port):
    """How to free host `port` when the runtime may still reserve it for a removed
    container, as a sentence to append to a resolution; "" for a runtime that does
    not. Finch can keep a crashed or half-started container's port reservations
    (a `sleep` process that holds the port, and CNI rules) after the container is
    gone; only restarting where Finch runs clears them."""
    if container_runtime().name != "finch":
        return ""
    if platform.system() == "Linux":
        fix = (
            f"stop the 'sleep' process that 'sudo ss -ltnp sport = :{port}' names, "
            "or restart the machine"
        )
    else:
        fix = "restart the Finch VM ('finch vm stop', then 'finch vm start')"
    return (
        f" If no container publishes port {port} ('finch ps -a'), Finch is still "
        f"reserving it for a removed container: {fix}."
    )


def _help_runtime():
    """The runtime to name in help text. Unlike :func:`container_runtime` this
    never raises: rendering help must work even with a bad runtime value."""
    try:
        return container_runtime()
    except UnsupportedRuntimeError:
        return RUNTIMES[DEFAULT_RUNTIME]


def runtime_help(text):
    """Fill ``{runtime}`` (display name) and ``{runtime_cli}`` (executable) in
    help text. Plain replace, not str.format, so other braces pass through."""
    if not isinstance(text, str):
        return text
    rt = _help_runtime()
    return text.replace("{runtime_cli}", rt.binary).replace(
        "{runtime}", rt.display_name
    )


class RuntimeHelpMixin:
    """Render a command's DESCRIPTION and ARG_TABLE help with the configured
    runtime. Applied per instance (help and arg tables are built from the
    instance), so the runtime is resolved when the command runs, not at import.
    """

    def __init__(self, session, *args, **kwargs):
        super().__init__(session, *args, **kwargs)
        self.DESCRIPTION = runtime_help(self.DESCRIPTION)
        self.ARG_TABLE = [
            dict(arg, help_text=runtime_help(arg["help_text"]))
            if "help_text" in arg
            else arg
            for arg in self.ARG_TABLE
        ]
