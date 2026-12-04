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
"""Tests for helpers in
:mod:`awscli.customizations.amplifygen3.integration.utils`.

This file is the single home for their unit tests.
"""

import io
import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.integration.env_vars import (
    EnvVar,
    EnvVarSpec,
    PLAINTEXT,
    SENSITIVE,
)
from awscli.customizations.amplifygen3.integration.type_plugins.s3 import (
    S3IntegrationPlugin,
)
from awscli.customizations.amplifygen3.integration.utils import (
    DEFAULT_CONNECT_ENV,
    EFFECT_PENDING,
    EFFECT_REMOVED,
    EFFECT_UPDATED,
    _is_resource_conflict,
    _resolve_local_app_name,
    _UsageError,
    _validate_connect_env,
    _validate_connect_name,
    parse_connect_envs_strict,
    print_integration_detail,
    render_env_var_summary,
    full_mode_steps,
    render_full_mode_note,
    render_redeploy_note,
    resolve_resource_region,
)


class TestValidateConnectName(unittest.TestCase):
    def test_happy_path_returns_stripped_value(self):
        self.assertEqual(_validate_connect_name('my_db'), 'my_db')

    def test_leading_and_trailing_whitespace_is_stripped(self):
        self.assertEqual(_validate_connect_name('  my_db  '), 'my_db')

    def test_none_is_treated_as_empty(self):
        with self.assertRaises(_UsageError) as cm:
            _validate_connect_name(None)
        self.assertEqual(
            str(cm.exception),
            '--name must be a non-empty string.',
        )

    def test_empty_string_is_rejected(self):
        with self.assertRaises(_UsageError) as cm:
            _validate_connect_name('')
        self.assertEqual(
            str(cm.exception),
            '--name must be a non-empty string.',
        )

    def test_whitespace_only_is_rejected(self):
        with self.assertRaises(_UsageError) as cm:
            _validate_connect_name('   ')
        self.assertEqual(
            str(cm.exception),
            '--name must be a non-empty string.',
        )

    def test_slash_in_middle_is_rejected(self):
        with self.assertRaises(_UsageError) as cm:
            _validate_connect_name('foo/bar')
        self.assertEqual(
            str(cm.exception),
            "--name must not contain '/' (got 'foo/bar').",
        )

    def test_slash_at_leading_edge_is_rejected(self):
        with self.assertRaises(_UsageError) as cm:
            _validate_connect_name('/foo')
        self.assertEqual(
            str(cm.exception),
            "--name must not contain '/' (got '/foo').",
        )

    def test_slash_at_trailing_edge_is_rejected(self):
        with self.assertRaises(_UsageError) as cm:
            _validate_connect_name('foo/')
        self.assertEqual(
            str(cm.exception),
            "--name must not contain '/' (got 'foo/').",
        )

    def test_exactly_140_chars_is_accepted(self):
        value = 'a' * 140
        self.assertEqual(_validate_connect_name(value), value)

    def test_141_chars_is_rejected(self):
        value = 'a' * 141
        with self.assertRaises(_UsageError) as cm:
            _validate_connect_name(value)
        self.assertEqual(
            str(cm.exception),
            '--name exceeds the 140-character limit (got 141 chars).',
        )

    def test_slash_check_fires_before_length_check(self):
        # A 200-char slashed value should produce the slash error,
        # not the length error. The slash check takes precedence so
        # the user sees
        # the more specific diagnostic.
        value = ('a' * 100) + '/' + ('b' * 100)
        with self.assertRaises(_UsageError) as cm:
            _validate_connect_name(value)
        self.assertIn("must not contain '/'", str(cm.exception))


class TestValidateConnectEnv(unittest.TestCase):
    def test_happy_path_returns_stripped_value(self):
        self.assertEqual(_validate_connect_env('preview'), 'preview')

    def test_leading_and_trailing_whitespace_is_stripped(self):
        self.assertEqual(_validate_connect_env('  preview  '), 'preview')

    def test_none_is_treated_as_empty(self):
        with self.assertRaises(_UsageError) as cm:
            _validate_connect_env(None)
        self.assertEqual(
            str(cm.exception),
            '--env must be a non-empty string.',
        )

    def test_empty_string_is_rejected(self):
        with self.assertRaises(_UsageError) as cm:
            _validate_connect_env('')
        self.assertEqual(
            str(cm.exception),
            '--env must be a non-empty string.',
        )

    def test_whitespace_only_is_rejected(self):
        with self.assertRaises(_UsageError) as cm:
            _validate_connect_env('   ')
        self.assertEqual(
            str(cm.exception),
            '--env must be a non-empty string.',
        )

    def test_slash_in_middle_is_rejected(self):
        with self.assertRaises(_UsageError) as cm:
            _validate_connect_env('foo/bar')
        self.assertEqual(
            str(cm.exception),
            "--env must not contain '/' (got 'foo/bar').",
        )

    def test_slash_at_leading_edge_is_rejected(self):
        with self.assertRaises(_UsageError) as cm:
            _validate_connect_env('/preview')
        self.assertEqual(
            str(cm.exception),
            "--env must not contain '/' (got '/preview').",
        )

    def test_slash_at_trailing_edge_is_rejected(self):
        with self.assertRaises(_UsageError) as cm:
            _validate_connect_env('preview/')
        self.assertEqual(
            str(cm.exception),
            "--env must not contain '/' (got 'preview/').",
        )

    def test_no_length_cap_enforced(self):
        """Only the 140-char cap on ``--name`` is checked locally;
        the EnvironmentArn's 512-char constraint is enforced by the service
        rather than duplicated client-side. A 500-char env name must
        pass the local validator."""
        value = 'a' * 500
        self.assertEqual(_validate_connect_env(value), value)


