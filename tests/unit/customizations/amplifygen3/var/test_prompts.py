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
"""Tests for :mod:`awscli.customizations.amplifygen3.var.prompts`.

Covers:

* :func:`secret_prompt` TTY branch invokes :func:`getpass.getpass`
  exactly once with ``f'Value for {key}: '``.
* :func:`secret_prompt` pipe branch reads from :data:`sys.stdin` and
  strips a single trailing ``\\n``.
* :func:`select_secret_keys` non-TTY (numeric) fallback honors
  ``preselected`` and parses index input.
* :func:`select_secret_keys` TTY path runs an interactive
  ``prompt_toolkit`` checklist (arrow keys, space, ``a``, enter)
  and returns the selected key set; ``q``/``escape``/``ctrl+c``
  cancel the prompt by raising :class:`KeyboardInterrupt`.
* CI-mode (``isatty=False`` plus ``CI=true``) raises
  :class:`AmplifyError`.
"""

import io
import os
import unittest
from unittest import mock

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.customizations.amplifygen3.var import prompts


class TestSecretPromptTTY(unittest.TestCase):
    def test_tty_branch_invokes_getpass_once_with_expected_prompt(self):
        with (
            mock.patch.object(
                prompts.sys, 'stdin', mock.MagicMock(isatty=lambda: True)
            ),
            mock.patch.object(
                prompts.getpass, 'getpass', return_value='s3cret'
            ) as mock_getpass,
        ):
            value = prompts.secret_prompt('API_KEY')

        self.assertEqual(value, 's3cret')
        mock_getpass.assert_called_once_with('Value for API_KEY: ')


class TestSecretPromptPipe(unittest.TestCase):
    def test_pipe_branch_reads_stdin_and_strips_one_trailing_newline(self):
        fake_stdin = io.StringIO('s3cret\n')
        fake_stdin.isatty = lambda: False
        with (
            mock.patch.object(prompts.sys, 'stdin', fake_stdin),
            mock.patch.object(prompts.getpass, 'getpass') as mock_getpass,
        ):
            value = prompts.secret_prompt('API_KEY')

        self.assertEqual(value, 's3cret')
        mock_getpass.assert_not_called()

    def test_pipe_branch_strips_only_one_trailing_newline(self):
        # Confirm exactly-one-trailing-newline semantics: a value
        # ending in multiple newlines (e.g. a PEM key whose armor
        # footer is followed by a blank line) retains every newline
        # except the final separator the shell appended. An
        # ``rstrip('\n')`` would collapse all of them and silently
        # corrupt the secret.
        fake_stdin = io.StringIO('value\n\n')
        fake_stdin.isatty = lambda: False
        with mock.patch.object(prompts.sys, 'stdin', fake_stdin):
            value = prompts.secret_prompt('SECRET')

        self.assertEqual(value, 'value\n')

    def test_pipe_branch_preserves_inner_newlines(self):
        fake_stdin = io.StringIO('line1\nline2\n')
        fake_stdin.isatty = lambda: False
        with mock.patch.object(prompts.sys, 'stdin', fake_stdin):
            value = prompts.secret_prompt('MULTILINE')

        self.assertEqual(value, 'line1\nline2')

    def test_pipe_branch_preserves_pem_style_trailing_newlines(self):
        # PEM keys typically end with the armor footer followed by a
        # newline; pipes append one more newline, so the helper sees
        # two trailing newlines and must keep exactly one.
        pem = (
            '-----BEGIN PRIVATE KEY-----\nMIIB...\n-----END PRIVATE KEY-----\n'
        )
        fake_stdin = io.StringIO(pem + '\n')
        fake_stdin.isatty = lambda: False
        with mock.patch.object(prompts.sys, 'stdin', fake_stdin):
            value = prompts.secret_prompt('PRIVATE_KEY')

        self.assertEqual(value, pem)

    def test_pipe_branch_value_without_trailing_newline_is_unchanged(self):
        # Some pipe sources (e.g. ``printf 's3cret'``) don't append a
        # newline. The helper must not invent a strip in that case.
        fake_stdin = io.StringIO('s3cret')
        fake_stdin.isatty = lambda: False
        with mock.patch.object(prompts.sys, 'stdin', fake_stdin):
            value = prompts.secret_prompt('API_KEY')

        self.assertEqual(value, 's3cret')

    def test_pipe_branch_preserves_trailing_whitespace_other_than_newline(
        self,
    ):
        # Confirms the contract: only '\n' is stripped, so a value
        # ending in a literal space round-trips unchanged.
        fake_stdin = io.StringIO('s3cret  \n')
        fake_stdin.isatty = lambda: False
        with mock.patch.object(prompts.sys, 'stdin', fake_stdin):
            value = prompts.secret_prompt('API_KEY')

        self.assertEqual(value, 's3cret  ')


