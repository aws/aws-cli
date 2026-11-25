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
"""Tests for :func:`awscli.customizations.amplifygen3.prompts.select`.

``select`` is the shared single/multi selector extracted out of
``var.prompts``. It always returns a ``set`` of the chosen items (a
one-element set in single mode), renders an interactive
``prompt_toolkit`` menu on a TTY, falls back to a numbered ``input()``
prompt otherwise, and refuses under CI_Mode via
:func:`reject_prompt_in_ci`.
"""

import io
import os
import unittest
from unittest import mock

from awscli.customizations.amplifygen3 import prompts
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    InternalCLIError,
    SelectionCancelled,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
)


def _tty():
    return mock.MagicMock(isatty=lambda: True)


def _not_tty():
    return mock.MagicMock(isatty=lambda: False)


class TestSelectReturnType(unittest.TestCase):
    """``select`` returns a set of items in both modes (never an index)."""

    def test_single_select_returns_one_element_set_of_the_item(self):
        with (
            mock.patch.object(prompts.sys, 'stdin', _tty()),
            mock.patch.object(
                prompts,
                'interactive_menu',
                return_value={
                    'cursor': 1,
                    'selected': set(),
                    'cancelled': False,
                },
            ),
        ):
            os.environ.pop('CI', None)
            result = prompts.select('pick one', ['a', 'b'])
        # cursor 1 -> the item at index 1, wrapped in a set.
        self.assertEqual(result, {'b'})

    def test_multi_select_returns_set_of_selected_items(self):
        with (
            mock.patch.object(prompts.sys, 'stdin', _tty()),
            mock.patch.object(
                prompts,
                'interactive_menu',
                return_value={
                    'cursor': 0,
                    'selected': {'a', 'c'},
                    'cancelled': False,
                },
            ),
        ):
            os.environ.pop('CI', None)
            result = prompts.select('pick many', ['a', 'b', 'c'], multi=True)
        self.assertEqual(result, {'a', 'c'})


class TestSelectNonTty(unittest.TestCase):
    """Non-TTY stdin uses the numbered ``input()`` fallback."""

    def test_single_select_numeric_fallback(self):
        with (
            mock.patch.object(prompts.sys, 'stdin', _not_tty()),
            mock.patch('builtins.input', return_value='2'),
        ):
            os.environ.pop('CI', None)
            result = prompts.select('pick one', ['a', 'b'])
        self.assertEqual(result, {'b'})

    def test_multi_select_numeric_fallback(self):
        with (
            mock.patch.object(prompts.sys, 'stdin', _not_tty()),
            mock.patch('builtins.input', return_value='1 3'),
        ):
            os.environ.pop('CI', None)
            result = prompts.select(
                'pick many',
                ['a', 'b', 'c'],
                multi=True,
            )
        self.assertEqual(result, {'a', 'c'})


class TestSelectCancelAndEmpty(unittest.TestCase):
    def test_cancel_raises_amplify_error(self):
        with (
            mock.patch.object(prompts.sys, 'stdin', _tty()),
            mock.patch.object(
                prompts,
                'interactive_menu',
                return_value={
                    'cursor': 0,
                    'selected': set(),
                    'cancelled': True,
                },
            ),
        ):
            os.environ.pop('CI', None)
            with self.assertRaises(SelectionCancelled):
                prompts.select('pick one', ['a', 'b'])

    def test_empty_items_raises_internal_cli_error(self):
        # Every caller builds a non-empty menu, so an empty one is a CLI
        # bug, and telemetry must count it as one.
        with self.assertRaises(InternalCLIError):
            prompts.select('pick one', [])


class TestSelectRefusesInCi(unittest.TestCase):
    """The CI guard runs before any prompt, even on a TTY."""

    class _PromptReached(AssertionError):
        """Raised by the armed backend if a prompt is ever entered."""

    def test_refuses_on_a_tty_under_ci(self):
        with (
            mock.patch.object(prompts.sys, 'stdin', _tty()),
            mock.patch.dict(os.environ, {'CI': 'true'}, clear=False),
            mock.patch.object(
                prompts,
                'interactive_menu',
                side_effect=self._PromptReached(),
            ),
        ):
            with self.assertRaises(ValidationError) as ctx:
                prompts.select('pick one', ['a', 'b'])
        self.assertIn(
            'Cannot prompt for selection in CI mode',
            str(ctx.exception),
        )

    def test_ci_refusal_carries_param_validation_rc(self):
        with (
            mock.patch.object(prompts.sys, 'stdin', _tty()),
            mock.patch.dict(os.environ, {'CI': 'true'}, clear=False),
        ):
            with self.assertRaises(AmplifyError) as ctx:
                prompts.select('p', ['a'])
        self.assertEqual(ctx.exception.exit_code, PARAM_VALIDATION_ERROR_RC)

    def test_tty_without_ci_still_reaches_the_prompt(self):
        # Negative control: the guard must be scoped to CI_Mode, not turn
        # every TTY prompt into an error.
        with (
            mock.patch.object(prompts.sys, 'stdin', _tty()),
            mock.patch.object(
                prompts,
                'interactive_menu',
                return_value={
                    'cursor': 1,
                    'selected': set(),
                    'cancelled': False,
                },
            ) as mock_menu,
        ):
            os.environ.pop('CI', None)
            result = prompts.select('pick one', ['a', 'b'])
        self.assertEqual(result, {'b'})
        mock_menu.assert_called_once()

    def test_ci_false_on_a_tty_still_reaches_the_prompt(self):
        # Only a case-insensitive 'true' is CI_Mode; a shell that exports
        # CI=false must keep prompting.
        with (
            mock.patch.object(prompts.sys, 'stdin', _tty()),
            mock.patch.dict(os.environ, {'CI': 'false'}, clear=False),
            mock.patch.object(
                prompts,
                'interactive_menu',
                return_value={
                    'cursor': 0,
                    'selected': set(),
                    'cancelled': False,
                },
            ) as mock_menu,
        ):
            result = prompts.select('pick one', ['a', 'b'])
        self.assertEqual(result, {'a'})
        mock_menu.assert_called_once()