class _StubPlugin:
    """Minimal plugin stub for ``print_integration_detail`` tests.

    Implements only the methods the renderer actually invokes
    (:meth:`render_resource_reference`). Used when the test asserts
    plugin-agnostic behavior — env-var rendering, connections
    grouping — and does not care about the type-specific
    resource-identifier line. The stub writes a pinned single
    line so tests can assert on it without coupling to
    ``S3IntegrationPlugin`` output.
    """

    def render_resource_reference(self, config, stream):
        stream.write('  stub:    stub-resource-id\n')


class TestPrintIntegrationDetail(unittest.TestCase):
    """Tests for :func:`print_integration_detail`.

    The renderer is type-agnostic — it delegates the
    resource-identifier line to the supplied plugin and drives the
    env-var block from ``config['EnvironmentVariables']``. Tests
    cover:
      * header / type / created lines;
      * plugin.render_resource_reference delegation;
      * env-var block: ``KeyOverride`` takes precedence, ``Key``
        fallback, empty list emits only the heading;
      * connections grouping (deterministic app order,
        ``(current)`` annotation, unknown-app fallback).
    """

    _SAMPLE_CONFIG = {
        'IntegrationName': 'uploads',
        'IntegrationTypeId': 'aws:s3:bucket',
        'ResourceConfiguration': {
            'S3': {'BucketArn': 'arn:aws:s3:::amplify-uploads-20260428'},
        },
        'EnvironmentVariables': [
            {'Key': 'BUCKET_NAME'},
            {'Key': 'BUCKET_REGION'},
        ],
        'CreatedAt': '2026-04-28T12:34:56Z',
    }

    def _render(self, config, connections=None, local_app=None, plugin=None):
        """Run ``print_integration_detail`` and return captured stdout.

        Defaults: empty connections, no local project, stub plugin.
        Overrides let individual tests target one variable at a time.
        """
        if connections is None:
            connections = []
        if plugin is None:
            plugin = _StubPlugin()
        stdout = io.StringIO()
        with mock.patch('sys.stdout', stdout):
            print_integration_detail(
                config,
                connections,
                local_app,
                plugin,
            )
        return stdout.getvalue()

    # ------------------------------------------------------------------
    # Header / summary block
    # ------------------------------------------------------------------

    def test_header_contains_integration_name(self):
        out = self._render(self._SAMPLE_CONFIG)
        self.assertIn("Integration 'uploads'", out)

    def test_summary_block_contains_type(self):
        out = self._render(self._SAMPLE_CONFIG)
        self.assertIn('  Type:       aws:s3:bucket\n', out)

    def test_summary_block_created_is_formatted(self):
        with mock.patch(
            'awscli.customizations.amplifygen3.output.format_timestamp',
            side_effect=lambda v: f'<{v}>',
        ):
            out = self._render(self._SAMPLE_CONFIG)
        self.assertIn(
            f"  CreatedAt:  <{self._SAMPLE_CONFIG['CreatedAt']}>\n",
            out,
        )

    def test_summary_block_shows_updated_when_present(self):
        config = dict(self._SAMPLE_CONFIG, UpdatedAt='2026-05-02T09:00:00Z')
        with mock.patch(
            'awscli.customizations.amplifygen3.output.format_timestamp',
            side_effect=lambda v: f'<{v}>',
        ):
            out = self._render(config)
        self.assertIn('  UpdatedAt:  <2026-05-02T09:00:00Z>\n', out)
        self.assertLess(out.index('  CreatedAt: '), out.index('  UpdatedAt: '))

    def test_summary_block_omits_updated_when_absent(self):
        config = dict(self._SAMPLE_CONFIG)
        config.pop('UpdatedAt', None)
        out = self._render(config)
        self.assertNotIn('UpdatedAt:', out)

    def test_summary_block_missing_created_renders_empty(self):
        config = dict(self._SAMPLE_CONFIG)
        config.pop('CreatedAt', None)
        out = self._render(config)
        self.assertIn('  CreatedAt:  \n', out)

    # ------------------------------------------------------------------
    # plugin.render_resource_reference delegation
    # ------------------------------------------------------------------

    def test_resource_identifier_line_is_emitted_by_plugin(self):
        """The stub plugin writes ``  stub:    stub-resource-id``;
        the canonical single-line format must appear in the rendered
        output verbatim."""
        out = self._render(self._SAMPLE_CONFIG)
        self.assertIn('  stub:    stub-resource-id\n', out)

    def test_s3_plugin_renders_bucket_arn_line(self):
        """With a real ``S3IntegrationPlugin`` the rendered output
        carries the S3 bucket ARN on the single-line detail block."""
        out = self._render(self._SAMPLE_CONFIG, plugin=S3IntegrationPlugin())
        self.assertIn(
            '  Bucket:     arn:aws:s3:::amplify-uploads-20260428\n',
            out,
        )

    def test_summary_block_values_start_in_one_column(self):
        config = dict(self._SAMPLE_CONFIG, UpdatedAt='2026-05-02T09:00:00Z')
        out = self._render(config, plugin=S3IntegrationPlugin())
        block = out.split('\n\n', 1)[0].splitlines()[1:]
        self.assertEqual(
            [line.split(':', 1)[0].strip() for line in block],
            ['Type', 'Bucket', 'CreatedAt', 'UpdatedAt'],
        )
        # Every value starts right after the longest label, 'UpdatedAt:'.
        self.assertEqual(
            {
                len(line) - len(line.split(':', 1)[1].lstrip())
                for line in block
            },
            {len('  UpdatedAt:  ')},
        )

    def test_plugin_render_resource_reference_is_called_with_config_and_stream(
        self,
    ):
        """The renderer passes ``config`` (not a copy) and
        ``sys.stdout`` to ``plugin.render_resource_reference``."""
        plugin = mock.MagicMock()
        plugin.render_resource_reference.return_value = None
        stdout = io.StringIO()
        with mock.patch('sys.stdout', stdout):
            print_integration_detail(
                self._SAMPLE_CONFIG,
                [],
                None,
                plugin,
            )
        plugin.render_resource_reference.assert_called_once()
        args, _ = plugin.render_resource_reference.call_args
        self.assertIs(args[0], self._SAMPLE_CONFIG)
        # Second positional is the stream — the patched stdout.
        self.assertIs(args[1], stdout)

    # ------------------------------------------------------------------
    # Env-var block
    # ------------------------------------------------------------------

    def test_env_var_block_heading_always_emitted(self):
        out = self._render(self._SAMPLE_CONFIG)
        self.assertIn(
            'Environment variables (resolved at deploy time):\n',
            out,
        )

    def test_env_var_block_uses_key_when_no_override(self):
        """With no ``KeyOverride`` the ``Key`` value is emitted
        verbatim (pre-refactor parity for canonical S3 integrations
        without a stamped ``--prefix``)."""
        out = self._render(self._SAMPLE_CONFIG)
        # The exact indented lines are emitted under the heading.
        self.assertIn('  BUCKET_NAME\n', out)
        self.assertIn('  BUCKET_REGION\n', out)

    def test_env_var_block_uses_key_override_when_present(self):
        """A ``--prefix``-stamped override renders as a
        ``[→ DEPLOYED]`` suffix on the service-standard ``Key``, so
        both names are visible."""
        config = dict(self._SAMPLE_CONFIG)
        config['EnvironmentVariables'] = [
            {
                'Key': 'BUCKET_NAME',
                'KeyOverride': 'UPLOADS_BUCKET_NAME',
            },
            {
                'Key': 'BUCKET_REGION',
                'KeyOverride': 'UPLOADS_BUCKET_REGION',
            },
        ]
        out = self._render(config)
        self.assertIn(
            '  BUCKET_NAME   [\u2192 UPLOADS_BUCKET_NAME]\n',
            out,
        )
        self.assertIn(
            '  BUCKET_REGION [\u2192 UPLOADS_BUCKET_REGION]\n',
            out,
        )
        # The bare keys must not appear as standalone lines.
        self.assertNotIn('  BUCKET_NAME\n', out)
        self.assertNotIn('  BUCKET_REGION\n', out)

    def test_env_var_block_mixes_override_and_fallback(self):
        """An override on one entry does not affect other entries;
        each entry is resolved independently."""
        config = dict(self._SAMPLE_CONFIG)
        config['EnvironmentVariables'] = [
            {
                'Key': 'BUCKET_NAME',
                'KeyOverride': 'UPLOADS_BUCKET_NAME',
            },
            {'Key': 'BUCKET_REGION'},
        ]
        out = self._render(config)
        self.assertIn(
            '  BUCKET_NAME   [\u2192 UPLOADS_BUCKET_NAME]\n',
            out,
        )
        self.assertIn('  BUCKET_REGION\n', out)

    def test_env_var_block_empty_list_emits_only_heading(self):
        """An empty ``EnvironmentVariables`` list renders the
        heading followed by a blank line — not an error."""
        config = dict(self._SAMPLE_CONFIG)
        config['EnvironmentVariables'] = []
        out = self._render(config)
        self.assertIn(
            'Environment variables (resolved at deploy time):\n',
            out,
        )
        # No indented env-var lines under the heading.
        heading = 'Environment variables (resolved at deploy time):\n'
        after = out.split(heading, 1)[1]
        # The next non-empty content after the heading is the
        # "Referenced by:" block.
        self.assertTrue(
            after.startswith('\nReferenced by:'),
            msg=f"expected blank + 'Referenced by:' after heading, "
            f"got {after!r}",
        )

    def test_env_var_block_missing_key_renders_empty_label(self):
        """Defensive: an entry with neither ``Key`` nor
        ``KeyOverride`` renders an empty label rather than
        crashing."""
        config = dict(self._SAMPLE_CONFIG)
        config['EnvironmentVariables'] = [{}]
        out = self._render(config)
        # Two-space indent, nothing after it, trailing newline.
        self.assertIn('\n  \n', out)

    def test_env_var_block_missing_field_tolerates_none(self):
        """A None value at the ``EnvironmentVariables`` key (e.g.
        the service returned null instead of an empty list) is treated as
        empty — the ``or []`` in the iteration guards against it."""
        config = dict(self._SAMPLE_CONFIG)
        config['EnvironmentVariables'] = None
        out = self._render(config)
        self.assertIn(
            'Environment variables (resolved at deploy time):\n',
            out,
        )

    def test_env_var_block_omits_parenthetical_prefix_hint(self):
        """The pre-refactor parenthetical hint about
        ``env_var_prefix`` is gone — env-var names are now
        data-driven so the hint is obsolete."""
        out = self._render(self._SAMPLE_CONFIG)
        self.assertNotIn('env_var_prefix', out)
        self.assertNotIn('prepend your integrations', out)

    # ------------------------------------------------------------------
    # Referenced-by block
    # ------------------------------------------------------------------

    def test_referenced_by_heading_always_emitted(self):
        out = self._render(self._SAMPLE_CONFIG)
        self.assertIn('Referenced by:\n', out)

    def test_referenced_by_groups_by_app_in_first_appearance_order(
        self,
    ):
        connections = [
            {
                'EnvironmentArn': 'arn:aws:amplifygen3:us-east-1:123456789012:'
                'app/my-app/environment/preview',
            },
            {
                'EnvironmentArn': 'arn:aws:amplifygen3:us-east-1:123456789012:'
                'app/shared-admin/environment/production',
            },
            {
                'EnvironmentArn': 'arn:aws:amplifygen3:us-east-1:123456789012:'
                'app/my-app/environment/production',
            },
        ]
        out = self._render(
            self._SAMPLE_CONFIG,
            connections=connections,
        )
        # my-app appears first in the list so it heads the
        # grouped output.
        my_app_pos = out.index('  my-app\n')
        shared_pos = out.index('  shared-admin\n')
        self.assertLess(my_app_pos, shared_pos)

    def test_referenced_by_lists_environments_by_name_alone(self):
        """The connection wire shape carries no state, so an
        environment is listed by name with no trailing separator."""
        connections = [
            {
                'EnvironmentArn': 'arn:aws:amplifygen3:us-east-1:123456789012:'
                'app/my-app/environment/preview',
            },
        ]
        out = self._render(
            self._SAMPLE_CONFIG,
            connections=connections,
        )
        self.assertIn('    preview\n', out)
        # No empty status column: an env line never ends in a colon.
        self.assertNotIn('    preview:', out)
        self.assertNotIn('preview   :', out)

    def test_referenced_by_ignores_a_status_key_on_the_wire(self):
        """A ``Status`` value is not rendered. No integration-connection
        response shape carries the field, so nothing may depend on it
        showing up."""
        connections = [
            {
                'EnvironmentArn': 'arn:aws:amplifygen3:us-east-1:123456789012:'
                'app/my-app/environment/preview',
                'Status': 'active',
            },
        ]
        out = self._render(
            self._SAMPLE_CONFIG,
            connections=connections,
        )
        self.assertNotIn('active', out)

    def test_referenced_by_applies_current_annotation(self):
        connections = [
            {
                'EnvironmentArn': 'arn:aws:amplifygen3:us-east-1:123456789012:'
                'app/my-app/environment/preview',
            },
        ]
        out = self._render(
            self._SAMPLE_CONFIG,
            connections=connections,
            local_app='my-app',
        )
        self.assertIn('  my-app (current)\n', out)

    def test_referenced_by_falls_back_to_unknown_app(self):
        """A malformed ``EnvironmentArn`` is grouped under a
        synthetic ``(unknown app)`` header so the connection
        is still visible."""
        connections = [
            {'EnvironmentArn': 'not-a-valid-arn'},
        ]
        out = self._render(
            self._SAMPLE_CONFIG,
            connections=connections,
        )
        self.assertIn('  (unknown app)\n', out)
        # The raw ARN surfaces as the env label.
        self.assertIn('    not-a-valid-arn\n', out)


