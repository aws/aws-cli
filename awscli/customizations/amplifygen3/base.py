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
"""Base command class for all Amplify CLI commands.

Provides unified telemetry recording, error handling, and
KeyboardInterrupt handling so individual commands only need to
implement ``_execute(parsed_args, parsed_globals)``.
"""

import argparse
import io
import logging
import os
import shlex
import sys
from difflib import get_close_matches

from botocore.useragent import is_agentic_caller

from awscli.commands import help_requested
from awscli.customizations.amplifygen3.display import human_output
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ReportedFailure,
)
from awscli.customizations.amplifygen3.exit_codes import GENERAL_ERROR_RC
from awscli.customizations.amplifygen3.output import write_structured
from awscli.customizations.amplifygen3.telemetry.api_call_tracker import (
    ApiCallTracker,
)
from awscli.customizations.amplifygen3.telemetry.recorder import (
    TelemetryRecorder,
)
from awscli.customizations.commands import (
    BasicCommand,
    BasicDocHandler,
)
from awscli.customizations.exceptions import ParamValidationError
from awscli.errorhandler import VALID_ERROR_FORMATS
from awscli.formatter import CLI_OUTPUT_FORMATS, get_formatter

LOG = logging.getLogger(__name__)

#: Error formats that produce machine-readable output: the valid error
#: formats that the shared formatter registry can actually build.
#: Derived from both, rather than listed here, so a format added
#: upstream needs no change here and so we never hand
#: :func:`get_formatter` a name it would reject. What is left over,
#: ``enhanced`` (the default) and ``legacy``, means "render for a
#: human".
STRUCTURED_ERROR_FORMATS = frozenset(VALID_ERROR_FORMATS) & frozenset(
    CLI_OUTPUT_FORMATS
)


class _AmplifyDocHandler(BasicDocHandler):
    """Document an option's fixed set of values the way AWS CLI pages do.

    Standard pages list the possible values of an option as a bullet list
    under its description. ``BasicDocHandler`` does not, so an option that
    declares ``choices`` (or whose command lists them in ``DOC_CHOICES``,
    for a value validated by the command itself) would show them nowhere
    but in prose.
    """

    def doc_option(self, arg_name, help_command, **kwargs):
        super().doc_option(arg_name, help_command, **kwargs)
        argument = help_command.arg_table[arg_name]
        choices = argument.choices or getattr(
            help_command.obj, 'DOC_CHOICES', {}
        ).get(argument.name)
        if not choices:
            return
        doc = help_command.doc
        doc.style.indent()
        doc.style.start_ul()
        for choice in choices:
            doc.style.li(f'``{choice}``')
        doc.style.end_ul()
        doc.style.dedent()
        doc.style.new_paragraph()


class _SummaryDocHandler(_AmplifyDocHandler):
    """Render the ``Available Commands`` list with a one-line summary.

    The default handler prints each subcommand as a bare name, so a
    caller (an agent especially) has to open one help page per command
    to learn what it does. When the group supplies ``subcommand_summaries``,
    render ``name - summary`` in the terminal (``man``) output. Other
    targets keep the plain ``tocitem`` so the HTML reference's cross-links
    stay intact.
    """

    def doc_subitem(self, command_name, help_command, **kwargs):
        if not help_command.command_table:
            return
        doc = help_command.doc
        obj = help_command.obj
        summary = getattr(obj, 'subcommand_summaries', {}).get(command_name)
        if summary and doc.target == 'man':
            doc.style.li(f'{command_name} - {summary}')
            return
        # A nested group is written to ``<name>/index.rst``, not
        # ``<name>.rst``, so point the toctree entry at its index the way
        # ``ServiceDocumentEventHandler`` does. A bare name would leave
        # Sphinx with no document to link and drop the entry.
        subcommand = help_command.command_table[command_name]
        if getattr(subcommand, 'subcommand_table', {}):
            doc.style.tocitem(command_name, file_name=f'{command_name}/index')
        else:
            doc.style.tocitem(command_name)


