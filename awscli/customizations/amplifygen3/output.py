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
"""Structured (machine-readable) output for Amplify commands.

Amplify commands are ``BasicCommand`` subclasses, so they never reach
``CLIOperationCaller._display_response`` -- the method that renders a
response for generated ``aws <service> <operation>`` commands, and the
reason those commands honor ``--query`` and ``--output``. A command that
hand-rolls ``json.dumps`` to stdout still *accepts* ``--query``, compiles
it (``awscli.customizations.globalargs._resolve_query``), and then
silently drops it.

:func:`write_structured` is the Amplify counterpart of
``_display_response`` and deliberately mirrors it: resolve the output
format, build a formatter with :func:`awscli.formatter.get_formatter`,
and write the payload. Everything else is the shared formatter's job --
``awscli.formatter.Formatter`` applies ``--query`` and strips
``ResponseMetadata`` for every format, so this module does not
reimplement either. That is what makes ``--output
json|text|table|yaml|yaml-stream|off`` and ``--query`` behave here
exactly as they do for any other AWS CLI command.

Resolving ``--output`` walks the same chain the generated commands walk:
the explicit flag, then the ``output`` config variable
(``AWS_DEFAULT_OUTPUT`` or the profile's ``output``), then a JSON
default. Reading that config variable needs a session, which is why
:func:`write_structured` requires one.

There are two ways to reach it, and which one applies is mechanical:

* Code with ``self`` -- every command method -- calls
  ``AmplifyBaseCommand._display_structured``, which supplies
  ``self._session``. This mirrors how ``CLIOperationCaller`` works for
  generated commands: the session lives on the object and
  ``_display_response`` reads it from ``self``, rather than every call
  site passing it along.

* Code without ``self`` -- render helpers that are module-level
  functions -- takes ``session`` as an explicit parameter and calls
  :func:`write_structured`. Callers are always command methods, so the
  argument is ``self._session``.

A module-level helper calling :func:`write_structured` is therefore
expected; a command method doing so is not, and should use
``_display_structured`` instead.

The one piece with no shared equivalent is
:func:`wants_structured_output`. Generated service commands have a single
rendering and always run it through a formatter; Amplify commands also
have a human-readable table/detail view, so they need a gate to choose
between the two.
"""

import argparse
import contextlib
import sys

from awscli.compat import get_stdout_text_writer
from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.display import strict
from awscli.formatter import get_formatter

#: Output format used when neither ``--output`` nor the ``output`` config
#: variable is set. Matches the terminal ``ConstantProvider(value='json')``
#: in ``clidriver.CLIDriver._construct_cli_output_chain`` so that
#: ``amplifygen3 app get --query App.AppName`` prints a JSON scalar.
DEFAULT_OUTPUT_FORMAT = 'json'


#: The botocore transport envelope (request id, HTTP status, retry
#: counts). Not part of any service contract, so it never belongs
#: in structured output.
RESPONSE_METADATA_KEY = 'ResponseMetadata'


def plural(count, singular, plural_form=None):
    """``count`` and the word for it: ``1 migration``, ``3 migrations``.

    For human-readable messages, in place of a ``word(s)`` count. ``plural_form``
    is for a word that does not take an ``s`` (``schema``/``schemas`` does;
    ``directory``/``directories`` does not).
    """
    word = singular if count == 1 else (plural_form or f'{singular}s')
    return f'{count} {word}'


class NextStep(str):
    """A suggested next command: what it is for, and the command to run.

    It is a ``str`` so a JSON ``next_steps`` list carries it as text: the
    command, or ``json_text`` when given (the text that list carried before
    a terminal printed steps with :func:`format_next_steps`). A step with no
    ``why`` and no ``command`` is ``json_text`` alone: JSON keeps it, and a
    terminal leaves it out (:func:`json_only`). ``in_json=False`` is the
    other way round: a terminal prints it, and :func:`json_next_steps`
    leaves it out, so JSON stays what it was.
    """

    def __new__(cls, why, command, json_text=None, in_json=True):
        step = super().__new__(
            cls, command if json_text is None else json_text
        )
        step.why = why
        step.command = command
        step.in_json = in_json
        return step


#: Where an app is set up (``create``, ``local init`` and a ``deploy`` that
#: creates the app) the CLI names the agent skill, so an agent that skipped
#: installing it hears about it from the CLI it is running. It prints after
#: the next steps, not among them: the skill is a one-time setup tip, not a
#: step of the command, and not everyone uses an agent.
AGENT_SKILL_TIP = (
    'Using an AI coding agent? Install the Amplify Gen 3 skill so the agent '
    'knows the Gen 3 commands and config'
)
#: The AWS CLI's own install command (``aws agent-toolkit``, AWS CLI v2
#: 2.35.0 and later).
AGENT_SKILL_INSTALL = 'aws agent-toolkit add-skill --skill-name aws-amplify'