if __name__ == '__main__':
    unittest.main()


class TestRequireInteractive(unittest.TestCase):
    """The gate a command passes before it fetches the choices it prompts
    with: headless (``CI`` set to a non-falsy value) is refused."""

    def test_headless_names_the_flag(self):
        for value in ('true', '1', 'yes'):
            with self.subTest(CI=value):
                with self.assertRaises(ValidationError) as cm:
                    prompts.require_interactive(
                        '--name',
                        environ={'CI': value},
                    )
                self.assertIn('--name is required', str(cm.exception))
                self.assertIn(
                    '(CI is set or an agent is running the command)',
                    str(cm.exception),
                )
                self.assertEqual(
                    cm.exception.exit_code,
                    PARAM_VALIDATION_ERROR_RC,
                )

    def test_interactive_returns(self):
        for environ in ({}, {'CI': 'false'}, {'CI': '0'}, {'CI': ''}):
            with self.subTest(environ=environ):
                self.assertIsNone(
                    prompts.require_interactive('--name', environ=environ),
                )


class TestPickRequiredOption(unittest.TestCase):
    """Picks one row and returns the value it stands for."""

    def test_returns_the_picked_rows_value(self):
        rows = {'main (git branch main)': 'arn:main', 'dev': 'arn:dev'}
        with mock.patch.object(
            prompts,
            'select',
            return_value={'dev'},
        ) as select:
            self.assertEqual(
                prompts.pick_required_option('Pick:', rows),
                'arn:dev',
            )
        select.assert_called_once_with(
            'Pick:',
            ['main (git branch main)', 'dev'],
        )

    def test_cancel_propagates(self):
        with mock.patch.object(
            prompts,
            'select',
            side_effect=SelectionCancelled('cancelled'),
        ):
            with self.assertRaises(SelectionCancelled):
                prompts.pick_required_option('Pick:', {'a': 1})


class TestNetworkReexports(unittest.TestCase):
    """The helpers moved here from ``network.utils`` stay importable there."""

    def test_same_objects(self):
        from awscli.customizations.amplifygen3.network import utils

        for name in (
            'is_headless',
            'prompt_for_required_option',
            'split_list_reply',
        ):
            self.assertIs(getattr(utils, name), getattr(prompts, name), name)


class TestConfirmDeletionLayout(unittest.TestCase):
    """An answered confirmation ends with a blank line, so what the command
    prints next (its result, or a refusal such as branch delete's for the
    live branch) starts a paragraph of its own (fnf 11/16)."""

    def _confirm(self, skip=False, **input_kwargs):
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(prompts.sys, 'stderr', stderr),
            mock.patch('builtins.input', **input_kwargs) as reply,
        ):
            os.environ.pop('CI', None)
            result = prompts.confirm_deletion('Delete it?', skip=skip)
        return result, stderr.getvalue(), reply

    def test_a_yes_is_followed_by_a_blank_line(self):
        # The terminal echoes the answer and its Enter; the CLI adds the
        # blank line.
        result, err, _ = self._confirm(return_value='y')
        self.assertTrue(result)
        self.assertEqual(err, 'Delete it? [y/N]: \n')

    def test_a_no_is_followed_by_a_blank_line_too(self):
        result, err, _ = self._confirm(return_value='n')
        self.assertFalse(result)
        self.assertEqual(err, 'Delete it? [y/N]: \n')

    def test_no_answer_adds_nothing(self):
        result, err, _ = self._confirm(side_effect=EOFError)
        self.assertFalse(result)
        self.assertEqual(err, 'Delete it? [y/N]: ')

    def test_yes_flag_prints_nothing(self):
        result, err, reply = self._confirm(skip=True)
        self.assertTrue(result)
        self.assertEqual(err, '')
        reply.assert_not_called()