class AmplifyGroupCommand(BasicCommand):
    """Base for Amplify subcommand groups: a bare group shows its help.

    Groups are pure containers, so ``_run_main`` runs only when no
    subcommand was given.

    A ``SUBCOMMANDS`` entry may carry two optional keys the base reads
    for help rendering: ``summary`` (a one-line description shown in the
    ``Available Commands`` list) and ``alias`` (``True`` to keep the
    entry dispatchable but leave it out of the help table, so redundant
    short forms do not clutter discovery or get their own reference
    pages). Both are ignored by dispatch, which reads only ``name`` and
    ``command_class``.
    """

    def _run_main(self, parsed_args, parsed_globals):
        # ``_display_help`` is the ``help`` token's own entry point, so
        # this matches ``aws <group> help``. RC 0: help was requested.
        if getattr(parsed_args, 'subcommand', None) is None:
            self._display_help(parsed_args, parsed_globals)
        return 0

    def __call__(self, args, parsed_globals):
        # The AWS CLI's own error for a subcommand the group does not have
        # ("Found invalid choice 'status'"), or for none at all ("too few
        # arguments"), names no valid one unless the typo is close to one, so
        # nothing says what the group offers. Say it here instead. An option
        # first, ``help`` or a known subcommand goes on as before.
        first = args[0] if args else None
        if first is None:
            if not help_requested(parsed_globals):
                raise ParamValidationError(self._subcommand_error(None))
        elif (
            not first.startswith('-')
            and first != 'help'
            and (first not in self.subcommand_table)
        ):
            raise ParamValidationError(self._subcommand_error(first))
        return super().__call__(args, parsed_globals)

    def _suggested_subcommands(self, given, visible):
        """The subcommands close to ``given``, as named in the list shown.

        A hidden alias is matched too (``nett`` is close to ``net``), but is
        suggested as the command it stands for (``network``): the list leaves
        the alias out, so naming it would point at a name shown nowhere. An
        alias and its command share a ``command_class``.
        """
        canonical = {}
        for entry in self.SUBCOMMANDS:
            if not entry.get('alias'):
                canonical.setdefault(entry['command_class'], entry['name'])
        alias_of = {
            entry['name']: canonical.get(entry['command_class'])
            for entry in self.SUBCOMMANDS
            if entry.get('alias')
        }
        suggested = []
        for name in get_close_matches(
            given, list(self.subcommand_table), cutoff=0.8
        ):
            name = alias_of.get(name, name)
            if name in visible and name not in suggested:
                suggested.append(name)
        return suggested

    def _subcommand_error(self, given):
        """The error for subcommand ``given`` (None: no subcommand), listing
        the group's subcommands as its help does: aliases left out, each with
        its summary."""
        command = 'aws ' + ' '.join(self.lineage_names)
        hidden = self.subcommand_aliases
        names = [name for name in self.subcommand_table if name not in hidden]
        summaries = self.subcommand_summaries
        if given is None:
            lines = [f"'{command}' needs a subcommand."]
        else:
            lines = [f"Found invalid choice '{given}' for '{command}'."]
            close = self._suggested_subcommands(given, names)
            if close:
                lines += ['', 'Maybe you meant:'] + [
                    f'  * {name}' for name in close
                ]
        width = max(len(name) for name in names) if names else 0
        lines += ['', 'Valid choices:']
        for name in names:
            summary = summaries.get(name)
            lines.append(
                f'  {name.ljust(width)}  {summary}' if summary else f'  {name}'
            )
        lines += ['', f"Run '{command} help' for more."]
        return '\n'.join(lines)

    @property
    def subcommand_summaries(self):
        """Map of subcommand name to its one-line help summary."""
        return {
            entry['name']: entry['summary']
            for entry in self.SUBCOMMANDS
            if entry.get('summary')
        }

    @property
    def subcommand_aliases(self):
        """Names kept dispatchable but left out of help and the reference."""
        return {
            entry['name'] for entry in self.SUBCOMMANDS if entry.get('alias')
        }

    def create_help_command(self):
        # Reuse the standard BasicHelp, but swap in the handler that renders
        # per-command summaries.
        help_command = super().create_help_command()
        help_command.EventHandlerClass = _SummaryDocHandler
        return help_command

    def create_help_command_table(self):
        # Leave the aliases out of the help table. Dispatch reads
        # ``subcommand_table``, so ``aws amplifygen3 ac ...`` still works,
        # but the help listing and the HTML reference generator
        # (doc/source/htmlgen) walk this table. With an alias in it, the
        # reference gets a second copy of every page of the aliased group.
        table = super().create_help_command_table()
        for name in self.subcommand_aliases:
            table.pop(name, None)
        return table


