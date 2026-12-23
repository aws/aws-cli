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
"""Tests for shared command-side helpers in
:mod:`awscli.customizations.amplifygen3.integration.type_plugins`.

Covers:
* :func:`build_raw_config`
* the :class:`IntegrationTypePlugin` connect hooks:
  :meth:`~IntegrationTypePlugin.connect_arg_table`,
  :meth:`~IntegrationTypePlugin.raw_config_from_args`,
  :attr:`~IntegrationTypePlugin.id_flag_help`,
  :meth:`~IntegrationTypePlugin.connect_description` and
  :meth:`~IntegrationTypePlugin.connect_examples`
"""

import unittest
from collections import OrderedDict
from types import SimpleNamespace

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.integration.type_plugins import (
    IntegrationTypePlugin,
    _validate_config_keys,
    build_raw_config,
)


def _args(**kwargs):
    """Factory for a parsed-args stand-in with both resource
    flags set to ``None`` unless overridden."""
    defaults = {'id': None, 'arn': None}
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


class _PermissiveStubPlugin(IntegrationTypePlugin):
    """Stub plugin that accepts the superset of keys used by the
    helper-layer tests, so ``build_raw_config`` validation
    does not couple these tests to the S3 plugin's schema."""

    type_id = 'aws:permissive:test'
    shorthand = 'permissive'

    def accepted_config_keys(self):
        return frozenset({'id', 'arn', 'bucket-name', 'extra'})

    def build_resource_configuration_from_user_values(
        self, raw_config, current_resource_configuration=None
    ):
        return {self.shorthand: dict(raw_config)}

    def render_resource_reference(self, service_response, stream):
        stream.write('  permissive:  stub\n')


_STUB = _PermissiveStubPlugin()


class TestValidateConfigKeys(unittest.TestCase):
    """Framework-level ``_validate_config_keys`` covers unknown-key
    rejection uniformly across every plugin entry point, so a
    misspelled key is reported rather than silently ignored.
    """

    def setUp(self):
        class _StrictStub(IntegrationTypePlugin):
            type_id = 'aws:strict:thing'
            shorthand = 'strict'

            def accepted_config_keys(self):
                return frozenset({'id', 'arn', 'bucket-name'})

            def build_resource_configuration_from_user_values(
                self, raw_config, current_resource_configuration=None
            ):
                return {'strict': dict(raw_config)}

            def render_resource_reference(self, service_response, stream):
                stream.write('  strict:   stub\n')

        self.plugin = _StrictStub()

    def test_unknown_key_raises_with_sorted_accepted_keys(self):
        with self.assertRaises(ValidationError) as cm:
            _validate_config_keys(self.plugin, {'junk': 'x'})
        self.assertEqual(
            str(cm.exception),
            "Unknown key 'junk' for integration type "
            "'aws:strict:thing'. "
            "Accepted keys: arn, bucket-name, id.",
        )

    def test_accepted_key_passes(self):
        # No raise for a known key.
        _validate_config_keys(self.plugin, {'id': 'x'})

    def test_empty_dict_passes(self):
        _validate_config_keys(self.plugin, {})

    def test_multiple_unknown_keys_reports_first_sorted(self):
        """Sorted order pins the error message so tests are stable
        across dict ordering."""
        with self.assertRaises(ValidationError) as cm:
            _validate_config_keys(
                self.plugin,
                {'zzz': 'x', 'aaa': 'y'},
            )
        self.assertIn("Unknown key 'aaa'", str(cm.exception))

    def test_build_raw_config_invokes_validator(self):
        """End-to-end check: an unknown key raises at
        ``build_raw_config`` time, before the plugin sees the config.
        """

        class _TypoPlugin(_PermissiveStubPlugin):
            def accepted_config_keys(self):
                return frozenset({'id', 'arn'})

            def raw_config_from_args(self, parsed_args):
                return {'bucjet-name': 'x'}

        with self.assertRaises(ValidationError) as cm:
            build_raw_config(_args(), _TypoPlugin())
        self.assertIn("'bucjet-name'", str(cm.exception))


