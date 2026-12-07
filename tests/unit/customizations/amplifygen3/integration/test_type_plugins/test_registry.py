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
"""Tests for
:class:`awscli.customizations.amplifygen3.integration.type_plugins.IntegrationTypePluginRegistry`.

Uses stub plugin classes defined in this test module rather than
the real :class:`S3IntegrationPlugin` so the registry tests stay
insulated from plugin-specific behavior changes.
"""

import io
import unittest

from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.integration.type_plugins import (
    IntegrationTypePlugin,
    IntegrationTypePluginRegistry,
)


class _BaseStubPlugin(IntegrationTypePlugin):
    """Minimal concrete plugin for registry tests.

    Every abstract method has a trivial implementation; tests
    override :attr:`type_id` (and optionally :attr:`shorthand`) via
    subclassing or by setting class attributes directly.
    """

    type_id = 'aws:stub:one'

    @property
    def wire_member(self):
        """Stand-in union member for registry tests.

        Real plugins declare this explicitly because it is a wire
        contract; these stubs never reach the wire, so deriving it from
        the shorthand keeps the registry tests focused on registration.
        """
        return self.shorthand.title()

    def accepted_config_keys(self):
        return frozenset({'id', 'arn'})

    def build_resource_configuration_from_user_values(
        self, raw_config, current_resource_configuration=None
    ):
        return {self.wire_member: {}}

    def render_resource_reference(self, service_response, stream):
        stream.write(f'  {self.shorthand}:  value\n')


