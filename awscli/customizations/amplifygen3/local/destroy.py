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
"""``aws amplifygen3 local destroy`` -- stop the local stack and wipe all data."""

import subprocess

from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.output import NextStep
from awscli.customizations.amplifygen3.local._config import load_config
from awscli.customizations.amplifygen3.local._shared import (
    await_port_release,
    config_check_name,
    container_exists,
    data_volume_name,
    forget_stopped_logs,
    mailpit_container_name,
    port_free,
    recorded_ports,
    remove_config_check,
    remove_mailpit,
    restore_stack_network,
    stack_container_name,
    volume_exists,
)
from awscli.customizations.amplifygen3.local._runtime import (
    ports_outlive_containers,
    require_runtime_answers,
    require_runtime_installed,
    runtime_cli,
    runtime_command,
    runtime_name,
)


__all__ = ['LocalDestroyCommand']


# What destroy removes, in the order it removes them, worded as the confirmation
# words it. Both the success line and a partial failure name these, so neither
# may leak an internal container or volume name.
BACKEND_CONTAINER = "the local backend container"
MAILPIT_CONTAINER = "the Mailpit container and its network"
CONFIG_CHECK_CONTAINER = "the configuration-check container and its network"
DATA_VOLUME = "the data volume (the database)"

REMOVAL_ORDER = (
    BACKEND_CONTAINER,
    MAILPIT_CONTAINER,
    CONFIG_CHECK_CONTAINER,
    DATA_VOLUME,
)


def _receipt(removed, failed_at=None):
    """What destroy got rid of, and what it left behind when it stopped early.

    ``failed_at`` is the step that failed: everything from it on is still there,
    because destroy returns at the first failure. Rides beside the success line
    and beside a ``destroy_failed`` error, so a destroy that only got partway
    says how much of the stack a caller still has rather than leaving it to
    guess. An object that was already gone is not claimed as removed.
    """
    data = {"removed": ", ".join(removed) if removed else "nothing"}
    if failed_at is not None:
        data["not_removed"] = ", ".join(
            REMOVAL_ORDER[REMOVAL_ORDER.index(failed_at) :]
        )
    return data