class TestSecretPromptPropagation(unittest.TestCase):
    def test_keyboard_interrupt_propagates_from_tty_branch(self):
        with (
            mock.patch.object(
                prompts.sys, 'stdin', mock.MagicMock(isatty=lambda: True)
            ),
            mock.patch.object(
                prompts.getpass, 'getpass', side_effect=KeyboardInterrupt
            ),
        ):
            with self.assertRaises(KeyboardInterrupt):
                prompts.secret_prompt('API_KEY')

    def test_eof_error_propagates_from_pipe_branch(self):
        fake_stdin = mock.MagicMock()
        fake_stdin.isatty.return_value = False
        fake_stdin.read.side_effect = EOFError
        with mock.patch.object(prompts.sys, 'stdin', fake_stdin):
            with self.assertRaises(EOFError):
                prompts.secret_prompt('API_KEY')


# ---------------------------------------------------------------------
# Numeric (non-TTY) fallback for select_secret_keys.
#
# The helper falls back to a numeric prompt when stdin is not a TTY,
# so scripted callers (and the existing piped-stdin tests) keep
# working unchanged. The CI-mode short-circuit only fires when stdin
# is non-TTY AND the ``CI`` env var is truthy.
# ---------------------------------------------------------------------


def _non_tty_stdin():
    return mock.MagicMock(isatty=lambda: False)


class TestSelectSecretKeysNumericReturnsSelection(unittest.TestCase):
    def test_returns_selected_key_set_from_indices(self):
        with (
            mock.patch.object(prompts.sys, 'stdin', _non_tty_stdin()),
            mock.patch.object(prompts.sys, 'stderr', new_callable=io.StringIO),
            mock.patch.dict(
                os.environ,
                {k: v for k, v in os.environ.items() if k != 'CI'},
                clear=True,
            ),
            mock.patch('builtins.input', return_value='1 3'),
        ):
            selected = prompts.select_secret_keys(
                ['API_KEY', 'NODE_ENV', 'DATABASE_URL']
            )

        self.assertEqual(selected, {'API_KEY', 'DATABASE_URL'})

    def test_returns_empty_set_when_no_indices_and_no_preselected(self):
        with (
            mock.patch.object(prompts.sys, 'stdin', _non_tty_stdin()),
            mock.patch.object(prompts.sys, 'stderr', new_callable=io.StringIO),
            mock.patch.dict(
                os.environ,
                {k: v for k, v in os.environ.items() if k != 'CI'},
                clear=True,
            ),
            mock.patch('builtins.input', return_value=''),
        ):
            selected = prompts.select_secret_keys(['API_KEY', 'NODE_ENV'])

        self.assertEqual(selected, set())

    def test_invalid_index_raises_validation_error(self):
        with (
            mock.patch.object(prompts.sys, 'stdin', _non_tty_stdin()),
            mock.patch.object(prompts.sys, 'stderr', new_callable=io.StringIO),
            mock.patch.dict(
                os.environ,
                {k: v for k, v in os.environ.items() if k != 'CI'},
                clear=True,
            ),
            mock.patch('builtins.input', return_value='not-a-number'),
        ):
            with self.assertRaises(ValidationError):
                prompts.select_secret_keys(['API_KEY', 'NODE_ENV'])

    def test_out_of_range_index_raises_validation_error(self):
        with (
            mock.patch.object(prompts.sys, 'stdin', _non_tty_stdin()),
            mock.patch.object(prompts.sys, 'stderr', new_callable=io.StringIO),
            mock.patch.dict(
                os.environ,
                {k: v for k, v in os.environ.items() if k != 'CI'},
                clear=True,
            ),
            mock.patch('builtins.input', return_value='42'),
        ):
            with self.assertRaises(ValidationError):
                prompts.select_secret_keys(['API_KEY', 'NODE_ENV'])


