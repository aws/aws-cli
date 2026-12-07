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
"""Unit tests for ``aws amplifygen3 integration edit``.

Mocks :class:`AmplifyApiClient` at the module import site and asserts
on return codes, stderr content, and the kwargs passed to the
wrapper. The resource configuration — including the resource
reference (ARN/ID) — is immutable on ``edit``: ``--id`` / ``--arn``
stay registered only to reject them with an actionable error, and
there is no flag for editing type-specific configuration. Every test
drives the mutation surface that remains: ``--prefix`` /
``--no-prefix`` and the customer env-var flags. The edit command resolves the plugin from
``current['IntegrationTypeId']`` after the pre-flight GET.
"""

import io
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from awscli.argparser import ArgTableArgParser
from awscli.customizations.exceptions import ParamValidationError
from awscli.customizations.amplifygen3.exceptions import (
    AuthError,
    AmplifyResourceConflictError,
    SelectionCancelled,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.customizations.amplifygen3.integration import (
    IntegrationEditCommand,
    AmplifyIntegrationCommand,
)
from awscli.customizations.amplifygen3.integration.edit import (
    _build_edit_arg_table,
)
from awscli.customizations.amplifygen3.integration.type_plugins import (
    REGISTRY,
    IntegrationTypePlugin,
)
from awscli.customizations.amplifygen3.amplify_command import AmplifyCommand


class TestIntegrationEditCommand(unittest.TestCase):
    """End-to-end tests for ``IntegrationEditCommand._run_main``.

    Every test patches :class:`AmplifyApiClient` at the module
    import site so no real service calls fire. Parsed args are built
    via :meth:`_make_parsed_args` with every flag defaulting to
    the "omitted" sentinel the command expects from argparse
    (``None`` for string flags, ``False`` for booleans).
    """

    _S3_CATALOG = [
        {
            'Id': 'aws:s3:bucket',
            'Name': 's3',
            'EnvironmentVariables': [
                {'Key': 'BUCKET_NAME', 'IsSecret': False},
                {'Key': 'BUCKET_REGION', 'IsSecret': False},
            ],
        },
    ]

    # A record as GetIntegrationConfiguration returns it for an S3
    # integration.
    _S3_STORED_VARS = [
        {'Key': 'BUCKET_NAME', 'Value': 'uploads-2026', 'Type': 'PLAINTEXT'},
        {'Key': 'BUCKET_REGION', 'Value': 'us-east-1', 'Type': 'PLAINTEXT'},
    ]

    _SAMPLE_CURRENT = {
        'IntegrationName': 'uploads',
        'IntegrationArn': (
            'arn:aws:amplifygen3:us-east-1:123456789012:'
            'integration-configuration/uploads'
        ),
        'IntegrationTypeId': 'aws:s3:bucket',
        'ResourceConfiguration': {
            'S3': {'BucketArn': 'arn:aws:s3:::uploads-2026'},
        },
        'EnvironmentVariables': _S3_STORED_VARS,
        'CreatedAt': '2026-04-24T12:34:56Z',
        'UpdatedAt': '2026-04-24T12:34:56Z',
    }

    _SAMPLE_UPDATE_RESPONSE = {
        'IntegrationName': 'uploads',
        'IntegrationArn': (
            'arn:aws:amplifygen3:us-east-1:123456789012:'
            'integration-configuration/uploads'
        ),
        'IntegrationTypeId': 'aws:s3:bucket',
        'ResourceConfiguration': {
            'S3': {'BucketArn': 'arn:aws:s3:::uploads-2026'},
        },
        'CreatedAt': '2026-04-24T12:34:56Z',
        'UpdatedAt': '2026-04-30T01:02:03Z',
    }

    # ------------------------------------------------------------------
    # Fixture helpers
    # ------------------------------------------------------------------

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

    def _make_parsed_args(
        self,
        name='uploads',
        arn=None,
        id_=None,
        prefix=None,
        no_prefix=False,
        integ_env_var=None,
        integ_secret_env_var=None,
        integ_secret_env_file=None,
        integ_env_var_unset=None,
    ):
        """Return a MagicMock with every flag the command reads.

        argparse produces a Namespace, but the tests drive
        ``_run_main`` directly so a MagicMock with the right
        attributes is equivalent.

        ``--id`` / ``--arn`` are still registered on the command as
        reject-on-use flags, so they default to ``None`` and the
        ``id_`` trailing-underscore kwarg avoids shadowing the
        Python ``id`` builtin at the call site (the argparse
        attribute is ``id``). Setting either exercises the
        actionable-rejection path.

        The customer env-var flags default to ``None`` (argparse
        hands over a list for the repeatable ones) so they stay
        inert unless a test opts in — a bare MagicMock attribute
        would be truthy and trip both the no-op guard and the
        capability gate.
        """
        args = MagicMock()
        args.name = name
        args.id = id_
        args.arn = arn
        args.prefix = prefix
        args.no_prefix = no_prefix
        args.integ_env_var = integ_env_var
        args.integ_secret_env_var = integ_secret_env_var
        args.integ_secret_env_file = integ_secret_env_file
        args.integ_env_var_unset = integ_env_var_unset
        return args

    def _run(
        self,
        parsed_args=None,
        parsed_globals=None,
        current=None,
        get_side_effect=None,
        catalog=None,
        update_return_value=None,
        update_side_effect=None,
    ):
        """Patch AmplifyApiClient, run _run_main, capture stdout/stderr.

        ``current`` defaults to :attr:`_SAMPLE_CURRENT`. Pass
        ``get_side_effect=lambda _n: None`` to simulate the 404
        pre-flight path — a bare ``current=None`` kwarg can't
        distinguish "use the default" from "simulate 404", so the
        explicit side-effect form is used for the not-found case.
        """
        cmd = IntegrationEditCommand(MagicMock())
        parsed_args = parsed_args or self._make_parsed_args()
        parsed_globals = parsed_globals or self._make_parsed_globals()

        with patch(
            'awscli.customizations.amplifygen3.integration.edit.AmplifyApiClient'
        ) as mock_client_cls:
            api = mock_client_cls.return_value
            if get_side_effect is not None:
                api.get_integration_configuration.side_effect = get_side_effect
            else:
                api.get_integration_configuration.return_value = (
                    current if current is not None else self._SAMPLE_CURRENT
                )
            api.list_integration_types.return_value = (
                catalog if catalog is not None else self._S3_CATALOG
            )
            if update_side_effect is not None:
                api.update_integration_configuration.side_effect = (
                    update_side_effect
                )
            else:
                api.update_integration_configuration.return_value = (
                    update_return_value
                    if update_return_value is not None
                    else self._SAMPLE_UPDATE_RESPONSE
                )

            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                patch('sys.stdout', stdout),
                patch(
                    'sys.stderr',
                    stderr,
                ),
            ):
                rc = cmd._run_main(parsed_args, parsed_globals)
            return (
                rc,
                stdout.getvalue(),
                stderr.getvalue(),
                mock_client_cls,
            )

    # ------------------------------------------------------------------
    # Arg-table surface + ARN/ID reject-on-use
    # ------------------------------------------------------------------

    def test_arg_table_includes_id_and_arn_as_reject_only(self):
        """``--id`` / ``--arn`` stay registered so misuse hits an
        actionable error rather than the generic argparse "Unknown
        options" message. Their help text must flag them as not
        editable.
        """
        cmd = IntegrationEditCommand(MagicMock())
        arg_table = cmd._build_arg_table()
        for expected in (
            'name',
            'id',
            'arn',
            'prefix',
            'no-prefix',
        ):
            self.assertIn(expected, arg_table)
        # Help text marks the reference flags as not editable.
        self.assertIn(
            'Not editable',
            arg_table['id'].documentation,
        )
        self.assertIn(
            'Not editable',
            arg_table['arn'].documentation,
        )

    def test_arg_table_has_no_type_config_flag(self):
        """Resource configuration is immutable on edit, so the flag
        is gone from both the live arg table and the documented
        ``ARG_TABLE``."""
        cmd = IntegrationEditCommand(MagicMock())
        self.assertNotIn('type-config', cmd._build_arg_table())
        self.assertNotIn(
            'type-config',
            {entry['name'] for entry in IntegrationEditCommand.ARG_TABLE},
        )
        self.assertNotIn(
            '--type-config',
            IntegrationEditCommand.DESCRIPTION,
        )

    def test_arn_returns_rc_2_with_immutable_message(self):
        """Passing ``--arn`` fails with the actionable immutability
        error before any request is sent."""
        args = self._make_parsed_args(arn='arn:aws:s3:::new-bucket')
        rc, stdout, stderr, mock_client_cls = self._run(
            parsed_args=args,
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            stderr.strip(),
            "--arn/--id cannot be changed on edit: an "
            "integration's resource reference is immutable. Delete "
            "and recreate the integration to point it at a "
            "different resource.",
        )
        self.assertEqual(stdout, '')
        # Rejected before the pre-flight GET — no service calls at all.
        api = mock_client_cls.return_value
        self.assertEqual(
            api.get_integration_configuration.call_count,
            0,
        )
        self.assertEqual(
            api.update_integration_configuration.call_count,
            0,
        )

    def test_id_returns_rc_2_with_immutable_message(self):
        args = self._make_parsed_args(id_='new-bucket')
        rc, stdout, stderr, mock_client_cls = self._run(
            parsed_args=args,
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            stderr.strip(),
            "--arn/--id cannot be changed on edit: an "
            "integration's resource reference is immutable. Delete "
            "and recreate the integration to point it at a "
            "different resource.",
        )
        self.assertEqual(stdout, '')
        api = mock_client_cls.return_value
        self.assertEqual(
            api.get_integration_configuration.call_count,
            0,
        )

    def test_arn_takes_precedence_over_other_mutations(self):
        """``--arn`` combined with a valid mutation still rejects —
        the immutability error fires first so the user gets the
        clearest signal regardless of what else was passed."""
        args = self._make_parsed_args(
            arn='arn:aws:s3:::new-bucket',
            prefix='UPLOADS',
        )
        rc, stdout, stderr, mock_client_cls = self._run(
            parsed_args=args,
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            "resource reference is immutable",
            stderr,
        )
        self.assertEqual(stdout, '')
        api = mock_client_cls.return_value
        self.assertEqual(
            api.update_integration_configuration.call_count,
            0,
        )

    def test_arn_and_id_together_rejected_with_immutable_message(self):
        """Both flags set → still the immutability error (not a
        mutual-exclusion error)."""
        args = self._make_parsed_args(
            arn='arn:aws:s3:::a',
            id_='b',
        )
        rc, stdout, stderr, mock_client_cls = self._run(
            parsed_args=args,
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            "resource reference is immutable",
            stderr,
        )
        self.assertEqual(stdout, '')

    # ------------------------------------------------------------------
    # Flag-validation tests (usage errors)
    # ------------------------------------------------------------------

    def test_no_mutation_flags_returns_rc_2_when_headless(self):
        """No-op invocation, headless (CI set) — exact message
        references the new flag set. Outside CI the same invocation
        opens the interactive field picker instead (see
        ``TestInteractiveFlow``)."""
        args = self._make_parsed_args()  # only --name
        with patch.dict(os.environ, {'CI': 'true'}, clear=False):
            rc, stdout, stderr, mock_client_cls = self._run(
                parsed_args=args,
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            stderr.strip(),
            'No changes requested. Pass --prefix, '
            '--no-prefix, --integ-env-var, '
            '--integ-secret-env-var, --integ-secret-env-file, or --integ-env-var-unset.',
        )
        self.assertEqual(stdout, '')
        # The pre-flight GET now always runs -- resolving the plugin
        # is what lets the (unreached, here) interactive picker decide
        # whether to offer the env-var field -- but UPDATE is never
        # called: the usage error still short-circuits before any
        # write.
        api = mock_client_cls.return_value
        self.assertEqual(
            api.update_integration_configuration.call_count,
            0,
        )

    def test_both_prefix_and_no_prefix_returns_rc_2(self):
        args = self._make_parsed_args(
            prefix='UPLOADS',
            no_prefix=True,
        )
        rc, stdout, stderr, mock_client_cls = self._run(
            parsed_args=args,
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            '--prefix and --no-prefix are mutually exclusive',
            stderr,
        )
        self.assertEqual(stdout, '')
        api = mock_client_cls.return_value
        self.assertEqual(
            api.get_integration_configuration.call_count,
            0,
        )
        self.assertEqual(
            api.update_integration_configuration.call_count,
            0,
        )

    # ------------------------------------------------------------------
    # Pre-flight tests
    # ------------------------------------------------------------------

    def test_404_preflight_returns_rc_1(self):
        args = self._make_parsed_args(prefix='UPLOADS')
        rc, stdout, stderr, mock_client_cls = self._run(
            parsed_args=args,
            get_side_effect=lambda _n: None,
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertEqual(
            stderr.strip(),
            "Integration 'uploads' not found.",
        )
        self.assertEqual(stdout, '')
        api = mock_client_cls.return_value
        self.assertEqual(
            api.update_integration_configuration.call_count,
            0,
        )

    def test_non_resource_edit_reuses_current_resource_config(self):
        """A non-resource edit must leave the resource reference
        untouched — the service request reuses the pre-flight
        ResourceConfiguration verbatim (the ARN/ID is immutable)."""
        args = self._make_parsed_args(prefix='UPLOADS')
        rc, _, stderr, mock_client_cls = self._run(parsed_args=args)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api = mock_client_cls.return_value
        call = api.update_integration_configuration.call_args
        self.assertEqual(
            call.kwargs['resource_configuration'],
            self._SAMPLE_CURRENT['ResourceConfiguration'],
        )

    # ------------------------------------------------------------------
    # ResourceConfiguration passthrough (immutable on edit)
    # ------------------------------------------------------------------

    def test_edit_succeeds_without_type_config(self):
        """The mutation surface that remains needs no resource-config
        flag: a prefix-only edit is a complete, successful edit, and
        the stored resource config rides along verbatim."""
        args = self._make_parsed_args(prefix='UPLOADS')
        rc, stdout, stderr, mock_client_cls = self._run(
            parsed_args=args,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api = mock_client_cls.return_value
        self.assertEqual(
            api.update_integration_configuration.call_count,
            1,
        )
        call = api.update_integration_configuration.call_args
        self.assertEqual(
            call.kwargs['resource_configuration'],
            self._SAMPLE_CURRENT['ResourceConfiguration'],
        )

    # ------------------------------------------------------------------
    # Prefix tests
    # ------------------------------------------------------------------

    def test_prefix_only_happy_path(self):
        args = self._make_parsed_args(prefix='UPLOADS')
        rc, stdout, stderr, mock_client_cls = self._run(
            parsed_args=args,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api = mock_client_cls.return_value
        # The stored record names the keys; no catalog round-trip.
        api.list_integration_types.assert_not_called()
        call = api.update_integration_configuration.call_args
        self.assertEqual(
            call.kwargs['environment_variables'],
            [
                {'Key': 'BUCKET_NAME', 'KeyOverride': 'UPLOADS_BUCKET_NAME'},
                {
                    'Key': 'BUCKET_REGION',
                    'KeyOverride': 'UPLOADS_BUCKET_REGION',
                },
            ],
        )
        # The resource reference is untouched by a prefix-only edit.
        self.assertEqual(
            call.kwargs['resource_configuration'],
            self._SAMPLE_CURRENT['ResourceConfiguration'],
        )
        self.assertIn('Note: env-var names changed', stdout)

    def test_no_prefix_skips_catalog_fetch(self):
        args = self._make_parsed_args(no_prefix=True)
        rc, stdout, stderr, mock_client_cls = self._run(
            parsed_args=args,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api = mock_client_cls.return_value
        # No catalog round-trip — the stored record names the keys.
        self.assertEqual(api.list_integration_types.call_count, 0)
        call = api.update_integration_configuration.call_args
        self.assertEqual(
            call.kwargs['environment_variables'],
            [
                {'Key': 'BUCKET_NAME', 'KeyOverride': 'BUCKET_NAME'},
                {'Key': 'BUCKET_REGION', 'KeyOverride': 'BUCKET_REGION'},
            ],
        )
        # The advisory fires whenever env-var naming changes.
        self.assertIn('Note: env-var names changed', stdout)

    def test_no_prefix_clears_stored_renames_on_first_party(self):
        """The service keeps a stored KeyOverride when the field is
        omitted, so clearing must send KeyOverride equal to the key for
        every stored variable. An empty list was sent
        before, which changed nothing while reporting success."""
        current = dict(
            self._SAMPLE_CURRENT,
            EnvironmentVariables=[
                {
                    'Key': 'BUCKET_NAME',
                    'Value': 'uploads-2026',
                    'KeyOverride': 'NEW_BUCKET_NAME',
                    'Type': 'PLAINTEXT',
                },
                {
                    'Key': 'BUCKET_REGION',
                    'Value': 'us-east-1',
                    'KeyOverride': 'NEW_BUCKET_REGION',
                    'Type': 'PLAINTEXT',
                },
            ],
        )
        args = self._make_parsed_args(no_prefix=True)
        rc, _, stderr, mock_client_cls = self._run(
            parsed_args=args,
            current=current,
        )
        self.assertEqual(rc, 0, msg=stderr)
        api = mock_client_cls.return_value
        self.assertEqual(api.list_integration_types.call_count, 0)
        call = api.update_integration_configuration.call_args
        # Metadata only: no Value, so the service keeps the values.
        self.assertEqual(
            call.kwargs['environment_variables'],
            [
                {'Key': 'BUCKET_NAME', 'KeyOverride': 'BUCKET_NAME'},
                {'Key': 'BUCKET_REGION', 'KeyOverride': 'BUCKET_REGION'},
            ],
        )
        self.assertEqual(
            call.kwargs['resource_configuration'],
            self._SAMPLE_CURRENT['ResourceConfiguration'],
        )

    def test_prefix_with_no_stored_variables_is_rejected(self):
        """An empty rename list changes nothing, so the
        edit must fail rather than report success."""
        current = dict(self._SAMPLE_CURRENT)
        del current['EnvironmentVariables']
        for flags in ({'prefix': 'UPLOADS'}, {'no_prefix': True}):
            with self.subTest(**flags):
                args = self._make_parsed_args(**flags)
                rc, stdout, stderr, mock_client_cls = self._run(
                    parsed_args=args,
                    current=current,
                )
                flag = '--prefix' if 'prefix' in flags else '--no-prefix'
                self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                self.assertEqual(
                    stderr.strip(),
                    f"{flag}: integration 'uploads' has no environment "
                    "variables to rename.",
                )
                self.assertEqual(stdout, '')
                api = mock_client_cls.return_value
                api.update_integration_configuration.assert_not_called()

    def test_lowercase_prefix_returns_rc_2(self):
        """Exact validate_prefix_shape message surfaces verbatim."""
        args = self._make_parsed_args(prefix='uploads')
        rc, stdout, stderr, mock_client_cls = self._run(
            parsed_args=args,
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            stderr.strip(),
            "--prefix must be uppercase snake_case starting with a letter "
            "(got 'uploads').",
        )
        self.assertEqual(stdout, '')
        api = mock_client_cls.return_value
        self.assertEqual(
            api.update_integration_configuration.call_count,
            0,
        )

    def test_prefix_renames_only_stored_variables(self):
        """An all-models Bedrock integration declares BEDROCK_MODEL_ID
        but stores only BEDROCK_REGION. Building the renames from the
        catalog named BEDROCK_MODEL_ID too, and the service added it as
        a new, empty X_BEDROCK_MODEL_ID."""
        current = {
            'IntegrationName': 'models',
            'IntegrationArn': (
                'arn:aws:amplifygen3:us-east-1:123456789012:'
                'integration-configuration/models'
            ),
            'IntegrationTypeId': 'aws:bedrock:model',
            'ResourceConfiguration': {
                'Bedrock': {'RegionName': 'us-east-1'},
            },
            'EnvironmentVariables': [
                {
                    'Key': 'BEDROCK_REGION',
                    'Value': 'us-east-1',
                    'Type': 'PLAINTEXT',
                },
            ],
            'CreatedAt': '2026-04-24T12:34:56Z',
            'UpdatedAt': '2026-04-24T12:34:56Z',
        }
        bedrock_catalog = [
            {
                'Id': 'aws:bedrock:model',
                'Name': 'bedrock',
                'EnvironmentVariables': [
                    {'Key': 'BEDROCK_REGION', 'IsSecret': False},
                    {'Key': 'BEDROCK_MODEL_ID', 'IsSecret': False},
                ],
            }
        ]
        args = self._make_parsed_args(name='models', prefix='X')
        rc, _, stderr, mock_client_cls = self._run(
            parsed_args=args,
            current=current,
            catalog=bedrock_catalog,
        )
        self.assertEqual(rc, 0, msg=stderr)
        api = mock_client_cls.return_value
        api.list_integration_types.assert_not_called()
        call = api.update_integration_configuration.call_args
        self.assertEqual(
            call.kwargs['environment_variables'],
            [{'Key': 'BEDROCK_REGION', 'KeyOverride': 'X_BEDROCK_REGION'}],
        )

    def test_malformed_prefix_skips_update(self):
        """Prefix shape is validated before the update call, and edit
        never fetches the catalog."""
        args = self._make_parsed_args(prefix='lowercase')
        rc, stdout, stderr, mock_client_cls = self._run(
            parsed_args=args,
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('uppercase snake_case', stderr)
        self.assertEqual(stdout, '')
        api = mock_client_cls.return_value
        api.list_integration_types.assert_not_called()
        self.assertEqual(
            api.update_integration_configuration.call_count,
            0,
        )

    # ------------------------------------------------------------------
    # Combined-mutation + output-mode tests
    # ------------------------------------------------------------------

    def test_combined_mutation_single_update_call(self):
        """A prefix edit issues exactly one PUT and reuses the
        current (immutable) resource reference."""
        args = self._make_parsed_args(
            prefix='UPLOADS',
        )
        rc, stdout, stderr, mock_client_cls = self._run(
            parsed_args=args,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api = mock_client_cls.return_value
        self.assertEqual(
            api.update_integration_configuration.call_count,
            1,
        )
        call = api.update_integration_configuration.call_args
        self.assertEqual(
            call.kwargs,
            {
                'integration_name': 'uploads',
                'integration_type': 'aws:s3:bucket',
                'resource_configuration': {
                    'S3': {
                        'BucketArn': 'arn:aws:s3:::uploads-2026',
                    },
                },
                'environment_variables': [
                    {
                        'Key': 'BUCKET_NAME',
                        'KeyOverride': 'UPLOADS_BUCKET_NAME',
                    },
                    {
                        'Key': 'BUCKET_REGION',
                        'KeyOverride': 'UPLOADS_BUCKET_REGION',
                    },
                ],
                # No --integ-env-var-unset on a 1P edit — the kwarg is
                # always passed and omitted from the wire by the API
                # layer when empty.
                'remove_environment_variable_keys': None,
            },
        )

    def test_json_output_dumps_response_and_skips_detail_render(self):
        args = self._make_parsed_args(prefix='UPLOADS')
        pg = self._make_parsed_globals(output='json')
        # Patch print_integration_detail so we can assert call_count.
        with patch(
            'awscli.customizations.amplifygen3.integration.edit.'
            'print_integration_detail'
        ) as mock_render:
            rc, stdout, stderr, _ = self._run(
                parsed_args=args,
                parsed_globals=pg,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        # JSON mode — no banner, no advisory, no detail render.
        self.assertNotIn('\u2713 Edited integration', stdout)
        self.assertNotIn('Note: env-var names changed', stdout)
        self.assertEqual(mock_render.call_count, 0)
        # The response dumps cleanly.
        parsed = json.loads(stdout)
        self.assertEqual(
            parsed['IntegrationName'],
            self._SAMPLE_UPDATE_RESPONSE['IntegrationName'],
        )

    def test_409_during_update_returns_conflict_rc(self):
        args = self._make_parsed_args(prefix='UPLOADS')
        rc, stdout, stderr, mock_client_cls = self._run(
            parsed_args=args,
            update_side_effect=AmplifyResourceConflictError(
                "Integration 'uploads' was modified concurrently. "
                'Retry with fresh flags.'
            ),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertEqual(
            stderr.strip(),
            "Integration 'uploads' was modified concurrently. "
            'Retry with fresh flags.',
        )
        self.assertEqual(stdout, '')

    def test_preflight_get_failure_keeps_its_own_rc(self):
        # The pre-flight GET has no local handler, so a translated wire
        # error reaches the envelope with the code it earned rather than
        # a code chosen by this command.
        args = self._make_parsed_args(prefix='UPLOADS')
        rc, stdout, stderr, _ = self._run(
            parsed_args=args,
            get_side_effect=AuthError('You are not authorized.'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(stderr.strip(), 'You are not authorized.')
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------
# Edit against a non-S3 type (DSQL) — resource config stays immutable
# ---------------------------------------------------------------------


class TestEditDsqlResourceConfig(unittest.TestCase):
    """DSQL ``ResourceConfiguration`` is immutable after create.

    The cluster ARN and database role are fixed at create time, so
    ``edit`` accepts only env-prefix and tag changes and echoes the
    stored resource configuration back verbatim. DSQL is a real
    registered plugin, so this exercises the genuine plugin
    resolution path on a type other than S3.
    """

    _DSQL_CLUSTER_ARN = (
        'arn:aws:dsql:us-east-1:123456789012:cluster/'
        'abcdefghijklmnopqrstuvwxyz'
    )

    _DSQL_CATALOG = [
        {
            'Id': 'aws:dsql:cluster',
            'Name': 'dsql',
            'EnvironmentVariables': [
                {'Key': 'PGHOST', 'IsSecret': False},
                {'Key': 'PGUSER', 'IsSecret': False},
            ],
        },
    ]

    _DSQL_CURRENT = {
        'IntegrationName': 'orders-db',
        'IntegrationArn': (
            'arn:aws:amplifygen3:us-east-1:123456789012:'
            'integration-configuration/orders-db'
        ),
        'IntegrationTypeId': 'aws:dsql:cluster',
        'ResourceConfiguration': {
            'Dsql': {
                'ClusterArn': _DSQL_CLUSTER_ARN,
                'DatabaseUser': 'admin',
            },
        },
        'EnvironmentVariables': [
            {
                'Key': 'PGHOST',
                'Value': 'abc.dsql.us-east-1.on.aws',
                'Type': 'PLAINTEXT',
            },
            {'Key': 'PGUSER', 'Value': 'admin', 'Type': 'PLAINTEXT'},
        ],
        'CreatedAt': '2026-04-24T12:34:56Z',
        'UpdatedAt': '2026-04-24T12:34:56Z',
    }

    def _run(
        self,
        prefix=None,
        no_prefix=False,
    ):
        cmd = IntegrationEditCommand(MagicMock())
        args = MagicMock()
        args.name = 'orders-db'
        args.id = None
        args.arn = None
        args.prefix = prefix
        args.no_prefix = no_prefix
        args.integ_env_var = None
        args.integ_secret_env_var = None
        args.integ_secret_env_file = None
        args.integ_env_var_unset = None
        g = MagicMock()
        g.region = 'us-east-1'
        g.endpoint_url = None
        g.output = None
        # Real parsed_globals always carry these; a bare
        # MagicMock would make `query` a truthy Mock.
        g.query = None
        g.color = 'off'

        with patch(
            'awscli.customizations.amplifygen3.integration.edit.AmplifyApiClient'
        ) as mock_client_cls:
            api = mock_client_cls.return_value
            api.get_integration_configuration.return_value = self._DSQL_CURRENT
            api.list_integration_types.return_value = self._DSQL_CATALOG
            api.update_integration_configuration.return_value = {
                'IntegrationName': 'orders-db',
                'IntegrationTypeId': 'aws:dsql:cluster',
                'ResourceConfiguration': {
                    'Dsql': {
                        'ClusterArn': self._DSQL_CLUSTER_ARN,
                        'DatabaseUser': 'admin',
                    },
                },
            }
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                patch('sys.stdout', stdout),
                patch(
                    'sys.stderr',
                    stderr,
                ),
            ):
                rc = cmd._run_main(args, g)
            return (
                rc,
                stdout.getvalue(),
                stderr.getvalue(),
                mock_client_cls,
            )

    def test_prefix_edit_allowed(self):
        rc, stdout, stderr, mock_client_cls = self._run(
            prefix='ORDERS',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api = mock_client_cls.return_value
        # The stored record names the keys; no catalog round-trip.
        api.list_integration_types.assert_not_called()
        call = api.update_integration_configuration.call_args
        self.assertEqual(
            call.kwargs['environment_variables'],
            [
                {'Key': 'PGHOST', 'KeyOverride': 'ORDERS_PGHOST'},
                {'Key': 'PGUSER', 'KeyOverride': 'ORDERS_PGUSER'},
            ],
        )
        # ResourceConfiguration unchanged; only env-var naming
        # changes on a prefix-only edit.
        self.assertEqual(
            call.kwargs['resource_configuration'],
            self._DSQL_CURRENT['ResourceConfiguration'],
        )


# ---------------------------------------------------------------------
# Missing-plugin test — the service returns a type this CLI version doesn't know
# ---------------------------------------------------------------------


class TestIntegrationEditMissingPlugin(unittest.TestCase):
    """Edit fails on unknown integration types with exit code 1.

    If the service returns an ``IntegrationType`` that has no registered
    plugin in this CLI version, the command cannot gate the env-var
    flags and cannot render the success block. The registry's pinned
    message is surfaced verbatim.
    """

    _UNKNOWN_TYPE_CURRENT = {
        'IntegrationName': 'ghost',
        'IntegrationArn': (
            'arn:aws:amplifygen3:us-east-1:123456789012:'
            'integration-configuration/ghost'
        ),
        'IntegrationTypeId': 'aws:mystery:thing',
        'ResourceConfiguration': {},
        'CreatedAt': '2026-04-24T12:34:56Z',
        'UpdatedAt': '2026-04-24T12:34:56Z',
    }

    def test_unknown_type_returns_rc_1_with_registry_message(self):
        cmd = IntegrationEditCommand(MagicMock())
        args = MagicMock()
        args.name = 'ghost'
        args.id = None
        args.arn = None
        args.prefix = None
        args.no_prefix = False
        # A type-agnostic mutation flag so the command proceeds past
        # the no-op guard to plugin resolution (which is where the
        # unknown type fails).
        args.integ_env_var = None
        args.integ_secret_env_var = None
        args.integ_secret_env_file = None
        args.integ_env_var_unset = None
        g = MagicMock()
        g.region = 'us-east-1'
        g.endpoint_url = None
        g.output = None
        # Real parsed_globals always carry these; a bare
        # MagicMock would make `query` a truthy Mock.
        g.query = None
        g.color = 'off'
        g.json = False

        with patch(
            'awscli.customizations.amplifygen3.integration.edit.AmplifyApiClient'
        ) as mock_client_cls:
            api = mock_client_cls.return_value
            api.get_integration_configuration.return_value = (
                self._UNKNOWN_TYPE_CURRENT
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                patch('sys.stdout', stdout),
                patch(
                    'sys.stderr',
                    stderr,
                ),
            ):
                rc = cmd._run_main(args, g)

        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn(
            "Integration type 'aws:mystery:thing' is not supported",
            stderr.getvalue(),
        )
        # No UPDATE was issued.
        self.assertEqual(
            mock_client_cls.return_value.update_integration_configuration.call_count,
            0,
        )


# ---------------------------------------------------------------------
# Routing tests
# ---------------------------------------------------------------------


class TestIntegrationEditRouting(unittest.TestCase):
    """``edit`` resolves to ``IntegrationEditCommand`` under both
    ``aws amplifygen3 integration`` and ``aws amplifygen3 integ``."""

    def test_edit_key_resolves_to_edit_command(self):
        session = MagicMock()
        integ = AmplifyIntegrationCommand(session)
        subcommand_table = integ._build_subcommand_table()
        self.assertIn('edit', subcommand_table)
        self.assertIsInstance(
            subcommand_table['edit'],
            IntegrationEditCommand,
        )

    def test_amplify_integ_namespace_alias_reaches_edit_command(self):
        session = MagicMock()
        amplify = AmplifyCommand(session)
        amplify_subcommand_table = amplify._build_subcommand_table()
        # Both 'integration' and 'integ' resolve to the same class.
        for ns_key in ('integration', 'integ'):
            integration_cmd = amplify_subcommand_table[ns_key]
            self.assertIsInstance(
                integration_cmd,
                AmplifyIntegrationCommand,
            )
            integ_subs = integration_cmd._build_subcommand_table()
            self.assertIsInstance(
                integ_subs['edit'],
                IntegrationEditCommand,
            )


# ---------------------------------------------------------------------
# Customer env-var flags on edit
# ---------------------------------------------------------------------


class TestEditCustomerEnvVars(unittest.TestCase):
    """``integration edit`` env-var flag wiring.

    Drives the real ``custom`` plugin (``supports_customer_env_vars
    = True``) for the accept path and the real S3 plugin for the
    rejection path. An env-var-only edit omits
    ``ResourceConfiguration`` so the service PATCH leaves the stored
    resource config untouched.
    """

    _CUSTOM_ARN = 'arn:aws:sqs:us-east-1:123456789012:my-app-queue'

    _CUSTOM_CURRENT = {
        'IntegrationName': 'my-queue',
        'IntegrationArn': (
            'arn:aws:amplifygen3:us-east-1:123456789012:'
            'integration-configuration/my-queue'
        ),
        'IntegrationTypeId': 'custom',
        'ResourceConfiguration': {
            'Custom': {'ResourceArn': _CUSTOM_ARN},
        },
        'CreatedAt': '2026-07-27T12:34:56Z',
        'UpdatedAt': '2026-07-27T12:34:56Z',
    }

    _S3_CURRENT = {
        'IntegrationName': 'uploads',
        'IntegrationTypeId': 'aws:s3:bucket',
        'ResourceConfiguration': {
            'S3': {'BucketArn': 'arn:aws:s3:::uploads-2026'},
        },
    }

    def _write_env_file(self, body):
        handle = tempfile.NamedTemporaryFile(
            'w',
            suffix='.env',
            delete=False,
        )
        handle.write(body)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def _make_args(self, **kwargs):
        args = MagicMock()
        args.name = kwargs.pop('name', 'my-queue')
        args.id = None
        args.arn = None
        args.prefix = kwargs.pop('prefix', None)
        args.no_prefix = kwargs.pop('no_prefix', False)
        args.integ_env_var = kwargs.pop('integ_env_var', None)
        args.integ_secret_env_var = kwargs.pop('integ_secret_env_var', None)
        args.integ_secret_env_file = kwargs.pop('integ_secret_env_file', None)
        args.integ_env_var_unset = kwargs.pop('integ_env_var_unset', None)
        self.assertEqual(kwargs, {}, msg='unexpected kwargs')
        return args

    def _run(self, args, current=None, output=None):
        cmd = IntegrationEditCommand(MagicMock())
        g = MagicMock()
        g.region = 'us-east-1'
        g.endpoint_url = None
        g.output = output
        # Real parsed_globals always carry these; a bare
        # MagicMock would make `query` a truthy Mock.
        g.query = None
        g.color = 'off'
        current = current if current is not None else self._CUSTOM_CURRENT
        with patch(
            'awscli.customizations.amplifygen3.integration.edit.AmplifyApiClient'
        ) as mock_client_cls:
            api = mock_client_cls.return_value
            api.get_integration_configuration.return_value = current
            api.list_integration_types.return_value = []
            api.update_integration_configuration.return_value = dict(
                current,
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                patch('sys.stdout', stdout),
                patch(
                    'sys.stderr',
                    stderr,
                ),
            ):
                rc = cmd._run_main(args, g)
            return rc, stdout.getvalue(), stderr.getvalue(), api

    # ------------------------------------------------------------------
    # Arg table
    # ------------------------------------------------------------------

    def test_arg_table_has_env_var_flags(self):
        cmd = IntegrationEditCommand(MagicMock())
        arg_table = cmd._build_arg_table()
        for expected in (
            'integ-env-var',
            'integ-secret-env-var',
            'integ-secret-env-file',
            'integ-env-var-unset',
        ):
            self.assertIn(expected, arg_table)
        documented = {
            entry['name'] for entry in IntegrationEditCommand.ARG_TABLE
        }
        self.assertTrue(
            {
                'integ-env-var',
                'integ-secret-env-var',
                'integ-secret-env-file',
                'integ-env-var-unset',
            }.issubset(documented),
        )

    # ------------------------------------------------------------------
    # Capability gate
    # ------------------------------------------------------------------

    def test_s3_rejects_env_var_with_pinned_message(self):
        args = self._make_args(
            name='uploads',
            integ_env_var=['QUEUE_URL=https://sqs'],
        )
        rc, stdout, stderr, api = self._run(
            args,
            current=self._S3_CURRENT,
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            stderr.strip(),
            "Environment variable flags are not supported for "
            "'aws:s3:bucket' integrations. Env vars for this type "
            "are computed by Amplify; use --prefix to rename them.",
        )
        self.assertEqual(stdout, '')
        api.update_integration_configuration.assert_not_called()

    def test_s3_rejects_remove_env_var_with_pinned_message(self):
        args = self._make_args(
            name='uploads',
            integ_env_var_unset=['QUEUE_URL'],
        )
        rc, _, stderr, api = self._run(
            args,
            current=self._S3_CURRENT,
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            "not supported for 'aws:s3:bucket' integrations",
            stderr,
        )
        api.update_integration_configuration.assert_not_called()

    # ------------------------------------------------------------------
    # No-op guard
    # ------------------------------------------------------------------

    def test_env_var_flag_satisfies_no_op_guard(self):
        args = self._make_args(integ_env_var=['QUEUE_URL=https://sqs'])
        rc, _, stderr, api = self._run(args)
        self.assertEqual(rc, 0, msg=f'stderr: {stderr}')
        api.update_integration_configuration.assert_called_once()

    def test_remove_env_var_flag_satisfies_no_op_guard(self):
        args = self._make_args(integ_env_var_unset=['QUEUE_URL'])
        rc, _, stderr, api = self._run(args)
        self.assertEqual(rc, 0, msg=f'stderr: {stderr}')
        api.update_integration_configuration.assert_called_once()

    # ------------------------------------------------------------------
    # Payload shape
    # ------------------------------------------------------------------

    def test_env_var_only_edit_omits_resource_configuration(self):
        args = self._make_args(integ_env_var=['QUEUE_URL=https://sqs'])
        rc, _, stderr, api = self._run(args)
        self.assertEqual(rc, 0, msg=f'stderr: {stderr}')
        call = api.update_integration_configuration.call_args
        self.assertIsNone(call.kwargs['resource_configuration'])
        self.assertEqual(
            call.kwargs['environment_variables'],
            [
                {
                    'Key': 'QUEUE_URL',
                    'Value': 'https://sqs',
                    'Type': 'PLAINTEXT',
                },
            ],
        )
        self.assertIsNone(
            call.kwargs['remove_environment_variable_keys'],
        )

    def test_remove_env_var_keys_wired_to_payload(self):
        args = self._make_args(
            integ_env_var_unset=['OLD_URL', 'STALE', 'OLD_URL'],
        )
        rc, _, stderr, api = self._run(args)
        self.assertEqual(rc, 0, msg=f'stderr: {stderr}')
        call = api.update_integration_configuration.call_args
        self.assertEqual(
            call.kwargs['remove_environment_variable_keys'],
            ['OLD_URL', 'STALE'],
        )
        # Removal-only edit sends no upsert list and no resource
        # config.
        self.assertIsNone(call.kwargs['environment_variables'])
        self.assertIsNone(call.kwargs['resource_configuration'])

    def test_upsert_and_remove_in_one_edit(self):
        args = self._make_args(
            integ_env_var=['QUEUE_URL=https://sqs'],
            integ_env_var_unset=['OLD_URL'],
        )
        rc, _, stderr, api = self._run(args)
        self.assertEqual(rc, 0, msg=f'stderr: {stderr}')
        call = api.update_integration_configuration.call_args
        self.assertEqual(
            call.kwargs['remove_environment_variable_keys'],
            ['OLD_URL'],
        )
        self.assertEqual(
            [e['Key'] for e in call.kwargs['environment_variables']],
            ['QUEUE_URL'],
        )

    def test_upsert_remove_overlap_returns_rc_2(self):
        args = self._make_args(
            integ_env_var=['QUEUE_URL=https://sqs'],
            integ_env_var_unset=['QUEUE_URL'],
        )
        rc, _, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            stderr.strip(),
            "'QUEUE_URL' cannot be both set and removed in the same edit.",
        )
        api.update_integration_configuration.assert_not_called()

    def test_secret_env_var_edit_sends_sensitive_type(self):
        path = self._write_env_file('TOKEN=s3cr3t\n')
        args = self._make_args(
            integ_secret_env_var=['TOKEN'],
            integ_secret_env_file=path,
        )
        rc, _, stderr, api = self._run(args)
        self.assertEqual(rc, 0, msg=f'stderr: {stderr}')
        call = api.update_integration_configuration.call_args
        self.assertEqual(
            call.kwargs['environment_variables'],
            [
                {
                    'Key': 'TOKEN',
                    'Value': 's3cr3t',
                    'Type': 'SENSITIVE',
                },
            ],
        )

    def test_prefix_folds_into_key_override_and_skips_catalog(self):
        args = self._make_args(
            integ_env_var=['QUEUE_URL=https://sqs'],
            prefix='BACKEND',
        )
        rc, _, stderr, api = self._run(args)
        self.assertEqual(rc, 0, msg=f'stderr: {stderr}')
        api.list_integration_types.assert_not_called()
        call = api.update_integration_configuration.call_args
        self.assertEqual(
            call.kwargs['environment_variables'],
            [
                {
                    'Key': 'QUEUE_URL',
                    'Value': 'https://sqs',
                    'Type': 'PLAINTEXT',
                    'KeyOverride': 'BACKEND_QUEUE_URL',
                },
            ],
        )

    # ------------------------------------------------------------------
    # Whole-set --prefix / --no-prefix on a customer-env-var type
    # ------------------------------------------------------------------

    _CUSTOM_CURRENT_WITH_VARS = dict(
        _CUSTOM_CURRENT,
        EnvironmentVariables=[
            {'Key': 'QUEUE_URL', 'Value': 'https://sqs', 'Type': 'PLAINTEXT'},
            # SENSITIVE entries come back from GET without a Value.
            {'Key': 'TOKEN', 'Type': 'SENSITIVE'},
        ],
    )

    def test_prefix_alone_renames_all_stored_vars(self):
        """Metadata-only {Key, KeyOverride} entries for every stored
        var — no Value/Type re-sent (the service PATCH merge keeps
        omitted fields, secrets included)."""
        args = self._make_args(prefix='BACKEND')
        rc, _, stderr, api = self._run(
            args,
            current=self._CUSTOM_CURRENT_WITH_VARS,
        )
        self.assertEqual(rc, 0, msg=f'stderr: {stderr}')
        call = api.update_integration_configuration.call_args
        self.assertEqual(
            call.kwargs['environment_variables'],
            [
                {'Key': 'QUEUE_URL', 'KeyOverride': 'BACKEND_QUEUE_URL'},
                {'Key': 'TOKEN', 'KeyOverride': 'BACKEND_TOKEN'},
            ],
        )
        # Rename is an env-var-only edit: stored resource config is
        # left untouched via PATCH omission.
        self.assertIsNone(call.kwargs['resource_configuration'])

    def test_no_prefix_resets_deployed_names_to_bare_keys(self):
        """KeyOverride cannot be cleared by omission (the service merge
        keeps it), so --no-prefix pins each deployed name to the
        bare key; renderers suppress the suffix when they match."""
        args = self._make_args(no_prefix=True)
        rc, _, stderr, api = self._run(
            args,
            current=self._CUSTOM_CURRENT_WITH_VARS,
        )
        self.assertEqual(rc, 0, msg=f'stderr: {stderr}')
        call = api.update_integration_configuration.call_args
        self.assertEqual(
            call.kwargs['environment_variables'],
            [
                {'Key': 'QUEUE_URL', 'KeyOverride': 'QUEUE_URL'},
                {'Key': 'TOKEN', 'KeyOverride': 'TOKEN'},
            ],
        )

    def test_prefix_with_upsert_renames_untouched_vars_too(self):
        args = self._make_args(
            integ_env_var=['QUEUE_URL=https://sqs/v2'],
            prefix='BACKEND',
        )
        rc, _, stderr, api = self._run(
            args,
            current=self._CUSTOM_CURRENT_WITH_VARS,
        )
        self.assertEqual(rc, 0, msg=f'stderr: {stderr}')
        call = api.update_integration_configuration.call_args
        self.assertEqual(
            call.kwargs['environment_variables'],
            [
                {
                    'Key': 'QUEUE_URL',
                    'Value': 'https://sqs/v2',
                    'Type': 'PLAINTEXT',
                    'KeyOverride': 'BACKEND_QUEUE_URL',
                },
                {'Key': 'TOKEN', 'KeyOverride': 'BACKEND_TOKEN'},
            ],
        )

    def test_prefix_skips_keys_being_removed(self):
        args = self._make_args(
            integ_env_var_unset=['TOKEN'],
            prefix='BACKEND',
        )
        rc, _, stderr, api = self._run(
            args,
            current=self._CUSTOM_CURRENT_WITH_VARS,
        )
        self.assertEqual(rc, 0, msg=f'stderr: {stderr}')
        call = api.update_integration_configuration.call_args
        self.assertEqual(
            call.kwargs['environment_variables'],
            [
                {'Key': 'QUEUE_URL', 'KeyOverride': 'BACKEND_QUEUE_URL'},
            ],
        )
        self.assertEqual(
            call.kwargs['remove_environment_variable_keys'],
            ['TOKEN'],
        )

    def test_no_prefix_upsert_gets_bare_deployed_key(self):
        """An upsert alongside --no-prefix must pin KeyOverride=Key
        explicitly — omitting it would keep any stored override."""
        args = self._make_args(
            integ_env_var=['NEW=v'],
            no_prefix=True,
        )
        rc, _, stderr, api = self._run(
            args,
            current=self._CUSTOM_CURRENT_WITH_VARS,
        )
        self.assertEqual(rc, 0, msg=f'stderr: {stderr}')
        call = api.update_integration_configuration.call_args
        self.assertEqual(
            call.kwargs['environment_variables'],
            [
                {
                    'Key': 'NEW',
                    'Value': 'v',
                    'Type': 'PLAINTEXT',
                    'KeyOverride': 'NEW',
                },
                {'Key': 'QUEUE_URL', 'KeyOverride': 'QUEUE_URL'},
                {'Key': 'TOKEN', 'KeyOverride': 'TOKEN'},
            ],
        )

    def test_prefix_alone_with_no_vars_returns_rc_2(self):
        """Nothing to rename is a pinned usage error, not a silent
        no-op (the stored integration has zero env vars)."""
        args = self._make_args(prefix='BACKEND')
        rc, _, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            stderr.strip(),
            "--prefix: integration 'my-queue' has no environment "
            "variables to rename. Add variables with "
            "--integ-env-var/--integ-secret-env-var/"
            "--integ-secret-env-file.",
        )
        api.update_integration_configuration.assert_not_called()

    def test_no_prefix_with_no_vars_returns_rc_2(self):
        args = self._make_args(no_prefix=True)
        rc, _, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            '--no-prefix: integration',
            stderr,
        )
        api.update_integration_configuration.assert_not_called()

    def test_prefix_rename_advisory_notes_name_change(self):
        args = self._make_args(prefix='BACKEND')
        rc, stdout, stderr, _ = self._run(
            args,
            current=self._CUSTOM_CURRENT_WITH_VARS,
        )
        self.assertEqual(rc, 0, msg=f'stderr: {stderr}')
        self.assertIn('env-var names changed', stdout)

    # ------------------------------------------------------------------
    # RC classes
    # ------------------------------------------------------------------

    def test_missing_env_file_path_returns_rc_2(self):
        args = self._make_args(
            integ_secret_env_var=['TOKEN'],
            integ_secret_env_file='/no/such/app.env',
        )
        rc, _, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            stderr.strip(),
            '--integ-secret-env-file not found: /no/such/app.env.',
        )
        api.update_integration_configuration.assert_not_called()

    def test_malformed_env_file_content_is_a_config_failure(self):
        path = self._write_env_file('not a valid line\n')
        args = self._make_args(
            integ_secret_env_var=['TOKEN'],
            integ_secret_env_file=path,
        )
        rc, _, stderr, api = self._run(args)
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('Failed to parse', stderr)
        api.update_integration_configuration.assert_not_called()

    def test_arn_still_rejected_with_env_var_flags(self):
        args = self._make_args(integ_env_var=['QUEUE_URL=https://sqs'])
        args.arn = 'arn:aws:sqs:us-east-1:123456789012:other'
        rc, _, stderr, api = self._run(args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            '--arn/--id cannot be changed on edit',
            stderr,
        )
        api.get_integration_configuration.assert_not_called()

    # ------------------------------------------------------------------
    # Output
    # ------------------------------------------------------------------

    def test_text_output_notes_env_vars_changed(self):
        args = self._make_args(integ_env_var=['QUEUE_URL=https://sqs'])
        rc, stdout, stderr, _ = self._run(args)
        self.assertEqual(rc, 0, msg=f'stderr: {stderr}')
        self.assertIn(
            "\u2713 Edited integration 'my-queue'",
            stdout,
        )
        self.assertIn('Note: env vars changed', stdout)

    def test_json_output_passthrough(self):
        args = self._make_args(integ_env_var=['QUEUE_URL=https://sqs'])
        rc, stdout, stderr, _ = self._run(args, output='json')
        self.assertEqual(rc, 0, msg=f'stderr: {stderr}')
        self.assertEqual(
            json.loads(stdout)['IntegrationTypeId'],
            'custom',
        )
        self.assertNotIn('Note: env vars changed', stdout)


# ---------------------------------------------------------------------
# Real-argparse smoke tests over the edit arg table
# ---------------------------------------------------------------------


class TestEditArgTableThroughArgparse(unittest.TestCase):
    """Drive ``_build_edit_arg_table`` through the real parser.

    The tests above hand-build ``parsed_args``, which never proves
    that an argv the user can type reaches ``_run_main``.
    ``BasicCommand.__call__`` raises ``Unknown options`` when
    ``parse_known_args`` leaves anything in ``remaining``.
    """

    def _parse(self, argv):
        parser = ArgTableArgParser(_build_edit_arg_table(), {})
        return parser.parse_known_args(argv)

    def test_edit_parses_without_type_config(self):
        parsed_args, remaining = self._parse(
            ['--name', 'uploads', '--prefix', 'UPLOADS'],
        )
        self.assertEqual(remaining, [])
        self.assertEqual(parsed_args.name, 'uploads')
        self.assertEqual(parsed_args.prefix, 'UPLOADS')
        self.assertNotIn('type_config', vars(parsed_args))

    def test_type_config_is_rejected_as_unknown_arg(self):
        _, remaining = self._parse(
            ['--name', 'uploads', '--type-config', 'bucket-name=x'],
        )
        self.assertIn('--type-config', remaining)

    def test_unknown_options_surface_from_remaining(self):
        """The framework turns leftover argv into a usage error, so
        ``--type-config`` now fails the way any other unknown flag
        does."""
        # ``unpack_argument`` routes every value through
        # ``emit_first_non_none_response``; returning None opts out of
        # the plugin-override hook so argparse's own values survive.
        session = MagicMock()
        session.emit_first_non_none_response.return_value = None
        session.user_agent_extra = ''
        cmd = IntegrationEditCommand(session)
        with self.assertRaises(ParamValidationError) as ctx:
            cmd(
                ['--name', 'uploads', '--type-config', 'k=v'],
                self._parsed_globals(),
            )
        self.assertIn('--type-config', str(ctx.exception))

    def test_env_var_append_flags_survive_the_parse(self):
        parsed_args, remaining = self._parse(
            [
                '--name',
                'my-queue',
                '--integ-env-var',
                'A=1',
                '--integ-env-var',
                'B=2',
                '--integ-secret-env-var',
                'TOKEN',
                '--integ-env-var-unset',
                'OLD',
            ]
        )
        self.assertEqual(remaining, [])
        self.assertEqual(parsed_args.integ_env_var, ['A=1', 'B=2'])
        self.assertEqual(parsed_args.integ_secret_env_var, ['TOKEN'])
        self.assertEqual(parsed_args.integ_env_var_unset, ['OLD'])

    def test_id_and_arn_still_parse_so_edit_can_reject_them(self):
        for flag, dest in (('--id', 'id'), ('--arn', 'arn')):
            parsed_args, remaining = self._parse(
                ['--name', 'uploads', flag, 'value'],
            )
            self.assertEqual(remaining, [], f'{flag} left {remaining}')
            self.assertEqual(getattr(parsed_args, dest), 'value')

    def _parsed_globals(self):
        g = MagicMock()
        g.region = 'us-east-1'
        g.endpoint_url = None
        g.output = None
        return g


# ---------------------------------------------------------------------------
# Interactive field picker, no mutation flag supplied, not headless
# ---------------------------------------------------------------------------


class TestInteractiveFlow(unittest.TestCase):
    """No mutation flag supplied, outside a headless session: the shared
    cursor-select multi-select menu lets the user pick which of prefix
    and (on a customer-env-var type) env vars to change, then
    rejoins the flag-driven validate -> update path."""

    _CUSTOM_ARN = 'arn:aws:sqs:us-east-1:123456789012:my-app-queue'

    _CUSTOM_CURRENT = {
        'IntegrationName': 'my-queue',
        'IntegrationTypeId': 'custom',
        'ResourceConfiguration': {'Custom': {'ResourceArn': _CUSTOM_ARN}},
        'EnvironmentVariables': [
            {'Key': 'QUEUE_URL', 'Value': 'https://sqs', 'Type': 'PLAINTEXT'},
        ],
    }

    _S3_CURRENT = {
        'IntegrationName': 'uploads',
        'IntegrationTypeId': 'aws:s3:bucket',
        'ResourceConfiguration': {
            'S3': {'BucketArn': 'arn:aws:s3:::uploads-2026'},
        },
    }

    def _make_args(self, name='uploads'):
        args = MagicMock()
        args.name = name
        args.id = None
        args.arn = None
        args.prefix = None
        args.no_prefix = False
        args.integ_env_var = None
        args.integ_secret_env_var = None
        args.integ_secret_env_file = None
        args.integ_env_var_unset = None
        return args

    def _run_interactive(
        self,
        select_fn,
        *,
        input_values=None,
        current=None,
        name='uploads',
    ):
        """Drive the interactive picker with ``select`` / ``input``
        patched, mirroring ``env`` / ``network`` / ``domain``'s own
        ``fake_select`` convention: ``select_fn(prompt, items,
        multi=False, **kw)``'s ``multi=True`` call is the field picker.

        Returns ``(rc, stdout, stderr, api_mock)``.
        """
        cmd = IntegrationEditCommand(MagicMock())
        args = self._make_args(name=name)
        g = MagicMock()
        g.region = 'us-east-1'
        g.endpoint_url = None
        g.output = None
        g.query = None
        g.color = 'off'
        replies = iter(input_values or [])
        with (
            patch(
                'awscli.customizations.amplifygen3.integration.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.integration.edit.select',
                side_effect=select_fn,
            ),
            patch(
                'builtins.input',
                lambda *a, **k: next(replies),
            ),
            patch.dict(os.environ, {'CI': ''}, clear=False),
        ):
            api = mock_client_cls.return_value
            fixture = current if current is not None else self._CUSTOM_CURRENT
            api.get_integration_configuration.return_value = fixture
            api.list_integration_types.return_value = []
            api.update_integration_configuration.return_value = dict(fixture)
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(args, g)
        return rc, stdout.getvalue(), stderr.getvalue(), mock_client_cls

    def test_empty_selection_makes_no_changes(self):
        def fake_select(prompt, items, multi=False, **kw):
            return set()

        rc, stdout, _, mock_client_cls = self._run_interactive(fake_select)
        self.assertEqual(rc, 0)
        self.assertIn('No changes.', stdout)
        mock_client_cls.return_value.update_integration_configuration.assert_not_called()

    def test_cancelling_the_picker_makes_no_changes(self):
        # Cancelling (q/esc/ctrl+c) is the other way to select nothing;
        # select() raises SelectionCancelled on cancel, which must land on the
        # same "No changes." result as an empty selection rather than
        # propagating as an uncaught error.
        def fake_select(prompt, items, multi=False, **kw):
            raise SelectionCancelled('Selection cancelled.')

        rc, stdout, stderr, mock_client_cls = self._run_interactive(
            fake_select,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertIn('No changes.', stdout)
        mock_client_cls.return_value.update_integration_configuration.assert_not_called()

    def test_customer_env_var_type_offers_env_vars_row(self):
        captured = {}

        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                captured['items'] = list(items)
            return set()

        self._run_interactive(fake_select, current=self._CUSTOM_CURRENT)
        self.assertTrue(
            any(i.startswith('env vars:') for i in captured['items'])
        )
        self.assertTrue(
            any(i.startswith('--prefix:') for i in captured['items'])
        )

    def test_non_customer_type_omits_env_vars_row(self):
        captured = {}

        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                captured['items'] = list(items)
            return set()

        self._run_interactive(fake_select, current=self._S3_CURRENT)
        self.assertFalse(
            any(i.startswith('env vars:') for i in captured['items'])
        )

    def test_choosing_prefix_prompts_and_sends_new_prefix(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {r for r in items if r.startswith('--prefix')}
            return set()

        rc, _, _, mock_client_cls = self._run_interactive(
            fake_select,
            input_values=['BACKEND'],
        )
        self.assertEqual(rc, 0)
        api = mock_client_cls.return_value
        api.update_integration_configuration.assert_called_once()
        _, kwargs = api.update_integration_configuration.call_args
        # Every stored var gets a metadata-only rename entry.
        self.assertEqual(
            kwargs['environment_variables'],
            [{'Key': 'QUEUE_URL', 'KeyOverride': 'BACKEND_QUEUE_URL'}],
        )

    def test_choosing_env_vars_upserts_plaintext_vars(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {r for r in items if r.startswith('env vars')}
            return set()

        rc, _, _, mock_client_cls = self._run_interactive(
            fake_select,
            input_values=['BATCH_SIZE=20', ''],
        )
        self.assertEqual(rc, 0)
        api = mock_client_cls.return_value
        _, kwargs = api.update_integration_configuration.call_args
        self.assertEqual(
            kwargs['environment_variables'],
            [{'Key': 'BATCH_SIZE', 'Value': '20', 'Type': 'PLAINTEXT'}],
        )

    def test_choosing_env_vars_removes_keys(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {r for r in items if r.startswith('env vars')}
            return set()

        rc, _, _, mock_client_cls = self._run_interactive(
            fake_select,
            input_values=['', 'QUEUE_URL'],
        )
        self.assertEqual(rc, 0)
        api = mock_client_cls.return_value
        _, kwargs = api.update_integration_configuration.call_args
        self.assertEqual(
            kwargs['remove_environment_variable_keys'],
            ['QUEUE_URL'],
        )

    def test_env_vars_comma_separated_upsert_splits_into_entries(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {r for r in items if r.startswith('env vars')}
            return set()

        rc, _, _, mock_client_cls = self._run_interactive(
            fake_select,
            input_values=['BATCH_SIZE=20, RETRIES=3', ''],
        )
        self.assertEqual(rc, 0)
        api = mock_client_cls.return_value
        _, kwargs = api.update_integration_configuration.call_args
        self.assertEqual(
            kwargs['environment_variables'],
            [
                {'Key': 'BATCH_SIZE', 'Value': '20', 'Type': 'PLAINTEXT'},
                {'Key': 'RETRIES', 'Value': '3', 'Type': 'PLAINTEXT'},
            ],
        )

    def test_multiple_fields_selected_all_applied_together(self):
        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {
                    r
                    for r in items
                    if r.startswith('--prefix') or r.startswith('env vars')
                }
            return set()

        rc, _, _, mock_client_cls = self._run_interactive(
            fake_select,
            input_values=['UPLOADS', 'BATCH_SIZE=20', ''],
        )
        self.assertEqual(rc, 0)
        api = mock_client_cls.return_value
        _, kwargs = api.update_integration_configuration.call_args
        # Both fields land in one payload: the upserted variable carries
        # the chosen prefix in its deployed key, and the stored variable
        # that was not upserted gets a metadata-only rename entry.
        self.assertEqual(
            kwargs['environment_variables'],
            [
                {
                    'Key': 'BATCH_SIZE',
                    'Value': '20',
                    'Type': 'PLAINTEXT',
                    'KeyOverride': 'UPLOADS_BATCH_SIZE',
                },
                {'Key': 'QUEUE_URL', 'KeyOverride': 'UPLOADS_QUEUE_URL'},
            ],
        )

    def test_headless_still_rejects_with_usage_error(self):
        # A sanity check that CI_Mode is honored even though this
        # class's tests otherwise force CI='' -- the interactive
        # picker must never run headless.
        def fake_select(prompt, items, multi=False, **kw):
            raise AssertionError('select must not be called when headless')

        args = self._make_args()
        g = MagicMock()
        g.region = 'us-east-1'
        g.endpoint_url = None
        g.output = None
        g.query = None
        g.color = 'off'
        cmd = IntegrationEditCommand(MagicMock())
        with (
            patch(
                'awscli.customizations.amplifygen3.integration.edit.AmplifyApiClient'
            ) as mock_client_cls,
            patch(
                'awscli.customizations.amplifygen3.integration.edit.select',
                side_effect=fake_select,
            ),
            patch.dict(os.environ, {'CI': 'true'}, clear=False),
        ):
            api = mock_client_cls.return_value
            api.get_integration_configuration.return_value = (
                self._CUSTOM_CURRENT
            )
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(args, g)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('No changes requested', stderr.getvalue())


if __name__ == '__main__':
    unittest.main()