def cmd_destroy(args, out):
    """Stop the local stack and permanently delete all data."""
    config = load_config()
    # load_config returns raw json.load output; a non-object top level (e.g. a
    # list) or non-dict "project" must yield the structured error, not a raw
    # AttributeError/TypeError.
    project = config.get("project") if isinstance(config, dict) else None
    if not isinstance(project, dict) or not project.get("name"):
        out.error(
            "not_initialized",
            "No amplify.local.json found.",
            resolution="Run 'aws amplifygen3 local init --type fullstack', or 'aws amplifygen3 local run' for an app that already has amplify.jsonc",
        )
        return

    project = project["name"]
    container_name = stack_container_name(project)
    volume = data_volume_name(project)

    # Guard docker up front so an absent binary yields a structured error rather
    # than a raw FileNotFoundError from the docker calls below.
    require_runtime_installed(out, for_stack=True)

    # Confirmation gate: this permanently wipes local data, so require --yes
    # (or an interactive y/N, where a "no" exits 0 having changed nothing; see
    # Output.confirm_destructive).
    if not out.confirm_destructive(
        yes=getattr(args, "yes", False),
        command="aws amplifygen3 local destroy",
        description=f"This will permanently delete ALL local data for '{project}'.",
        declined=f"The local backend for '{project}' was not destroyed.",
        changes=[
            "Remove the local backend container",
            "Remove its data volume (the database)",
            "Remove the Mailpit container, with every email it caught",
            "Remove the network the backend and Mailpit containers share",
            "Remove the configuration-check container and network, if an interrupted "
            "'aws amplifygen3 local run' left them",
        ],
    ):
        return

    removed = []

    # A runtime that cannot list its containers may not answer at all, and then
    # nothing below can be removed: say so before trying.
    exists = container_exists(container_name)
    if exists is None:
        require_runtime_answers(
            out,
            for_stack=True,
            down_kind="destroy_failed",
            data=_receipt(removed, failed_at=BACKEND_CONTAINER),
        )

    # Force remove container (stop + rm). Finch removes one only while its network
    # is there (restore_stack_network), and can exit 0 when it did not.
    previous = exists is not False
    restore_stack_network(project)
    result = subprocess.run(
        [runtime_cli(), "rm", "-f", container_name],
        capture_output=True,
        text=True,
    )
    if container_exists(container_name) is True:
        reason = result.stderr.strip() or f"{runtime_name()} left it in place"
        out.error(
            "destroy_failed",
            f"Could not remove the local backend container {container_name}: {reason}",
            resolution=(
                "Run 'aws amplifygen3 local destroy --yes' again. If "
                f"'{runtime_command()} ps -a' still lists {container_name}, restart "
                f"{runtime_name()}, then run it again"
            ),
            data=_receipt(removed, failed_at=BACKEND_CONTAINER),
        )
        return
    forget_stopped_logs(container_name)
    if previous:
        removed.append(BACKEND_CONTAINER)

    # Remove the Mailpit sidecar and its shared network, and a config-check
    # container a `local run` killed mid-check left behind. Both removals are
    # best-effort and report nothing, so ask what is there before them: the
    # receipt claims only what this destroy found and got rid of.
    had_mailpit = container_exists(mailpit_container_name(project)) is True
    remove_mailpit(project)
    if had_mailpit:
        removed.append(MAILPIT_CONTAINER)
    had_config_check = container_exists(config_check_name(project)) is True
    remove_config_check(project)
    if had_config_check:
        removed.append(CONFIG_CHECK_CONTAINER)

    # Remove the data volume. A volume that is not there is already gone.
    result = subprocess.run(
        [runtime_cli(), "volume", "rm", volume], capture_output=True, text=True
    )
    if result.returncode == 0:
        removed.append(DATA_VOLUME)
    elif volume_exists(volume) is not False:
        out.error(
            "destroy_failed",
            f"Could not remove {DATA_VOLUME}: {result.stderr.strip()}",
            data=_receipt(removed, failed_at=DATA_VOLUME),
        )
        return

    # The next `local run` reuses the recorded ports: where the runtime releases a
    # removed container's ports late, it would see them held and move them.
    if previous and ports_outlive_containers():
        await_port_release(out, recorded_ports(config), port_free)

    out.success(
        "Local backend destroyed."
        if removed
        else "Nothing to destroy: no local backend exists on this app.",
        data=_receipt(removed),
        next_steps=[
            NextStep(
                "Start a fresh local backend",
                "aws amplifygen3 local run",
                json_text="aws amplifygen3 local run  (fresh start)",
            ),
        ],
    )


class LocalDestroyCommand(LocalBaseCommand):
    NAME = 'destroy'
    DESCRIPTION = (
        'Stop the local development stack and permanently delete ALL local data: '
        'the local backend container and its data volume (the database), the '
        'Mailpit mail-catcher '
        'container with every email it caught, the network the two containers '
        "share, and any configuration-check container and network an interrupted "
        '``aws amplifygen3 local run`` left behind. Project files '
        '(amplify.jsonc, amplify.local.json, migrations/, .secrets/) and '
        'downloaded images are kept. This is destructive: on a terminal it '
        'asks first, and answering no deletes nothing and exits 0. Where it '
        'cannot ask (not a terminal, or CI mode) it requires --yes; without '
        'it, it deletes nothing and fails with confirmation_required (exit '
        '252), listing what would be removed.'
    )
    ARG_TABLE = [
        {
            'name': 'yes',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Skip the confirmation prompt and destroy the local stack '
                'immediately. Required when the command runs without a '
                'terminal, where there is no prompt to answer.'
            ),
        },
    ]

    REQUIRES_RUNTIME = True

    def _run(self, parsed_args, parsed_globals, out):
        cmd_destroy(parsed_args, out)