class TestRenderRedeployNote(unittest.TestCase):
    """Tests for :func:`render_redeploy_note`.

    Shared by ``connect``, ``edit`` and ``disconnect``. The note names
    the environment variables and session policy rather than saying only
    "changes take effect": the connection record is written immediately
    and shows in the console right away.
    """

    def _render(self, **kwargs):
        stream = io.StringIO()
        render_redeploy_note(stream, **kwargs)
        return stream.getvalue()

    @staticmethod
    def _flat(text):
        """Collapse whitespace; the advisory is wrapped to 79 columns."""
        return ' '.join(text.split())

    def test_names_env_vars_and_session_policy(self):
        flat = self._flat(self._render(envs=['preview']))
        self.assertIn('environment variables', flat)
        self.assertIn('session policy', flat)

    def test_does_not_say_only_that_changes_take_effect(self):
        # A connection record is created right away, not on the next
        # deployment.
        flat = self._flat(self._render(envs=['preview']))
        self.assertNotIn('changes take effect on the next deployment', flat)

    def test_envs_produce_one_runnable_deploy_command_each(self):
        out = self._render(envs=['preview', 'production'])
        self.assertIn('  aws amplifygen3 deploy\n', out)
        self.assertIn(
            '  aws amplifygen3 deploy --env production\n',
            out,
        )

    def test_the_default_environment_is_named_without_the_flag(self):
        # A plain `deploy` already targets preview; `--env preview` reads as
        # if the default were something else, such as production.
        out = self._render(envs=['preview'])
        self.assertIn(
            'Deploy preview to apply it:\n    aws amplifygen3 deploy\n', out
        )
        self.assertNotIn('--env preview', out)

    def test_any_other_environment_keeps_the_flag(self):
        # Without the flag the command would deploy preview instead.
        for env in ('production', 'staging'):
            with self.subTest(env):
                out = self._render(envs=[env])
                self.assertIn(f'  aws amplifygen3 deploy --env {env}\n', out)

    def test_each_environment_gets_its_own_command(self):
        out = self._render(envs=['production', 'preview', 'staging'])
        commands = [
            line.strip()
            for line in out.splitlines()
            if line.strip().startswith('aws amplifygen3 deploy')
        ]
        self.assertEqual(
            commands,
            [
                'aws amplifygen3 deploy --env production',
                'aws amplifygen3 deploy',
                'aws amplifygen3 deploy --env staging',
            ],
        )

    def test_the_named_default_is_the_one_deploy_uses(self):
        # The flag is dropped on the strength of deploy's own default, so the
        # two must not drift apart.
        from awscli.customizations.amplifygen3.deploy.command import (
            DeployCommand,
        )
        from awscli.customizations.amplifygen3.integration.utils import (
            _DEPLOY_DEFAULT_ENV,
        )

        env_arg = next(
            a for a in DeployCommand.ARG_TABLE if a['name'] == 'env'
        )
        self.assertEqual(env_arg['default'], _DEPLOY_DEFAULT_ENV)

    def test_no_envs_falls_back_to_the_generic_wording(self):
        out = self._render()
        self.assertIn(
            'Redeploy the environments that reference this integration.',
            self._flat(out),
        )
        self.assertNotIn('aws amplifygen3 deploy', out)

    def test_connect_direction_says_not_yet_available(self):
        flat = self._flat(
            self._render(envs=['preview'], effect=EFFECT_PENDING)
        )
        self.assertIn('are not available to the app', flat)

    def test_disconnect_direction_says_they_are_still_in_place(self):
        # Direction matters: after a disconnect the variables ARE still
        # there, so the connect wording would be actively wrong.
        flat = self._flat(
            self._render(envs=['preview'], effect=EFFECT_REMOVED)
        )
        self.assertIn('stay in place on the running app', flat)
        self.assertNotIn('not available', flat)

    def test_edit_direction_says_the_app_keeps_the_previous_values(self):
        flat = self._flat(
            self._render(change_note='env vars changed', effect=EFFECT_UPDATED)
        )
        self.assertIn('keeps the previous environment variables', flat)

    def test_change_note_is_rendered_ahead_of_the_advisory(self):
        flat = self._flat(
            self._render(change_note='env vars changed', effect=EFFECT_UPDATED)
        )
        self.assertTrue(flat.startswith('Note: env vars changed —'), flat)

    def test_every_direction_wraps_within_terminal_width(self):
        for effect in (EFFECT_PENDING, EFFECT_REMOVED, EFFECT_UPDATED):
            for kwargs in ({'envs': ['preview']}, {}):
                out = self._render(effect=effect, **kwargs)
                for line in out.split('\n'):
                    self.assertLessEqual(
                        len(line),
                        79,
                        f'line too long ({len(line)}): {line!r}',
                    )

    def test_hyphenated_words_are_not_split_across_lines(self):
        out = self._render(
            change_note='env-var names changed',
            effect=EFFECT_UPDATED,
        )
        self.assertIn('env-var', self._flat(out))
        self.assertNotIn('env-\nvar', out)

    def test_empty_env_list_falls_back_to_the_generic_wording(self):
        """An all-failed fan-out passes an empty list, which must not
        emit a command block with no commands under it."""
        out = self._render(envs=[])
        self.assertIn(
            'Redeploy the environments that reference this integration.',
            self._flat(out),
        )
        self.assertNotIn('Apply with', out)

    def test_change_note_precedes_the_advisory(self):
        out = self._render(
            envs=['preview'],
            change_note='env vars changed',
        )
        self.assertIn(
            "Note: env vars changed \u2014 this integration's environment "
            'variables and session policy are not available to the app '
            'until the environment is deployed again. Next: Deploy preview '
            'to apply it: aws amplifygen3 deploy',
            self._flat(out),
        )
        self.assertNotIn('--env', self._flat(out))

    def test_change_note_precedes_the_generic_advisory(self):
        out = self._render(change_note='env-var names changed')
        self.assertIn(
            "Note: env-var names changed \u2014 this integration's "
            'environment variables and session policy are not available '
            'to the app until the environment is deployed again. '
            'Redeploy the environments that reference this integration.',
            self._flat(out),
        )

    def test_note_is_preceded_by_a_blank_line(self):
        """The advisory separates itself from whatever the caller
        rendered above it."""
        self.assertTrue(
            self._render(envs=['preview']).startswith('\n'),
        )
        self.assertTrue(self._render().startswith('\n'))