def agent_skill_tip(indent='  '):
    """The agent skill tip as text: what it is for, then the command to run
    on the line under it, ``indent`` in."""
    return f'{AGENT_SKILL_TIP}:\n{indent}{AGENT_SKILL_INSTALL}\n'


def json_only(step):
    """``step`` kept in JSON ``next_steps`` with the same text, and left out
    of a terminal's ``Next:`` section."""
    return NextStep(None, None, json_text=str(step))


def json_next_steps(steps):
    """The ``next_steps`` a JSON result carries: ``steps`` without the ones
    only a terminal prints (``NextStep(..., in_json=False)``)."""
    return [step for step in steps if getattr(step, 'in_json', True)]


def format_next_steps(steps, indent='  '):
    """The lines of a terminal's ``Next:`` section for ``steps``.

    Each step says what it is for on its own line, ending in a colon, with
    its command on the line under it, indented, so the command can be
    copied and run as it is. A ``#`` after a command is not a comment in an
    interactive zsh, and a ``(note)`` after one fails in every shell. A
    plain string prints as it is. No lines at all when no step prints (every
    one is :func:`json_only`), so there is no empty ``Next:``.
    """
    lines = []
    for step in steps:
        if not isinstance(step, NextStep):
            lines.append(f'{indent}{step}')
        elif step.why is not None:
            lines.append(f'{indent}{step.why}:')
            lines.append(f'{indent}  {step.command}')
    return ['Next:'] + lines if lines else []


def next_steps_text(steps):
    """:func:`format_next_steps` as text, every line ending in a newline."""
    return ''.join(f'{line}\n' for line in format_next_steps(steps))


def strip_response_metadata(response):
    """Return a shallow copy of ``response`` without ``ResponseMetadata``.

    ``awscli.formatter.Formatter._remove_request_id`` already drops the
    key from the *top level* of whatever it is handed, which covers the
    common case of a payload that is itself a service response. It cannot
    reach a response nested under a key, so a payload shaped like
    ``{'integration': service_response, ...}`` has to strip the inner
    response itself -- otherwise botocore's request id leaks into
    ``--output json`` and ``--query`` results.

    A copy is returned so the caller's response dict is left intact
    (callers commonly go on reading other fields from it). ``None`` is
    tolerated and yields an empty dict.
    """
    payload = dict(response or {})
    payload.pop(RESPONSE_METADATA_KEY, None)
    return payload


def has_query(parsed_globals):
    """Return True if the user supplied a ``--query`` expression.

    By the time a command runs the value is a compiled JMESPath
    expression rather than the raw string (see
    ``globalargs._resolve_query``).
    """
    return getattr(parsed_globals, 'query', None) is not None


def has_explicit_output(parsed_globals):
    """Return True if the user passed ``--output`` on the command line.

    Deliberately narrower than :func:`resolve_output_format`, which also
    consults the ``output`` config variable and a default. Only the flag
    counts as a request for machine-readable output; see
    :func:`wants_structured_output`.
    """
    return getattr(parsed_globals, 'output', None) is not None


def wants_structured_output(parsed_globals):
    """Return True if output should be machine-readable rather than human.

    True when the user passed any ``--output`` format, and for any
    ``--query``, since a JMESPath expression only has meaning against
    the structured payload. Commands use this to pick between
    :func:`write_structured` and their hand-formatted detail/table view,
    and to suppress progress chatter and success banners that would
    corrupt a scripted read.

    Every format ``awscli.formatter`` supports routes here, not just
    ``json``. ``--output table`` and ``--output yaml`` are requests for a
    particular rendering of the payload, and ``--output off`` is a
    request for silence; recognizing only ``json`` would leave the rest
    of them dead, silently falling through to the human view while the
    user's chosen format was ignored.

    Keyed on the *presence of the flag*, not on the format
    :func:`resolve_output_format` settles on. The AWS CLI defaults
    ``output`` to ``json`` when nothing is configured, so gating on the
    resolved value would send every command down the structured path and
    make the human-readable view unreachable.

    One consequence of that: the ``output`` config variable does not by
    itself select machine-readable output. ``amplifygen3 app list`` with
    ``output = yaml`` configured and no flags still prints the human
    table, whereas adding ``--query`` renders it as YAML. That asymmetry
    is the price of having a human-readable view at all -- a command with
    only one rendering, like any generated service command, never has to
    make this choice.
    """
    return has_explicit_output(parsed_globals) or has_query(parsed_globals)