class TestSelectSecretKeysNumericHonorsPreselected(unittest.TestCase):
    def test_blank_input_returns_preselected_intersected_with_all_keys(self):
        # Property-8-aligned: the caller passes
        # ``preselected = existing ∩ parsed`` already, so any value
        # in preselected that isn't in all_keys is silently dropped.
        all_keys = ['API_KEY', 'NODE_ENV', 'DB_URL']
        preselected = ['API_KEY', 'DB_URL', 'STALE_KEY']
        with (
            mock.patch.object(prompts.sys, 'stdin', _non_tty_stdin()),
            mock.patch.object(prompts.sys, 'stderr', new_callable=io.StringIO),
            mock.patch.dict(
                os.environ,
                {k: v for k, v in os.environ.items() if k != 'CI'},
                clear=True,
            ),
            mock.patch('builtins.input', return_value=''),
        ):
            selected = prompts.select_secret_keys(
                all_keys, preselected=preselected
            )

        self.assertEqual(selected, {'API_KEY', 'DB_URL'})

    def test_preselected_keys_are_marked_in_rendered_output(self):
        stderr = io.StringIO()
        with (
            mock.patch.object(prompts.sys, 'stdin', _non_tty_stdin()),
            mock.patch.object(prompts.sys, 'stderr', stderr),
            mock.patch.dict(
                os.environ,
                {k: v for k, v in os.environ.items() if k != 'CI'},
                clear=True,
            ),
            mock.patch('builtins.input', return_value=''),
        ):
            prompts.select_secret_keys(
                ['API_KEY', 'NODE_ENV'], preselected={'API_KEY'}
            )

        rendered = stderr.getvalue()
        self.assertIn('[x] API_KEY', rendered)
        self.assertIn('[ ] NODE_ENV', rendered)

    def test_user_indices_replace_preselected(self):
        # Confirms replacement (not toggle) semantics: the indices
        # the user types form the final set, regardless of what was
        # pre-checked. This makes the helper's contract simple:
        # "return what the user picked".
        all_keys = ['API_KEY', 'NODE_ENV', 'DB_URL']
        with (
            mock.patch.object(prompts.sys, 'stdin', _non_tty_stdin()),
            mock.patch.object(prompts.sys, 'stderr', new_callable=io.StringIO),
            mock.patch.dict(
                os.environ,
                {k: v for k, v in os.environ.items() if k != 'CI'},
                clear=True,
            ),
            mock.patch('builtins.input', return_value='2'),
        ):
            selected = prompts.select_secret_keys(
                all_keys, preselected={'API_KEY', 'DB_URL'}
            )

        self.assertEqual(selected, {'NODE_ENV'})


class TestSelectSecretKeysCIMode(unittest.TestCase):
    def test_non_tty_with_ci_truthy_raises_amplify_error(self):
        with (
            mock.patch.object(
                prompts.sys, 'stdin', mock.MagicMock(isatty=lambda: False)
            ),
            mock.patch.dict(os.environ, {'CI': 'true'}, clear=False),
        ):
            with self.assertRaises(AmplifyError) as ctx:
                prompts.select_secret_keys(['API_KEY'])

        self.assertEqual(
            str(ctx.exception),
            'Cannot prompt for secret selection in CI mode. '
            'Pass --secrets explicitly.',
        )

    def test_non_tty_without_ci_does_not_short_circuit(self):
        # Defensive: dropping the CI variable lets the helper fall
        # through to the numeric ``input()`` path even when stdin
        # isn't a TTY.
        env_without_ci = {k: v for k, v in os.environ.items() if k != 'CI'}
        with (
            mock.patch.object(
                prompts.sys, 'stdin', mock.MagicMock(isatty=lambda: False)
            ),
            mock.patch.object(prompts.sys, 'stderr', new_callable=io.StringIO),
            mock.patch.dict(os.environ, env_without_ci, clear=True),
            mock.patch('builtins.input', return_value=''),
        ):
            selected = prompts.select_secret_keys(
                ['API_KEY'], preselected={'API_KEY'}
            )

        self.assertEqual(selected, {'API_KEY'})


