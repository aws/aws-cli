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
"""Tests for :mod:`awscli.customizations.amplifygen3.var.utils`.

Covers the shared ``--env`` / ``-e`` plumbing and the
:func:`resolve_target_env` defaulting site that every leaf command
relies on.
"""

import argparse
import types
import unittest
from unittest import mock

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.var.utils import (
    PREVIEW_ENV,
    _EnvArgument,
    env_arg_table_entry,
    multi_env_arg_table_entry,
    resolve_region,
    resolve_target_env,
    resolve_target_envs,
)


def _build_parser():
    """Return an argparse parser with the shared env arg attached."""
    parser = argparse.ArgumentParser()
    _, env_arg = env_arg_table_entry()
    env_arg.add_to_parser(parser)
    return parser


class TestPreviewEnvConstant(unittest.TestCase):
    def test_preview_env_value(self):
        # Document the default. Several leaf commands rely on this
        # exact string when they fall back to the preview environment.
        self.assertEqual(PREVIEW_ENV, 'preview')


class TestResolveTargetEnv(unittest.TestCase):
    def test_explicit_long_form_resolves_to_value(self):
        parser = _build_parser()
        ns = parser.parse_args(['--env', 'staging'])
        self.assertEqual(resolve_target_env(ns), 'staging')

    def test_explicit_short_form_resolves_to_value(self):
        parser = _build_parser()
        ns = parser.parse_args(['-e', 'prod'])
        self.assertEqual(resolve_target_env(ns), 'prod')

    def test_omitted_flag_defaults_to_preview(self):
        parser = _build_parser()
        ns = parser.parse_args([])
        self.assertEqual(resolve_target_env(ns), 'preview')
        # Cross-check: the namespace itself carries the default so
        # downstream code that reads ``parsed_args.env`` directly
        # also sees 'preview' without a None-check.
        self.assertEqual(ns.env, 'preview')

    def test_namespace_without_env_attribute_defaults_to_preview(self):
        # ``getattr(parsed_args, 'env', None) or PREVIEW_ENV`` covers
        # the case where the arg table somehow didn't contribute an
        # env attribute (defensive — shouldn't happen in practice).
        ns = types.SimpleNamespace()
        self.assertEqual(resolve_target_env(ns), 'preview')

    def test_explicit_empty_string_defaults_to_preview(self):
        # An explicit empty string is falsy, so the ``or PREVIEW_ENV``
        # fallback engages — this matches the documented "single
        # defaulting site" behavior.
        ns = types.SimpleNamespace(env='')
        self.assertEqual(resolve_target_env(ns), 'preview')


