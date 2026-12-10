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
"""Shared interactive selection prompt for the ``aws amplifygen3`` commands.

The public entry points:

* :func:`select` lets a command ask the user to pick one or several
  entries from a list. It renders an arrow-key ``prompt_toolkit`` menu
  when stdin is a TTY and falls back to a numbered ``input()`` prompt
  otherwise, so scripted and piped callers keep working unchanged.
* :func:`confirm_deletion` is the shared destructive-action gate every
  ``delete`` command uses: ``--yes``/``-y`` skips the prompt, and
  without it the command asks a plain ``y/N`` question rather than the
  "type the name back" pattern.
* :func:`prompt_for_required_option` and :func:`pick_required_option`
  resolve a required option the user left out: a typed value, or one
  picked from a list the command fetched. A headless session (``CI``
  set, :func:`is_headless`) gets the "pass the flag" error instead;
  :func:`require_interactive` raises it before the command fetches
  anything to pick from.

Every prompt in this module passes through :func:`reject_prompt_in_ci`
first, so CI mode never reaches an interactive read regardless of which
branch the TTY check would have taken.

Command-group-specific prompts live in their own modules and reuse
:func:`select` / :func:`confirm_deletion` from here so there is one
implementation of each rather than one per command.
"""

import os
import re
import sys

from awscli.customizations.amplifygen3.exceptions import (
    InternalCLIError,
    SelectionCancelled,
    ValidationError,
)


def reject_prompt_in_ci(message, hint=None):
    """Raise when CI mode is active, otherwise return.

    The single gate every prompt in this module passes through, so
    "can I ask the user something?" is answered the same way whether
    the prompt would have been a ``getpass`` read, a ``prompt_toolkit``
    UI, or a numeric fallback.

    Deliberately independent of :func:`sys.stdin.isatty`: ``CI`` does
    not imply no terminal. Agentic callers commonly allocate a pty, and
    ``base._enable_ci_for_agentic_caller`` sets ``CI`` for them from
    environment detection alone, so a TTY-only check would block on a
    prompt with nobody to answer it. A TTY means a prompt is *possible*;
    ``CI`` means it is not *appropriate*.

    Raises :class:`ValidationError` (RC 252) rather than a bare
    ``AmplifyError`` (RC 255): the caller omitted an input the command
    needs and no service call was made, which is what 252 denotes.
    ``ValidationError`` subclasses ``AmplifyError``, so callers already
    catching the broader type are unaffected.
    """
    # Imported lazily to avoid a circular import: ``app.utils`` loads the
    # ``app`` package, whose ``delete`` command imports ``confirm_deletion``
    # from this module, so importing it at module load time would create a
    # cycle.
    from awscli.customizations.amplifygen3.app.utils import _is_ci_mode

    if _is_ci_mode():
        raise ValidationError(message, hint=hint)


def _parse_index(token, count):
    """Parse a 1-based index ``token`` into a 0-based index in
    ``range(count)``. Raises :class:`ValidationError` on non-integers or
    out-of-range values. Shared by both numeric-fallback modes."""
    try:
        idx = int(token)
    except ValueError:
        raise ValidationError(f'Invalid selection: {token!r}') from None
    if not 1 <= idx <= count:
        raise ValidationError(f'Index out of range: {idx}')
    return idx - 1


def numeric_menu(title, items, multi, preselected):
    """Non-TTY fallback for :func:`select`, for both ``multi`` and single.

    Prints a numbered list on stderr and reads indices on stdin via
    :func:`input`. In ``multi`` mode it renders ``[x]`` / ``[ ]`` markers,
    accepts a space-separated index list (blank keeps ``preselected``),
    and returns a ``set``. In single mode it reads one index and returns
    that 0-based ``int``.
    """
    sys.stderr.write(f'{title}\n')
    for i, item in enumerate(items, start=1):
        if multi:
            marker = 'x' if item in preselected else ' '
            sys.stderr.write(f'  {i}) [{marker}] {item}\n')
        else:
            sys.stderr.write(f'  {i}) {item}\n')
    if multi:
        sys.stderr.write(
            'Enter space-separated numbers '
            '(blank to accept current selection): '
        )
    else:
        sys.stderr.write('Enter the number of your selection: ')
    sys.stderr.flush()

    raw = input().strip()
    if not multi:
        return _parse_index(raw, len(items))
    if not raw:
        return set(preselected)
    selected = set()
    for token in raw.split():
        selected.add(items[_parse_index(token, len(items))])
    return selected