if __name__ == '__main__':
    unittest.main()


class TestResolveResourceRegion(unittest.TestCase):
    """Tests for the shared resource-region resolution helper.

    ``--region`` wins; otherwise the region the caller configured
    (``AWS_REGION`` / ``AWS_DEFAULT_REGION``, then the profile); with none,
    a validation error that says how to set one.
    """

    def test_explicit_region_flag_wins(self):
        parsed_globals = SimpleNamespace(region='eu-west-1')
        session = mock.MagicMock()
        session.get_config_variable.return_value = 'us-west-2'
        self.assertEqual(
            resolve_resource_region(parsed_globals, session),
            'eu-west-1',
        )

    def test_uses_the_configured_region_when_flag_absent(self):
        parsed_globals = SimpleNamespace(region=None)
        session = mock.MagicMock()
        session.get_config_variable.return_value = 'us-west-2'
        self.assertEqual(
            resolve_resource_region(parsed_globals, session),
            'us-west-2',
        )
        session.get_config_variable.assert_called_once_with('region')

    def test_missing_region_attribute_uses_the_configured_region(self):
        # parsed_globals without a ``region`` attribute at all.
        session = mock.MagicMock()
        session.get_config_variable.return_value = 'ap-southeast-2'
        self.assertEqual(
            resolve_resource_region(SimpleNamespace(), session),
            'ap-southeast-2',
        )

    def test_no_region_anywhere_is_a_validation_error_naming_the_fix(self):
        session = mock.MagicMock()
        session.get_config_variable.return_value = None
        for parsed_globals, sess in (
            (SimpleNamespace(region=None), session),
            (SimpleNamespace(region=None), None),
        ):
            with self.assertRaises(ValidationError) as ctx:
                resolve_resource_region(parsed_globals, sess)
            self.assertIn('No AWS region is configured', str(ctx.exception))
            self.assertIn('--region', ctx.exception.hint)