class TestEnvArgumentAddToParser(unittest.TestCase):
    def test_registers_both_option_strings_on_a_single_argparse_call(self):
        # Spy on ``parser.add_argument`` and assert it is called
        # exactly once with both '--env' and '-e' as positional args
        # — this is the load-bearing invariant from the design
        # (mirrors integration/utils._ShortAliasArgument).
        parser = mock.MagicMock(spec=argparse.ArgumentParser)
        _, env_arg = env_arg_table_entry()
        env_arg.add_to_parser(parser)

        parser.add_argument.assert_called_once()
        args, kwargs = parser.add_argument.call_args
        self.assertEqual(args[0], '--env')
        self.assertEqual(args[1], '-e')
        self.assertEqual(kwargs.get('default'), PREVIEW_ENV)

    def test_long_and_short_forms_share_the_same_dest(self):
        # End-to-end: both option strings populate the same
        # namespace attribute. argparse derives the dest from the
        # first positional ('--env'), so this confirms the alias
        # wiring without needing to assert the explicit ``dest``
        # kwarg.
        parser = _build_parser()
        ns_long = parser.parse_args(['--env', 'staging'])
        ns_short = parser.parse_args(['-e', 'staging'])
        self.assertEqual(ns_long.env, 'staging')
        self.assertEqual(ns_short.env, 'staging')

    def test_arg_table_entry_returns_env_keyed_pair(self):
        # The returned pair is consumed by leaf commands' arg-table
        # builders as ``arg_table['env'] = _EnvArgument(...)``.
        name, env_arg = env_arg_table_entry()
        self.assertEqual(name, 'env')
        self.assertIsInstance(env_arg, _EnvArgument)

    def test_add_to_parser_forwards_optional_kwargs(self):
        # ``_EnvArgument.add_to_parser`` mirrors
        # ``CustomArgument.add_to_parser`` -- when the user-facing
        # constructor sets any of ``dest``, ``action``, ``choices``,
        # ``nargs``, or ``const`` they must each be forwarded to
        # ``parser.add_argument``. The shipped ``env_arg_table_entry``
        # only sets ``default`` and ``required``, so we construct a
        # second ``_EnvArgument`` with all the optional kwargs set
        # to pin the forwarding contract -- protecting against a
        # regression where the override drops one of the branches.
        env_arg = _EnvArgument(
            name='env',
            help_text='custom',
            dest='target_env',
            action='store',
            default='preview',
            required=True,
            choices=['preview', 'staging', 'prod'],
            nargs='?',
            const='preview',
        )
        parser = mock.MagicMock(spec=argparse.ArgumentParser)
        env_arg.add_to_parser(parser)

        parser.add_argument.assert_called_once()
        args, kwargs = parser.add_argument.call_args
        self.assertEqual(args, ('--env', '-e'))
        # Each non-None constructor arg lands in the kwargs dict so
        # argparse picks it up when building the action.
        self.assertEqual(kwargs.get('dest'), 'target_env')
        self.assertEqual(kwargs.get('action'), 'store')
        self.assertEqual(kwargs.get('default'), 'preview')
        self.assertEqual(kwargs.get('required'), True)
        self.assertEqual(
            kwargs.get('choices'),
            ['preview', 'staging', 'prod'],
        )
        self.assertEqual(kwargs.get('nargs'), '?')
        self.assertEqual(kwargs.get('const'), 'preview')


class TestSingleEnvArgumentRejectsSeveral(unittest.TestCase):
    """The read commands take one environment, so a second ``-e`` or a
    comma-separated list is a usage error, instead of argparse's silent
    last-one-wins or a service-side not-found."""

    def _parse(self, argv):
        parser = argparse.ArgumentParser(exit_on_error=False)
        _, env_arg = env_arg_table_entry()
        env_arg.add_to_parser(parser)
        return parser.parse_args(argv)

    def test_second_occurrence_names_both_values(self):
        with self.assertRaises(argparse.ArgumentError) as ctx:
            self._parse(['-e', 'preview', '--env', 'production'])
        message = str(ctx.exception)
        self.assertIn('--env/-e', message)
        self.assertIn("('preview', then 'production')", message)
        self.assertIn('run it once per environment', message)

    def test_the_same_value_twice_is_also_rejected(self):
        with self.assertRaises(argparse.ArgumentError):
            self._parse(['-e', 'preview', '-e', 'preview'])

    def test_comma_separated_list_names_the_value(self):
        for value in ('preview,production', 'preview,'):
            with self.subTest(value=value):
                with self.assertRaises(argparse.ArgumentError) as ctx:
                    self._parse(['-e', value])
                message = str(ctx.exception)
                self.assertIn(
                    f"got a comma-separated list ('{value}')",
                    message,
                )
                self.assertIn('run it once per environment', message)

    def test_one_occurrence_and_the_default_still_parse(self):
        self.assertEqual(self._parse(['-e', 'production']).env, 'production')
        self.assertEqual(self._parse([]).env, PREVIEW_ENV)

    def test_each_read_command_rejects_it_before_any_call(self):
        from awscli.argparser import ArgParseException
        from awscli.customizations.amplifygen3.var.download import (
            VarDownloadCommand,
        )
        from awscli.customizations.amplifygen3.var.get import VarGetCommand
        from awscli.customizations.amplifygen3.var.list import VarListCommand

        session = mock.MagicMock()
        session.emit_first_non_none_response.return_value = None
        session.user_agent_extra = ''
        for command_cls, module, positional in (
            (VarGetCommand, 'get', ['API_URL']),
            (VarListCommand, 'list', []),
            (VarDownloadCommand, 'download', ['out.env']),
        ):
            for env_args, expected in (
                (
                    ['-e', 'preview', '-e', 'production'],
                    "given more than once ('preview', then 'production')",
                ),
                (
                    ['-e', 'preview,production'],
                    "got a comma-separated list ('preview,production')",
                ),
            ):
                with (
                    self.subTest(command=module, env=env_args),
                    mock.patch(
                        f'awscli.customizations.amplifygen3.var.{module}.'
                        'AmplifyApiClient',
                    ) as api_cls,
                ):
                    with self.assertRaises(ArgParseException) as ctx:
                        command_cls(session)(
                            positional + env_args,
                            mock.MagicMock(),
                        )
                    self.assertIn(expected, str(ctx.exception))
                    api_cls.assert_not_called()