class TestSelectSecretKeysNumericPropagation(unittest.TestCase):
    def test_keyboard_interrupt_propagates_from_numeric_path(self):
        with (
            mock.patch.object(prompts.sys, 'stdin', _non_tty_stdin()),
            mock.patch.object(prompts.sys, 'stderr', new_callable=io.StringIO),
            mock.patch.dict(
                os.environ,
                {k: v for k, v in os.environ.items() if k != 'CI'},
                clear=True,
            ),
            mock.patch('builtins.input', side_effect=KeyboardInterrupt),
        ):
            with self.assertRaises(KeyboardInterrupt):
                prompts.select_secret_keys(['API_KEY'])

    def test_eof_error_propagates_from_numeric_path(self):
        with (
            mock.patch.object(prompts.sys, 'stdin', _non_tty_stdin()),
            mock.patch.object(prompts.sys, 'stderr', new_callable=io.StringIO),
            mock.patch.dict(
                os.environ,
                {k: v for k, v in os.environ.items() if k != 'CI'},
                clear=True,
            ),
            mock.patch('builtins.input', side_effect=EOFError),
        ):
            with self.assertRaises(EOFError):
                prompts.select_secret_keys(['API_KEY'])


# ---------------------------------------------------------------------
# Interactive (TTY) checklist for select_secret_keys.
#
# The widget runs a ``prompt_toolkit.Application`` so these tests use
# the same pattern as ``tests/unit/customizations/logs/test_startlivetail.py``:
# a ``create_pipe_input`` to feed key events and a ``DummyOutput`` to
# discard rendered frames. Inputs are queued *before* the app runs so
# the feed processes them on the first event-loop tick.
# ---------------------------------------------------------------------


@pytest.fixture
def tty_stdin():
    """Pretend stdin is a TTY so ``select_secret_keys`` takes the
    interactive branch."""
    with mock.patch.object(
        prompts.sys, 'stdin', mock.MagicMock(isatty=lambda: True)
    ):
        yield


def _run_widget(keys, preselected, key_events):
    """Drive the interactive widget by feeding the given key events
    through a ``prompt_toolkit`` pipe input.

    ``key_events`` is a sequence of strings; each is sent via
    :meth:`PipeInput.send_text` (so values like ``'\\x1b[B'`` for
    the down arrow or ``' '`` for space work directly).
    """
    from prompt_toolkit.application import create_app_session

    with create_pipe_input() as pipe_input:
        for event in key_events:
            pipe_input.send_text(event)
        with create_app_session(input=pipe_input, output=DummyOutput()):
            return prompts.select_secret_keys(
                keys,
                preselected=preselected,
            )


# Raw escape sequences for the cursor keys; ``prompt_toolkit`` parses
# these via its vt100 input handler and dispatches to the registered
# ``up``/``down`` bindings.
_DOWN = '\x1b[B'
_UP = '\x1b[A'
_ENTER = '\r'
_ESC = '\x1b'


def test_interactive_enter_with_no_changes_returns_preselected(
    tty_stdin,
):
    # Pressing enter immediately accepts the pre-checked set.
    selected = _run_widget(
        ['API_KEY', 'NODE_ENV', 'DB_URL'],
        preselected={'API_KEY'},
        key_events=[_ENTER],
    )
    assert selected == {'API_KEY'}


def test_interactive_space_toggles_row_under_cursor(tty_stdin):
    # Cursor starts at row 0 (API_KEY). Space toggles it OFF (it's
    # in preselected), then enter accepts -> empty set.
    selected = _run_widget(
        ['API_KEY', 'NODE_ENV'],
        preselected={'API_KEY'},
        key_events=[' ', _ENTER],
    )
    assert selected == set()


def test_interactive_down_then_space_selects_second_row(tty_stdin):
    # Start at row 0; down -> row 1; space toggles NODE_ENV ON;
    # enter accepts.
    selected = _run_widget(
        ['API_KEY', 'NODE_ENV'],
        preselected=set(),
        key_events=[_DOWN, ' ', _ENTER],
    )
    assert selected == {'NODE_ENV'}


def test_interactive_up_wraps_around_to_last_row(tty_stdin):
    # Cursor at row 0; up wraps to last row (DB_URL); space adds
    # it; enter accepts.
    selected = _run_widget(
        ['API_KEY', 'NODE_ENV', 'DB_URL'],
        preselected=set(),
        key_events=[_UP, ' ', _ENTER],
    )
    assert selected == {'DB_URL'}


def test_interactive_a_marks_all_when_some_unmarked(tty_stdin):
    # Mixed preselection -> ``a`` marks every row.
    selected = _run_widget(
        ['API_KEY', 'NODE_ENV', 'DB_URL'],
        preselected={'API_KEY'},
        key_events=['a', _ENTER],
    )
    assert selected == {'API_KEY', 'NODE_ENV', 'DB_URL'}


