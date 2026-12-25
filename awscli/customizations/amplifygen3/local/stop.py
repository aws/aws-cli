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
"""``aws amplifygen3 local stop`` -- stop the local development stack (data persists)."""

import subprocess
from pathlib import Path

from awscli.customizations.amplifygen3.local import _dev_server
from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.output import NextStep
from awscli.customizations.amplifygen3.local._config import (
    load_config,
    not_initialized_error,
)
from awscli.customizations.amplifygen3.local._shared import (
    await_port_release,
    container_exists,
    mailpit_container_name,
    port_free,
    recorded_ports,
    remove_config_check,
    remove_stack_network,
    restore_stack_network,
    removed_on_stop,
    save_stopped_logs,
    stack_container_name,
    stop_mailpit,
)
from awscli.customizations.amplifygen3.local._runtime import (
    require_runtime_answers,
    require_runtime_installed,
    RuntimeHelpMixin,
    runtime_cli,
    runtime_name,
)


__all__ = ['LocalStopCommand']


def _get_project_name():
    """Read project name from amplify.local.json."""
    config = load_config()
    # load_config returns raw json.load output; guard a non-object top level or
    # non-dict "project" so a malformed config yields the caller's structured
    # not_initialized error rather than a raw AttributeError/TypeError.
    project = config.get("project") if isinstance(config, dict) else None
    if not isinstance(project, dict) or not project.get("name"):
        return ""
    return project["name"]


def _remove_stopped_stack(out, project, config, removed=False):
    """Remove the stopped stack and Mailpit containers and then their network,
    keeping the stack's output for `local logs` and `local status`
    (`save_stopped_logs`), then wait for the recorded ports to be free. `removed`:
    an earlier `stop` already removed the stack container.

    A stopped stack then holds no network, so stopped projects do not use up the
    runtime's address pools (Docker's defaults hold about 30 networks). Where the
    runtime is in a VM that keeps a stopped container's host ports
    (`ports_outlive_containers`: Finch on macOS, over a minute; a removed one's are
    free at once), it also frees them. The data is in the named volume, `run`
    starts a new container and creates the network either way, and Mailpit keeps
    its mail only while it runs. When the output cannot be saved, the containers
    and the network stay.
    """
    container_name = stack_container_name(project)
    if not removed:
        reason = save_stopped_logs(container_name)
        if reason is not None:
            reason = f"its logs could not be saved: {reason}"
        else:
            subprocess.run(
                [runtime_cli(), "rm", "-f", container_name],
                capture_output=True,
            )
            if container_exists(container_name) is True:
                reason = f"{runtime_name()} left it in place"
        if reason is not None:
            out.warn(
                f"The stopped local backend container was not removed ({reason}), so "
                f"{runtime_name()} keeps its ports reserved until the next "
                "'aws amplifygen3 local run' or 'aws amplifygen3 local destroy'."
            )
            return
    subprocess.run(
        [runtime_cli(), "rm", "-f", mailpit_container_name(project)],
        capture_output=True,
    )
    remove_stack_network(project)
    await_port_release(out, recorded_ports(config), port_free)


#: The dev server states that need the user's attention, so they are warnings.
_FRONTEND_WARNINGS = (
    _dev_server.STATE_NOT_OURS,
    _dev_server.STATE_NOT_STOPPED,
    _dev_server.STATE_UNSUPPORTED,
)


def _stop_frontend(out):
    """End the frontend dev server `run` recorded for this project, and say what became of it.

    First, before anything that can fail or return early: the dev server is the
    customer's app talking to the stack, and it is the one `stop` can otherwise
    leave running with no sign of it. Nothing is said when none was recorded.
    """
    result = _dev_server.stop(Path.cwd())
    message = _dev_server.describe(result)
    if message is None:
        return result
    if result.state in _FRONTEND_WARNINGS:
        out.warn(message)
    else:
        out.info(
            message,
            data={"frontend": _dev_server.as_data(result)},
            show_data=False,
        )
    return result


def cmd_stop(args, out):
    """Stop the local development stack and the frontend dev server. Data persists."""
    project = _get_project_name()
    if not project:
        not_initialized_error(out)
        return
    frontend = _stop_frontend(out)

    # Guard docker up front so an absent binary yields a structured error rather
    # than a raw FileNotFoundError from the docker stop below.
    require_runtime_installed(out, for_stack=True)

    container_name = stack_container_name(project)
    # Finch stops a container only while its network is there (restore_stack_network).
    restore_stack_network(project)
    # Stop the Mailpit sidecar alongside the stack (best-effort; no-op if absent).
    stop_mailpit(project)
    # A config-check container a `local run` killed mid-check left behind.
    remove_config_check(project)

    result = subprocess.run(
        [runtime_cli(), "stop", container_name], capture_output=True, text=True
    )
    removed = result.returncode != 0
    if removed:
        exists = container_exists(container_name)
        if exists is None:
            # The runtime cannot list its containers either: say so when it does
            # not answer at all, rather than with its own words for that.
            require_runtime_answers(
                out, for_stack=True, down_kind="stop_failed"
            )
        if exists is not False:
            out.error(
                "stop_failed",
                result.stderr.strip()
                or f"{runtime_name()} could not stop {container_name}",
                resolution=(
                    "Run 'aws amplifygen3 local stop' again. If it still fails, restart "
                    f"{runtime_name()}, then run it again"
                ),
            )
        # An earlier `stop` removed it (`_remove_stopped_stack`): it is stopped.
        if removed_on_stop(container_name) is None:
            out.warn("The local backend is not running")
            return
    _remove_stopped_stack(out, project, load_config(), removed=removed)

    out.success(
        "Local backend stopped. Data persists.",
        data={
            "backend": {
                "container": container_name,
                "ports": recorded_ports(load_config()),
            },
            "frontend": _dev_server.as_data(frontend),
        },
        show_data=False,
        next_steps=[
            NextStep(
                "Start it again",
                "aws amplifygen3 local run",
                json_text="aws amplifygen3 local run  (restart)",
            ),
            NextStep(
                "Delete its data",
                "aws amplifygen3 local destroy",
                json_text="aws amplifygen3 local destroy  (wipe data)",
            ),
        ],
    )


class LocalStopCommand(RuntimeHelpMixin, LocalBaseCommand):
    NAME = 'stop'
    DESCRIPTION = (
        'Stop the local development stack and the frontend dev server that '
        '``aws amplifygen3 local run`` started, with everything the dev server '
        'spawned. It says which it stopped, the dev server by its process ID and '
        'port. Data persists in the named '
        '{runtime} volumes -- use ``aws amplifygen3 local run`` to restart, or '
        '``aws amplifygen3 local destroy`` to wipe it.'
    )
    ARG_TABLE = []

    REQUIRES_RUNTIME = True

    def _run(self, parsed_args, parsed_globals, out):
        cmd_stop(parsed_args, out)