class _FlagStubPlugin(_PermissiveStubPlugin):
    """Stub declaring a flag table so the ABC's default
    ``raw_config_from_args`` mapping can be exercised directly."""

    type_id = 'aws:flagstub:test'
    shorthand = 'flagstub'

    def accepted_config_keys(self):
        return frozenset({'id', 'arn', 'extra', 'multi-word', 'toggle'})

    def connect_arg_table(self):
        table = OrderedDict()
        table['extra'] = CustomArgument(name='extra', help_text='x')
        table['multi-word'] = CustomArgument(
            name='multi-word',
            help_text='y',
        )
        table['toggle'] = CustomArgument(
            name='toggle',
            help_text='z',
            action='store_true',
            default=False,
        )
        return table


class TestConnectArgTableDefaults(unittest.TestCase):
    def test_default_arg_table_is_empty_ordered_dict(self):
        table = _STUB.connect_arg_table()
        self.assertIsInstance(table, OrderedDict)
        self.assertEqual(table, OrderedDict())

    def test_default_id_flag_help_is_none(self):
        self.assertIsNone(_STUB.id_flag_help)

    def test_default_raw_config_from_args_is_empty(self):
        self.assertEqual(_STUB.raw_config_from_args(_args()), {})

    def test_default_description_mentions_shorthand(self):
        self.assertIn('permissive', _STUB.connect_description())

    def test_default_examples_is_none(self):
        self.assertIsNone(_STUB.connect_examples())


class TestDefaultRawConfigFromArgs(unittest.TestCase):
    def setUp(self):
        self.plugin = _FlagStubPlugin()

    def test_maps_flag_names_to_same_named_keys(self):
        parsed_args = _args(
            extra='value',
            multi_word='other',
            toggle=True,
        )
        self.assertEqual(
            self.plugin.raw_config_from_args(parsed_args),
            {'extra': 'value', 'multi-word': 'other', 'toggle': True},
        )

    def test_skips_none_values(self):
        parsed_args = _args(
            extra='value',
            multi_word=None,
            toggle=None,
        )
        self.assertEqual(
            self.plugin.raw_config_from_args(parsed_args),
            {'extra': 'value'},
        )

    def test_skips_false_values(self):
        parsed_args = _args(extra=None, multi_word=None, toggle=False)
        self.assertEqual(
            self.plugin.raw_config_from_args(parsed_args),
            {},
        )

    def test_keeps_empty_string_values(self):
        parsed_args = _args(extra='', multi_word=None, toggle=False)
        self.assertEqual(
            self.plugin.raw_config_from_args(parsed_args),
            {'extra': ''},
        )

    def test_missing_attribute_is_skipped(self):
        # ``parsed_args`` from a command whose table omits the flag.
        self.assertEqual(
            self.plugin.raw_config_from_args(SimpleNamespace()),
            {},
        )


class TestBuildRawConfig(unittest.TestCase):
    def setUp(self):
        self.plugin = _FlagStubPlugin()

    def test_empty_args_returns_empty_dict(self):
        self.assertEqual(build_raw_config(_args(), _STUB), {})

    def test_id_only(self):
        self.assertEqual(
            build_raw_config(_args(id='my-bucket'), _STUB),
            {'id': 'my-bucket'},
        )

    def test_arn_only(self):
        self.assertEqual(
            build_raw_config(_args(arn='arn:aws:s3:::b'), _STUB),
            {'arn': 'arn:aws:s3:::b'},
        )

    def test_id_and_arn_both_set_raises_validation_error(self):
        with self.assertRaises(ValidationError) as cm:
            build_raw_config(
                _args(id='b', arn='arn:aws:s3:::b'),
                _STUB,
            )
        self.assertEqual(
            str(cm.exception),
            '--id and --arn are mutually exclusive.',
        )

    def test_merges_identifier_and_plugin_flags(self):
        parsed_args = _args(
            arn='arn:aws:s3:::b',
            extra='value',
            multi_word=None,
            toggle=False,
        )
        self.assertEqual(
            build_raw_config(parsed_args, self.plugin),
            {'arn': 'arn:aws:s3:::b', 'extra': 'value'},
        )

    def test_rejects_key_the_plugin_does_not_accept(self):
        class _NarrowPlugin(_FlagStubPlugin):
            def accepted_config_keys(self):
                return frozenset({'id', 'arn'})

        parsed_args = _args(extra='value', multi_word=None, toggle=False)
        with self.assertRaises(ValidationError) as cm:
            build_raw_config(parsed_args, _NarrowPlugin())
        message = str(cm.exception)
        self.assertIn("Unknown key 'extra'", message)
        self.assertIn('Accepted keys: arn, id.', message)