def _shell_word(value):
    """``value`` as one word to paste into a shell.

    Double quotes when they are enough, since SQL and other values often hold
    single quotes, which ``shlex.quote`` turns into ``'"'"'``.
    """
    quoted = shlex.quote(value)
    if quoted == value:
        return value
    if not set(value) & set('"$`\\!\n'):
        return f'"{value}"'
    return quoted


def flagged_positionals(arg_table, args):
    """The positional arguments ``args`` passes as options, such as ``--sql``.

    Returns ``(found, rest)``: ``found`` maps each such name to the value that
    followed it (``None`` when there was none), in the order given, and
    ``rest`` is ``args`` without those options and their values. Nothing is
    found for a name that is also an option of the command.
    """
    positional = {
        name
        for name, arg in arg_table.items()
        if getattr(arg, 'positional_arg', False)
    }
    options = {
        name
        for name, arg in arg_table.items()
        if not getattr(arg, 'positional_arg', False)
    }
    names = positional - options
    found, rest = {}, []
    index = 0
    while index < len(args):
        token = args[index]
        if token == '--':
            rest.extend(args[index:])
            break
        name, equals, value = (
            token[2:].partition('=')
            if token.startswith('--')
            else ('', '', '')
        )
        if name in names:
            if not equals:
                following = args[index + 1] if index + 1 < len(args) else None
                if following is not None and not following.startswith('--'):
                    value = following
                    index += 1
                else:
                    value = None
            found[name] = value
        else:
            rest.append(token)
        index += 1
    return found, rest


def flagged_positionals_message(lineage_names, arg_table, found, rest):
    """The error for positional arguments passed as options.

    The generic one only says the option is unknown, and suggests the
    option whose name is closest (``--psql`` for ``--sql``), which is not
    what the user meant. This says the value goes by position and shows the
    command with it there: the user's own command when that can be told,
    else the command's positional form.
    """
    positionals = [
        name
        for name, arg in arg_table.items()
        if getattr(arg, 'positional_arg', False)
    ]
    flags = [f'--{name}' for name in found]
    lines = [f"Unknown options: {', '.join(flags)}", '']
    for name in found:
        lines.append(
            f'--{name} is not an option: give the {name} by position, '
            f'without --{name}.'
        )
    command = ['aws', *lineage_names]
    if len(positionals) == 1 or all(name in found for name in positionals):
        words = [
            _shell_word(found[name])
            if found.get(name) is not None
            else f'<{name}>'
            for name in positionals
            if name in found
        ]
        example = command + words + [_shell_word(word) for word in rest]
        lines += ['', 'For example:', '  ' + ' '.join(example)]
    else:
        usage = command + [f'<{name}>' for name in positionals] + ['[options]']
        lines += ['', 'Usage:', '  ' + ' '.join(usage)]
    return '\n'.join(lines)


