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
"""Tests for :mod:`awscli.customizations.amplifygen3.multi_env`.

The behavior of ``run_multi_env`` / ``render_multi_env_results`` is
covered in depth by ``access_control/test_utils.py`` (which drives them
through the historical re-export). This module pins the two things that
module cannot: that the shared home and the access-control names are the
same objects, and that the repeatable ``--env`` builder is wired the way
``BasicCommand`` needs.
"""

import argparse

import pytest

from awscli.customizations.amplifygen3 import multi_env
from awscli.customizations.amplifygen3.access_control import utils as ac_utils
from awscli.customizations.amplifygen3.exceptions import ReportedFailure
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    IN_PROGRESS_RC,
)


def _parser():
    parser = argparse.ArgumentParser()
    multi_env.build_repeatable_env_argument().add_to_parser(parser)
    return parser


class TestAccessControlReExports:
    """``access_control.utils`` keeps exposing the historical names.

    The helpers moved to ``amplifygen3.multi_env`` so ``var`` and the
    integration wiring commands could adopt the convention without
    importing a sibling command group. Existing access-control call
    sites (``disable``, ``edit``, ``enable``) and their tests still
    reach them through ``access_control.utils``.
    """

    def test_build_env_argument_is_the_shared_builder(self):
        assert (
            ac_utils.build_env_argument
            is multi_env.build_repeatable_env_argument
        )

    def test_run_multi_env_is_shared(self):
        assert ac_utils.run_multi_env is multi_env.run_multi_env

    def test_render_multi_env_results_is_shared(self):
        assert (
            ac_utils.render_multi_env_results
            is multi_env.render_multi_env_results
        )


class TestBuildRepeatableEnvArgument:
    def test_repeats_into_ordered_list(self):
        parsed = _parser().parse_args(
            ['-e', 'preview', '--env', 'production'],
        )
        assert parsed.env == ['preview', 'production']

    def test_single_occurrence_is_one_element_list(self):
        assert _parser().parse_args(['-e', 'preview']).env == ['preview']

    def test_argument_model_cleared(self):
        # A CustomArgument without ``nargs`` builds a scalar-string
        # ``argument_model``; BasicCommand.__call__ would validate the
        # appended list against it and raise a botocore
        # ParamValidationError before ``_run_main`` ever runs.
        arg = multi_env.build_repeatable_env_argument()
        assert arg.argument_model is None

    def test_no_argparse_default(self):
        # argparse's append action copies the current value before
        # appending, so any scalar default would raise AttributeError on
        # the first occurrence. Callers own the default instead.
        parser = argparse.ArgumentParser()
        multi_env.build_repeatable_env_argument(
            required=False,
        ).add_to_parser(parser)
        assert parser.parse_args([]).env is None

    def test_required_is_configurable(self):
        assert (
            multi_env.build_repeatable_env_argument(required=True).required
            is True
        )
        assert (
            multi_env.build_repeatable_env_argument(required=False).required
            is False
        )

    def test_custom_help_text_is_used(self):
        arg = multi_env.build_repeatable_env_argument(
            help_text='custom help',
        )
        assert arg.documentation == 'custom help'


class TestCollectMultiEnv:
    """``collect_multi_env`` is ``run_multi_env`` without the rendering,
    for a command that reports the results as a structured document."""

    def _op(self, outcomes):
        from awscli.customizations.amplifygen3.exceptions import AmplifyError
        from awscli.customizations.amplifygen3.waiter import WaitTimeout

        def op(env):
            outcome = outcomes.get(env)
            if outcome == 'fail':
                raise AmplifyError(f'{env} broke')
            if outcome == 'pending':
                raise WaitTimeout(f'{env} still provisioning')

        return op

    def test_returns_the_outcome_without_printing(self, capsys):
        outcome = multi_env.collect_multi_env(
            ['preview', 'production'],
            self._op({'production': 'fail'}),
        )
        assert outcome.results == (
            ('preview', True, None),
            ('production', False, 'production broke'),
        )
        assert [str(e) for e in outcome.failures] == ['production broke']
        assert outcome.pending == ()
        assert capsys.readouterr().out == ''

    def test_finish_returns_zero_when_every_env_succeeded(self):
        outcome = multi_env.collect_multi_env(['a', 'b'], self._op({}))
        assert outcome.finish() == 0

    def test_finish_returns_in_progress_for_a_pending_env(self):
        outcome = multi_env.collect_multi_env(
            ['a', 'b'],
            self._op({'b': 'pending'}),
        )
        assert outcome.finish() == IN_PROGRESS_RC

    def test_finish_raises_for_a_failed_env_even_with_one_pending(self):
        outcome = multi_env.collect_multi_env(
            ['a', 'b'],
            self._op({'a': 'fail', 'b': 'pending'}),
        )
        with pytest.raises(ReportedFailure) as raised:
            outcome.finish()
        assert raised.value.exit_code == GENERAL_ERROR_RC
        assert raised.value.errors == outcome.failures

    def test_run_multi_env_ends_like_finish(self, capsys):
        for outcomes in (
            {},
            {'a': 'fail'},
            {'b': 'pending'},
            {'a': 'fail', 'b': 'pending'},
        ):
            collected = multi_env.collect_multi_env(
                ['a', 'b'],
                self._op(outcomes),
            )
            assert _ending(collected.finish) == _ending(
                lambda: multi_env.run_multi_env(['a', 'b'], self._op(outcomes))
            ), outcomes
        capsys.readouterr()

    def test_run_multi_env_renders_every_line_before_raising(self, capsys):
        with pytest.raises(ReportedFailure):
            multi_env.run_multi_env(
                ['preview', 'production'],
                self._op({'production': 'fail'}),
            )
        assert capsys.readouterr().out == (
            '\u2713 preview\n\u2717 production: production broke\n'
        )


def _ending(finish):
    """The exit code ``finish`` ends with, whether returned or raised."""
    try:
        return finish()
    except ReportedFailure as e:
        return e.exit_code


class TestMultiEnvResultsPayload:
    def test_maps_each_outcome(self):
        assert multi_env.multi_env_results_payload(
            [
                ('preview', True, None),
                ('production', False, 'Environment not found.'),
                ('staging', None, 'still provisioning'),
            ]
        ) == [
            {'EnvironmentName': 'preview', 'Status': 'SUCCEEDED'},
            {
                'EnvironmentName': 'production',
                'Status': 'FAILED',
                'Error': 'Environment not found.',
            },
            {
                'EnvironmentName': 'staging',
                'Status': 'IN_PROGRESS',
                'Error': 'still provisioning',
            },
        ]

    def test_empty(self):
        assert multi_env.multi_env_results_payload([]) == []
