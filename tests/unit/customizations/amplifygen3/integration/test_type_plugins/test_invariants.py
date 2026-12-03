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
"""Correctness invariants over :data:`REGISTRY`.

Tests parametrize over the live REGISTRY so they pick up future
plugins automatically — these are structural invariants every
registered plugin must uphold, not plugin-specific behavior.
"""

import io
import re
import unittest
from collections import OrderedDict
from types import SimpleNamespace
from unittest import mock

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.type_plugins import (
    REGISTRY,
    build_raw_config,
)


def _plugin_type_sample_configs(plugin):
    """Return known-good raw configs for ``plugin``.

    Tailored per ``type_id``. Plugins without a branch here surface
    via ``self.fail`` in the caller so coverage gaps fail loudly.
    """
    if plugin.type_id == 'aws:s3:bucket':
        return [
            {'id': 'my-bucket'},
            {'arn': 'arn:aws:s3:::my-bucket'},
        ]
    if plugin.type_id == 'aws:bedrock:model':
        # --arn pins one model; a frame-supplied region with no ARN is
        # the all-models integration. ARN first so the canonical
        # render probe has a model id to describe.
        return [
            {
                'arn': (
                    'arn:aws:bedrock:us-west-2::foundation-model/'
                    'anthropic.claude-sonnet-4-20250514-v1:0'
                ),
            },
            {'region': 'us-west-2'},
        ]
    if plugin.type_id == 'custom':
        # custom rejects --id (no service context to build an ARN
        # from); --arn is optional, and an empty config is the
        # env-var-only integration. Any syntactically valid AWS ARN is
        # accepted — no service allowlist. ARN first so the canonical
        # render probe has a resource to describe.
        return [
            {'arn': 'arn:aws:sqs:us-east-1:123456789012:my-queue'},
            {},
        ]
    if plugin.type_id == 'aws:dsql:cluster':
        # DSQL rejects --id; only --arn is a valid
        # build_resource_configuration_from_user_values input.
        # Cluster IDs are exactly 26 lowercase alphanumeric chars
        # (server-assigned).
        return [
            {
                'arn': (
                    'arn:aws:dsql:us-east-1:123456789012:'
                    'cluster/abcdefghij0123456789klmnop'
                ),
            },
        ]
    return []


# A ``--id`` value each plugin's own validators consider well-formed.
# Keyed by ``type_id`` because a bare id is type-specific: an S3
# bucket name and a Bedrock foundation-model id share no grammar.
_ID_PROBES = {
    'aws:s3:bucket': 'my-bucket',
    'aws:bedrock:model': 'anthropic.claude-sonnet-4-20250514-v1:0',
}

# Non-identifier raw_config keys a plugin requires before it will look
# at ``id`` on the create path. Bedrock validates its use-case fields
# first, so a probe without them fails for an unrelated reason.


def _plugin_consumes_bare_id(plugin, probe_id):
    """Return True when ``plugin`` consumes a bare ``{'id': ...}``.

    One path reaches a plugin with the frame-resolved identifier,
    :meth:`build_resource_configuration_from_user_values`. s3 promotes
    a bucket name to an ARN there; the other types reject a bare id
    because it carries no region or account to build an ARN from.
    """
    try:
        plugin.build_resource_configuration_from_user_values(
            {'id': probe_id},
        )
        return True
    except AmplifyError:
        return False