class AmplifyBaseCommand(BasicCommand):
    """Base class for Amplify leaf commands with built-in telemetry.

    Subclasses override :meth:`_execute` instead of ``_run_main``.
    The telemetry boilerplate (start recorder, catch exceptions,
    record metric) is handled once here.

    Class-level knobs:

    * ``INTERRUPT_EXIT_CODE`` — exit code on ``KeyboardInterrupt``.
      Default ``130`` (standard POSIX SIGINT convention: 128 + signal 2).
    * ``INTERRUPT_MESSAGE`` — message written to stderr on
      ``KeyboardInterrupt``. A trailing newline is appended
      automatically. Default ``'Cancelled.'``.
    """

    INTERRUPT_EXIT_CODE = 130
    INTERRUPT_MESSAGE = 'Cancelled.'

    #: Option name -> possible values, for an option whose value is
    #: validated by the command and so declares no argparse ``choices``.
    #: Used only to list the values in help.
    DOC_CHOICES = {}

    def create_help_command(self):
        help_command = super().create_help_command()
        help_command.EventHandlerClass = _AmplifyDocHandler
        return help_command

    def __call__(self, args, parsed_globals):
        # A positional argument passed as an option (``db query --sql "..."``)
        # would otherwise be reported as an unknown option with the closest
        # option name as a guess, which points the wrong way.
        found, rest = flagged_positionals(self.arg_table, args)
        if found:
            raise ParamValidationError(
                flagged_positionals_message(
                    self.lineage_names,
                    self.arg_table,
                    found,
                    rest,
                )
            )
        return super().__call__(args, parsed_globals)

    def _run_main(self, parsed_args, parsed_globals):
        # Everything the command prints, its errors included, is written
        # in a form the stdout and stderr encodings can show (see display).
        with human_output():
            return self._run_with_telemetry(parsed_args, parsed_globals)

    def _run_with_telemetry(self, parsed_args, parsed_globals):
        _enable_ci_for_agentic_caller()
        recorder = TelemetryRecorder()
        recorder.start(
            ' '.join(self.lineage_names), self._session, parsed_globals
        )
        tracker = ApiCallTracker()
        self._session.register('after-call', tracker.handler)
        exception = None
        exit_code = 0
        try:
            # Validated here, not on the wait path: --timeout only takes
            # effect with --follow / --watch, but a malformed value is a
            # locally-rejectable parameter and must fail at 252 even when
            # the flag that consumes it was omitted. Imported inside the
            # function because ci_wait imports this module at module scope.
            from awscli.customizations.amplifygen3.ci_wait import (
                validate_timeout_argument,
            )

            validate_timeout_argument(parsed_args)
            exit_code = self._execute(parsed_args, parsed_globals)
        except ReportedFailure as e:
            # The command already wrote its own failure output; raising only
            # hands telemetry the cause.
            exception = e
            exit_code = e.exit_code
        except AmplifyError as e:
            exception = e
            exit_code = (
                e.exit_code if e.exit_code is not None else GENERAL_ERROR_RC
            )
            write_amplify_error(e, parsed_globals, self._session)
        except KeyboardInterrupt as e:
            exception = e
            exit_code = self.INTERRUPT_EXIT_CODE
            safe_stderr_write(f'{self.INTERRUPT_MESSAGE}\n')
        except Exception as e:
            exception = e
            exit_code = GENERAL_ERROR_RC
            # Re-raise unexpected exceptions for visibility; telemetry is still recorded in the `finally`
            raise
        finally:
            # The region the command ran against: the user's configured one
            # (--region / env / profile), which is also the service's.
            region = self._session.get_config_variable('region')
            recorder.record(
                exit_code,
                exception,
                aws_region=region,
                api_calls=tracker.api_calls,
            )
        return exit_code

    def _execute(self, parsed_args, parsed_globals):
        """Implement the command's business logic.

        Returns ``0`` for success, or a state code (10-19, see
        :mod:`~awscli.customizations.amplifygen3.exit_codes`) for a
        resource still on its way. A failure must raise, never be
        returned, so telemetry can attribute it:

        * ``AmplifyError`` — caught, printed to stderr, and exits with
          the exception's own exit code (255 for an unclassified
          ``AmplifyError``).
        * ``ReportedFailure`` — for a command that already printed its
          own failure output; exits with its ``exit_code``.

        A returned failure code is recorded as a CLI error.
        """
        raise NotImplementedError("_execute")

    def _display_structured(self, data, parsed_globals, stream=None):
        """Write ``data`` as machine-readable output.

        The Amplify analogue of ``CLIOperationCaller._display_response``:
        passes ``self._session`` so format resolution can read the
        ``output`` config variable (``AWS_DEFAULT_OUTPUT`` or the
        profile's ``output``). Commands should use this instead of
        calling ``write_structured`` directly; module-level render
        helpers that have no ``self`` take a ``session`` argument and
        forward it.
        """
        write_structured(
            data, parsed_globals, session=self._session, stream=stream
        )


def _enable_ci_for_agentic_caller():
    """Default ``CI=true`` when an agentic caller drives an Amplify command.

    ``CI`` is this CLI's own headless switch, not just a hint for the
    tooling it shells out to. ``_is_ci_mode`` (``app/utils.py``) and
    ``is_headless`` (``prompts.py``) both read it, and between them
    they gate the confirmation prompts and interactive flows in ``app
    create``, ``app edit``, ``deploy`` and ``integration edit``;
    ``ci_wait`` reads it to cap how long a command blocks. An agent --
    rather than a human at a terminal -- has no one to answer those
    prompts, so they hang.

    Those readers consult :data:`os.environ`, so the value is set on the
    process rather than passed as ``env=`` on an individual
    ``subprocess.run``. Child processes inherit it and go
    non-interactive too (``npm install`` in ``framework.py``, ``git`` in
    ``git.py``), but that is a side effect, not the reason.

    An explicit ``CI`` value already present in the environment is left
    untouched so the user (or their CI system) stays in control.
    """
    if 'CI' in os.environ:
        return
    if is_agentic_caller():
        os.environ['CI'] = 'true'


