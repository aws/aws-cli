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
"""``aws amplifygen3 local status`` -- show current local project state.

Local state only. Remote / cloud backend state is the domain of the endpoint-backed ``aws amplifygen3`` commands.
"""

from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.local._config import (
    LOCAL_PUBLISHABLE_KEY,
    STACK_RESTART_STEPS,
    access_next_steps,
    load_config,
    not_initialized_error,
)
from awscli.customizations.amplifygen3.local._health import (
    UNHEALTHY,
    UNREACHABLE,
    check_local_health,
)
from awscli.customizations.amplifygen3.local._shared import (
    MAIL_NOT_RUNNING,
    MAIL_RESTART_STEPS,
    MAIL_RUNNING,
    PAUSED_STATE,
    mail_status,
    removed_on_stop,
    stack_container_name,
)
from awscli.customizations.amplifygen3.local._shared import (
    container_status as read_container_status,
)
from awscli.customizations.amplifygen3.output import NextStep, json_only

__all__ = ['LocalStatusCommand']

# No container (or no runtime to ask).
NOT_RUNNING = "not running"
# A terminal shows the container state as a word, "Running" or "Stopped". A
# stopped stack's container has exited; any other state is its own word,
# capitalized.
_STATE_WORDS = {"exited": "Stopped"}


def state_word(state):
    """The container state as ``local status`` shows it in a terminal."""
    return _STATE_WORDS.get(state, state[:1].upper() + state[1:])


def cmd_status(args, out):
    config = load_config()
    # load_config returns raw json.load output; a non-object top level (e.g. a
    # list) or non-dict "project" must yield the structured error, not a raw
    # AttributeError/TypeError.
    project = config.get("project") if isinstance(config, dict) else None
    if not isinstance(project, dict) or not project.get("name"):
        not_initialized_error(out)
        return

    project = project["name"]
    # Guard the shape: a malformed "local" (e.g. a string/list) would otherwise
    # make the later local.get(...) raise a raw AttributeError. .get(default)
    # only covers an absent key, not a non-dict value. Matches reset.py /
    # _config.resolve_local_endpoint.
    local = config.get("local")
    if not isinstance(local, dict):
        local = {}

    # Local container state.
    container_name = stack_container_name(project)
    container_status = read_container_status(container_name)
    if container_status is None:
        container_status = (
            "exited" if removed_on_stop(container_name) else NOT_RUNNING
        )

    data = {"project": project, "local": container_status}
    if local.get("endpoint"):
        data["endpoint"] = local["endpoint"]
        data["publishable_key"] = LOCAL_PUBLISHABLE_KEY
    if local.get("db_url"):
        data["db_url"] = local["db_url"]
    if local.get("gui_url"):
        data["gui_url"] = local["gui_url"]

    # Per-subsystem health. A "running" container only means the process is up --
    # the gateway, db, and auth sidecar can each be down
    # independently, so probe them and report each. Skip the probes when the
    # container isn't running to avoid pointless per-service timeouts.
    if container_status == "running":
        gateway_port = local.get("port", 3000)
        db_port = local.get("db_port", 5432)
        data["services"] = check_local_health(gateway_port, db_port)
    else:
        data["services"] = "not running"
    # The mail catcher that captures local auth email (`run` starts it beside the stack).
    data["mail"] = mail_status(project)

    # Point at the obvious next command for the state we found: start the
    # stack when it is down, read its logs when a subsystem is unhealthy.
    if container_status == PAUSED_STATE:
        # It counts as running, so `local run` would keep it as it is.
        out.warn(
            "The local backend container is paused, so it does not answer until it restarts."
        )
        next_steps = STACK_RESTART_STEPS
    elif container_status != "running":
        next_steps = [
            NextStep("Start the local backend", "aws amplifygen3 local run"),
        ]
    elif any(
        label in (UNHEALTHY, UNREACHABLE)
        for label in data["services"].values()
    ):
        # Its logs say why; `local run` alone would keep it as it is.
        next_steps = [
            NextStep(
                "Read its output to see why", "aws amplifygen3 local logs"
            ),
        ] + STACK_RESTART_STEPS
    else:
        # Healthy: nothing to do next, so a terminal prints no Next section;
        # JSON keeps how to call the Data API by hand (anon and
        # service_role). Both say how to bring back a mail catcher that is not
        # running.
        next_steps = (
            list(map(json_only, access_next_steps(data["endpoint"])))
            if data.get("endpoint")
            else []
        )
        if data["mail"]["status"] == MAIL_NOT_RUNNING:
            next_steps += MAIL_RESTART_STEPS

    # The heading says the status in a word. No check mark: it reports a state,
    # and a check beside a stopped stack reads as "all good". JSON keeps `data`
    # as it is.
    out.success(
        f"Status: {state_word(container_status)}",
        data=data if out.json_mode else readable_status(data),
        next_steps=next_steps,
        mark=False,
    )


def readable_status(data):
    """`data` with its `services` and `mail` objects as one line each, for a
    terminal; JSON keeps the objects."""
    view = dict(data)
    services = view.get("services")
    if isinstance(services, dict):
        view["services"] = ", ".join(
            f"{name} {state}" for name, state in services.items()
        )
    mail = view.get("mail")
    if isinstance(mail, dict):
        if mail.get("status") == MAIL_RUNNING:
            view["mail"] = (
                f"running ({mail['ui']})" if mail.get("ui") else "running"
            )
        else:
            line = str(mail.get("status", MAIL_NOT_RUNNING))
            if mail.get("reason"):
                line += f" ({mail['reason']})"
            if mail.get("required_by"):
                line += f"; needed by {', '.join(mail['required_by'])}"
            view["mail"] = line
    return view


class LocalStatusCommand(LocalBaseCommand):
    NAME = 'status'
    DESCRIPTION = (
        "Show the current local app state: the local backend's name (the app's "
        "name and a hash of this checkout's path), the local "
        'container status, the recorded endpoint, database URL and local console '
        'URL, and a '
        'per-subsystem health report (gateway, db, auth) '
        'when the container is running, plus whether the Mailpit mail catcher that '
        'captures local auth email is running: its web UI URL when it is, and when it '
        'is not, the backend.auth settings that sign-up or sign-in needs it for.'
    )
    ARG_TABLE = []

    REQUIRES_RUNTIME = True

    def _run(self, parsed_args, parsed_globals, out):
        cmd_status(parsed_args, out)