def progress_to_stderr(parsed_globals):
    """A context in which, under ``--output`` / ``--query``, what a person
    reads (prompts, progress, waits) goes to stderr, so the one document
    the command writes after it is all stdout carries. ``deploy`` does
    this for its whole run. Without either flag it changes nothing.

    Write the document after leaving the context: inside it, stdout is
    stderr.
    """
    if wants_structured_output(parsed_globals):
        return contextlib.redirect_stdout(sys.stderr)
    return contextlib.nullcontext()


def resolve_output_format(parsed_globals, session):
    """Return the output format to render in.

    Resolution order is the one ``CLIOperationCaller._display_response``
    uses: the explicit ``--output`` flag, then the ``output`` config
    variable (which covers ``AWS_DEFAULT_OUTPUT`` and the profile's
    ``output`` setting), then :data:`DEFAULT_OUTPUT_FORMAT` -- which is
    only reached when the session itself resolves ``output`` to ``None``.
    """
    output = getattr(parsed_globals, 'output', None)
    if output is None:
        output = session.get_config_variable('output')
    if output is None:
        output = DEFAULT_OUTPUT_FORMAT
    return output


def _formatter_args(parsed_globals):
    """Return the args object the ``awscli.formatter`` factories read.

    The formatters read exactly two attributes: ``query`` (all of them,
    via ``Formatter._apply_query_if_needed``) and ``color``
    (``TableFormatter.__init__``). Naming them here keeps that contract
    explicit instead of handing the formatter the whole namespace;
    ``awscli.errorhandler`` builds the same two-field namespace.

    ``query`` is passed through untouched -- the formatter is what
    applies it.
    """
    return argparse.Namespace(
        query=getattr(parsed_globals, 'query', None),
        color=getattr(parsed_globals, 'color', 'auto'),
    )


def write_structured(
    data, parsed_globals, *, session, stream=None, command_name='amplifygen3'
):
    """Write ``data`` as machine-readable output on ``stream``.

    ``data`` is any JSON-serializable structure. ``command_name`` is used
    by ``--output table`` as the table title. ``session`` supplies the
    ``output`` config variable during format resolution (see
    :func:`resolve_output_format`); ``AmplifyBaseCommand._display_structured``
    fills it in for commands.

    ``--query`` is applied by the formatter, not here -- applying it in
    both places would run the second search against the *result* of the
    first.
    """
    if stream is None:
        stream = get_stdout_text_writer()
    # A document is data, so it is never rewritten for the encoding.
    stream = strict(stream)
    output_format = resolve_output_format(parsed_globals, session)
    formatter = get_formatter(output_format, _formatter_args(parsed_globals))
    formatter(command_name, data, stream)


#: Words a human-readable label spells in capitals (or another fixed way), as
#: the rest of the CLI does in its labels and messages.
_LABEL_WORDS = {
    'api': 'API',
    'db': 'DB',
    'dir': 'directory',
    'filename': 'file name',
    'gui': 'GUI',
    'http': 'HTTP',
    'id': 'ID',
    'jwt': 'JWT',
    'sdk': 'SDK',
    'sql': 'SQL',
    'ui': 'UI',
    'uri': 'URI',
    'url': 'URL',
}

#: Whole keys whose label is not their words: `local status`'s ``local`` is the
#: state of the local backend container, and its ``gui_url`` the local console,
#: the name that browser UI shows for itself.
_KEY_LABELS = {
    'expiresAt': 'Expires at',
    'gui_url': 'Local console',
    'local': 'Local backend',
    'sslmode': 'SSL mode',
}


def label(key):
    """The human-readable label for a result key, in the sentence case the
    CLI's labels use (``App:``, ``Production branch:``): ``client_sdk`` is
    ``Client SDK``, ``migrations_error`` ``Migrations error``.

    Only a snake_case key is rewritten. One a caller already spelled for
    people (``EmailVerified``), or that names something verbatim
    (``AMPLIFY_BACKEND_URL``, ``local.endpoint``), prints as given.
    Structured output keeps every key as it is.
    """
    text = str(key)
    if text in _KEY_LABELS:
        return _KEY_LABELS[text]
    if not text or text != text.lower() or not text.replace('_', '').isalnum():
        return text
    words = ' '.join(_LABEL_WORDS.get(w, w) for w in text.split('_') if w)
    return words[:1].upper() + words[1:]