def format_unstructured_error(payload, show_ids=False):
    """Render an error payload for a human.

    Takes the same payload as :func:`format_structured_error` and
    returns a string rather than writing, so the two renderings are
    symmetric and :func:`write_amplify_error` has a single write.

    Always starts with the message (the same as ``str(e)``). Envelope fields
    each add one line, only when present::

        App 'my-app' not found.
        Hint: Run 'aws amplifygen3 app list' to see your apps.
        This error may be transient; retrying the command may succeed.

    A command's ``notes`` (what it left behind) follow the hint, so the
    state is said before the retry advice that depends on it.

    Retry guidance is printed only when ``Retryable`` is explicitly
    ``True`` — ``False`` and absent (unknown) both stay silent, so we
    never invite a retry loop on a user-fixable error.

    ``DeploymentId`` and ``RequestId`` are printed only with
    ``show_ids`` (the error's own ``show_ids``, set by ``deploy``):
    the deployment ID first, the request ID last. With ``show_ids``, a
    request ID and no deployment ID means the call failed before a
    deployment was created, and the line says so::

        Environment with name 'staging' not found in app 'my-app'
        No deployment was created. Request ID: b197c2d5-...

    Which fields a surface shows is the renderer's decision; what the
    error carries is the payload's.
    """
    deployment_id = payload.get('DeploymentId') if show_ids else None
    request_id = payload.get('RequestId') if show_ids else None
    lines = []
    if deployment_id:
        lines.append(f'Deployment ID: {deployment_id}')
    lines.append(payload['Message'])
    hint = payload.get('Hint')
    if hint:
        lines.append(f'Hint: {hint}')
    lines.extend(payload.get('Notes') or ())
    if payload.get('Retryable') is True:
        lines.append(
            'This error may be transient; retrying the command may succeed.'
        )
    if request_id and deployment_id:
        lines.append(f'Request ID: {request_id}')
    elif request_id:
        lines.append(f'No deployment was created. Request ID: {request_id}')
    return '\n'.join(lines) + '\n'


def _error_code(error):
    """Machine-readable identifier for ``error``.

    Three tiers, most specific first:

    1. ``code`` — the granular catalog identifier, when a call site or
       the service supplies one. Nothing populates it for translated
       wire errors today; it is where a granular service error code
       would land.
    2. ``wire_code`` — the modeled exception name the service put on
       the wire (``Error.Code``), so machine consumers see the service
       contract, ``ValidationException``, not our class name.
    3. The exception class name, for errors that never came off the
       wire. Provisional, and deliberately confined to this function so
       there is a single place to change once a published error
       taxonomy exists.
    """
    return (
        getattr(error, 'code', None)
        or getattr(error, 'wire_code', None)
        or type(error).__name__
    )


def build_amplify_error_payload(error):
    """Build the machine-readable payload for an :class:`AmplifyError`.

    ``Code`` and ``Message`` mirror the shape every other AWS CLI
    error uses under ``--cli-error-format``, so one parser handles
    ``aws amplifygen3`` and ``aws s3api`` alike. The remaining fields
    are the Amplify error envelope and appear only when known:

    * ``Hint`` — the actionable next step, when we have one.
    * ``Notes`` — what the failed command left behind, when it says
      (``app create``).
    * ``Retryable`` — omitted entirely when retryability is unknown;
      emitting ``false`` there would assert something we cannot.
    * ``DeploymentId`` — the deployment the failure belongs to.
    * ``RequestId`` — the support correlation handle. In human output
      only with ``show_ids``; see :func:`format_unstructured_error`.

    ``Code`` and ``Message`` lead the payload, which is the order
    ``json`` renders. ``yaml``, ``text`` and ``table`` sort keys
    alphabetically in the shared formatter, so the column order there
    is not ours to pick.
    """
    payload = {'Code': _error_code(error), 'Message': str(error)}
    deployment_id = getattr(error, 'deployment_id', None)
    if deployment_id:
        payload['DeploymentId'] = deployment_id
    hint = getattr(error, 'hint', None)
    if hint:
        payload['Hint'] = hint
    notes = getattr(error, 'notes', None)
    if notes:
        payload['Notes'] = list(notes)
    retryable = getattr(error, 'retryable', None)
    if retryable is not None:
        payload['Retryable'] = retryable
    request_id = getattr(error, 'request_id', None)
    if request_id:
        payload['RequestId'] = request_id
    return payload