class TestConfirmOffer(unittest.TestCase):
    """``confirm_offer`` gates an action the command offers to do.

    Unlike :func:`confirm_deletion`, which guards an action the user already
    asked for, this one defaults to yes and declines quietly when headless
    instead of raising -- a command that merely offers has to stay usable in
    CI without the opt-in flag.
    """

    def _never_called(self, *args, **kwargs):
        raise AssertionError('should not have prompted')

    def test_skip_flag_accepts_without_prompting(self):
        with mock.patch('builtins.input', self._never_called):
            self.assertTrue(
                prompts.confirm_offer('Install?', skip=True, environ={})
            )

    def test_headless_declines_without_prompting_and_without_raising(self):
        # Raising here would fail every CI
        # `create` of a Nuxt, Astro or SvelteKit app.
        with mock.patch('builtins.input', self._never_called):
            self.assertFalse(
                prompts.confirm_offer(
                    'Install?', skip=False, environ={'CI': 'true'}
                )
            )

    def test_skip_flag_wins_over_headless(self):
        with mock.patch('builtins.input', self._never_called):
            self.assertTrue(
                prompts.confirm_offer(
                    'Install?', skip=True, environ={'CI': 'true'}
                )
            )

    def test_blank_reply_accepts_because_the_default_is_yes(self):
        with mock.patch('builtins.input', return_value=''):
            self.assertTrue(
                prompts.confirm_offer('Install?', skip=False, environ={})
            )

    def test_affirmative_replies_accept(self):
        for reply in ('y', 'Y', 'yes', 'YES', '  yes  '):
            with self.subTest(reply=reply):
                with mock.patch('builtins.input', return_value=reply):
                    self.assertTrue(
                        prompts.confirm_offer(
                            'Install?', skip=False, environ={}
                        )
                    )

    def test_anything_else_declines(self):
        for reply in ('n', 'no', 'N', 'nope', 'maybe', 'q'):
            with self.subTest(reply=reply):
                with mock.patch('builtins.input', return_value=reply):
                    self.assertFalse(
                        prompts.confirm_offer(
                            'Install?', skip=False, environ={}
                        )
                    )

    def test_eof_declines(self):
        with mock.patch('builtins.input', side_effect=EOFError):
            self.assertFalse(
                prompts.confirm_offer('Install?', skip=False, environ={})
            )

    def test_interrupt_propagates_for_the_shared_cancel_handling(self):
        with mock.patch('builtins.input', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                prompts.confirm_offer('Install?', skip=False, environ={})

    def test_an_answered_prompt_is_followed_by_a_blank_line(self):
        # Same layout as confirm_deletion (fnf 11/16): what the command
        # prints next starts a paragraph of its own.
        for reply in ('', 'y', 'n'):
            with self.subTest(reply=reply):
                stderr = io.StringIO()
                with (
                    mock.patch.object(prompts.sys, 'stderr', stderr),
                    mock.patch('builtins.input', return_value=reply),
                ):
                    prompts.confirm_offer(
                        'Install it?', skip=False, environ={}
                    )
                self.assertEqual(stderr.getvalue(), 'Install it? [Y/n]: \n')

    def test_no_answer_adds_nothing(self):
        stderr = io.StringIO()
        with (
            mock.patch.object(prompts.sys, 'stderr', stderr),
            mock.patch('builtins.input', side_effect=EOFError),
        ):
            self.assertFalse(
                prompts.confirm_offer('Install it?', skip=False, environ={})
            )
        self.assertEqual(stderr.getvalue(), 'Install it? [Y/n]: ')

    def test_yes_flag_prints_nothing(self):
        stderr = io.StringIO()
        with (
            mock.patch.object(prompts.sys, 'stderr', stderr),
            mock.patch('builtins.input') as reply,
        ):
            self.assertTrue(
                prompts.confirm_offer('Install it?', skip=True, environ={})
            )
        self.assertEqual(stderr.getvalue(), '')
        reply.assert_not_called()

    def test_blank_line_after_can_be_turned_off(self):
        stderr = io.StringIO()
        with (
            mock.patch.object(prompts.sys, 'stderr', stderr),
            mock.patch('builtins.input', return_value='y'),
        ):
            self.assertTrue(
                prompts.confirm_offer(
                    'Deploy?',
                    skip=False,
                    environ={},
                    blank_line_after=False,
                )
            )
        self.assertEqual(stderr.getvalue(), 'Deploy? [Y/n]: ')

    def test_prompt_shows_the_yes_default(self):
        with mock.patch('builtins.input', return_value='') as fake_input:
            with mock.patch('sys.stderr') as fake_stderr:
                prompts.confirm_offer('Install it?', skip=False, environ={})
        self.assertTrue(fake_input.called)
        written = ''.join(
            call.args[0] for call in fake_stderr.write.call_args_list
        )
        self.assertIn('Install it?', written)
        self.assertIn('[Y/n]', written)