def data_lines(data, indent=''):
    """``data`` as human-readable ``Label: value`` lines at ``indent``, every
    value in one column, one space after the longest label, so a reader
    finds a value without reading each line. A value of several lines (a
    database error's ``LINE`` and ``HINT``) continues in that column; its
    trailing newline adds no line, and a CRLF ends a line as LF does. A list
    (``db report``'s files) prints one item per line the same way, as
    ``deployment get`` lists migrations, and an empty one as ``-``, the
    CLI's empty value.
    """
    labels = {k: f'{label(k)}:' for k in data}
    width = max((len(text) for text in labels.values()), default=0)
    lines = []
    for k, v in data.items():
        if isinstance(v, (list, tuple)):
            v = '\n'.join(str(item) for item in v) or '-'
        first, *rest = str(v).splitlines() or ['']
        lines.append(f'{indent}{labels[k]:<{width}} {first}')
        lines.extend(f'{indent}{"":<{width}} {line}' for line in rest)
    return lines


def table_lines(headers, rows, *, indent=''):
    """``headers`` and ``rows`` as aligned table lines, without newlines.

    The one table format of the human views, the one ``access-control
    list`` introduced. Defaults, which every command gets unless it
    passes an option:

    * the caller's ``headers`` are printed as given, in upper case by
      convention, in the first line; there is no separator row;
    * columns appear in the order given, left-aligned, each as wide as its
      widest header or cell, so no cell is truncated or wrapped;
    * columns are two spaces apart and trailing blanks are stripped;
    * ``rows`` are tuples of strings, one cell per header; an empty
      ``rows`` gives the header line only (a caller that wants a sentence
      such as ``No environments have access control enabled.`` writes it
      instead of calling this);
    * ``indent`` (default ``''``) is written before every line.

    Options are keyword-only and :func:`write_table` forwards them, so a
    command that needs to differ for a reason (a column order, an
    alignment, a width limit, an empty-state message, a row formatter)
    gets a new option here with its current behaviour as the default,
    not a copy of this renderer. None exists yet because no command needs
    one.
    """
    widths = [
        max(len(headers[i]), max((len(r[i]) for r in rows), default=0))
        for i in range(len(headers))
    ]
    return [
        (
            indent
            + '  '.join(
                str(cells[i]).ljust(widths[i]) for i in range(len(headers))
            )
        ).rstrip()
        for cells in (headers, *rows)
    ]


def write_table(out, headers, rows, **options):
    """Write :func:`table_lines` to ``out``, one line each.

    ``options`` are the keyword options of :func:`table_lines`.
    """
    for line in table_lines(headers, rows, **options):
        out.write(line + '\n')


# ---------------------------------------------------------------------
# Creation and update times
# ---------------------------------------------------------------------

#: Table column headers for a creation and an update time.
CREATED_HEADER = 'CREATED AT'
UPDATED_HEADER = 'UPDATED AT'


def updated_time(item):
    """The time a list's ``UPDATED AT`` column shows: ``UpdatedAt``, or
    ``CreatedAt`` for an item the service sends no update time for (one
    never changed was last changed when it was created). The JSON view
    keeps the item as sent.
    """
    return item.get('UpdatedAt') or item.get('CreatedAt')


def time_rows(item, keys, *, always=()):
    """``(label, formatted time)`` rows for the time fields ``keys`` of
    ``item`` (``CreatedAt``, ``UpdatedAt``, ``EnabledAt``), in that order.

    Each time is labelled with its ``--output json`` key, so the text view
    names a time as the JSON does. A field the item lacks is left out,
    unless it is in ``always``, which gives it a row with an empty value
    so the block keeps its shape.
    """
    return [
        (key, format_timestamp(item.get(key)))
        for key in keys
        if item.get(key) or key in always
    ]


# ---------------------------------------------------------------------
# Detail views
# ---------------------------------------------------------------------


def detail_lines(rows, *, indent='', gap=2, label_width=None):
    """``(label, value)`` rows as ``Label:  value`` lines, without newlines.

    The one key-value format of the detail views (``app get``,
    ``deployment get``, ``access-control get``, ``integration get``):

    * the label is given in sentence case (``App name``, ``ARN``) and this
      adds the colon;
    * every value starts in one column, ``gap`` spaces after the longest
      label's colon (``label_width``, when given, is that column's width
      instead: for a block written a line at a time);
    * a value of several lines continues in the value column;
    * ``indent`` is written before every line.
    """
    width = label_width or max((len(name) + 1 for name, _ in rows), default=0)
    pad = ' ' * gap
    lines = []
    for name, value in rows:
        first, *rest = str(value).split('\n')
        lines.append(f'{indent}{(name + ":").ljust(width)}{pad}{first}')
        lines.extend(f'{indent}{"".ljust(width)}{pad}{line}' for line in rest)
    return lines


def write_detail(out, rows, **options):
    """Write :func:`detail_lines` to ``out``, one line each.

    ``options`` are the keyword options of :func:`detail_lines`.
    """
    for line in detail_lines(rows, **options):
        out.write(line + '\n')
