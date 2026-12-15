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
"""Hidden-input and interactive selection prompts.

Helpers shared by ``amplifygen3 var set`` / ``amplifygen3 var upload``
and the ``amplifygen3`` git resolvers:

* :func:`secret_prompt` reads a single secret value, branching between
  a no-echo TTY prompt (:func:`getpass.getpass`) and a piped-stdin
  read.
* :func:`select_secret_keys` lets the user pick which keys to mark
  as secrets. On a TTY it renders an interactive ``prompt_toolkit``
  checklist (arrow keys to navigate, ``space`` to toggle, ``a`` to
  toggle all, ``enter`` to accept, ``ctrl+c`` to cancel) and honors
  a ``preselected`` set so re-uploading an env keeps existing secret
  entries pre-checked. When stdin is not a TTY it falls back to a
  numeric-checklist prompt driven by ``input()`` so scripted use
  (and piped tests) keep working unchanged.

:class:`KeyboardInterrupt` and :class:`EOFError` propagate from both
helpers; the upload command catches them and exits cleanly with no
backend write.

Every prompt in this module is gated on :func:`_reject_prompt_in_ci`
first, so CI mode never reaches an interactive read no matter which
branch the TTY check would have selected. Each rejection names the flag
or stdin form that answers the question non-interactively, so the fix
is in the error rather than in the help output.
"""

import getpass
import sys

from awscli.customizations.amplifygen3.prompts import (
    confirm_deletion,
    interactive_menu,
    numeric_menu,
    reject_prompt_in_ci,
)
from awscli.customizations.amplifygen3.var.backend_refs import _join


def secret_prompt(key, *, pipe_command=None):
    """Read a secret value for ``key`` from the controlling terminal
    or stdin pipe.

    Behavior:

    * stdin is a TTY -> :func:`getpass.getpass` with the prompt
      ``f'Value for {key}: '`` (no echo to terminal).
    * stdin is a pipe -> :func:`sys.stdin.read` with exactly one
      trailing ``\\n`` stripped if present (no prompt printed), so
      that ``echo s | amplifygen3 var set X --secret`` and an
      interactive session produce identical stored values. A value
      that ends in multiple newlines (for example a PEM-formatted key
      whose armor footer is followed by a blank line) keeps every
      newline except the final separator the shell appended; an
      ``rstrip('\\n')`` would silently truncate the payload.

    :class:`KeyboardInterrupt` and :class:`EOFError` propagate; the
    caller (``amplifygen3 var set`` / ``amplifygen3 var upload``)
    catches them. ``pipe_command`` is the command the CI refusal tells the
    caller to pipe the value into (default: ``var set <key> --secret``).

    Raises:
        AmplifyError: when CI mode is active and stdin is a TTY, i.e.
            there is a terminal to prompt on but nobody expected to be
            answering it. See :func:`_reject_prompt_in_ci`.
    """
    if sys.stdin.isatty():
        reject_prompt_in_ci(
            f'Cannot prompt for the value of {key} in CI mode.',
            hint=(
                'Pipe the value on stdin instead, e.g., '
                f"'printf %s \"$SECRET\" | "
                f"{pipe_command or f'aws amplifygen3 var set {key} --secret'}'."
            ),
        )
        return getpass.getpass(f'Value for {key}: ')
    value = sys.stdin.read()
    if value.endswith('\n'):
        return value[:-1]
    return value


def confirm_secret_replacement(key, environments):
    """Warn that the stored secret value of ``key`` is about to be
    replaced, and ask the user to confirm.

    For a command that replaces a secret the user did not explicitly
    ask to replace with ``--secret``: ``var set KEY`` with no value
    against a variable that is already a secret. The old value cannot
    be read back, so the user is told before the new one is read.
    ``environments`` names where ``key`` is a secret.

    * stdin is a TTY: CI mode is refused first (nobody is there to
      answer), then the warning and a ``y/N`` question go to stderr.
      Only ``y`` / ``yes`` confirm, as in :func:`confirm_deletion`.
    * stdin is a pipe: the pipe carries the new value, so there is no
      separate answer to read. The warning is still written and the
      call confirms, the same way ``--secret`` reads a piped value
      without asking.

    Returns ``True`` to go on and ``False`` when the user declines.
    ``KeyboardInterrupt`` propagates to the standard envelope.
    """
    interactive = sys.stdin.isatty()
    if interactive:
        reject_prompt_in_ci(
            f'Cannot confirm replacing the secret value of {key} in CI '
            'mode.',
            hint=(
                'Pipe the new value on stdin into '
                f"'aws amplifygen3 var set {key} --secret' instead."
            ),
        )
    sys.stderr.write(
        f'Warning: {key} is already a secret in {_join(environments)}. '
        'Its current value will be replaced and cannot be recovered.\n'
    )
    if not interactive:
        return True
    return confirm_deletion(
        f'Replace the secret value of {key}?',
        skip=False,
    )