def interactive_menu(
    title, items, multi, preselected, pick_cursor_if_empty=False
):
    """Interactive ``prompt_toolkit`` menu for :func:`select`, for both
    ``multi`` and single.

    Renders ``items`` with a reverse-video cursor and returns the raw
    ``state`` dict (``cursor`` int, ``selected`` set, ``cancelled`` bool)
    so :func:`select` can apply its own return type and cancel handling.
    ``prompt_toolkit`` is imported lazily so callers that only ever hit
    the non-TTY branch don't pay for it.

    ``pick_cursor_if_empty`` (``multi`` only): when the user presses enter
    with nothing checked, select the row under the cursor instead of
    accepting an empty selection. Lets a "pick at least one" flow treat a
    bare enter as "choose the highlighted row"; cancel (q/esc/ctrl+c) is
    then the way to accept nothing.

    Key bindings:

    * ``up`` / ``k`` and ``down`` / ``j``: move the cursor.
    * ``enter``: accept (or, with ``pick_cursor_if_empty`` and nothing
      checked, select the hovered row first).
    * ``q`` / ``escape`` / ``ctrl+c``: cancel (sets ``cancelled``).
    * ``space`` (``multi`` only): toggle the row under the cursor.
    * ``a`` (``multi`` only): toggle every row.
    """
    from prompt_toolkit.application import Application
    from prompt_toolkit.formatted_text import FormattedText
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import Layout
    from prompt_toolkit.layout.containers import HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.layout.dimension import Dimension

    state = {'cursor': 0, 'selected': set(preselected), 'cancelled': False}

    def render():
        lines = [('class:title', f'{title}\n')]
        for i, item in enumerate(items):
            if multi:
                marker = 'x' if item in state['selected'] else ' '
                row = f'[{marker}] {item}'
            else:
                row = item
            if i == state['cursor']:
                lines.append(('reverse', f'> {row}\n'))
            else:
                lines.append(('', f'  {row}\n'))
        if multi:
            hint = (
                '\n[space] toggle  [a] toggle all  [enter] accept  '
                '[q/esc/ctrl+c] cancel\n'
            )
        else:
            hint = '\n[up/down] move  [enter] select  [q/esc/ctrl+c] cancel\n'
        lines.append(('class:hint', hint))
        return FormattedText(lines)

    bindings = KeyBindings()

    @bindings.add('up')
    @bindings.add('k')
    def _(event):
        state['cursor'] = (state['cursor'] - 1) % len(items)

    @bindings.add('down')
    @bindings.add('j')
    def _(event):
        state['cursor'] = (state['cursor'] + 1) % len(items)

    if multi:

        @bindings.add('space')
        def _(event):
            item = items[state['cursor']]
            if item in state['selected']:
                state['selected'].discard(item)
            else:
                state['selected'].add(item)

        @bindings.add('a')
        def _(event):
            # Toggle all: clear when every row is already selected,
            # otherwise mark every row.
            if state['selected'] == set(items):
                state['selected'].clear()
            else:
                state['selected'] = set(items)

    @bindings.add('enter')
    def _(event):
        if multi and pick_cursor_if_empty and not state['selected']:
            state['selected'].add(items[state['cursor']])
        event.app.exit()

    @bindings.add('q')
    @bindings.add('escape')
    @bindings.add('c-c')
    def _(event):
        state['cancelled'] = True
        event.app.exit()

    control = FormattedTextControl(text=render, focusable=True)
    body = Window(
        content=control,
        # Height = title + N rows + blank + hint
        height=Dimension(min=len(items) + 3, max=len(items) + 3),
        always_hide_cursor=True,
    )
    layout = Layout(HSplit([body]))
    app = Application(
        layout=layout,
        key_bindings=bindings,
        full_screen=False,
        erase_when_done=True,
    )
    app.run()
    return state