class TestParseConnectEnvsStrict(unittest.TestCase):
    """``parse_connect_envs_strict`` — repeatable-only ``--env``."""

    def test_omitted_env_defaults_to_preview(self):
        self.assertEqual(parse_connect_envs_strict(None), ['preview'])
        self.assertEqual(DEFAULT_CONNECT_ENV, 'preview')

    def test_empty_list_defaults_to_preview(self):
        self.assertEqual(parse_connect_envs_strict([]), ['preview'])

    def test_empty_tuple_defaults_to_preview(self):
        self.assertEqual(parse_connect_envs_strict(()), ['preview'])

    def test_scalar_empty_string_is_rejected(self):
        # A supplied-but-empty value is a usage error, not a request
        # for the default: only an absent flag defaults. Same wording
        # as the [''] list form.
        with self.assertRaises(_UsageError) as cm:
            parse_connect_envs_strict('')
        self.assertEqual(
            str(cm.exception),
            '--env must be a non-empty string.',
        )

    def test_scalar_whitespace_only_is_rejected(self):
        with self.assertRaises(_UsageError) as cm:
            parse_connect_envs_strict('   ')
        self.assertEqual(
            str(cm.exception),
            '--env must be a non-empty string.',
        )

    def test_scalar_and_list_empty_forms_agree(self):
        # The scalar and single-element-list spellings of an empty
        # --env must fail identically.
        with self.assertRaises(_UsageError) as scalar:
            parse_connect_envs_strict('')
        with self.assertRaises(_UsageError) as listed:
            parse_connect_envs_strict([''])
        self.assertEqual(
            str(scalar.exception),
            str(listed.exception),
        )

    def test_single_occurrence(self):
        self.assertEqual(
            parse_connect_envs_strict(['production']),
            ['production'],
        )

    def test_bare_string_is_accepted(self):
        self.assertEqual(
            parse_connect_envs_strict('production'),
            ['production'],
        )

    def test_multiple_occurrences_preserve_order(self):
        self.assertEqual(
            parse_connect_envs_strict(['production', 'preview', 'qa']),
            ['production', 'preview', 'qa'],
        )

    def test_values_are_stripped(self):
        self.assertEqual(
            parse_connect_envs_strict(['  preview  ']),
            ['preview'],
        )

    def test_comma_separated_value_is_rejected(self):
        with self.assertRaises(_UsageError) as cm:
            parse_connect_envs_strict(['preview,production'])
        self.assertEqual(
            str(cm.exception),
            '--env takes one environment per flag; repeat -e/--env '
            "to target several (got 'preview,production').",
        )

    def test_comma_rejected_in_a_later_occurrence(self):
        with self.assertRaises(_UsageError) as cm:
            parse_connect_envs_strict(['preview', 'qa,production'])
        self.assertIn("(got 'qa,production').", str(cm.exception))

    def test_trailing_comma_is_rejected_as_a_comma_value(self):
        with self.assertRaises(_UsageError) as cm:
            parse_connect_envs_strict(['preview,'])
        self.assertIn("(got 'preview,').", str(cm.exception))

    def test_lone_comma_is_rejected_as_a_comma_value(self):
        with self.assertRaises(_UsageError) as cm:
            parse_connect_envs_strict([','])
        self.assertIn("(got ',').", str(cm.exception))

    def test_empty_value_keeps_existing_wording(self):
        with self.assertRaises(_UsageError) as cm:
            parse_connect_envs_strict([''])
        self.assertEqual(
            str(cm.exception),
            '--env must be a non-empty string.',
        )

    def test_whitespace_only_value_keeps_existing_wording(self):
        with self.assertRaises(_UsageError) as cm:
            parse_connect_envs_strict(['   '])
        self.assertEqual(
            str(cm.exception),
            '--env must be a non-empty string.',
        )

    def test_slash_keeps_existing_wording(self):
        with self.assertRaises(_UsageError) as cm:
            parse_connect_envs_strict(['proj/env'])
        self.assertEqual(
            str(cm.exception),
            "--env must not contain '/' (got 'proj/env').",
        )

    def test_duplicate_keeps_existing_wording(self):
        with self.assertRaises(_UsageError) as cm:
            parse_connect_envs_strict(['preview', 'preview'])
        self.assertEqual(
            str(cm.exception),
            "--env contains duplicate environment 'preview'.",
        )

    def test_duplicate_detected_after_stripping(self):
        with self.assertRaises(_UsageError) as cm:
            parse_connect_envs_strict(['preview', ' preview '])
        self.assertEqual(
            str(cm.exception),
            "--env contains duplicate environment 'preview'.",
        )


