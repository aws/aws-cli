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
"""Output engine for ``aws amplifygen3 local`` commands.

Dual-mode output: JSON for agents/pipes, human-friendly for a TTY, with
structured errors (kind/resolution) and next-step hints.

On an error this raises :class:`LocalCommandExit` rather than calling
``sys.exit``, so the failure rides through the awscli command envelope rather
than exiting the interpreter from inside a subcommand. The shared local
command base (:mod:`amplifygen3.local._base`) turns it into the exit code and
the telemetry outcome. The exit code is the error kind's
(:func:`amplifygen3.error_kinds.exit_code_for_kind`), from the AWS CLI's return
codes: 252 for a flag or argument, including a destructive command run without
``--yes`` where it cannot ask; 253 for the environment or configuration; 255
for anything else.

The global ``--output`` and ``--query`` apply as they do to every other
Amplify command (:mod:`amplifygen3.output`). A leaf passes its
``parsed_globals`` and session in, and then:

* without ``--output`` or ``--query``, JSON mode follows the TTY as before;
* ``--output json`` turns JSON mode on, on a terminal too, and prints what a
  pipe gets: the same documents and progress lines;
* ``--query``, or an ``--output`` other than ``json``, renders the result
  document (``success``, and ``db`` rows) through
  :func:`amplifygen3.output.write_structured`, so the query filters it and the
  format is the AWS CLI's. Progress lines and warnings then go to stderr, so
  stdout holds only that document. Errors always go to stderr as JSON.
"""

import argparse
import contextlib
import json
import sys
from typing import Any, Dict, List, Optional

import colorama

from awscli.customizations.amplifygen3 import dbexec_core
from awscli.customizations.amplifygen3.display import (
    HEADING_STYLE,
    SUCCESS_STYLE,
    StatusStyler,
)
from awscli.customizations.amplifygen3.error_category import CLI_ERROR
from awscli.customizations.amplifygen3.error_kinds import (
    category_for_kind,
    exit_code_for_kind,
)
from awscli.customizations.amplifygen3.exceptions import ReportedFailure
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK, CROSS_MARK
from awscli.customizations.amplifygen3.output import (
    data_lines,
    format_next_steps,
    json_next_steps,
    label,  # noqa: F401 (the local commands' label, now in the shared module)
    wants_structured_output,
    write_structured,
)


def _print_data(data: dict[str, Any], indent: str, file: Any = None):
    """Print ``data`` as aligned ``Label: value`` lines at ``indent``
    (:func:`amplifygen3.output.data_lines`, which ``user get`` shares)."""
    print("\n".join(data_lines(data, indent)), file=file)


#: The error kind of a destructive command run without ``--yes`` where it
#: cannot ask (:meth:`Output.confirm_destructive`).
CONFIRMATION_REQUIRED = "confirmation_required"


class LocalCommandExit(Exception):
    """Signals a non-zero exit from a local command.

    Carries the exit ``code`` the command would otherwise pass to ``sys.exit``
    (the error kind's, :func:`amplifygen3.error_kinds.exit_code_for_kind`),
    the ``kind`` and its telemetry ``category``. The shared local command base
    (:mod:`amplifygen3.local._base`) turns it into what
    ``AmplifyBaseCommand`` reports (:meth:`reported`), so the exit code is
    the process's and telemetry learns why.
    """

    def __init__(
        self,
        code: int,
        *,
        kind: Optional[str] = None,
        category: Optional[str] = None,
    ):
        super().__init__(f'local command exited with code {code}')
        self.code = code
        self.kind = kind
        self.category = category

    def reported(self):
        """The ``ReportedFailure`` for this exit.

        The output is already written, so it prints nothing more. The error
        is named ``Local/<kind>`` in telemetry, with the category its kind
        carries.
        """
        return ReportedFailure(
            self.code,
            reason=f'Local/{self.kind or "error"}',
            category=self.category or CLI_ERROR,
        )