def select_secret_keys(all_keys, preselected=None, *, interactive=True):
    """Interactively pick which keys should be marked as secrets.

    On a TTY this renders an interactive ``prompt_toolkit`` checklist
    where the user moves through rows with the arrow keys and
    toggles selection with ``space``. ``a`` toggles every row,
    ``enter`` accepts the current selection, ``q`` / ``escape`` /
    ``ctrl+c`` cancel by raising :class:`KeyboardInterrupt`. Rows in
    ``preselected`` are pre-checked, so re-uploading an env that
    already has secrets keeps them marked without retyping.

    On a non-TTY stdin (pipe, redirect) the helper falls back to a
    numeric prompt: it prints the same checklist on stderr and
    reads a space-separated list of 1-based indices on stdin via
    :func:`input`. Submitting an empty line accepts ``preselected``
    as-is. This keeps scripted callers and piped-stdin tests working
    unchanged.

    Args:
        all_keys: ordered iterable of Key strings parsed from the
            dotenv file. Order is preserved in the rendered list and
            in any returned subset.
        preselected: iterable of Keys (subset of ``all_keys``) that
            are stored as secrets in the target Environment today.
            ``None`` is treated as an empty set.
        interactive: ``False`` forces the numeric prompt even on a TTY.
            The ``prompt_toolkit`` checklist draws on stdout, so a
            caller whose stdout carries a structured document (``var
            upload --output``) passes ``False`` to keep the prompt on
            stderr.

    Returns:
        ``set[str]`` of Keys the user selected. Always a subset of
        ``all_keys``.

    Raises:
        ValidationError: when CI mode is active -- ``CI`` equal to
            ``'true'``, case-insensitively, per
            :func:`~awscli.customizations.amplifygen3.app.utils._is_ci_mode`.
            Other values (``'1'``, ``'yes'``, ``'on'``, ``'false'``) are
            not CI mode and reach one of the two prompts. Checked
            regardless of whether stdin is a TTY, per
            :func:`_reject_prompt_in_ci`. The message names the
            ``--secrets`` escape hatch so pipelines can override.
            ``amplifygen3 var upload`` rejects that combination before
            it reads anything, so reaching this raise means a caller
            got here another way.
        ValidationError: in the non-TTY fallback only, when the user
            enters a non-integer or out-of-range index.
        KeyboardInterrupt, EOFError: propagate from the underlying
            input mechanism so the caller can exit cleanly.
    """
    keys = list(all_keys)
    pre = {k for k in (preselected or []) if k in keys}

    reject_prompt_in_ci(
        'Cannot prompt for secret selection in CI mode. '
        'Pass --secrets explicitly.'
    )
    if not interactive or not sys.stdin.isatty():
        return _numeric_select(keys, pre)
    return _interactive_select(keys, pre)


def _numeric_select(keys, preselected):
    """Non-TTY checklist fallback for :func:`select_secret_keys`.

    Thin wrapper over :func:`_numeric_menu` in ``multi`` mode, kept so the
    existing call site and tests that reference ``_numeric_select`` keep
    working. Returns the selected ``set``.
    """
    return numeric_menu(
        'Select variables to mark as secrets:',
        keys,
        multi=True,
        preselected=preselected,
    )


def _interactive_select(keys, preselected):
    """TTY checklist for :func:`select_secret_keys`.

    Thin wrapper over :func:`_interactive_menu` in ``multi`` mode. Returns
    the selected ``set`` and raises :class:`KeyboardInterrupt` on cancel so
    the upload command's standard envelope renders "Cancelled.".
    """
    state = interactive_menu(
        'Select variables to mark as secrets:',
        keys,
        multi=True,
        preselected=preselected,
    )
    if state['cancelled']:
        raise KeyboardInterrupt()
    return set(state['selected'])