class TestIntegrationTypePluginRegistry(unittest.TestCase):
    def setUp(self):
        self.registry = IntegrationTypePluginRegistry()

    # -- register happy path ---------------------------------------

    def test_register_adds_plugin_to_both_lookup_tables(self):
        class P(_BaseStubPlugin):
            type_id = 'aws:foo:bar'
            shorthand = 'foo'

        p = P()
        self.registry.register(p)

        self.assertIs(self.registry.get('aws:foo:bar'), p)
        self.assertIs(self.registry.get_by_shorthand('foo'), p)

    # -- duplicate id rejection ------------------------------------

    def test_register_rejects_duplicate_type_id(self):
        class P(_BaseStubPlugin):
            type_id = 'aws:foo:bar'
            shorthand = 'foo'

        self.registry.register(P())
        with self.assertRaises(AmplifyError) as cm:
            self.registry.register(P())
        self.assertEqual(
            str(cm.exception),
            "Duplicate integration type plugin registration: 'aws:foo:bar'.",
        )

    # -- type_id pattern enforcement -------------------------------

    def test_register_rejects_non_lowercase_namespace(self):
        """The relaxed module pattern still rejects uppercase."""

        class P(_BaseStubPlugin):
            type_id = 'aws:Foo:bar'

        with self.assertRaises(AmplifyError) as cm:
            self.registry.register(P())
        self.assertIn(
            "violates pattern",
            str(cm.exception),
        )

    def test_register_accepts_non_aws_namespace(self):
        """The relaxed pattern is namespace-agnostic — a third-party /
        external-auth plugin can register without an ``aws:`` prefix.
        """

        class P(_BaseStubPlugin):
            type_id = 'acme:auth:custom'

        plugin_instance = P()
        self.registry.register(plugin_instance)
        self.assertIs(
            self.registry.get('acme:auth:custom'),
            plugin_instance,
        )

    def test_register_accepts_bare_single_segment_type_id(self):
        """Catalog types with no namespace register too — the service
        registers the custom type as the bare string ``custom``.
        Such a plugin must declare ``shorthand`` itself.
        """

        class P(_BaseStubPlugin):
            type_id = 'custom'
            shorthand = 'custom'

        plugin_instance = P()
        self.registry.register(plugin_instance)
        self.assertIs(self.registry.get('custom'), plugin_instance)
        self.assertIs(
            self.registry.get_by_shorthand('custom'),
            plugin_instance,
        )

    def test_register_rejects_type_id_with_wrong_segment_count(self):
        class P(_BaseStubPlugin):
            type_id = 'aws:foo'

        with self.assertRaises(AmplifyError):
            self.registry.register(P())

    # -- shorthand handling ----------------------------------------

    def test_shorthand_defaults_to_type_id_middle_segment(self):
        """When a plugin doesn't declare ``shorthand``, the base
        property derives it from ``type_id``."""

        class P(_BaseStubPlugin):
            type_id = 'aws:foo:bar'

        self.assertEqual(P().shorthand, 'foo')

    def test_plugin_can_override_shorthand_independently(self):
        """``shorthand`` is independent of ``type_id`` — a plugin
        whose user-facing CLI value diverges from the catalog
        middle segment can override."""

        class P(_BaseStubPlugin):
            type_id = 'aws:foo:bar'
            shorthand = 'storage'

        plugin_instance = P()
        self.registry.register(plugin_instance)
        self.assertIs(
            self.registry.get_by_shorthand('storage'),
            plugin_instance,
        )

    def test_register_rejects_duplicate_shorthand(self):
        """Two plugins with distinct ``type_id``\\ s sharing a middle
        segment both claim the same shorthand; the second
        registration is rejected."""

        class First(_BaseStubPlugin):
            type_id = 'aws:foo:bar'
            shorthand = 'foo'

        class Second(_BaseStubPlugin):
            type_id = 'aws:foo:baz'
            shorthand = 'foo'

        self.registry.register(First())
        with self.assertRaises(AmplifyError) as cm:
            self.registry.register(Second())
        message = str(cm.exception)
        self.assertIn("Duplicate shorthand 'foo'", message)
        self.assertIn("'aws:foo:bar'", message)

    # -- get / get_by_shorthand failure paths ----------------------

    def test_get_unknown_type_id_raises_with_available_list(self):
        class P(_BaseStubPlugin):
            type_id = 'aws:foo:bar'
            shorthand = 'foo'

        self.registry.register(P())
        with self.assertRaises(AmplifyError) as cm:
            self.registry.get('aws:missing:type')
        self.assertEqual(
            str(cm.exception),
            "Integration type 'aws:missing:type' is not supported "
            "by this CLI version. Available types: aws:foo:bar.",
        )

    def test_get_unknown_on_empty_registry_says_none(self):
        with self.assertRaises(AmplifyError) as cm:
            self.registry.get('aws:missing:type')
        self.assertIn('Available types: (none).', str(cm.exception))

    def test_get_by_shorthand_unknown_raises_with_available_list(
        self,
    ):
        class P(_BaseStubPlugin):
            type_id = 'aws:foo:bar'
            shorthand = 'foo'

        self.registry.register(P())
        with self.assertRaises(AmplifyError) as cm:
            self.registry.get_by_shorthand('missing')
        self.assertEqual(
            str(cm.exception),
            "Unsupported integration type 'missing'. Available types: foo.",
        )

    def test_get_by_shorthand_unknown_on_empty_registry_says_none(
        self,
    ):
        with self.assertRaises(AmplifyError) as cm:
            self.registry.get_by_shorthand('missing')
        self.assertIn('Available types: (none).', str(cm.exception))

    # -- unregister ------------------------------------------------

    def test_unregister_removes_from_both_tables(self):
        class P(_BaseStubPlugin):
            type_id = 'aws:foo:bar'
            shorthand = 'foo'

        p = P()
        self.registry.register(p)
        self.registry.unregister(p)

        with self.assertRaises(AmplifyError):
            self.registry.get('aws:foo:bar')
        with self.assertRaises(AmplifyError):
            self.registry.get_by_shorthand('foo')

    def test_unregister_is_idempotent(self):
        class P(_BaseStubPlugin):
            type_id = 'aws:foo:bar'
            shorthand = 'foo'

        # Calling unregister on an unregistered plugin is a no-op
        # (doesn't raise) so test tearDown helpers don't need to
        # guard against 'already cleaned up' branches.
        self.registry.unregister(P())

    # -- deterministic ordering ------------------------------------

    def test_ids_returns_alphabetical_order(self):
        for type_id, short in [
            ('aws:zeta:one', 'zeta'),
            ('aws:alpha:one', 'alpha'),
            ('aws:mu:one', 'mu'),
        ]:

            class P(_BaseStubPlugin):
                pass

            P.type_id = type_id
            P.shorthand = short
            self.registry.register(P())

        self.assertEqual(
            self.registry.ids(),
            ['aws:alpha:one', 'aws:mu:one', 'aws:zeta:one'],
        )

    def test_shorthands_returns_alphabetical_order(self):
        for type_id, short in [
            ('aws:zeta:one', 'zeta'),
            ('aws:alpha:one', 'alpha'),
            ('aws:mu:one', 'mu'),
        ]:

            class P(_BaseStubPlugin):
                pass

            P.type_id = type_id
            P.shorthand = short
            self.registry.register(P())

        self.assertEqual(
            self.registry.shorthands(),
            ['alpha', 'mu', 'zeta'],
        )

    def test_iter_yields_plugins_in_alphabetical_type_id_order(self):
        plugins = []
        for type_id, short in [
            ('aws:zeta:one', 'zeta'),
            ('aws:alpha:one', 'alpha'),
            ('aws:mu:one', 'mu'),
        ]:

            class P(_BaseStubPlugin):
                pass

            P.type_id = type_id
            P.shorthand = short
            p = P()
            plugins.append(p)
            self.registry.register(p)

        iterated = list(self.registry)
        self.assertEqual(
            [p.type_id for p in iterated],
            ['aws:alpha:one', 'aws:mu:one', 'aws:zeta:one'],
        )

    def test_iter_on_empty_registry_yields_nothing(self):
        self.assertEqual(list(self.registry), [])


class TestModuleLevelRegistry(unittest.TestCase):
    """Smoke tests for the module-level :data:`REGISTRY` singleton."""

    def test_registry_has_s3_plugin_registered(self):
        from awscli.customizations.amplifygen3.integration.type_plugins import (
            REGISTRY,
        )

        self.assertIn('aws:s3:bucket', REGISTRY.ids())
        self.assertIn('s3', REGISTRY.shorthands())

    def test_registry_get_s3_returns_s3_plugin_instance(self):
        from awscli.customizations.amplifygen3.integration.type_plugins import (
            REGISTRY,
        )
        from awscli.customizations.amplifygen3.integration.type_plugins.s3 import (
            S3IntegrationPlugin,
        )

        plugin = REGISTRY.get('aws:s3:bucket')
        self.assertIsInstance(plugin, S3IntegrationPlugin)

    def test_registry_get_by_shorthand_s3_returns_same_instance(self):
        from awscli.customizations.amplifygen3.integration.type_plugins import (
            REGISTRY,
        )

        self.assertIs(
            REGISTRY.get('aws:s3:bucket'),
            REGISTRY.get_by_shorthand('s3'),
        )


if __name__ == '__main__':
    unittest.main()