def select(
    prompt, items, multi=False, preselected=None, pick_cursor_if_empty=False
):
    """Interactively pick either one or multiple entries from ``items``.

    On a TTY this renders an interactive ``prompt_toolkit`` menu where
    the user moves through rows with the arrow keys (``up`` / ``k`` and
    ``down`` / ``j``), accepts the highlighted row with ``enter``, and
    cancels with ``q`` / ``escape`` / ``ctrl+c``. On a non-TTY stdin
    (pipe, redirect) it falls back to a numbered prompt read via
    :func:`input`.

    Args:
        prompt: header string shown above the list.
        items: ordered, non-empty list of option strings.
        multi: whether this selection should take multiple entries
        preselected: iterable of items that are already selected as part
            of the items list
        pick_cursor_if_empty: multi + TTY only. When enter is pressed with
            nothing checked, select the hovered row instead of accepting an
            empty set (cancel to accept nothing). No effect on the non-TTY
            fallback, where there is no cursor.

    Returns:
        set of selected items

    Raises:
        InternalCLIError: when ``items`` is empty.
        SelectionCancelled: when the user cancels the interactive menu.
        ValidationError: when CI mode is active (``CI`` equal to
            ``'true'``, case-insensitively, per
            :func:`~awscli.customizations.amplifygen3.app.utils._is_ci_mode`),
            regardless of whether stdin is a TTY, per
            :func:`reject_prompt_in_ci`.
        ValidationError: in the non-TTY fallback only, when the user
            enters a non-integer or out-of-range index.
    """
    items = list(items)
    if not items:
        # Every caller builds a non-empty menu (fixed choices, field tables,
        # or a list it has already checked), so an empty one is a CLI bug.
        raise InternalCLIError('No items to select from.')

    pre = {i for i in (preselected or []) if i in items}

    reject_prompt_in_ci('Cannot prompt for selection in CI mode.')
    if not sys.stdin.isatty():
        result = numeric_menu(prompt, items, multi, preselected=pre)
        return result if multi else {items[result]}
    state = interactive_menu(
        prompt,
        items,
        multi,
        preselected=pre,
        pick_cursor_if_empty=pick_cursor_if_empty,
    )
    if state['cancelled']:
        raise SelectionCancelled('Selection cancelled.')
    return set(state['selected']) if multi else {items[state['cursor']]}


# ---------------------------------------------------------------------------
# Prompting / headless handling for missing required options
# ---------------------------------------------------------------------------

# Environment variable that marks a non-interactive ("headless") session.
# CI systems export ``CI`` (typically ``CI=true``); when it is set the
# command must fail fast on a missing required option rather than block on
# a prompt. A present-but-explicitly-falsy value (``CI=false`` / ``CI=0``
# / ``CI=no``) is treated as interactive so a local shell that exports
# ``CI=false`` still prompts.
_HEADLESS_ENV_VAR = 'CI'
_HEADLESS_FALSE_VALUES = frozenset({'', '0', 'false', 'no'})

# Why a session is headless, for error messages. ``CI`` is also set for
# the user when an agent runs the command (``base.py``), so naming only
# ``CI`` would blame a variable the user never set.
HEADLESS_REASON = 'CI is set or an agent is running the command'

# Split a prompted list reply on commas and/or runs of whitespace so a user
# can answer a repeatable option (``--subnet`` / ``--security-group``) with
# either "a,b" or "a b" or "a, b".
_LIST_REPLY_SPLIT = re.compile(r'[,\s]+')