class TestIsResourceConflict(unittest.TestCase):
    """``_is_resource_conflict`` inspects the cause chain, not text."""

    def _wrapped(self, code):
        from botocore.exceptions import ClientError

        from awscli.customizations.amplifygen3.exceptions import AmplifyError

        cause = ClientError(
            {'Error': {'Code': code, 'Message': 'boom'}},
            'CreateIntegrationConfiguration',
        )
        error = AmplifyError('rewritten message')
        error.__cause__ = cause
        return error

    def test_resource_conflict_is_detected(self):
        self.assertTrue(
            _is_resource_conflict(
                self._wrapped('ResourceConflictException'),
            ),
        )

    def test_other_service_codes_are_not_conflicts(self):
        for code in ('BadRequestException', 'ThrottlingException'):
            with self.subTest(code=code):
                self.assertFalse(
                    _is_resource_conflict(self._wrapped(code)),
                )

    def test_no_cause_chain_is_not_a_conflict(self):
        from awscli.customizations.amplifygen3.exceptions import AmplifyError

        self.assertFalse(
            _is_resource_conflict(AmplifyError('already exists')),
        )


class TestRenderEnvVarSummary(unittest.TestCase):
    def test_empty_spec_writes_nothing(self):
        stream = io.StringIO()
        render_env_var_summary(EnvVarSpec(), stream)
        self.assertEqual(stream.getvalue(), '')

    def test_none_spec_writes_nothing(self):
        stream = io.StringIO()
        render_env_var_summary(None, stream)
        self.assertEqual(stream.getvalue(), '')

    def test_secret_keys_are_annotated_and_values_never_rendered(self):
        spec = EnvVarSpec(
            (
                EnvVar('QUEUE_URL', 'https://sqs', PLAINTEXT),
                EnvVar('API_KEY', 's3cret', SENSITIVE),
            )
        )
        stream = io.StringIO()
        render_env_var_summary(spec, stream)
        self.assertEqual(
            stream.getvalue(),
            '  Env vars:   QUEUE_URL, API_KEY (secret)\n',
        )
        self.assertNotIn('s3cret', stream.getvalue())


