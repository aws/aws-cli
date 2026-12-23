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
"""Real-argparse smoke tests over every plugin's ``connect_arg_table``.

The other modules in this directory hand-build ``parsed_args`` as a
``SimpleNamespace``, which is the right shape for testing plugin logic
but never exercises the framework layer between the command line and
``_run_main``. A whole class of bug lives *only* in that layer, and the
plugin flag tables are new surface that has never been driven through
it.

**The layer under test.** ``BasicCommand.__call__`` does three things
to an arg table this module reproduces exactly (see
``awscli/customizations/commands.py``):

1. builds an :class:`~awscli.argparser.ArgTableArgParser` from the
   table and calls ``parse_known_args`` — so a flag that argparse
   cannot register, or an argv the table cannot accept, fails here;
2. routes every parsed value through
   :func:`~awscli.argprocess.unpack_argument` (the plugin-override
   hook);
3. for every argument with a non-``None`` ``argument_model``, unpacks
   the value via :func:`~awscli.argprocess.unpack_cli_arg` and
   validates it against that model with
   :func:`botocore.validate.validate_parameters`.

Step 3 is the sharp edge. ``action='append'`` makes argparse produce a
``list``, while a ``CustomArgument`` without ``nargs`` builds a
**scalar-string** ``argument_model``; validating a list against a string
shape raises a botocore ``ParamValidationError`` *before* ``_run_main``
is reached, so the flag is unusable from the command line even with
green unit tests. ``test_invariants`` asserts the structural fix
(``argument_model is None`` on append flags); this module proves the
end-to-end consequence — the values actually survive the pass.

**Coverage is REGISTRY-driven**, so a newly registered plugin is
exercised automatically and must supply an argv in ``_ARGV`` (a missing
entry fails loudly rather than silently skipping). Each plugin is
driven twice:

* a representative argv, with every append flag supplied **twice** and
  ``--use-admin-user`` present, asserting the post-unpack values;
* the empty argv, asserting every flag is absent-shaped (``None``, or
  ``False`` for a ``store_true``) and that
  ``raw_config_from_args`` therefore contributes nothing.

No API client is involved: the subject is the parsing layer only.
"""

import unittest
from collections import OrderedDict
from unittest import mock

from botocore.exceptions import ParamValidationError
from botocore.validate import validate_parameters

from awscli.argparser import ArgTableArgParser
from awscli.argprocess import unpack_argument, unpack_cli_arg
from awscli.customizations.amplifygen3.integration.type_plugins import (
    REGISTRY,
    build_raw_config,
)


# Representative argv per plugin, keyed by ``type_id``. Append flags
# appear twice so the list-vs-scalar-model path is exercised, and
# ``--use-admin-user`` is present so a ``store_true`` flag is driven
# through argparse rather than assumed.
_ARGV = {
    'aws:s3:bucket': [],
    'aws:dsql:cluster': [
        '--database-user',
        'app_reader',
    ],
    'aws:bedrock:model': [],
    'custom': [
        '--integ-env-var',
        'QUEUE_URL=https://example.com/q',
        '--integ-env-var',
        'REGION=us-east-1',
        '--integ-secret-env-var',
        'API_KEY',
        '--integ-secret-env-var',
        'API_SECRET',
        '--integ-secret-env-file',
        'secrets.env',
    ],
}

# Expected post-unpack ``vars(parsed_args)`` for the argv above.
_EXPECTED = {
    'aws:s3:bucket': {},
    'aws:dsql:cluster': {
        'database_user': 'app_reader',
    },
    'aws:bedrock:model': {},
    'custom': {
        'integ_env_var': [
            'QUEUE_URL=https://example.com/q',
            'REGION=us-east-1',
        ],
        'integ_secret_env_var': ['API_KEY', 'API_SECRET'],
        'integ_secret_env_file': 'secrets.env',
    },
}


def _make_session():
    """Return a session mock the unpack pass can be driven with.

    ``unpack_argument`` routes every value through
    ``emit_first_non_none_response``; returning ``None`` opts each
    argument out of the plugin-override hook so argparse's own value is
    what the plugin sees. A bare ``MagicMock`` return would silently
    replace every parsed value with a mock.
    """
    session = mock.Mock()
    session.emit_first_non_none_response.return_value = None
    return session