def _build_multi_env_parser():
    """Return an argparse parser with the repeatable env arg attached."""
    parser = argparse.ArgumentParser()
    _, env_arg = multi_env_arg_table_entry()
    env_arg.add_to_parser(parser)
    return parser


class TestMultiEnvArgTableEntry(unittest.TestCase):
    """The repeatable ``--env`` / ``-e`` binding used by ``var set``."""

    def test_returns_env_keyed_pair(self):
        name, env_arg = multi_env_arg_table_entry()
        self.assertEqual(name, 'env')
        self.assertEqual(env_arg.name, 'env')

    def test_argument_model_is_cleared(self):
        # Load-bearing: a CustomArgument without ``nargs`` builds a
        # scalar-string ``argument_model``, and ``BasicCommand.__call__``
        # would validate the appended list against it and raise a
        # botocore ParamValidationError before ``_run_main`` runs.
        _, env_arg = multi_env_arg_table_entry()
        self.assertIsNone(env_arg.argument_model)

    def test_registers_both_option_strings(self):
        parser = mock.MagicMock(spec=argparse.ArgumentParser)
        _, env_arg = multi_env_arg_table_entry()
        env_arg.add_to_parser(parser)
        parser.add_argument.assert_called_once()
        args, kwargs = parser.add_argument.call_args
        self.assertEqual(args, ('--env', '-e'))
        self.assertEqual(kwargs.get('action'), 'append')

    def test_no_argparse_default(self):
        # argparse's append action copies the current value before
        # appending, so a scalar ``'preview'`` default would raise
        # ``AttributeError: 'str' object has no attribute 'append'`` on
        # the first ``-e``. The fallback lives in resolve_target_envs.
        _, env_arg = multi_env_arg_table_entry()
        parser = mock.MagicMock(spec=argparse.ArgumentParser)
        env_arg.add_to_parser(parser)
        _, kwargs = parser.add_argument.call_args
        self.assertNotIn('default', kwargs)
        self.assertIsNone(_build_multi_env_parser().parse_args([]).env)

    def test_repeated_occurrences_accumulate_in_order(self):
        parser = _build_multi_env_parser()
        self.assertEqual(
            parser.parse_args(
                ['-e', 'preview', '--env', 'production', '-e', 'staging'],
            ).env,
            ['preview', 'production', 'staging'],
        )