class TestRenderFullModeNote(unittest.TestCase):
    class _Requires:
        shorthand = 'custom'
        requires_full_permissions_mode = True

    class _Plain:
        shorthand = 's3'
        requires_full_permissions_mode = False

    def test_note_names_full_mode_without_a_command(self):
        # The env edit command is a next step (full_mode_steps).
        stream = io.StringIO()
        render_full_mode_note(self._Requires(), ['preview'], stream)
        out = stream.getvalue()
        self.assertIn('role permissions mode is FULL.', ' '.join(out.split()))
        self.assertNotIn('aws amplifygen3 env edit', out)

    def test_steps_prefill_each_env(self):
        steps = full_mode_steps(self._Requires(), ['preview', 'production'])
        self.assertEqual(
            [step.command for step in steps],
            [
                'aws amplifygen3 env edit --env preview --role-permissions-mode full',
                'aws amplifygen3 env edit --env production --role-permissions-mode full',
            ],
        )

    def test_steps_fall_back_to_env_placeholder(self):
        self.assertEqual(
            [step.command for step in full_mode_steps(self._Requires(), None)],
            [
                'aws amplifygen3 env edit --env <env> --role-permissions-mode full'
            ],
        )

    def test_no_steps_for_plugin_not_requiring_full_mode(self):
        self.assertEqual(full_mode_steps(self._Plain(), ['preview']), [])

    def test_no_note_for_plugin_not_requiring_full_mode(self):
        stream = io.StringIO()
        render_full_mode_note(self._Plain(), ['preview'], stream)
        self.assertEqual(stream.getvalue(), '')