def test_interactive_a_clears_all_when_every_row_already_marked(
    tty_stdin,
):
    # When every row is already marked, ``a`` clears the set.
    selected = _run_widget(
        ['API_KEY', 'NODE_ENV'],
        preselected={'API_KEY', 'NODE_ENV'},
        key_events=['a', _ENTER],
    )
    assert selected == set()


def test_interactive_q_cancels_with_keyboard_interrupt(tty_stdin):
    # ``q`` cancels the prompt; the helper raises so the upload
    # command's standard envelope can render "Cancelled.".
    with pytest.raises(KeyboardInterrupt):
        _run_widget(
            ['API_KEY'],
            preselected=set(),
            key_events=['q'],
        )


def test_interactive_escape_cancels_with_keyboard_interrupt(tty_stdin):
    with pytest.raises(KeyboardInterrupt):
        _run_widget(
            ['API_KEY'],
            preselected=set(),
            key_events=[_ESC],
        )


def test_interactive_preselected_keys_filtered_to_all_keys(tty_stdin):
    # Pre-check filtering: a Key in ``preselected`` that's not in
    # ``all_keys`` is silently dropped.
    selected = _run_widget(
        ['API_KEY', 'NODE_ENV'],
        preselected={'API_KEY', 'STALE_KEY'},
        key_events=[_ENTER],
    )
    assert selected == {'API_KEY'}


class TestCiModeIsCheckedIndependentlyOfTty(unittest.TestCase):
    """Every prompt refuses in CI mode even when stdin is a TTY.

    ``CI`` does not imply there is no terminal:
    ``base._enable_ci_for_agentic_caller`` sets ``CI`` from environment
    detection alone, and agents commonly allocate a pty. If the CI check sat behind ``not isatty()``, a command
    with ``CI=true`` and a TTY would block on a prompt nobody will answer.

    Each test below arms the interactive backend to raise, so "the
    prompt was reached" fails as a distinct error rather than hanging
    the suite. Reaching ``ValidationError`` instead proves the guard
    ran first.
    """

    class _PromptReached(AssertionError):
        """Raised by the armed backend if a prompt is ever entered."""

    def _tty(self):
        return mock.MagicMock(isatty=lambda: True)

    def test_secret_prompt_refuses_on_a_tty(self):
        with (
            mock.patch.object(prompts.sys, 'stdin', self._tty()),
            mock.patch.dict(os.environ, {'CI': 'true'}, clear=False),
            mock.patch.object(
                prompts.getpass,
                'getpass',
                side_effect=self._PromptReached(),
            ),
        ):
            with self.assertRaises(ValidationError) as ctx:
                prompts.secret_prompt('API_KEY')
        self.assertIn(
            'Cannot prompt for the value of API_KEY',
            str(ctx.exception),
        )
        # The hint has to name a way to supply the value without a
        # prompt, or the error is a dead end in exactly the context
        # that cannot act on it.
        self.assertIn('stdin', ctx.exception.hint)
        self.assertIn('--secret', ctx.exception.hint)

    def test_select_secret_keys_refuses_on_a_tty(self):
        with (
            mock.patch.object(prompts.sys, 'stdin', self._tty()),
            mock.patch.dict(os.environ, {'CI': 'true'}, clear=False),
            mock.patch.object(
                prompts,
                '_interactive_select',
                side_effect=self._PromptReached(),
            ),
        ):
            with self.assertRaises(ValidationError) as ctx:
                prompts.select_secret_keys(['API_KEY'])
        self.assertIn('--secrets', str(ctx.exception))

    def test_both_carry_the_param_validation_rc(self):
        # RC 252 ("invalid command line ... never called the service"):
        # the caller omitted an input and no service call was made.
        cases = (
            ('secret_prompt', lambda: prompts.secret_prompt('K')),
            (
                'select_secret_keys',
                lambda: prompts.select_secret_keys(['K']),
            ),
        )
        for name, call in cases:
            with self.subTest(helper=name):
                with (
                    mock.patch.object(prompts.sys, 'stdin', self._tty()),
                    mock.patch.dict(os.environ, {'CI': 'true'}, clear=False),
                ):
                    with self.assertRaises(AmplifyError) as ctx:
                        call()
                self.assertEqual(
                    ctx.exception.exit_code,
                    PARAM_VALIDATION_ERROR_RC,
                )


if __name__ == '__main__':
    unittest.main()