class TestResolveTargetEnvs(unittest.TestCase):
    """``resolve_target_envs`` normalizes the repeatable ``--env``."""

    def _resolve(self, env):
        return resolve_target_envs(types.SimpleNamespace(env=env))

    def test_omitted_env_defaults_to_preview(self):
        # Parity with the single-env ``resolve_target_env`` fallback:
        # no ``--env`` means the preview environment.
        self.assertEqual(self._resolve(None), [PREVIEW_ENV])

    def test_empty_list_defaults_to_preview(self):
        self.assertEqual(self._resolve([]), [PREVIEW_ENV])

    def test_missing_attribute_defaults_to_preview(self):
        self.assertEqual(
            resolve_target_envs(types.SimpleNamespace()),
            [PREVIEW_ENV],
        )

    def test_single_element_list(self):
        self.assertEqual(self._resolve(['staging']), ['staging'])

    def test_bare_string_accepted(self):
        # Tolerates a scalar so a caller wired with the non-repeatable
        # env arg still resolves correctly.
        self.assertEqual(self._resolve('staging'), ['staging'])

    def test_repeated_values_preserve_order(self):
        self.assertEqual(
            self._resolve(['production', 'preview']),
            ['production', 'preview'],
        )

    def test_comma_separated_value_is_split(self):
        self.assertEqual(
            self._resolve(['preview,production']),
            ['preview', 'production'],
        )

    def test_repeated_and_comma_spellings_can_be_mixed(self):
        self.assertEqual(
            self._resolve(['preview,staging', 'production']),
            ['preview', 'staging', 'production'],
        )

    def test_whitespace_is_stripped(self):
        self.assertEqual(
            self._resolve([' preview ', 'a , b']),
            ['preview', 'a', 'b'],
        )

    def test_empty_segment_raises_amplify_error(self):
        with self.assertRaises(AmplifyError) as ctx:
            self._resolve(['preview', '  '])
        self.assertEqual(
            str(ctx.exception),
            '--env must be a non-empty string.',
        )

    def test_slash_raises_amplify_error(self):
        with self.assertRaises(AmplifyError) as ctx:
            self._resolve(['pre/view'])
        self.assertEqual(
            str(ctx.exception),
            "--env must not contain '/' (got 'pre/view').",
        )

    def test_duplicate_raises_amplify_error(self):
        with self.assertRaises(AmplifyError) as ctx:
            self._resolve(['preview', 'production', 'preview'])
        self.assertEqual(
            str(ctx.exception),
            "--env contains duplicate environment 'preview'.",
        )


class TestResolveRegion(unittest.TestCase):
    """``resolve_region`` follows the region policy of every AWS CLI service
    (delegating to ``resolve_resource_region``): the explicit ``--region``
    flag wins, otherwise the caller's ``AWS_REGION`` / ``AWS_DEFAULT_REGION``
    / profile region, and with neither a clear error. The service is
    regional, so that one region is both the SigV4 signing region and the
    region in the ``EnvironmentArn``.
    """

    def _make_parsed_globals(self, region=None):
        pg = mock.MagicMock()
        pg.region = region
        return pg

    def _make_session(self, config_region=None):
        session = mock.MagicMock()
        session.get_config_variable.return_value = config_region
        return session

    def test_explicit_flag_takes_precedence(self):
        session = self._make_session(config_region='us-east-1')
        pg = self._make_parsed_globals(region='us-west-2')
        self.assertEqual(resolve_region(session, pg), 'us-west-2')

    def test_uses_the_configured_region_when_flag_omitted(self):
        session = self._make_session(config_region='us-west-2')
        pg = self._make_parsed_globals(region=None)
        self.assertEqual(resolve_region(session, pg), 'us-west-2')

    def test_empty_string_flag_counts_as_not_supplied(self):
        session = self._make_session(config_region='eu-west-1')
        pg = self._make_parsed_globals(region='')
        self.assertEqual(resolve_region(session, pg), 'eu-west-1')

    def test_missing_region_attr_uses_the_configured_region(self):
        # Defensive: a parsed_globals without a ``region`` attribute.
        session = self._make_session(config_region='ap-south-1')
        pg = mock.MagicMock(spec=[])  # no ``region`` attribute
        self.assertEqual(resolve_region(session, pg), 'ap-south-1')

    def test_no_region_anywhere_is_a_validation_error(self):
        session = self._make_session(config_region=None)
        pg = self._make_parsed_globals(region=None)
        with self.assertRaises(ValidationError) as ctx:
            resolve_region(session, pg)
        self.assertIn('No AWS region is configured', str(ctx.exception))
        self.assertIn('--region', ctx.exception.hint)


if __name__ == '__main__':
    unittest.main()