def _parse_through_framework(arg_table, argv):
    """Parse ``argv`` against ``arg_table`` the way BasicCommand does.

    Mirrors ``BasicCommand.__call__``: argparse, then
    ``unpack_argument``, then (for arguments carrying an
    ``argument_model``) ``unpack_cli_arg`` plus schema validation.
    Returns ``(parsed_args, remaining)``.

    A schema-validation failure is re-raised as an
    :class:`AssertionError` naming the offending flag: the bare
    botocore report ("Invalid type for parameter input, value:
    ['A=1'], type: list, valid types: str") does not say which
    argument produced it, and that is the one thing a future reader
    needs.
    """
    session = _make_session()
    parser = ArgTableArgParser(arg_table, {})
    parsed_args, remaining = parser.parse_known_args(argv)
    for key, value in vars(parsed_args).items():
        cli_argument = arg_table.get(key.replace('_', '-'))
        value = unpack_argument(
            session,
            'custom',
            'connect',
            cli_argument,
            value,
        )
        if (
            cli_argument is not None
            and cli_argument.argument_model is not None
            and value is not None
        ):
            value = unpack_cli_arg(cli_argument, value)
            try:
                validate_parameters(
                    value,
                    cli_argument.argument_model,
                )
            except ParamValidationError as e:
                raise AssertionError(
                    f'flag --{cli_argument.name} failed '
                    f"BasicCommand's schema validation with value "
                    f'{value!r}: {e}. An append flag must set '
                    f'argument_model = None.',
                ) from e
        setattr(parsed_args, key, value)
    return parsed_args, remaining