def split_list_reply(reply):
    """Split one typed reply into a list of tokens for a repeatable option.

    Tokens may be separated by commas and/or whitespace (``"a,b"``,
    ``"a b"``, ``"a, b"`` all split the same way); empty tokens (from
    leading/trailing/doubled separators) are dropped. Shared by
    :func:`prompt_for_required_option`'s list mode and any other prompt
    that collects a whole-set-replace list interactively (e.g.
    ``network edit``'s ``--subnet`` / ``--security-group`` picker), so
    the splitting rule cannot drift between the two.

    Returns ``[]`` for an empty or whitespace-only reply.
    """
    return [tok for tok in _LIST_REPLY_SPLIT.split(reply or '') if tok]


def is_headless(environ=None):
    """Return ``True`` when running in a headless environment.

    Headless is signalled by the ``CI`` environment variable being set to
    any non-falsy value. ``environ`` defaults to ``os.environ`` and is
    injectable for tests.
    """
    environ = environ if environ is not None else os.environ
    value = environ.get(_HEADLESS_ENV_VAR)
    if value is None:
        return False
    return value.strip().lower() not in _HEADLESS_FALSE_VALUES


def require_interactive(flag, environ=None):
    """Raise the missing-``flag`` error when headless; return otherwise.

    For a command that fetches the choices it prompts with: called before
    the fetch, so a headless run fails on the missing flag without a
    service call.
    """
    if is_headless(environ):
        raise ValidationError(
            f'{flag} is required. A headless environment was detected '
            f'({HEADLESS_REASON}), so the value cannot be '
            f'prompted for interactively; pass {flag} explicitly.'
        )


def prompt_for_required_option(
    flag,
    label,
    *,
    is_list=False,
    example=None,
    environ=None,
    input_fn=None,
    err_stream=None,
):
    """Resolve a missing required option by prompting, or fail in CI.

    * Headless (``CI`` set): raise :class:`ValidationError` naming the
      missing ``flag`` without prompting.
    * Interactive: write a prompt to stderr (stdout is reserved for
      machine-readable output) and read one line from stdin. For a
      repeatable option (``is_list=True``) the reply is split on commas
      and/or whitespace into a list. An empty reply or EOF raises
      :class:`ValidationError` -- the option is required.

    Returns the entered value: a ``str`` for a scalar option, or a
    ``list[str]`` for a repeatable one. ``input_fn`` / ``err_stream`` are
    injectable for tests (default ``input`` / ``sys.stderr``).
    """
    require_interactive(flag, environ)

    err_stream = err_stream if err_stream is not None else sys.stderr
    input_fn = input_fn if input_fn is not None else input

    hint = f' (e.g., {example})' if example else ''
    if is_list:
        hint += ' [comma- or space-separated]'
    err_stream.write(f'Enter {label}{hint}: ')
    err_stream.flush()

    try:
        reply = input_fn()
    except EOFError:
        raise ValidationError(f'{flag} is required but no value was provided.')

    reply = (reply or '').strip()
    if not reply:
        raise ValidationError(f'{flag} is required but no value was provided.')
    if is_list:
        return split_list_reply(reply)
    return reply


def pick_required_option(title, rows):
    """Resolve a missing required option by picking one of ``rows``.

    ``rows`` maps each menu row (unique, as the user reads it) to the
    value it stands for, in display order; the picked row's value is
    returned. The caller has already passed :func:`require_interactive`
    and fetched the rows. Cancelling the menu raises
    :class:`SelectionCancelled`: the option is required, so there is no
    empty answer to fall back to.
    """
    rows = dict(rows)
    picked = next(iter(select(title, list(rows))))
    return rows[picked]


