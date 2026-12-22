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
import io
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.customizations.amplifygen3.integration import IntegrationGetCommand


class TestIntegrationGetCommand(unittest.TestCase):
    """End-to-end tests for IntegrationGetCommand._run_main.

    Mocks AmplifyApiClient at the module import site. For the
    `(current)` annotation tests, AmplifyConfigWriter is also mocked so
    the test does not depend on the cwd containing an amplify.jsonc.
    """

    # Sentinel used by ``_run`` to distinguish "config arg omitted" (use
    # the canned sample) from "caller explicitly passed None" (simulate
    # a service 404). Plain ``None`` as a default would conflate the two.
    _UNSET = object()

    _SAMPLE_CONFIG = {
        'IntegrationName': 'uploads',
        'IntegrationArn': (
            'arn:aws:amplifygen3:us-east-1:123456789012:'
            'integration-configuration/uploads'
        ),
        'IntegrationTypeId': 'aws:s3:bucket',
        'ResourceConfiguration': {
            'S3': {'BucketArn': 'arn:aws:s3:::amplify-uploads-20260424'}
        },
        'EnvironmentVariables': [
            {'Key': 'BUCKET_NAME'},
            {'Key': 'BUCKET_REGION'},
        ],
        'CreatedAt': '2026-04-24T12:34:56Z',
    }

    # Two apps referenced by the integration, three connections total.
    # First app (my-app) has two envs; second (shared-admin) has one.
    # Shaped like the wire: a connection carries ids, ARNs and
    # timestamps, and no status.
    _SAMPLE_CONNECTIONS = [
        {
            'ConnectionId': 'c1',
            'EnvironmentArn': (
                'arn:aws:amplifygen3:us-east-1:123456789012:'
                'app/my-app/environment/preview'
            ),
        },
        {
            'ConnectionId': 'c2',
            'EnvironmentArn': (
                'arn:aws:amplifygen3:us-east-1:123456789012:'
                'app/my-app/environment/production'
            ),
        },
        {
            'ConnectionId': 'c3',
            'EnvironmentArn': (
                'arn:aws:amplifygen3:us-east-1:123456789012:'
                'app/shared-admin/environment/production'
            ),
        },
    ]

    def _make_parsed_globals(self, output=None):
        g = MagicMock()
        g.region = 'us-east-1'
        g.endpoint_url = None
        g.output = output
        # Real parsed_globals always carry these; a bare
        # MagicMock would make `query` a truthy Mock.
        g.query = None
        g.color = 'off'
        return g

    def _run(
        self,
        name='uploads',
        config=_UNSET,
        connections=None,
        get_side_effect=None,
        list_side_effect=None,
        parsed_globals=None,
        local_app=None,
        package_json_name=_UNSET,
        include_tags=False,
    ):
        """Patch AmplifyApiClient + AmplifyConfigWriter, run _run_main.

        ``config`` defaults to a sentinel so callers can explicitly pass
        ``None`` to simulate a service 404 (the wrapper returns None on
        not-found). Omitting the argument uses the canned sample config.

        ``local_app`` is the value returned by the mocked
        ``AmplifyConfigWriter('amplify.jsonc').read().get('name')`` path.
        Pass None to simulate "no local amplify.jsonc" (the mocked read
        returns an empty dict, which the helper treats as a missing
        name and falls through to ``package.json``).

        ``package_json_name`` controls the ``package.json`` fallback:

        * Default (sentinel): no ``package.json`` on disk —
          ``os.path.exists`` returns False and ``open`` is never called.
        * ``None``: a ``package.json`` exists but has no ``name`` field
          (empty dict). The helper falls through to returning None.
        * ``<string>``: a ``package.json`` exists with the given name.
        * ``'__raise__'``: a ``package.json`` exists but ``open`` raises
          ``OSError`` — exercises the defensive error swallowing.
        * ``'__bad_json__'``: a ``package.json`` exists but ``json.load``
          raises ``JSONDecodeError`` — same defensive path.
        """
        cmd = IntegrationGetCommand(MagicMock())
        parsed_args = MagicMock()
        parsed_args.name = name
        parsed_args.include_tags = include_tags
        parsed_globals = parsed_globals or self._make_parsed_globals()

        config_writer_data = {}
        if local_app is not None:
            config_writer_data['name'] = local_app

        # Default: no package.json on disk.
        pkg_exists = package_json_name is not self._UNSET
        open_side_effect = None
        open_read_data = None
        if pkg_exists:
            if package_json_name == '__raise__':
                open_side_effect = OSError('permission denied')
            elif package_json_name == '__bad_json__':
                open_read_data = 'not valid json {{{'
            elif package_json_name is None:
                open_read_data = json.dumps({})
            else:
                open_read_data = json.dumps({'name': package_json_name})

        patches = [
            patch(
                'awscli.customizations.amplifygen3.integration.get.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.integration.utils.AmplifyConfigWriter'
            ),
            patch(
                'os.path.exists',
                return_value=pkg_exists,
            ),
        ]
        if open_side_effect is not None:
            patches.append(
                # package.json is read through the file-system layer.
                patch(
                    'awscli.customizations.amplifygen3._localfs.open_read',
                    side_effect=open_side_effect,
                )
            )
        elif open_read_data is not None:
            from unittest.mock import mock_open

            patches.append(
                # package.json is read through the file-system layer.
                patch(
                    'awscli.customizations.amplifygen3._localfs.open_read',
                    mock_open(read_data=open_read_data),
                )
            )

        ctx = [p.start() for p in patches]
        try:
            mock_client_cls, mock_writer_cls = ctx[0], ctx[1]
            api = mock_client_cls.return_value
            if get_side_effect is not None:
                api.get_integration_configuration.side_effect = get_side_effect
            else:
                # `config` is the sentinel iff the caller didn't pass
                # the argument; in that case, return the canned sample.
                # An explicit None means "the service returned 404".
                api.get_integration_configuration.return_value = (
                    self._SAMPLE_CONFIG if config is self._UNSET else config
                )
            if list_side_effect is not None:
                api.list_integration_connections.side_effect = list_side_effect
            else:
                api.list_integration_connections.return_value = (
                    connections
                    if connections is not None
                    else self._SAMPLE_CONNECTIONS
                )

            mock_writer_cls.return_value.read.return_value = config_writer_data

            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(parsed_args, parsed_globals)
            return (
                rc,
                stdout.getvalue(),
                stderr.getvalue(),
                mock_client_cls,
                mock_writer_cls,
            )
        finally:
            for p in reversed(patches):
                p.stop()

    # ------------------------------------------------------------------
    # Happy path
    # ------------------------------------------------------------------

    def test_happy_path_returns_rc_0(self):
        rc, _, stderr, _, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')

    def test_happy_path_output_contains_integration_header(self):
        _, stdout, _, _, _ = self._run()
        self.assertIn("Integration 'uploads'", stdout)
        self.assertIn('aws:s3:bucket', stdout)
        self.assertIn('arn:aws:s3:::amplify-uploads-20260424', stdout)
        self.assertIn('2026-04-24', stdout)
        # The time portion of CreatedAt must not leak.
        self.assertNotIn('T12:34:56Z', stdout)

    def test_happy_path_env_var_block_renders_keys_from_response(self):
        """The env-var block is driven by ``EnvironmentVariables``
        in the response. With no ``KeyOverride`` stamped, the
        rendered lines are the bare ``Key`` values (a canonical S3
        integration without ``--prefix``)."""
        _, stdout, _, _, _ = self._run()
        self.assertIn(
            'Environment variables (resolved at deploy time):', stdout
        )
        self.assertIn('BUCKET_NAME', stdout)
        self.assertIn('BUCKET_REGION', stdout)
        # Pre-refactor hardcoded hint line is gone — env-var names
        # are now data-driven, the advisory is obsolete.
        self.assertNotIn('env_var_prefix', stdout)
        self.assertNotIn('prepend your integrations', stdout)

    def test_prefix_stamped_env_vars_render_with_key_override(self):
        """When an integration was created with
        ``--prefix UPLOADS``, the service response carries
        ``KeyOverride`` values on each ``EnvironmentVariables``
        entry. Those overrides drive the rendered env-var names —
        the rename is preserved end-to-end."""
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
        _, stdout, _, _, _ = self._run(config=config)
        self.assertIn('UPLOADS_BUCKET_NAME', stdout)
        self.assertIn('UPLOADS_BUCKET_REGION', stdout)
        # The bare service-standard names must NOT appear on their
        # own indented lines when overrides are present.
        self.assertNotIn('\n  BUCKET_NAME\n', stdout)
        self.assertNotIn('\n  BUCKET_REGION\n', stdout)

    # ------------------------------------------------------------------
    # Env-var rendering: values, masking, deployed names
    # ------------------------------------------------------------------

    def _run_with_env_vars(self, entries):
        """Render the sample integration with ``entries`` as its
        ``EnvironmentVariables`` and return stdout."""
        config = dict(self._SAMPLE_CONFIG)
        config['EnvironmentVariables'] = entries
        _, stdout, _, _, _ = self._run(config=config)
        return stdout

    def test_env_var_values_are_rendered_when_on_the_wire(self):
        """Customer-supplied vars (custom integrations) carry ``Value``
        on the wire; it is rendered as ``KEY = VALUE``."""
        stdout = self._run_with_env_vars(
            [
                {
                    'Key': 'QUEUE_URL',
                    'Value': 'https://sqs.us-east-1.amazonaws.com/1234/q',
                    'Type': 'PLAINTEXT',
                },
            ]
        )
        self.assertIn(
            '  QUEUE_URL = https://sqs.us-east-1.amazonaws.com/1234/q\n',
            stdout,
        )

    def test_env_var_keys_are_padded_to_the_longest_key(self):
        """The ``=`` signs line up: every key is padded to the longest
        ``Key`` in the list."""
        stdout = self._run_with_env_vars(
            [
                {
                    'Key': 'QUEUE_URL',
                    'Value': 'https://q',
                    'Type': 'PLAINTEXT',
                },
                {
                    'Key': 'QUEUE_BATCH_SIZE',
                    'Value': '10',
                    'Type': 'PLAINTEXT',
                },
            ]
        )
        self.assertIn('  QUEUE_URL        = https://q\n', stdout)
        self.assertIn('  QUEUE_BATCH_SIZE = 10\n', stdout)

    def test_sensitive_env_var_is_masked(self):
        """A SENSITIVE entry has no ``Value`` on the wire — the mask
        with its annotation is rendered instead."""
        stdout = self._run_with_env_vars(
            [
                {'Key': 'API_TOKEN', 'Type': 'SENSITIVE'},
            ]
        )
        self.assertIn('  API_TOKEN = ******** (SENSITIVE)\n', stdout)

    def test_sensitive_env_var_value_is_masked_even_if_wire_leaks_it(self):
        """Defensive: if the wire ever carried a value on a SENSITIVE
        entry, the renderer still masks it — ``Type`` wins."""
        stdout = self._run_with_env_vars(
            [
                {
                    'Key': 'API_TOKEN',
                    'Value': 'super-secret',
                    'Type': 'SENSITIVE',
                },
            ]
        )
        self.assertIn('  API_TOKEN = ******** (SENSITIVE)\n', stdout)
        self.assertNotIn('super-secret', stdout)

    def test_key_override_field_renders_suffix(self):
        """The ``KeyOverride`` field produces the ``[→ DEPLOYED]`` suffix."""
        stdout = self._run_with_env_vars(
            [
                {
                    'Key': 'QUEUE_URL',
                    'Value': 'https://q',
                    'Type': 'PLAINTEXT',
                    'KeyOverride': 'BACKEND_QUEUE_URL',
                },
            ]
        )
        self.assertIn(
            '  QUEUE_URL = https://q [\u2192 BACKEND_QUEUE_URL]\n',
            stdout,
        )

    def test_deployed_key_equal_to_key_renders_no_suffix(self):
        """No suffix when the deployed name matches ``Key`` — there is
        no rename to report."""
        stdout = self._run_with_env_vars(
            [
                {
                    'Key': 'QUEUE_URL',
                    'Value': 'https://q',
                    'Type': 'PLAINTEXT',
                    'KeyOverride': 'QUEUE_URL',
                },
            ]
        )
        self.assertIn('  QUEUE_URL = https://q\n', stdout)
        self.assertNotIn('\u2192', stdout)

    def test_sensitive_and_plaintext_entries_share_alignment(self):
        stdout = self._run_with_env_vars(
            [
                {
                    'Key': 'QUEUE_URL',
                    'Value': 'https://q',
                    'Type': 'PLAINTEXT',
                },
                {'Key': 'QUEUE_DLQ_ENDPOINT', 'Type': 'SENSITIVE'},
            ]
        )
        self.assertIn('  QUEUE_URL          = https://q\n', stdout)
        self.assertIn(
            '  QUEUE_DLQ_ENDPOINT = ******** (SENSITIVE)\n',
            stdout,
        )

    def test_empty_env_var_list_renders_no_entry_lines(self):
        """An empty list renders the heading with nothing under it (the
        heading itself is a pre-existing pinned contract)."""
        stdout = self._run_with_env_vars([])
        heading = 'Environment variables (resolved at deploy time):\n'
        self.assertIn(heading, stdout)
        after = stdout.split(heading, 1)[1]
        self.assertTrue(
            after.startswith('\nReferenced by:'),
            msg=f'expected no env-var lines, got {after!r}',
        )

    def test_missing_env_var_field_renders_no_entry_lines(self):
        """A service response with no ``EnvironmentVariables`` key at all
        behaves like an empty list."""
        config = dict(self._SAMPLE_CONFIG)
        config.pop('EnvironmentVariables')
        _, stdout, _, _, _ = self._run(config=config)
        heading = 'Environment variables (resolved at deploy time):\n'
        after = stdout.split(heading, 1)[1]
        self.assertTrue(after.startswith('\nReferenced by:'))

    def test_json_output_passes_env_vars_through_verbatim(self):
        """JSON mode is untouched by the renderer: the service's env-var
        list (already masked server-side) is emitted as-is, with no
        mask token injected and no field renaming."""
        import json as _json

        entries = [
            {
                'Key': 'QUEUE_URL',
                'Value': 'https://q',
                'Type': 'PLAINTEXT',
                'KeyOverride': 'BACKEND_QUEUE_URL',
            },
            {'Key': 'API_TOKEN', 'Type': 'SENSITIVE'},
        ]
        config = dict(self._SAMPLE_CONFIG)
        config['EnvironmentVariables'] = entries
        _, stdout, _, _, _ = self._run(
            config=config,
            parsed_globals=self._make_parsed_globals(output='json'),
        )
        parsed = _json.loads(stdout)
        self.assertEqual(parsed['EnvironmentVariables'], entries)
        self.assertNotIn('SENSITIVE)', stdout)

    def test_happy_path_referenced_by_lists_both_apps(self):
        _, stdout, _, _, _ = self._run()
        self.assertIn('Referenced by:', stdout)
        self.assertIn('my-app', stdout)
        self.assertIn('shared-admin', stdout)
        self.assertIn('preview', stdout)
        self.assertIn('production', stdout)

    def test_happy_path_environments_carry_no_status_column(self):
        """No integration-connection response shape carries a status,
        so an environment is listed by name with nothing after it."""
        _, stdout, _, _, _ = self._run()
        self.assertIn('    preview\n', stdout)
        self.assertNotIn('    preview:', stdout)
        self.assertNotIn('preview   :', stdout)

    def test_happy_path_passes_integration_arn_to_list_connections(self):
        _, _, _, mock_client_cls, _ = self._run()
        api = mock_client_cls.return_value
        api.list_integration_connections.assert_called_once_with(
            integration_arn=self._SAMPLE_CONFIG['IntegrationArn'],
        )

    def test_happy_path_instantiates_client_with_session_and_globals(self):
        globals_ = self._make_parsed_globals()
        globals_.region = 'us-west-2'
        globals_.endpoint_url = 'https://example.invalid'
        _, _, _, mock_client_cls, _ = self._run(parsed_globals=globals_)
        _, kwargs = mock_client_cls.call_args
        self.assertEqual(kwargs.get('region_name'), 'us-west-2')
        self.assertEqual(
            kwargs.get('endpoint_url'),
            'https://example.invalid',
        )

    # ------------------------------------------------------------------
    # No-connections case
    # ------------------------------------------------------------------

    def test_no_connections_returns_rc_0(self):
        rc, stdout, stderr, _, _ = self._run(connections=[])
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')

    def test_no_connections_referenced_by_section_is_empty(self):
        _, stdout, _, _, _ = self._run(connections=[])
        # Header is present, but no indented app lines follow.
        self.assertIn('Referenced by:', stdout)
        # The integration header, env var block, and "Referenced by:"
        # are the only non-trivial content — no app lines at all.
        self.assertNotIn('my-app', stdout)
        self.assertNotIn('shared-admin', stdout)

    # ------------------------------------------------------------------
    # Not-found case
    # ------------------------------------------------------------------

    def test_not_found_returns_rc_1(self):
        rc, _, stderr, _, _ = self._run(
            name='missing',
            config=None,  # wrapper returns None on 404
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        # Exact pinned message.
        self.assertEqual(
            stderr.strip(),
            "Integration 'missing' not found.",
        )

    def test_not_found_does_not_call_list_connections(self):
        _, _, _, mock_client_cls, _ = self._run(
            name='missing',
            config=None,
        )
        api = mock_client_cls.return_value
        api.list_integration_connections.assert_not_called()

    def test_not_found_writes_nothing_to_stdout(self):
        _, stdout, _, _, _ = self._run(
            name='missing',
            config=None,
        )
        self.assertEqual(stdout, '')

    # ------------------------------------------------------------------
    # (current) annotation
    # ------------------------------------------------------------------

    def test_current_annotation_present_when_jsonc_matches(self):
        """amplify.jsonc has name='my-app' → (current) next to my-app."""
        _, stdout, _, _, _ = self._run(local_app='my-app')
        # The `(current)` marker is on the app header line, not
        # on any env line.
        self.assertIn('my-app (current)', stdout)
        # shared-admin does not get the marker.
        self.assertNotIn('shared-admin (current)', stdout)

    def test_current_annotation_omitted_when_jsonc_missing(self):
        """No amplify.jsonc in cwd → no `(current)` annotation anywhere."""
        _, stdout, _, _, _ = self._run(local_app=None)
        self.assertNotIn('(current)', stdout)

    def test_current_annotation_omitted_when_jsonc_name_differs(self):
        """amplify.jsonc name doesn't match any referenced app."""
        _, stdout, _, _, _ = self._run(local_app='other-app')
        self.assertNotIn('(current)', stdout)

    # ------------------------------------------------------------------
    # (current) annotation — package.json fallback
    # ------------------------------------------------------------------

    def test_current_annotation_falls_back_to_package_json(self):
        """No amplify.jsonc name → read package.json; match on its name."""
        _, stdout, _, _, _ = self._run(
            local_app=None,
            package_json_name='my-app',
        )
        self.assertIn('my-app (current)', stdout)

    def test_package_json_scope_prefix_is_stripped(self):
        """@org/my-app in package.json → 'my-app' for matching purposes."""
        _, stdout, _, _, _ = self._run(
            local_app=None,
            package_json_name='@org/my-app',
        )
        self.assertIn('my-app (current)', stdout)

    def test_jsonc_takes_priority_over_package_json(self):
        """amplify.jsonc name beats package.json name when both present."""
        # jsonc says my-app, package.json says something else. The
        # (current) annotation should land on my-app (jsonc wins).
        _, stdout, _, _, _ = self._run(
            local_app='my-app',
            package_json_name='shared-admin',
        )
        self.assertIn('my-app (current)', stdout)
        # shared-admin is a real referenced app in the sample
        # connections — it must NOT get the (current) marker even
        # though package.json named it.
        self.assertNotIn('shared-admin (current)', stdout)

    def test_package_json_without_name_field_yields_none(self):
        """package.json exists but has no 'name' field → no (current)."""
        _, stdout, _, _, _ = self._run(
            local_app=None,
            package_json_name=None,
        )
        self.assertNotIn('(current)', stdout)

    def test_package_json_os_error_is_swallowed(self):
        """Permission / IO errors while reading package.json → no
        (current). Must not raise — the read-only `get` command should
        never fail because of a broken local file."""
        rc, stdout, _, _, _ = self._run(
            local_app=None,
            package_json_name='__raise__',
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('(current)', stdout)

    def test_package_json_malformed_json_is_swallowed(self):
        """Malformed package.json → no (current), no exception."""
        rc, stdout, _, _, _ = self._run(
            local_app=None,
            package_json_name='__bad_json__',
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('(current)', stdout)

    # ------------------------------------------------------------------
    # JSON output
    # ------------------------------------------------------------------

    def test_json_output_is_single_object_with_connections_key(self):
        import json as _json

        rc, stdout, _, _, _ = self._run(
            parsed_globals=self._make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        parsed = _json.loads(stdout)
        # All raw config fields survive — shallow-copy semantics.
        self.assertEqual(
            parsed['IntegrationName'],
            self._SAMPLE_CONFIG['IntegrationName'],
        )
        self.assertEqual(
            parsed['IntegrationArn'],
            self._SAMPLE_CONFIG['IntegrationArn'],
        )
        self.assertEqual(
            parsed['ResourceConfiguration'],
            self._SAMPLE_CONFIG['ResourceConfiguration'],
        )
        # `Connections` is appended to the same top-level object
        # (not nested under a wrapper key).
        self.assertIn('Connections', parsed)
        self.assertEqual(
            parsed['Connections'],
            self._SAMPLE_CONNECTIONS,
        )

    def test_json_output_empty_connections(self):
        import json as _json

        rc, stdout, _, _, _ = self._run(
            connections=[],
            parsed_globals=self._make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        parsed = _json.loads(stdout)
        self.assertEqual(parsed['Connections'], [])

    # ------------------------------------------------------------------
    # Error paths
    # ------------------------------------------------------------------

    def test_amplify_error_from_get_returns_rc_1(self):
        rc, stdout, stderr, _, _ = self._run(
            get_side_effect=AmplifyError('Authentication failed: bad creds'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Authentication failed: bad creds', stderr)
        # Nothing goes to stdout on the error path.
        self.assertEqual(stdout, '')

    def test_amplify_error_from_get_skips_list_call(self):
        _, _, _, mock_client_cls, _ = self._run(
            get_side_effect=AmplifyError('boom'),
        )
        api = mock_client_cls.return_value
        api.list_integration_connections.assert_not_called()

    def test_amplify_error_from_list_connections_returns_rc_1(self):
        rc, stdout, stderr, _, _ = self._run(
            list_side_effect=AmplifyError(
                'Failed to list integration connections: net down'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn(
            'Failed to list integration connections',
            stderr,
        )
        self.assertEqual(stdout, '')

    # ------------------------------------------------------------------
    # Plugin resolution
    # ------------------------------------------------------------------

    def test_text_output_missing_plugin_returns_rc_1(self):
        """A service-recognized-but-CLI-unregistered integration type
        renders with code 1 in text mode — we can't format the
        resource-identifier line without a plugin. The registry's
        pinned message surfaces on stderr."""
        config = dict(self._SAMPLE_CONFIG)
        config['IntegrationTypeId'] = 'aws:lambda:function'
        rc, stdout, stderr, _, _ = self._run(config=config)
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn("'aws:lambda:function'", stderr)
        self.assertIn('not supported by this CLI version', stderr)
        # Nothing goes to stdout on the error path.
        self.assertEqual(stdout, '')

    def test_json_output_missing_plugin_succeeds_with_raw_passthrough(
        self,
    ):
        """JSON mode skips the registry lookup entirely — a
        service-known-but-plugin-missing type still succeeds with the
        raw service response plus the synthetic ``Connections`` key."""
        import json as _json

        config = dict(self._SAMPLE_CONFIG)
        config['IntegrationTypeId'] = 'aws:lambda:function'
        rc, stdout, stderr, _, _ = self._run(
            config=config,
            parsed_globals=self._make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        parsed = _json.loads(stdout)
        self.assertEqual(parsed['IntegrationTypeId'], 'aws:lambda:function')
        self.assertIn('Connections', parsed)

    def test_json_output_never_calls_registry_get(self):
        """JSON mode's plugin-lookup skip is a visible contract —
        patching ``REGISTRY.get`` and asserting it was never called
        pins that JSON mode makes no lookup."""
        with patch(
            'awscli.customizations.amplifygen3.integration.get.REGISTRY'
        ) as mock_registry:
            # Don't stub .get — if the command calls it the assertion
            # at the end fails with a clear "not called" message.
            rc, stdout, _, _, _ = self._run(
                parsed_globals=self._make_parsed_globals(output='json'),
            )
            self.assertEqual(rc, 0)
            mock_registry.get.assert_not_called()

    def test_text_output_calls_registry_get_with_integration_type(self):
        """Text mode resolves the plugin for the fetched integration's
        ``IntegrationType`` exactly once, after the service GET returns."""
        with patch(
            'awscli.customizations.amplifygen3.integration.get.REGISTRY'
        ) as mock_registry:
            # Supply a minimal stub plugin so render_resource_reference succeeds.
            stub = MagicMock()
            stub.render_resource_reference.side_effect = lambda cfg, stream: (
                stream.write('  stub:    stub-id\n')
            )
            mock_registry.get.return_value = stub
            rc, _, _, _, _ = self._run()
            self.assertEqual(rc, 0)
            mock_registry.get.assert_called_once_with(
                'aws:s3:bucket',
            )


class TestIncludeTags(unittest.TestCase):
    """``--include-tags`` adds the integration's tags; without it they are
    not read."""

    _MODULE = 'awscli.customizations.amplifygen3.integration.get'

    def _run(self, include_tags, output=None, tags=None):
        owner = TestIntegrationGetCommand()
        globals_ = owner._make_parsed_globals(output=output)
        with patch(
            f'{self._MODULE}.read_tags', return_value=tags or {}
        ) as read_tags:
            result = owner._run(
                parsed_globals=globals_, include_tags=include_tags
            )
        rc, out = result[0], result[1]
        return rc, out, read_tags

    def test_no_tags_read_without_the_flag(self):
        rc, out, read_tags = self._run(include_tags=False)
        self.assertEqual(rc, 0)
        read_tags.assert_not_called()
        self.assertNotIn('Tags:', out)

    def test_tags_are_read_for_the_integration_arn(self):
        _, _, read_tags = self._run(include_tags=True)
        _, arn, label = read_tags.call_args.args
        self.assertEqual(
            arn, TestIntegrationGetCommand._SAMPLE_CONFIG['IntegrationArn']
        )
        self.assertEqual(label, "integration 'uploads'")

    def test_json_has_the_tags_beside_the_arn(self):
        rc, out, _ = self._run(True, output='json', tags={'team': 'web'})
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)['Tags'], {'team': 'web'})

    def test_text_ends_with_the_tags(self):
        rc, out, _ = self._run(True, tags={'team': 'web'})
        self.assertEqual(rc, 0)
        self.assertTrue(out.endswith('\n\nTags:\n  team:  web\n'), out)