def _resolve_error_format(parsed_globals=None, session=None):
    """Resolve the effective ``--cli-error-format``.

    Mirrors the resolution order in :mod:`awscli.errorhandler`: the
    command line wins, then the ``cli_error_format`` config variable,
    then ``enhanced``.
    """
    error_format = getattr(parsed_globals, 'cli_error_format', None)
    if error_format:
        return error_format.lower()
    if session is not None:
        try:
            error_format = session.get_config_variable('cli_error_format')
        except (KeyError, AttributeError) as e:
            LOG.debug('Failed to get cli_error_format from config: %s', e)
        else:
            if error_format:
                return error_format.lower()
    return 'enhanced'


def format_structured_error(payload, error_format, parsed_globals=None):
    """Render an error payload in ``error_format``, machine-readable.

    Takes the same payload as :func:`format_unstructured_error` and
    returns a string, or ``None`` when the format cannot be rendered so
    the caller can fall back to the human rendering. An error path must
    never itself swallow the error, so a formatter failure returns
    ``None`` rather than propagating.

    Formatting into a buffer, rather than handing the formatter a live
    stderr, is what makes the fallback safe: a formatter that raised
    midway through would otherwise leave a partial payload on stderr
    and then be followed by the human rendering.
    """
    try:
        color = getattr(parsed_globals, 'color', 'auto')
        formatter = get_formatter(
            error_format, argparse.Namespace(query=None, color=color)
        )
        buffer = io.StringIO()
        formatter('error', payload, buffer)
        return buffer.getvalue()
    except Exception as e:
        LOG.debug('Failed to format structured error: %s', e, exc_info=True)
        return None


def write_amplify_error(error, parsed_globals=None, session=None):
    """Write ``error`` to stderr in the format the caller asked for.

    Builds the payload once and hands it to one of two formatters,
    which both return a string, so there is a single write and a single
    place where the fallback is decided.

    ``--cli-error-format json`` (or ``yaml``, ``text``, ``table``)
    yields the machine-readable rendering; every other value, including
    the ``enhanced`` default, yields the human one. This is the same
    split the rest of the CLI makes: ``--output`` governs successful
    output only, and errors are governed by their own flag.

    An unrecognised value warns before falling back, matching
    :mod:`awscli.errorhandler`. The command line is validated by the
    parser, but the ``cli_error_format`` config variable is not, so a
    typo there would otherwise be silently ignored.
    """
    payload = build_amplify_error_payload(error)
    error_format = _resolve_error_format(parsed_globals, session)
    if error_format not in VALID_ERROR_FORMATS:
        LOG.warning(
            "Invalid cli_error_format: '%s'. Using 'enhanced' format.",
            error_format,
        )
        error_format = 'enhanced'
    rendered = None
    if error_format in STRUCTURED_ERROR_FORMATS:
        rendered = format_structured_error(
            payload, error_format, parsed_globals
        )
    if rendered is None:
        rendered = format_unstructured_error(
            payload, show_ids=getattr(error, 'show_ids', False)
        )
    safe_stderr_write(rendered)


def safe_stderr_write(text):
    """Write ``text`` to stderr, swallowing any I/O failure.

    A closed stderr (e.g. ``aws ... 2>&-``) or a broken pipe
    (e.g. ``aws ... 2>&1 | head -n 0``) MUST NOT change the
    return code. The broad ``except Exception`` is
    intentional: any error class raised by the underlying stream
    write — ``OSError``, ``ValueError`` (closed file),
    ``BrokenPipeError`` (subclass of ``OSError``) — is absorbed
    so the runtime-error path can return the right RC unmodified.
    """
    try:
        sys.stderr.write(text)
    except Exception:
        pass