class TestRegistryInvariants(unittest.TestCase):
    """Invariants over the live :data:`REGISTRY` singleton.

    setUp/tearDown snapshot the registry so cross-test mutations
    can't contaminate the invariants run.
    """

    #: Flags the ``connect`` frame registers on every subcommand:
    #: ``_build_shared_connect_args`` (name/env/app/config),
    #: ``_build_identifier_args`` (id/arn) and
    #: ``_build_creation_args`` (prefix/tags/tag). The plugin's own table
    #: is merged in last, so a plugin reusing one of these names
    #: silently overwrites the frame's argument and shadows
    #: load-bearing behavior rather than failing loudly.
    _FRAME_OWNED_FLAGS = frozenset(
        {
            'name',
            'env',
            'app',
            'config',
            'id',
            'arn',
            'prefix',
            'tags',
            'tag',
        }
    )

    def setUp(self):
        self._registry_by_id_snapshot = dict(REGISTRY._by_id)
        self._registry_by_shorthand_snapshot = dict(
            REGISTRY._by_shorthand,
        )

    def tearDown(self):
        REGISTRY._by_id.clear()
        REGISTRY._by_id.update(self._registry_by_id_snapshot)
        REGISTRY._by_shorthand.clear()
        REGISTRY._by_shorthand.update(
            self._registry_by_shorthand_snapshot,
        )

    def test_build_resource_configuration_returns_single_key_equal_to_wire_member(
        self,
    ):
        for plugin in REGISTRY:
            sample_configs = _plugin_type_sample_configs(plugin)
            if not sample_configs:
                self.fail(
                    f'No sample configs registered for '
                    f'{plugin.type_id}; update '
                    f'_plugin_type_sample_configs in this module.',
                )
            for raw_config in sample_configs:
                result = plugin.build_resource_configuration_from_user_values(
                    raw_config
                )
                self.assertEqual(
                    list(result.keys()),
                    [plugin.wire_member],
                    f'plugin {plugin.type_id} build_resource_configuration_from_user_values output '
                    f'{result} for input {raw_config}',
                )

    def test_s3_build_resource_configuration_id_round_trips(self):
        plugin = REGISTRY.get('aws:s3:bucket')
        for name in ['my-bucket', 'a1b', 'some.dotted.name']:
            result = plugin.build_resource_configuration_from_user_values(
                {'id': name}
            )
            arn = result['S3']['BucketArn']
            self.assertTrue(
                arn.endswith(f':::{name}'),
                f'{arn} does not end with :::{name}',
            )

    def test_build_resource_configuration_only_raises_amplify_error(self):
        candidate_inputs = [
            {'junk-key': 'x'},
            {'id': 'INVALID'},
            {'arn': 'not-an-arn'},
            {'bucket-name': 'INVALID'},
            {},
            {'id': 'a', 'arn': 'arn:aws:s3:::b'},
        ]
        for plugin in REGISTRY:
            for raw in candidate_inputs:
                try:
                    plugin.build_resource_configuration_from_user_values(raw)
                except AmplifyError:
                    pass
                except Exception as e:  # noqa: BLE001
                    self.fail(
                        f'plugin {plugin.type_id} build_resource_configuration_from_user_values'
                        f'({raw!r}) raised unmapped {type(e).__name__}: '
                        f'{e}',
                    )

    def test_registry_round_trips_every_registered_plugin(self):
        for plugin in REGISTRY:
            self.assertIs(REGISTRY.get(plugin.type_id), plugin)
            self.assertIs(
                REGISTRY.get_by_shorthand(plugin.shorthand),
                plugin,
            )

    def test_plugin_identity_fields_match_convention(self):
        # Every registered plugin's type_id must satisfy the
        # registry's pattern: ``namespace:category:name``, or a bare
        # lowercase name for catalog types with no namespace (the
        # the service's ``custom``). Shorthand is independent of type_id —
        # not asserted to match the middle segment.
        pattern = re.compile(r'^[a-z][a-z0-9-]*(:[a-z0-9-]+:[a-z0-9-]+)?$')
        for plugin in REGISTRY:
            self.assertTrue(
                pattern.match(plugin.type_id),
                f'{plugin.type_id} does not match pattern',
            )

    def test_every_wire_member_exists_in_the_service_model(self):
        # The union key is a wire contract, so pin it against the shipped
        # model rather than against another CLI string. This is the guard
        # that catches a member rename (``s3`` -> ``S3``) instead of
        # letting every request fail parameter validation at runtime.
        from awscli.botocore.loaders import create_loader
        from awscli.customizations.amplifygen3.api import SERVICE_NAME

        model = create_loader().load_service_model(
            SERVICE_NAME,
            'service-2',
            '2025-09-18',
        )
        members = set(model['shapes']['ResourceConfiguration']['members'])
        for plugin in REGISTRY:
            self.assertIn(
                plugin.wire_member,
                members,
                f'{plugin.type_id} wire_member {plugin.wire_member!r} is '
                f'not a ResourceConfiguration member; model has '
                f'{sorted(members)}',
            )

    def test_render_resource_reference_first_line_matches_canonical_format(
        self,
    ):
        line_pattern = re.compile(r'^  [A-Z][A-Za-z ]*:\s+.+$')
        for plugin in REGISTRY:
            sample_configs = _plugin_type_sample_configs(plugin)
            if not sample_configs:
                self.fail(
                    f'No sample configs registered for '
                    f'{plugin.type_id}; update '
                    f'_plugin_type_sample_configs in this module.',
                )
            # Build a plugin-shaped ``ResourceConfiguration`` so the
            # render method has data to read.
            resource_configuration = (
                plugin.build_resource_configuration_from_user_values(
                    sample_configs[0],
                )
            )
            service_response = {
                'IntegrationName': 'uploads',
                'IntegrationTypeId': plugin.type_id,
                'ResourceConfiguration': resource_configuration,
                'EnvironmentVariables': [],
            }
            stream = io.StringIO()
            plugin.render_resource_reference(service_response, stream)
            lines = [
                line for line in stream.getvalue().splitlines() if line.strip()
            ]
            self.assertTrue(
                lines,
                f'plugin {plugin.type_id} render_resource_reference '
                f'produced no non-empty lines',
            )
            self.assertTrue(
                line_pattern.match(lines[0]),
                f'plugin {plugin.type_id} first line {lines[0]!r} '
                f'does not match canonical format',
            )

    def test_connect_arg_table_is_ordered_and_kebab_case(self):
        key_pattern = re.compile(r'^[a-z][a-z0-9]*(-[a-z0-9]+)*$')
        for plugin in REGISTRY:
            arg_table = plugin.connect_arg_table()
            self.assertIsInstance(
                arg_table,
                OrderedDict,
                f'plugin {plugin.type_id} connect_arg_table is not '
                f'an OrderedDict',
            )
            for flag_name, argument in arg_table.items():
                self.assertTrue(
                    key_pattern.match(flag_name),
                    f'plugin {plugin.type_id} flag {flag_name!r} is '
                    f'not kebab-case',
                )
                self.assertEqual(
                    argument.name,
                    flag_name,
                    f'plugin {plugin.type_id} flag {flag_name!r} '
                    f'does not match its CustomArgument name',
                )
                self.assertTrue(
                    argument.documentation.strip(),
                    f'plugin {plugin.type_id} flag {flag_name!r} '
                    f'has no help text',
                )

    def test_connect_arg_table_append_flags_clear_argument_model(self):
        # BasicCommand's schema validation rejects the list an append
        # flag collects unless argument_model is cleared.
        for plugin in REGISTRY:
            for flag_name, argument in plugin.connect_arg_table().items():
                if vars(argument).get('_action') != 'append':
                    continue
                self.assertIsNone(
                    argument.argument_model,
                    f'plugin {plugin.type_id} append flag '
                    f'{flag_name!r} keeps a non-None argument_model',
                )

    def test_raw_config_from_args_keys_are_accepted_config_keys(self):
        # Whatever a plugin collects off its own flags must pass the
        # frame's unknown-key guard.
        for plugin in REGISTRY:
            parsed_args = SimpleNamespace(
                name='uploads',
                **{
                    flag_name.replace('-', '_'): 'value'
                    for flag_name in plugin.connect_arg_table()
                },
            )
            raw_config = plugin.raw_config_from_args(parsed_args)
            unknown = set(raw_config) - plugin.accepted_config_keys()
            self.assertEqual(
                unknown,
                set(),
                f'plugin {plugin.type_id} raw_config_from_args '
                f'produced unaccepted keys {sorted(unknown)}',
            )

    def test_raw_config_from_args_omits_unsupplied_flags(self):
        for plugin in REGISTRY:
            parsed_args = SimpleNamespace(
                name='uploads',
                **{
                    flag_name.replace('-', '_'): None
                    for flag_name in plugin.connect_arg_table()
                },
            )
            self.assertEqual(
                plugin.raw_config_from_args(parsed_args),
                {},
                f'plugin {plugin.type_id} raw_config_from_args '
                f'produced keys for unsupplied flags',
            )

    def test_build_raw_config_merges_identifier_with_plugin_flags(self):
        for plugin in REGISTRY:
            parsed_args = SimpleNamespace(
                name='uploads',
                id=None,
                arn='arn:aws:sqs:us-east-1:123456789012:my-queue',
                **{
                    flag_name.replace('-', '_'): None
                    for flag_name in plugin.connect_arg_table()
                },
            )
            self.assertEqual(
                build_raw_config(parsed_args, plugin),
                {'arn': 'arn:aws:sqs:us-east-1:123456789012:my-queue'},
                f'plugin {plugin.type_id} build_raw_config dropped '
                f'or rewrote the identifier',
            )

    def test_build_raw_config_rejects_id_and_arn_together(self):
        for plugin in REGISTRY:
            parsed_args = SimpleNamespace(
                name='uploads',
                id='x',
                arn='arn:aws:s3:::b',
            )
            with self.assertRaises(ValidationError):
                build_raw_config(parsed_args, plugin)

    def test_id_flag_help_is_a_non_empty_string_or_none(self):
        for plugin in REGISTRY:
            help_text = plugin.id_flag_help
            if help_text is None:
                continue
            self.assertIsInstance(help_text, str)
            self.assertTrue(
                help_text.strip(),
                f'plugin {plugin.type_id} id_flag_help is blank',
            )

    def test_connect_arg_table_does_not_shadow_frame_flags(self):
        for plugin in REGISTRY:
            shadowed = (
                set(plugin.connect_arg_table()) & self._FRAME_OWNED_FLAGS
            )
            self.assertEqual(
                shadowed,
                set(),
                f'plugin {plugin.type_id} connect_arg_table declares '
                f'frame-owned flag(s) {sorted(shadowed)}',
            )

    def test_id_flag_help_tracks_id_support(self):
        # Both directions: declaring --id means the flag is
        # registered on the subcommand, so the plugin must consume a
        # well-formed bare id; not declaring it means the flag is
        # absent, so a bare id must be rejected.
        for plugin in REGISTRY:
            declares_id = plugin.id_flag_help is not None
            probe_id = _ID_PROBES.get(plugin.type_id, 'probe-id')
            if declares_id and plugin.type_id not in _ID_PROBES:
                self.fail(
                    f'No --id probe registered for '
                    f'{plugin.type_id}; add one to _ID_PROBES in '
                    f'this module.',
                )
            consumes_id = _plugin_consumes_bare_id(plugin, probe_id)
            self.assertEqual(
                consumes_id,
                declares_id,
                f'plugin {plugin.type_id} '
                f'id_flag_help set={declares_id} but consumes a bare '
                f'--id={consumes_id}',
            )

    def test_connect_description_is_non_empty(self):
        for plugin in REGISTRY:
            description = plugin.connect_description()
            self.assertIsInstance(description, str)
            self.assertTrue(
                description.strip(),
                f'plugin {plugin.type_id} connect_description is blank',
            )

    def test_connect_examples_are_none_or_non_empty(self):
        for plugin in REGISTRY:
            examples = plugin.connect_examples()
            if examples is None:
                continue
            self.assertIsInstance(examples, str)
            self.assertIn(
                f'connect {plugin.shorthand}',
                examples,
                f'plugin {plugin.type_id} examples do not invoke '
                f'its own subcommand',
            )


if __name__ == '__main__':
    unittest.main()