class Output:
    def __init__(
        self,
        *,
        json_mode: Optional[bool] = None,
        defer_warnings: bool = False,
        parsed_globals: Any = None,
        session: Any = None,
        grouped: bool = False,
        colorize: bool = False,
    ):
        # Human mode only: the command lays its output out in groups (`local
        # run`), so a line outside a group starts at the groups' column (2), beside
        # their titles, rather than at column 0.
        self._top_indent = "  " if grouped else ""
        # The global --output and --query (see the module docstring).
        self._parsed_globals = parsed_globals
        self._session = session
        self.output = getattr(parsed_globals, "output", None)
        self.query = getattr(parsed_globals, "query", None)
        if json_mode is not None:
            self.json_mode = json_mode
        elif wants_structured_output(parsed_globals):
            self.json_mode = True
        else:
            self.json_mode = not sys.stdout.isatty()
        self._status = StatusStyler(
            getattr(parsed_globals, "color", "auto")
            if colorize and not self.json_mode
            else "off"
        )
        # The result document goes through the AWS CLI formatter: --query
        # filters it, or --output names a format other than json.
        self._formatted = self.json_mode and (
            self.query is not None or self.output not in (None, "json")
        )
        # A one-shot command (e.g. init) promises exactly one JSON document on
        # its stream. With defer_warnings, JSON-mode warnings are held and
        # attached to the final success/error/confirm payload as "warnings"
        # instead of being printed as their own line, so the output stays
        # parseable with a single json.loads. Streaming commands (run, reset)
        # keep the default of one line per event.
        self._defer_warnings = defer_warnings
        self._warnings: List[str] = []
        # Human mode only: inside a group (`info(..., style="group")`) lines print
        # as bullets under its title. Lines from `hold` until the next group starts
        # wait in `_held` for `release`.
        self._in_group = False
        self._holding = False
        self._held: List[Any] = []

    def _attach_warnings(self, payload: Dict[str, Any]):
        if self._warnings:
            payload["warnings"] = self._warnings
            self._warnings = []

    def _document(self, value: Any):
        """Print the command's result document on stdout (JSON mode)."""
        if not self._formatted:
            print(json.dumps(value, default=str))
            return
        # The AWS CLI's JSON encoder knows datetimes and bytes only; a payload
        # here may hold a Path or other value json.dumps(default=str) prints.
        value = json.loads(json.dumps(value, default=str))
        parsed_globals = self._parsed_globals
        if self._session is None and self.output is None:
            # --query alone resolves the format from the session's config;
            # with no session, it is the AWS CLI's default.
            parsed_globals = argparse.Namespace(
                output="json",
                query=self.query,
                color=getattr(parsed_globals, "color", "auto"),
            )
        sys.stdout.flush()
        write_structured(value, parsed_globals, session=self._session)
        sys.stdout.flush()

    def _event(self, payload: Dict[str, Any]):
        """Print one JSON-mode progress line: on stdout, or on stderr when the
        result document is formatted, so stdout holds only that document."""
        stream = sys.stderr if self._formatted else sys.stdout
        print(json.dumps(payload, default=str), file=stream)
        # Off a terminal stdout is block-buffered. A reader of the file sees each
        # event as it happens, and a process stopped by a signal, or a child that
        # shares the file (`local run`'s dev server), cannot take events still
        # buffered with it. A reader that has gone away fails a later write, as it
        # did before this flush, not this line.
        with contextlib.suppress(OSError, ValueError):
            stream.flush()

    def render_rows(self, rows: List[Dict[str, Any]], fmt: str):
        """Render ``db`` result rows (:func:`amplifygen3.db_commands_core._render_rows`).

        JSON rows are the result document, so ``--query`` and the ``--output``
        format apply to them; the human table is
        :func:`amplifygen3.dbexec_core.render_rows`'.
        """
        if fmt == "json" and self._formatted:
            self._document(rows)
            return
        dbexec_core.render_rows(rows, fmt)

    def success(
        self,
        message: str,
        data: Optional[Dict[str, Any]] = None,
        next_steps: Optional[List[str]] = None,
        *,
        show_message: bool = True,
        show_data: bool = True,
        mark: bool = True,
        footer: Optional[str] = None,
    ):
        """The command's result. ``show_message`` and ``show_data`` are for a
        caller that already said them in a terminal. ``mark=False`` prints the
        message without the check mark, for a heading that reports a state
        rather than an action that finished. JSON mode ignores all three.
        ``footer`` is text a terminal prints last, after the next steps, in a
        block of its own. In JSON mode it goes to stderr after the document,
        so stdout still holds only that document: an agent, which reads a
        command off a pipe and so gets JSON, still sees it."""
        if self.json_mode:
            payload: Dict[str, Any] = {"ok": True}
            if data:
                payload["data"] = data
            steps = json_next_steps(next_steps or [])
            if steps:
                payload["next_steps"] = steps
            self._attach_warnings(payload)
            self._document(payload)
            if footer:
                sys.stderr.write(footer)
                sys.stderr.flush()
        else:
            self.release()
            self._in_group = False
            if show_message:
                # The CLI's check mark, before the text, as the cloud
                # commands print "✓ App 'x' created".
                prefix = (
                    self._status.style(CHECK_MARK, SUCCESS_STYLE) + " "
                    if mark
                    else ""
                )
                print(f"{prefix}{message}", file=self._status.stream)
            if data and show_data:
                # Two spaces in from the message's first word, not from the
                # mark: "✓ Created x" puts its block at column 4.
                _print_data(data, "    " if mark and show_message else "  ")
            lines = format_next_steps(next_steps or [])
            if lines:
                print("")
                print("\n".join(lines))
            if footer:
                print("")
                print(footer, end="")

    def info(
        self,
        message: str,
        data: Optional[Dict[str, Any]] = None,
        *,
        show_data: bool = True,
        human: bool = True,
        json_event: bool = True,
        style: Optional[str] = None,
    ):
        """One progress line. JSON mode prints it as its own event, the message as
        ``info`` (as ``warn`` prints ``warning``) beside any ``data``, so a reader
        can tell a progress line from the command's result. The human-only
        options do not change it.

        Human mode: ``show_data=False`` leaves ``data`` out (a caller that shows
        it another way), ``human=False`` prints nothing, ``style="group"``
        starts a group (later lines print as bullets under ``message``) and
        ``style="done"`` prints a group's result. ``json_event=False`` is a
        human-only line: JSON mode prints nothing for it.
        """
        if self.json_mode:
            if not json_event:
                return
            payload: Dict[str, Any] = {"ok": True}
            if message:
                payload["info"] = message
            if data:
                payload["data"] = data
            self._event(payload)
            return
        if not human:
            return
        if style == "group":
            self._holding = False
        elif self._holding:
            self._held.append(
                (
                    self.info,
                    (message, data),
                    dict(
                        show_data=show_data, json_event=json_event, style=style
                    ),
                )
            )
            return
        if style == "group":
            self._in_group = False
            print("")
            heading = self._status.style(message, HEADING_STYLE)
            print(f"  {heading}", file=self._status.stream)
            self._in_group = True
            return
        done = style == "done"
        mark = self._status.style(CHECK_MARK, SUCCESS_STYLE) if done else "·"
        if self._in_group:
            print(f"    {mark} {message}", file=self._status.stream)
            pad = "      "
        else:
            # A line outside a group starts at column 0, as the command's result
            # does (or at the groups' column, for a grouped command): only what
            # belongs under a line is indented, two spaces in from its first word.
            top = self._top_indent
            print(
                f"{top}{mark} {message}" if done else f"{top}{message}",
                file=self._status.stream,
            )
            pad = top + ("    " if done else "  ")
        if data and show_data:
            _print_data(data, pad)

    def warn(self, message: str):
        if self.json_mode and self._defer_warnings:
            self._warnings.append(message)
        elif self.json_mode:
            self._event({"ok": True, "warning": message})
        elif self._holding:
            self._held.append((self.warn, (message,), {}))
        else:
            indent = "    " if self._in_group else ""
            label = self._status.style("Warning:", colorama.Fore.YELLOW)
            print(f"{indent}{label} {message}", file=self._status.stream)

    def hold(self):
        """Human mode: keep the lines printed from here until `stop_holding` (or
        the next group), for `release` to print in a later group they belong to."""
        if not self.json_mode:
            self._holding = True

    def stop_holding(self):
        """Print what follows again; the lines held so far wait for `release`."""
        self._holding = False

    def release(self):
        """Print the held lines, in the current group when there is one."""
        held, self._held, self._holding = self._held, [], False
        for fn, args, kwargs in held:
            fn(*args, **kwargs)

    def end_group(self):
        """Close the current group, so what follows prints at the top level."""
        self._in_group = False

    def error(
        self,
        kind: str,
        message: str,
        resolution: Optional[str] = None,
        data: Optional[Dict[str, Any]] = None,
        *,
        category: Optional[str] = None,
        exit_code: Optional[int] = None,
    ):
        """Emit a structured error and raise ``LocalCommandExit`` with the
        kind's exit code (:func:`amplifygen3.error_kinds.exit_code_for_kind`).

        ``data`` is for a command that failed after it made something a caller
        still needs (``local run`` whose migrations failed on a stack it left
        running): it rides beside the error as the payload's ``data``.

        ``category`` is who telemetry blames: by default the one ``kind``
        carries (:func:`amplifygen3.error_kinds.category_for_kind`), passed
        only by a call site whose kind covers more than one cause. It is not
        printed. ``exit_code`` is the same for the exit code: a call site that
        knows the cause better than its kind does passes it.
        """
        # Lines held for a later group still say what happened before the error.
        self.release()
        error_obj: Dict[str, str] = {"kind": kind, "message": message}
        if resolution:
            error_obj["resolution"] = resolution
        payload: Dict[str, Any] = {"ok": False, "error": error_obj}
        if data:
            payload["data"] = data
        # Progress lines go to stdout, which a pipe buffers, and the error to stderr,
        # which it does not: flush first, so a reader of both streams (`2>&1 | tail`)
        # sees the error after them rather than an "ok" line as the last word. A
        # reader that has gone away must not cost the error its exit code.
        with contextlib.suppress(OSError, ValueError):
            sys.stdout.flush()
        if self.json_mode:
            self._attach_warnings(payload)
            print(json.dumps(payload, default=str), file=sys.stderr)
        else:
            print(f"{CROSS_MARK} {message}", file=sys.stderr)
            if resolution:
                # "Hint:", the word the cloud commands' errors use for what to
                # do next (base.format_unstructured_error).
                print(f"  Hint: {resolution}", file=sys.stderr)
            if data:
                _print_data(data, "  ", file=sys.stderr)
        raise LocalCommandExit(
            exit_code or exit_code_for_kind(kind),
            kind=kind,
            category=category or category_for_kind(kind),
        )

    def confirm_destructive(
        self,
        *,
        yes: bool,
        command: str,
        description: str,
        declined: str,
        changes: Optional[List[str]] = None,
    ) -> bool:
        """Gate a destructive action on ``--yes``, as the cloud ``delete``
        commands do (:func:`amplifygen3.prompts.confirm_deletion`).

        * ``yes`` -- returns True.
        * On a terminal outside CI mode -- shows ``description`` and
          ``changes`` and asks y/N. Only ``y``/``yes`` confirms. Any other
          answer declines: ``declined`` becomes the command's result (exit 0,
          nothing changed, ``deleted: false`` in JSON), and this returns
          False, so the caller stops.
        * Where it cannot ask -- stdout is not a terminal, or CI mode is on,
          which an agent session sets even on a pty -- fails with
          ``confirmation_required`` (exit 252) naming ``command`` with
          ``--yes``; the error's ``data`` lists ``changes``.
        """
        if yes:
            return True
        if not self._can_prompt():
            self.error(
                CONFIRMATION_REQUIRED,
                f"Confirmation required: {description}",
                resolution=f"Run '{command} --yes' to confirm",
                data={"changes": changes} if changes else None,
            )
        if not self.json_mode:
            print(f"Warning: {description}")
            for c in changes or ():
                print(f"  • {c}")
        else:
            # --output on a terminal: the person at it still sees what they
            # are agreeing to, on stderr, so stdout holds only the result.
            print(f"Warning: {description}", file=sys.stderr)
            for c in changes or ():
                print(f"  • {c}", file=sys.stderr)
            sys.stderr.write("Continue? [y/N]: ")
            sys.stderr.flush()
        try:
            answer = input("" if self.json_mode else "Continue? [y/N]: ")
        except EOFError:
            answer = ""
        if answer.strip().lower() in ("y", "yes"):
            return True
        # Declining is a successful no-op, not an error, as for the cloud commands.
        if self.json_mode:
            self.success(
                declined, data={"deleted": False, "message": declined}
            )
        else:
            self.release()
            print(declined)
        return False

    @staticmethod
    def _can_prompt() -> bool:
        """Whether a y/N may be asked: stdout is a terminal and CI mode is off
        (:func:`amplifygen3.prompts.reject_prompt_in_ci`'s rule)."""
        # Imported here, as prompts.py does: app.utils loads the app package.
        from awscli.customizations.amplifygen3.app.utils import _is_ci_mode

        return sys.stdout.isatty() and not _is_ci_mode()