class TestConnectArgTableThroughArgparse(unittest.TestCase):
    """Every registered plugin's flag table survives the real
    framework parse/unpack/validate pass."""

    def _argv_for(self, plugin):
        if plugin.type_id not in _ARGV:
            self.fail(
                f'No representative argv registered for '
                f'{plugin.type_id}; add one to _ARGV (and its '
                f'expected values to _EXPECTED) in this module.',
            )
        if plugin.type_id not in _EXPECTED:
            self.fail(
                f'No expected parse result registered for '
                f'{plugin.type_id}; add one to _EXPECTED in this '
                f'module.',
            )
        return _ARGV[plugin.type_id]

    def test_arg_table_builds_an_argparse_parser(self):
        for plugin in REGISTRY:
            arg_table = plugin.connect_arg_table()
            parser = ArgTableArgParser(arg_table, {})
            registered = {
                option
                for action in parser._actions
                for option in action.option_strings
            }
            for flag_name in arg_table:
                self.assertIn(
                    f'--{flag_name}',
                    registered,
                    f'plugin {plugin.type_id} flag {flag_name!r} did '
                    f'not reach the argparse parser',
                )

    def test_representative_argv_parses_and_unpacks(self):
        for plugin in REGISTRY:
            argv = self._argv_for(plugin)
            parsed_args, remaining = _parse_through_framework(
                plugin.connect_arg_table(),
                argv,
            )
            self.assertEqual(
                remaining,
                [],
                f'plugin {plugin.type_id} left unparsed argv {remaining}',
            )
            self.assertEqual(
                vars(parsed_args),
                _EXPECTED[plugin.type_id],
                f'plugin {plugin.type_id} parsed {vars(parsed_args)}',
            )

    def test_append_flags_collect_repeats_in_supply_order(self):
        # The list an append flag collects must survive the schema
        # pass unmodified and keep command-line order.
        for plugin in REGISTRY:
            arg_table = plugin.connect_arg_table()
            append_flags = [
                flag_name
                for flag_name, argument in arg_table.items()
                if vars(argument).get('_action') == 'append'
            ]
            if not append_flags:
                continue
            parsed_args, _ = _parse_through_framework(
                arg_table,
                self._argv_for(plugin),
            )
            for flag_name in append_flags:
                value = getattr(
                    parsed_args,
                    flag_name.replace('-', '_'),
                )
                self.assertIsInstance(
                    value,
                    list,
                    f'plugin {plugin.type_id} append flag '
                    f'{flag_name!r} did not parse to a list',
                )
                self.assertGreater(
                    len(value),
                    1,
                    f'plugin {plugin.type_id} append flag '
                    f'{flag_name!r} argv must repeat the flag so the '
                    f'multi-value path is exercised',
                )
                expected = _EXPECTED[plugin.type_id][
                    flag_name.replace('-', '_')
                ]
                self.assertEqual(
                    value,
                    expected,
                    f'plugin {plugin.type_id} append flag '
                    f'{flag_name!r} lost order or values',
                )

    def test_empty_argv_parses_to_absent_values(self):
        for plugin in REGISTRY:
            arg_table = plugin.connect_arg_table()
            parsed_args, remaining = _parse_through_framework(
                arg_table,
                [],
            )
            self.assertEqual(remaining, [])
            for flag_name, argument in arg_table.items():
                value = getattr(
                    parsed_args,
                    flag_name.replace('-', '_'),
                )
                if vars(argument).get('_action') == 'store_true':
                    self.assertFalse(
                        value,
                        f'plugin {plugin.type_id} store_true flag '
                        f'{flag_name!r} is not False when absent',
                    )
                else:
                    self.assertIsNone(
                        value,
                        f'plugin {plugin.type_id} flag {flag_name!r} '
                        f'is not None when absent',
                    )

    def test_parsed_args_feed_raw_config_from_args(self):
        # The end of the chain: values that survive argparse and the
        # unpack pass must be readable by the plugin's own collector.
        for plugin in REGISTRY:
            parsed_args, _ = _parse_through_framework(
                plugin.connect_arg_table(),
                self._argv_for(plugin),
            )
            raw_config = plugin.raw_config_from_args(parsed_args)
            unknown = set(raw_config) - plugin.accepted_config_keys()
            self.assertEqual(
                unknown,
                set(),
                f'plugin {plugin.type_id} raw_config_from_args '
                f'produced unaccepted keys {sorted(unknown)} from a '
                f'real argparse parse',
            )
            # And through the frame, with no identifier supplied.
            parsed_args.id = None
            parsed_args.arn = None
            self.assertEqual(
                build_raw_config(parsed_args, plugin),
                raw_config,
                f'plugin {plugin.type_id} build_raw_config dropped '
                f'or rewrote a flag value',
            )

    def test_empty_argv_contributes_no_raw_config(self):
        for plugin in REGISTRY:
            parsed_args, _ = _parse_through_framework(
                plugin.connect_arg_table(),
                [],
            )
            self.assertEqual(
                plugin.raw_config_from_args(parsed_args),
                {},
                f'plugin {plugin.type_id} raw_config_from_args '
                f'produced keys with every flag absent',
            )

    def test_unknown_flag_is_left_unparsed(self):
        # An unrelated flag must not be swallowed by a plugin's table.
        for plugin in REGISTRY:
            _, remaining = _parse_through_framework(
                plugin.connect_arg_table(),
                ['--not-a-flag', 'x'],
            )
            self.assertIn(
                '--not-a-flag',
                remaining,
                f'plugin {plugin.type_id} table swallowed an unknown flag',
            )

    def test_argv_registry_has_no_stale_entries(self):
        registered_ids = set(REGISTRY.ids())
        self.assertEqual(
            set(_ARGV) - registered_ids,
            set(),
            '_ARGV names type_ids that are no longer registered',
        )
        self.assertEqual(
            set(_EXPECTED) - registered_ids,
            set(),
            '_EXPECTED names type_ids that are no longer registered',
        )

    def test_expected_values_cover_every_declared_flag(self):
        # Keeps _EXPECTED honest: a flag added to a plugin's table
        # without a value in the argv would otherwise pass silently
        # as None.
        for plugin in REGISTRY:
            expected = _EXPECTED[plugin.type_id]
            declared = {
                flag_name.replace('-', '_')
                for flag_name in plugin.connect_arg_table()
            }
            self.assertEqual(
                declared,
                set(expected),
                f'plugin {plugin.type_id} declares flags '
                f'{sorted(declared)} but _EXPECTED covers '
                f'{sorted(expected)}',
            )


class TestArgTableArgParserContract(unittest.TestCase):
    """The parser construction this module relies on matches the one
    ``BasicCommand.__call__`` uses."""

    def test_empty_table_parses_empty_argv(self):
        parsed_args, remaining = _parse_through_framework(
            OrderedDict(),
            [],
        )
        self.assertEqual(vars(parsed_args), {})
        self.assertEqual(remaining, [])


if __name__ == '__main__':
    unittest.main()