class TestResolveLocalAppName(unittest.TestCase):
    """The lookup behind ``integration get``'s "(current)" hint: anything it
    cannot use is treated as no name, never raised."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._cwd = os.getcwd()
        os.chdir(self._tmpdir)
        self.addCleanup(shutil.rmtree, self._tmpdir, ignore_errors=True)
        self.addCleanup(os.chdir, self._cwd)

    def _write(self, filename, data):
        with open(
            os.path.join(self._tmpdir, filename), 'w', encoding='utf-8'
        ) as f:
            json.dump(data, f)

    def test_amplify_jsonc_name_wins(self):
        self._write('amplify.jsonc', {'name': 'from-config'})
        self._write('package.json', {'name': 'from-package'})
        self.assertEqual(_resolve_local_app_name(), 'from-config')

    def test_package_json_name_drops_its_scope(self):
        self._write('package.json', {'name': '@org/my-app'})
        self.assertEqual(_resolve_local_app_name(), 'my-app')

    def test_an_unusable_name_is_no_name(self):
        for filename, data in (
            ('package.json', {'name': 123}),
            ('package.json', ['not', 'an', 'object']),
            ('amplify.jsonc', {'name': 2024}),
        ):
            with self.subTest(filename=filename, data=data):
                for name in ('amplify.jsonc', 'package.json'):
                    path = os.path.join(self._tmpdir, name)
                    if os.path.exists(path):
                        os.remove(path)
                self._write(filename, data)
                self.assertIsNone(_resolve_local_app_name())