def confirm_offer(prompt, *, skip, environ=None, blank_line_after=True):
    """Yes/no gate for an action the command *offers* to do for the user.

    The counterpart to :func:`confirm_deletion`, which guards an action the
    user already asked for. Three differences follow from that:

    * The default is yes (``[Y/n]``), so a bare Enter accepts. Declining an
      offer costs the user nothing, where declining a deletion is the safe
      answer.
    * Headless returns ``False`` instead of raising. A command that merely
      offers must stay usable in CI without the flag -- the caller falls
      back to telling the user how to do it by hand. :func:`confirm_deletion`
      raises there because a deletion cannot proceed unconfirmed, but an
      offer declined is simply an offer declined.
    * The opt-in flag is the caller's, named in its own help text, since
      different commands spell it differently.

    Like :func:`confirm_deletion`, an answered prompt is followed by a
    blank line so what the command prints next -- the install line, or the
    steps left to do -- starts a paragraph of its own. Pass
    ``blank_line_after=False`` for a prompt whose output continues on the
    next line instead.

    Returns ``True`` when *skip* is set or the reply is affirmative (or
    blank), ``False`` on any other reply, EOF, or a headless environment.
    ``KeyboardInterrupt`` propagates, so the base command envelope's
    ``"Cancelled."`` / RC 130 handling applies as it does for every other
    prompt here.
    """
    if skip:
        return True
    if is_headless(environ):
        return False
    sys.stderr.write(f'{prompt} [Y/n]: ')
    sys.stderr.flush()
    try:
        reply = input()
    except EOFError:
        return False
    if blank_line_after:
        sys.stderr.write('\n')
        sys.stderr.flush()
    return reply.strip().lower() in ('', 'y', 'yes')


def confirm_deletion(prompt, *, skip):
    """The shared destructive-action gate for every ``delete`` command.

    Standardizes on a boolean ``--yes``/``-y`` skip flag plus a plain
    ``y/N`` prompt, rather than each command inventing its own
    confirmation flow (or having none at all):

    * ``skip=True`` (``--yes``/``-y`` was passed) -- returns ``True``
      immediately, no prompt. This is the only way to confirm headless
      (CI mode or otherwise non-interactive): there is no ``y/N`` to
      answer, so the caller must say so up front.
    * ``skip=False`` and CI mode is active -- raises
      :class:`ValidationError` (RC 252) naming ``--yes``/``-y`` as the
      required flag, via :func:`reject_prompt_in_ci`. Consistent with
      every other prompt in this module: CI mode means no prompt is
      appropriate, regardless of whether stdin happens to be a TTY.
    * ``skip=False`` and interactive -- writes ``prompt`` (expected to
      already state what will be deleted and that it is irreversible)
      to stderr, followed by ``' [y/N]: '``, then reads one line from
      stdin and, once it is answered, writes a blank line. Only ``y`` /
      ``yes`` (case-insensitive, surrounding
      whitespace stripped) confirm; anything else -- including a blank
      reply, EOF, or ``KeyboardInterrupt`` -- declines. ``KeyboardInterrupt``
      is allowed to propagate rather than being treated as a plain
      decline, so the base command envelope's ``"Cancelled.\\n"`` / RC
      130 handling applies uniformly, matching every other prompt path
      in the CLI.

    Returns ``True`` when the deletion is confirmed (skip flag or an
    affirmative reply), ``False`` when it is declined (any other
    reply, including a blank line or EOF). Callers MUST NOT proceed
    with the deletion when this returns ``False``, and should exit 0 --
    declining is a successful no-op, not a usage error.

    Unlike :func:`select`, this never raises to signal "the user said
    no" -- an empty confirmation is exactly as common and exactly as
    legitimate an outcome as an empty :func:`select` picker, so it gets
    the same plain boolean contract that fix gave the picker.
    """
    if skip:
        return True

    reject_prompt_in_ci(
        "Cannot prompt for confirmation in CI mode.",
        hint="Pass --yes/-y to confirm without prompting.",
    )

    sys.stderr.write(f'{prompt} [y/N]: ')
    sys.stderr.flush()
    try:
        reply = input()
    except EOFError:
        return False
    # A blank line after the answer, so what the command prints next (its
    # result, or a refusal such as branch delete's for the live branch)
    # starts a paragraph of its own instead of running on from the prompt.
    sys.stderr.write('\n')
    sys.stderr.flush()
    return reply.strip().lower() in ('y', 'yes')