class _ReservedKeyStubPlugin(_PermissiveStubPlugin):
    """Stub whose ``raw_config_from_args`` emits frame-owned keys.

    Models the bug the reserved-key guard exists to catch: a plugin
    that hijacks ``id`` / ``arn`` would silently replace the
    identifier the frame resolved from ``--id`` / ``--arn``.
    """

    type_id = 'aws:reserved:test'
    shorthand = 'reserved'

    #: raw_config keys this stub's ``raw_config_from_args`` returns.
    emits: dict = {}

    def raw_config_from_args(self, parsed_args):
        return dict(self.emits)


class TestBuildRawConfigRejectsReservedKeys(unittest.TestCase):
    """``build_raw_config`` rejects a plugin-emitted ``id`` / ``arn``.

    The frame owns both keys; a plugin contribution merged after the
    identifier would win the ``dict.update`` and quietly point the
    integration at a different resource.
    """

    def _plugin(self, emits):
        plugin = _ReservedKeyStubPlugin()
        plugin.emits = emits
        return plugin

    def test_plugin_emitted_arn_replacing_frame_arn_is_rejected(self):
        # Hijack scenario 1: the frame resolved --arn and the plugin
        # emits its own arn, which would overwrite it.
        plugin = self._plugin({'arn': 'arn:aws:s3:::hijacked'})
        with self.assertRaises(ValidationError) as cm:
            build_raw_config(_args(arn='arn:aws:s3:::real'), plugin)
        self.assertEqual(
            str(cm.exception),
            "Plugin 'aws:reserved:test' must not emit reserved "
            "raw_config key 'arn'; --id / --arn are owned by the "
            "connect frame.",
        )

    def test_plugin_emitted_id_and_arn_together_is_rejected(self):
        # Hijack scenario 2: both reserved keys emitted at once. The
        # error names the first in sorted order so the message is
        # stable across dict ordering.
        plugin = self._plugin(
            {'id': 'hijacked', 'arn': 'arn:aws:s3:::hijacked'},
        )
        with self.assertRaises(ValidationError) as cm:
            build_raw_config(_args(), plugin)
        self.assertEqual(
            str(cm.exception),
            "Plugin 'aws:reserved:test' must not emit reserved "
            "raw_config key 'arn'; --id / --arn are owned by the "
            "connect frame.",
        )

    def test_plugin_emitted_id_alone_is_rejected(self):
        plugin = self._plugin({'id': 'hijacked'})
        with self.assertRaises(ValidationError) as cm:
            build_raw_config(_args(), plugin)
        self.assertIn(
            "must not emit reserved raw_config key 'id'",
            str(cm.exception),
        )

    def test_rejection_precedes_the_merge(self):
        # The frame's identifier is never overwritten: the guard runs
        # before ``raw.update(plugin_raw)``, so no partially merged
        # dict escapes.
        plugin = self._plugin({'arn': 'arn:aws:s3:::hijacked'})
        with self.assertRaises(ValidationError):
            build_raw_config(_args(id='real-bucket'), plugin)

    def test_non_reserved_keys_still_merge(self):
        plugin = self._plugin({'extra': 'value'})
        self.assertEqual(
            build_raw_config(_args(id='real-bucket'), plugin),
            {'id': 'real-bucket', 'extra': 'value'},
        )


if __name__ == '__main__':
    unittest.main()
