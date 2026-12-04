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
"""Unit tests for the unified ``aws amplifygen3 integration connect``.

Covers the five-row resolution ladder (bare vs typed), the reuse rule
for a typed invocation on an existing name (and the divergent requests
it still refuses), idempotent bare wiring (including the service
conflict-to-success mapping), the
required-identifier rule for resource-backed types, multi-env
fan-out, the text and JSON output contracts, and prefix / tags /
customer env-var resolution.
"""

import argparse
import io
import json
import os
import signal
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

from awscli.customizations.amplifygen3.error_category import SERVICE_ERROR
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyThrottledError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.customizations.amplifygen3.integration import (
    AmplifyIntegrationCommand,
)
from awscli.customizations.amplifygen3.integration import (
    connect as connect_module,
)
from awscli.customizations.amplifygen3.integration.connect import (
    ConnectOutcome,
    IntegrationConnectCommand,
    TypedConnectCommand,
    build_connect_payload,
    connect_integration_to_envs,
    not_found_error,
    render_connect_result,
    resource_mismatch_error,
    type_mismatch_error,
    unappliable_flags_error,
    unknown_type_error,
)
from awscli.customizations.amplifygen3.integration.type_plugins import (
    REGISTRY,
    IntegrationTypePlugin,
)
from awscli.customizations.amplifygen3.integration.utils import (
    EFFECT_PENDING,
    render_redeploy_note,
)
from awscli.customizations.amplifygen3.telemetry.error_classifier import (
    Outcome,
    classify_outcome,
)
from awscli.customizations.amplifygen3.amplify_command import AmplifyCommand

_CONNECT_MODULE = 'awscli.customizations.amplifygen3.integration.connect'

_INTEGRATION_ARN = (
    'arn:aws:amplifygen3:us-west-2:123456789012:'
    'integration-configuration/uploads'
)
_BUCKET_ARN = 'arn:aws:s3:::my-bucket'


def _redeploy_note_lines():
    """The connect advisory's wrapped lines: the Note paragraph alone,
    without the Next section after it.

    Derived from the renderer rather than pasted in, so the exact-output
    assertions below pin the block's *position* without re-pinning its
    wording -- that is :class:`TestRenderRedeployNote`'s job, and the
    text wraps to 79 columns so a reworded sentence would otherwise mean
    re-hand-wrapping several fixtures.
    """
    stream = io.StringIO()
    render_redeploy_note(stream, envs=['preview'], effect=EFFECT_PENDING)
    lines = stream.getvalue().splitlines()
    # Leading '' from the blank separator; the paragraph ends at the
    # blank line before Next:.
    start = next(i for i, line in enumerate(lines) if line.startswith('Note:'))
    end = lines.index('', start)
    return lines[start:end]


def _next_deploy_lines(*envs):
    """The Next section the advisory ends with: one deploy per env."""
    lines = ['', 'Next:']
    for env in envs:
        lines += [
            f'  Deploy {env} to apply it:',
            f'    aws amplifygen3 deploy --env {env}',
        ]
    return lines


_REDEPLOY_NOTE_LINES = _redeploy_note_lines()

# Service record returned by the pre-flight GET for an existing integration.
_EXISTING_RECORD = {
    'IntegrationName': 'uploads',
    'IntegrationArn': _INTEGRATION_ARN,
    'IntegrationTypeId': 'aws:s3:bucket',
    'ResourceConfiguration': {'S3': {'BucketArn': _BUCKET_ARN}},
}

_CREATE_RESPONSE = {
    'IntegrationName': 'uploads',
    'IntegrationArn': _INTEGRATION_ARN,
    'IntegrationTypeId': 'aws:s3:bucket',
    'ResourceConfiguration': {'S3': {'BucketArn': _BUCKET_ARN}},
    'CreatedAt': '2026-04-29T12:34:56Z',
}

# Service record for an ARN-less (env-var-only) custom integration.
_CUSTOM_ENV_ONLY_RESPONSE = {
    'IntegrationName': 'uploads',
    'IntegrationArn': _INTEGRATION_ARN,
    'IntegrationTypeId': 'custom',
    'ResourceConfiguration': {'Custom': {}},
    'CreatedAt': '2026-04-29T12:34:56Z',
}

_CLUSTER_ARN = (
    'arn:aws:dsql:us-east-2:123456789012:cluster/abcdefghij0123456789klmnop'
)
_MODEL_ARN = (
    'arn:aws:bedrock:us-west-2::foundation-model/'
    'anthropic.claude-sonnet-4-20250514-v1:0'
)
_MODEL_ID = 'anthropic.claude-sonnet-4-20250514-v1:0'

# Pinned plugin errors for a typed connect with no identifier.
_S3_NO_IDENTIFIER_ERROR = (
    'An existing S3 bucket is required: pass --id (bucket name) or '
    '--arn (arn:<partition>:s3:::<bucket-name>).'
)
_DSQL_NO_IDENTIFIER_ERROR = (
    'An existing DSQL cluster is required: pass --arn '
    '(arn:<partition>:dsql:<region>:<account>:cluster/<26-char-id>).'
)

_DSQL_RESPONSE = {
    'IntegrationName': 'uploads',
    'IntegrationArn': _INTEGRATION_ARN,
    'IntegrationTypeId': 'aws:dsql:cluster',
    'ResourceConfiguration': {
        'Dsql': {'ClusterArn': _CLUSTER_ARN, 'DatabaseUser': 'admin'},
    },
}

_BEDROCK_RESPONSE = {
    'IntegrationName': 'uploads',
    'IntegrationArn': _INTEGRATION_ARN,
    'IntegrationTypeId': 'aws:bedrock:model',
    'ResourceConfiguration': {
        'Bedrock': {
            'RegionName': 'us-west-2',
            'ModelId': _MODEL_ID,
        },
    },
}

_BEDROCK_ALL_MODELS_RESPONSE = {
    'IntegrationName': 'uploads',
    'IntegrationArn': _INTEGRATION_ARN,
    'IntegrationTypeId': 'aws:bedrock:model',
    'ResourceConfiguration': {
        'Bedrock': {'RegionName': 'us-west-2'},
    },
}

_CONNECTION_RESPONSE = {
    'ConnectionId': '7f0bd3a0-4a0c-4b01-9c26-2c8e5e5e5e5e',
    'IntegrationName': 'uploads',
    'IntegrationArn': _INTEGRATION_ARN,
    'EnvironmentArn': (
        'arn:aws:amplifygen3:us-west-2:123456789012:'
        'app/my_app/environment/preview'
    ),
    'Status': 'PENDING',
}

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

# Every flag name the connect frame or any plugin can put on
# ``parsed_args``. Defaulted explicitly so an unset flag is falsy
# rather than a truthy mock attribute.
_ARG_DEFAULTS = {
    'name': 'uploads',
    'env': None,
    'app': None,
    'config': None,
    'id': None,
    'arn': None,
    'prefix': None,
    'tags': None,
    'tag': None,
    'integ_env_var': None,
    'integ_secret_env_var': None,
    'integ_secret_env_file': None,
    'database_user': None,
}

_DEFAULT = object()


def _args(**overrides):
    """Return a ``Namespace`` with every connect flag defaulted."""
    values = dict(_ARG_DEFAULTS)
    values.update(overrides)
    return argparse.Namespace(**values)


def _globals(output=None, region='us-west-2', endpoint_url=None, debug=False):
    return argparse.Namespace(
        output=output,
        region=region,
        endpoint_url=endpoint_url,
        debug=debug,
    )


def _session(account='123456789012', sts_raises=None):
    session = MagicMock()
    session.get_config_variable.return_value = 'us-west-2'
    # Real argparse dispatch runs values through ``unpack_argument``,
    # which replaces them with any non-None hook response, and appends
    # the command lineage to a string user agent.
    session.emit_first_non_none_response.return_value = None
    session.user_agent_extra = 'aws-cli/2.0.0'
    sts = MagicMock()
    if sts_raises is not None:
        sts.get_caller_identity.side_effect = sts_raises
    else:
        sts.get_caller_identity.return_value = {'Account': account}
    session.create_client.return_value = sts
    return session


def _bare(session=None):
    return IntegrationConnectCommand(session or _session())


def _typed(shorthand, session=None):
    return TypedConnectCommand(
        session or _session(),
        REGISTRY.get_by_shorthand(shorthand),
    )


def _conflict_error(
    message='Integration is already connected to this environment.',
    code='ResourceConflictException',
    with_cause=True,
):
    """Return the ``AmplifyError`` the API layer raises on a conflict."""
    error = AmplifyError(message)
    if with_cause:
        error.__cause__ = ClientError(
            {'Error': {'Code': code, 'Message': 'conflict'}},
            'CreateIntegrationConnection',
        )
    return error


class _Run:
    """Result of :func:`_run` — exit code, streams, and the API mock."""

    def __init__(self, rc, stdout, stderr, api):
        self.rc = rc
        self.stdout = stdout
        self.stderr = stderr
        self.api = api

    @property
    def payload(self):
        return json.loads(self.stdout)


def _run(
    cmd,
    args=None,
    parsed_globals=None,
    *,
    get_result=None,
    get_side_effect=None,
    config_response=_DEFAULT,
    config_side_effect=None,
    connect_result=_DEFAULT,
    connect_side_effect=None,
    catalog=_DEFAULT,
    catalog_side_effect=None,
    app='my_app',
    app_side_effect=None,
):
    """Drive ``cmd._run_main`` against patched collaborators."""
    args = args if args is not None else _args()
    parsed_globals = parsed_globals or _globals()

    with (
        patch(f'{_CONNECT_MODULE}.AmplifyApiClient') as api_cls,
        patch(f'{_CONNECT_MODULE}.resolve_app_name') as resolve_app,
    ):
        api = api_cls.return_value
        if get_side_effect is not None:
            api.get_integration_configuration.side_effect = get_side_effect
        else:
            api.get_integration_configuration.return_value = get_result

        if config_side_effect is not None:
            api.create_integration_configuration.side_effect = (
                config_side_effect
            )
        else:
            api.create_integration_configuration.return_value = (
                _CREATE_RESPONSE
                if config_response is _DEFAULT
                else config_response
            )

        if connect_side_effect is not None:
            api.create_integration_connection.side_effect = connect_side_effect
        else:
            api.create_integration_connection.return_value = (
                _CONNECTION_RESPONSE
                if connect_result is _DEFAULT
                else connect_result
            )

        if catalog_side_effect is not None:
            api.list_integration_types.side_effect = catalog_side_effect
        else:
            api.list_integration_types.return_value = (
                _S3_CATALOG if catalog is _DEFAULT else catalog
            )

        if app_side_effect is not None:
            resolve_app.side_effect = app_side_effect
        else:
            resolve_app.return_value = app

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(args, parsed_globals)
    return _Run(rc, stdout.getvalue(), stderr.getvalue(), api)


# ---------------------------------------------------------------------
# Command frame: argument tables and subcommand generation
# ---------------------------------------------------------------------


class TestBareArgTable(unittest.TestCase):
    def test_bare_table_is_wiring_only(self):
        # Creation flags do not exist on the bare command, so "bare
        # connect never creates" is structural.
        self.assertEqual(
            list(_bare().arg_table),
            ['name', 'env', 'app', 'config'],
        )

    def test_name_is_required_and_env_is_not(self):
        arg_table = _bare().arg_table
        self.assertTrue(arg_table['name'].required)
        self.assertFalse(arg_table['env'].required)

    def test_env_arg_clears_argument_model(self):
        # A CustomArgument without nargs builds a scalar-string
        # argument_model, and BasicCommand.__call__ would validate the
        # appended list against it before _run_main runs.
        self.assertIsNone(_bare().arg_table['env'].argument_model)

    def test_type_config_is_gone(self):
        self.assertNotIn('type-config', _bare().arg_table)


class TestTypedArgTables(unittest.TestCase):
    def test_s3_table_is_shared_plus_identifiers(self):
        self.assertEqual(
            list(_typed('s3').arg_table),
            [
                'name',
                'env',
                'app',
                'config',
                'id',
                'arn',
                'prefix',
                'tags',
                'tag',
            ],
        )

    def test_dsql_has_no_id_flag_and_owns_its_flags(self):
        arg_table = _typed('dsql').arg_table
        self.assertNotIn('id', arg_table)
        self.assertIn('arn', arg_table)
        self.assertIn('database-user', arg_table)
        self.assertNotIn('use-admin-user', arg_table)

    def test_bedrock_is_arn_only_with_no_extra_flags(self):
        arg_table = _typed('bedrock').arg_table
        self.assertEqual(
            list(arg_table),
            [
                'name',
                'env',
                'app',
                'config',
                'arn',
                'prefix',
                'tags',
                'tag',
            ],
        )
        for flag in (
            'id',
            'use-case',
            'company-name',
            'company-website',
            'intended-users',
            'industry',
            'other-industry',
        ):
            with self.subTest(flag=flag):
                self.assertNotIn(flag, arg_table)

    def test_bedrock_arn_help_accepts_inference_profiles(self):
        documentation = _typed('bedrock').arg_table['arn'].documentation
        self.assertIn('inference-profile/PROFILE_ID', documentation)
        self.assertNotIn(
            'Inference profile ARNs are not accepted',
            documentation,
        )

    def test_custom_owns_the_env_var_flags(self):
        arg_table = _typed('custom').arg_table
        self.assertNotIn('id', arg_table)
        for flag in (
            'integ-env-var',
            'integ-secret-env-var',
            'integ-secret-env-file',
        ):
            self.assertIn(flag, arg_table)
        # Append flags must clear argument_model (schema validation).
        self.assertIsNone(arg_table['integ-env-var'].argument_model)
        self.assertIsNone(
            arg_table['integ-secret-env-var'].argument_model,
        )

    def test_env_var_flags_are_absent_from_first_party_types(self):
        for shorthand in ('s3', 'dsql', 'bedrock'):
            with self.subTest(type=shorthand):
                self.assertNotIn(
                    'integ-env-var',
                    _typed(shorthand).arg_table,
                )

    def test_no_type_config_on_any_subcommand(self):
        for shorthand in REGISTRY.shorthands():
            with self.subTest(type=shorthand):
                self.assertNotIn(
                    'type-config',
                    _typed(shorthand).arg_table,
                )

    def test_arn_help_mentions_mutual_exclusion_only_with_id(self):
        self.assertIn(
            'Pass this or --id.',
            _typed('s3').arg_table['arn'].documentation,
        )
        self.assertNotIn(
            'Pass this or --id.',
            _typed('dsql').arg_table['arn'].documentation,
        )

    def test_description_and_examples_come_from_the_plugin(self):
        plugin = REGISTRY.get_by_shorthand('s3')
        command = _typed('s3')
        self.assertEqual(command.NAME, 's3')
        self.assertEqual(
            command.DESCRIPTION,
            plugin.connect_description(),
        )
        self.assertEqual(command.EXAMPLES, plugin.connect_examples())


class _StubPlugin(IntegrationTypePlugin):
    """Minimal reference-only plugin used to probe registry wiring."""

    type_id = 'aws:sqs:queue'
    shorthand = 'sqs'
    id_flag_help = None

    def accepted_config_keys(self):
        return frozenset({'id', 'arn'})

    def build_resource_configuration_from_user_values(
        self,
        raw_config,
        current_resource_configuration=None,
    ):
        return {'sqs': {'QueueArn': raw_config.get('arn', '')}}

    def render_resource_reference(self, service_response, stream):
        stream.write('  queue:   stub\n')


class TestSubcommandTableFromRegistry(unittest.TestCase):
    def test_one_subcommand_per_plugin_in_shorthand_order(self):
        command = _bare()
        self.assertEqual(
            [entry['name'] for entry in command.SUBCOMMANDS],
            REGISTRY.shorthands(),
        )
        self.assertEqual(
            list(command._build_subcommand_table()),
            ['bedrock', 'custom', 'dsql', 's3'],
        )

    def test_subcommands_are_typed_connect_commands_bound_to_plugins(
        self,
    ):
        table = _bare()._build_subcommand_table()
        for shorthand, subcommand in table.items():
            with self.subTest(type=shorthand):
                self.assertIsInstance(subcommand, TypedConnectCommand)
                self.assertEqual(subcommand.name, shorthand)
                self.assertIs(
                    subcommand._plugin,
                    REGISTRY.get_by_shorthand(shorthand),
                )

    def test_registering_a_plugin_adds_its_subcommand(self):
        plugin = _StubPlugin()
        REGISTRY.register(plugin)
        try:
            table = _bare()._build_subcommand_table()
            self.assertIn('sqs', table)
            self.assertIs(table['sqs']._plugin, plugin)
        finally:
            REGISTRY.unregister(plugin)
        self.assertNotIn('sqs', _bare()._build_subcommand_table())

    def test_connect_is_registered_on_the_integration_group(self):
        amplify = AmplifyCommand(_session())
        group = amplify._build_subcommand_table()['integration']
        self.assertIsInstance(group, AmplifyIntegrationCommand)
        self.assertIsInstance(
            group._build_subcommand_table()['connect'],
            IntegrationConnectCommand,
        )


class TestUnknownTypeInterception(unittest.TestCase):
    def _call(self, argv):
        command = _bare()
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch(f'{_CONNECT_MODULE}.AmplifyApiClient') as api_cls:
            with (
                patch('sys.stdout', stdout),
                patch(
                    'sys.stderr',
                    stderr,
                ),
            ):
                rc = command(argv, _globals())
        return rc, stdout.getvalue(), stderr.getvalue(), api_cls

    def test_unknown_type_token_returns_rc_2_with_pinned_message(self):
        rc, stdout, stderr, api_cls = self._call(
            ['s4', '--name', 'uploads'],
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            stderr,
            "Unknown integration type 's4'.\n"
            "\n"
            "Available types: bedrock, custom, dsql, s3\n",
        )
        self.assertEqual(stdout, '')
        api_cls.assert_not_called()

    def test_available_types_come_from_the_registry(self):
        plugin = _StubPlugin()
        REGISTRY.register(plugin)
        try:
            self.assertIn('sqs', unknown_type_error('s4'))
        finally:
            REGISTRY.unregister(plugin)

    def test_name_valued_s3_is_not_treated_as_a_type(self):
        # ``connect --name s3``: 's3' is a flag VALUE. It must neither
        # be swallowed by subcommand dispatch nor trip the unknown-type
        # check — the bare wiring path runs with name='s3'.
        command = _bare()
        with patch.object(
            IntegrationConnectCommand,
            '_execute',
            return_value=0,
        ) as execute:
            rc = command(['--name', 's3'], _globals())
        self.assertEqual(rc, 0)
        execute.assert_called_once()
        self.assertEqual(execute.call_args.args[0].name, 's3')

    def test_help_token_is_not_treated_as_a_type(self):
        command = _bare()
        with patch.object(
            IntegrationConnectCommand,
            '_display_help',
        ) as display_help:
            command(['help'], _globals())
        display_help.assert_called_once()

    def test_leading_flag_is_not_treated_as_a_type(self):
        command = _bare()
        with patch.object(
            IntegrationConnectCommand,
            '_execute',
            return_value=0,
        ) as execute:
            rc = command(['-e', 'preview', '--name', 'uploads'], _globals())
        self.assertEqual(rc, 0)
        self.assertEqual(execute.call_args.args[0].env, ['preview'])


# ---------------------------------------------------------------------
# Resolution ladder
# ---------------------------------------------------------------------


class TestLadderRow1BareExisting(unittest.TestCase):
    """No type + existing name → pure wiring, action ``connected``."""

    def test_wires_and_returns_rc_0(self):
        run = _run(_bare(), get_result=_EXISTING_RECORD)
        self.assertEqual(run.rc, 0, msg=run.stderr)
        run.api.create_integration_connection.assert_called_once_with(
            integration_arn=_INTEGRATION_ARN,
            environment_arn=(
                'arn:aws:amplifygen3:us-west-2:123456789012:'
                'app/my_app/environment/preview'
            ),
        )
        self.assertIn("\u2713 Connected integration 'uploads'", run.stdout)
        self.assertIn('\u2713 Connected to preview', run.stdout)

    def test_never_creates_an_integration(self):
        run = _run(_bare(), get_result=_EXISTING_RECORD)
        run.api.create_integration_configuration.assert_not_called()

    def test_environment_arn_uses_the_integration_arn_region(self):
        # Region and account come from the integration's own ARN, not
        # from --region or an STS lookup.
        record = dict(
            _EXISTING_RECORD,
            IntegrationArn=(
                'arn:aws:amplifygen3:eu-west-1:210987654321:'
                'integration-configuration/uploads'
            ),
        )
        run = _run(
            _bare(session=_session(account='999999999999')),
            parsed_globals=_globals(region='us-east-1'),
            get_result=record,
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        _, kwargs = run.api.create_integration_connection.call_args
        self.assertEqual(
            kwargs['environment_arn'],
            'arn:aws:amplifygen3:eu-west-1:210987654321:'
            'app/my_app/environment/preview',
        )

    def test_unparseable_integration_arn_fails_every_env(self):
        run = _run(
            _bare(),
            args=_args(env=['preview', 'production']),
            get_result={
                'IntegrationName': 'uploads',
                'IntegrationArn': 'not-an-arn',
            },
        )
        self.assertEqual(run.rc, GENERAL_ERROR_RC)
        run.api.create_integration_connection.assert_not_called()
        self.assertIn('could not be parsed', run.stderr)
        self.assertIn('\u2717 preview:', run.stderr)
        self.assertIn('\u2717 production:', run.stderr)


class TestLadderRow2TypedExisting(unittest.TestCase):
    """Type + existing name → reuse the record, action ``connected``.

    Registration is skipped and the run wires the integration that is
    already there: repeating the typed command with a second ``--env``
    is how customers reach for that, so it converges instead of
    failing.
    """

    def _assert_reused(self, run):
        self.assertEqual(run.rc, 0, msg=run.stderr)
        run.api.create_integration_configuration.assert_not_called()
        run.api.create_integration_connection.assert_called_once()

    def test_no_flags_reuses_and_wires(self):
        run = _run(_typed('s3'), get_result=_EXISTING_RECORD)
        self._assert_reused(run)
        _, kwargs = run.api.create_integration_connection.call_args
        self.assertEqual(kwargs['integration_arn'], _INTEGRATION_ARN)

    def test_matching_id_reuses(self):
        # --id my-bucket builds arn:aws:s3:::my-bucket, which is what
        # the stored record references.
        self._assert_reused(
            _run(
                _typed('s3'),
                args=_args(id='my-bucket'),
                get_result=_EXISTING_RECORD,
            ),
        )

    def test_matching_arn_reuses(self):
        self._assert_reused(
            _run(
                _typed('s3'),
                args=_args(arn=_BUCKET_ARN),
                get_result=_EXISTING_RECORD,
            ),
        )

    def test_second_env_connects_the_existing_integration(self):
        # The reported flow: register against preview, then run the
        # same typed command for production.
        run = _run(
            _typed('dsql'),
            args=_args(env=['production'], arn=_CLUSTER_ARN),
            get_result=_DSQL_RESPONSE,
        )
        self._assert_reused(run)
        _, kwargs = run.api.create_integration_connection.call_args
        self.assertTrue(
            kwargs['environment_arn'].endswith('environment/production'),
        )

    def test_dsql_arn_only_reuses_despite_the_stored_database_user(self):
        # DatabaseUser is backfilled from the record, so omitting
        # --database-user is not a divergence.
        self._assert_reused(
            _run(
                _typed('dsql'),
                args=_args(arn=_CLUSTER_ARN),
                get_result=_DSQL_RESPONSE,
            ),
        )

    def test_no_catalog_round_trip_on_reuse(self):
        run = _run(_typed('s3'), get_result=_EXISTING_RECORD)
        run.api.list_integration_types.assert_not_called()

    def test_headline_says_the_integration_already_existed(self):
        run = _run(_typed('s3'), get_result=_EXISTING_RECORD)
        self.assertIn(
            "✓ Connected existing S3 integration 'uploads'",
            run.stdout,
        )

    def test_note_says_nothing_was_created_or_changed(self):
        run = _run(_typed('s3'), get_result=_EXISTING_RECORD)
        self.assertIn(
            "Note: integration 'uploads' already existed, so it was "
            "connected as-is — no new integration was created and "
            "its configuration is unchanged.",
            run.stdout,
        )

    def test_stored_resource_is_echoed(self):
        run = _run(_typed('s3'), get_result=_EXISTING_RECORD)
        self.assertIn(f'  Bucket:     {_BUCKET_ARN}', run.stdout)

    def test_json_reports_connected_not_created(self):
        run = _run(
            _typed('s3'),
            parsed_globals=_globals(output='json'),
            get_result=_EXISTING_RECORD,
        )
        self.assertEqual(
            run.payload,
            {
                'integration': {
                    'name': 'uploads',
                    'type': 's3',
                    'resource': {'S3': {'BucketArn': _BUCKET_ARN}},
                },
                'action': 'connected',
                'connections': [
                    {'env': 'preview', 'status': 'connected'},
                ],
            },
        )


class TestTypedExistingRejectsADifferentRequest(unittest.TestCase):
    """Reuse is keyed on the name, so the request has to match.

    A typed invocation describing anything other than the stored
    integration fails rather than binding the app to a resource, or a
    configuration, that was never asked for.
    """

    def _assert_refused(self, run, rc=SERVICE_CONFLICT_RC):
        self.assertEqual(run.rc, rc)
        self.assertEqual(run.stdout, '')
        run.api.create_integration_configuration.assert_not_called()
        run.api.create_integration_connection.assert_not_called()

    def test_differing_arn_is_a_conflict(self):
        run = _run(
            _typed('s3'),
            args=_args(arn='arn:aws:s3:::other'),
            get_result=_EXISTING_RECORD,
        )
        self._assert_refused(run)
        self.assertIn(
            resource_mismatch_error(
                'uploads',
                {'S3': {'BucketArn': _BUCKET_ARN}},
                {'S3': {'BucketArn': 'arn:aws:s3:::other'}},
            ),
            run.stderr,
        )

    def test_conflict_echoes_both_resources(self):
        run = _run(
            _typed('s3'),
            args=_args(arn='arn:aws:s3:::other'),
            get_result=_EXISTING_RECORD,
        )
        self.assertIn(f'  existing:  BucketArn={_BUCKET_ARN}', run.stderr)
        self.assertIn(
            '  requested: BucketArn=arn:aws:s3:::other',
            run.stderr,
        )

    def test_differing_database_user_is_a_conflict(self):
        run = _run(
            _typed('dsql'),
            args=_args(arn=_CLUSTER_ARN, database_user='app_reader'),
            get_result=_DSQL_RESPONSE,
        )
        self._assert_refused(run)
        self.assertIn('DatabaseUser=app_reader', run.stderr)

    def test_other_type_on_the_same_name_is_a_conflict(self):
        run = _run(_typed('dsql'), get_result=_EXISTING_RECORD)
        self._assert_refused(run)
        self.assertIn(
            type_mismatch_error('uploads', 'aws:s3:bucket', 'dsql'),
            run.stderr,
        )

    def test_type_mismatch_names_both_types_by_shorthand(self):
        run = _run(_typed('dsql'), get_result=_EXISTING_RECORD)
        self.assertIn(
            "it is a s3 integration, not dsql",
            run.stderr,
        )

    def test_type_mismatch_falls_back_to_the_raw_catalog_id(self):
        # A record whose type this CLI version has no plugin for still
        # names the type it found.
        run = _run(
            _typed('s3'),
            get_result=dict(
                _EXISTING_RECORD,
                IntegrationTypeId='aws:future:thing',
            ),
        )
        self._assert_refused(run)
        self.assertIn('it is a aws:future:thing integration', run.stderr)

    def test_prefix_cannot_be_applied(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket', prefix='UPLOADS_'),
            get_result=_EXISTING_RECORD,
        )
        self._assert_refused(run, rc=PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            unappliable_flags_error('uploads', ['--prefix']),
            run.stderr,
        )

    def test_tags_cannot_be_applied(self):
        run = _run(
            _typed('s3'),
            args=_args(tags='team=amplify'),
            get_result=_EXISTING_RECORD,
        )
        self._assert_refused(run, rc=PARAM_VALIDATION_ERROR_RC)
        self.assertIn('connect cannot apply --tags', run.stderr)

    def test_tag_cannot_be_applied(self):
        run = _run(
            _typed('s3'),
            args=_args(tag=['team=amplify']),
            get_result=_EXISTING_RECORD,
        )
        self._assert_refused(run, rc=PARAM_VALIDATION_ERROR_RC)
        self.assertIn('connect cannot apply --tag.', run.stderr)

    def test_env_var_flags_cannot_be_applied(self):
        run = _run(
            _typed('custom'),
            args=_args(integ_env_var=['QUEUE_URL=https://example.com']),
            get_result=_CUSTOM_ENV_ONLY_RESPONSE,
        )
        self._assert_refused(run, rc=PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--integ-env-var', run.stderr)

    def test_every_supplied_flag_is_named(self):
        run = _run(
            _typed('custom'),
            args=_args(
                prefix='UPLOADS_',
                tags='team=amplify',
                integ_secret_env_var=['API_KEY'],
            ),
            get_result=_CUSTOM_ENV_ONLY_RESPONSE,
        )
        self.assertIn(
            'connect cannot apply --prefix, --tags, --integ-secret-env-var',
            run.stderr,
        )

    def test_unappliable_flags_error_points_at_edit(self):
        self.assertIn(
            '  aws amplifygen3 integ edit --name uploads --prefix ...',
            unappliable_flags_error('uploads', ['--prefix']),
        )

    def test_messages_are_pinned(self):
        # The failure, a blank line, then each remediation as its own
        # block with the command alone on an indented line.
        self.assertEqual(
            type_mismatch_error('uploads', 'aws:dsql:cluster', 's3'),
            "Integration 'uploads' already exists, and it is a dsql "
            "integration, not s3.\n"
            "\n"
            "To connect the existing integration to an environment, "
            "run:\n"
            "  aws amplifygen3 integ connect --name uploads [-e <env>]\n"
            "\n"
            "To register a s3 integration instead, pick a different "
            "--name.",
        )
        self.assertEqual(
            unappliable_flags_error('uploads', ['--tags']),
            "Integration 'uploads' already exists, so connect cannot "
            "apply --tags.\n"
            "\n"
            "To connect the existing integration to an environment, "
            "run:\n"
            "  aws amplifygen3 integ connect --name uploads [-e <env>]\n"
            "\n"
            "To change the existing integration, run:\n"
            "  aws amplifygen3 integ edit --name uploads --tags ...",
        )

    def test_env_var_only_resource_renders_as_no_resource(self):
        self.assertIn(
            '  existing:  (no resource)',
            resource_mismatch_error(
                'uploads',
                {'Custom': {}},
                {'Custom': {'ResourceArn': 'arn:aws:sqs:::q'}},
            ),
        )


class TestLadderRow3TypedWithArn(unittest.TestCase):
    """Type + identifier, free name → registers, action ``created``."""

    def test_id_registers_and_wires(self):
        run = _run(_typed('s3'), args=_args(id='my-bucket'))
        self.assertEqual(run.rc, 0, msg=run.stderr)
        _, kwargs = run.api.create_integration_configuration.call_args
        self.assertEqual(kwargs['integration_name'], 'uploads')
        self.assertEqual(kwargs['integration_type'], 'aws:s3:bucket')
        self.assertEqual(
            kwargs['resource_configuration'],
            {'S3': {'BucketArn': _BUCKET_ARN}},
        )
        run.api.create_integration_connection.assert_called_once()

    def test_arn_passes_through_verbatim(self):
        run = _run(
            _typed('s3'),
            args=_args(arn='arn:aws:s3:::existing'),
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        _, kwargs = run.api.create_integration_configuration.call_args
        self.assertEqual(
            kwargs['resource_configuration'],
            {'S3': {'BucketArn': 'arn:aws:s3:::existing'}},
        )

    def test_dsql_arn_with_database_user_registers_and_wires(self):
        run = _run(
            _typed('dsql'),
            args=_args(arn=_CLUSTER_ARN, database_user='app_reader'),
            config_response=_DSQL_RESPONSE,
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        _, kwargs = run.api.create_integration_configuration.call_args
        self.assertEqual(
            kwargs['integration_type'],
            'aws:dsql:cluster',
        )
        self.assertEqual(
            kwargs['resource_configuration'],
            {
                'Dsql': {
                    'ClusterArn': _CLUSTER_ARN,
                    'DatabaseUser': 'app_reader',
                }
            },
        )
        run.api.create_integration_connection.assert_called_once()

    def test_dsql_database_user_without_arn_is_rc_2(self):
        run = _run(
            _typed('dsql'),
            args=_args(database_user='app_reader'),
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            run.stderr,
            f'{_DSQL_NO_IDENTIFIER_ERROR}\n',
        )
        run.api.create_integration_configuration.assert_not_called()

    def test_headline_reports_created(self):
        run = _run(_typed('s3'), args=_args(id='my-bucket'))
        self.assertIn(
            f"\u2713 Created S3 integration 'uploads' ({_BUCKET_ARN})",
            run.stdout,
        )

    def test_id_and_arn_together_is_a_usage_error(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket', arn='arn:aws:s3:::my-bucket'),
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--id and --arn are mutually exclusive', run.stderr)
        run.api.create_integration_configuration.assert_not_called()

    def test_plugin_validation_error_is_rc_2(self):
        run = _run(_typed('s3'), args=_args(id='BAD'))
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn("Invalid S3 bucket name: 'BAD'", run.stderr)
        run.api.create_integration_configuration.assert_not_called()

    def test_bedrock_identifier_reports_created(self):
        run = _run(
            _typed('bedrock'),
            args=_args(arn=_MODEL_ARN),
            config_response=_BEDROCK_RESPONSE,
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        _, kwargs = run.api.create_integration_configuration.call_args
        self.assertEqual(
            kwargs['resource_configuration'],
            {'Bedrock': {'RegionName': 'us-west-2', 'ModelId': _MODEL_ID}},
        )
        self.assertIn(
            "\u2713 Created Bedrock integration 'uploads'",
            run.stdout,
        )

    def test_invalid_arn_missing_prefix_is_rc_2(self):
        run = _run(
            _typed('s3'),
            args=_args(arn='arn:aws:lambda:::some-func'),
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            "Invalid S3 bucket ARN: 'arn:aws:lambda:::some-func'",
            run.stderr,
        )

    def test_invalid_arn_with_extra_colons_is_rc_2(self):
        run = _run(
            _typed('s3'),
            args=_args(arn='arn:aws:s3:::my:bucket'),
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            'S3 bucket ARNs do not contain region or account segments',
            run.stderr,
        )

    def test_service_failure_is_rc_1(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket'),
            config_side_effect=AmplifyError(
                "Integration 'uploads' already exists.",
            ),
        )
        self.assertEqual(run.rc, GENERAL_ERROR_RC)
        self.assertIn("Integration 'uploads' already exists.", run.stderr)
        self.assertEqual(run.stdout, '')
        run.api.create_integration_connection.assert_not_called()


class TestLadderRow4TypedNoIdentifier(unittest.TestCase):
    """Type, no identifier, free name.

    A type whose resource cannot be named without an identifier
    refuses the invocation; ``custom`` registers on its env vars
    alone, and ``bedrock`` registers against every model in the
    resolved region.
    """

    def _assert_required_identifier(self, run, message):
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(run.stderr, f'{message}\n')
        self.assertEqual(run.stdout, '')
        run.api.create_integration_configuration.assert_not_called()
        run.api.create_integration_connection.assert_not_called()

    def test_s3_without_an_identifier_is_rc_2(self):
        self._assert_required_identifier(
            _run(_typed('s3')),
            _S3_NO_IDENTIFIER_ERROR,
        )

    def test_dsql_without_an_identifier_is_rc_2(self):
        self._assert_required_identifier(
            _run(_typed('dsql')),
            _DSQL_NO_IDENTIFIER_ERROR,
        )

    def test_bedrock_without_an_identifier_grants_all_models(self):
        run = _run(
            _typed('bedrock'),
            config_response=_BEDROCK_ALL_MODELS_RESPONSE,
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        _, kwargs = run.api.create_integration_configuration.call_args
        resource_config = kwargs['resource_configuration']
        self.assertEqual(
            resource_config,
            {'Bedrock': {'RegionName': 'us-west-2'}},
        )
        self.assertNotIn('ModelId', resource_config['Bedrock'])
        run.api.create_integration_connection.assert_called_once()

    def test_bedrock_all_models_reports_created(self):
        run = _run(
            _typed('bedrock'),
            config_response=_BEDROCK_ALL_MODELS_RESPONSE,
        )
        self.assertEqual(
            run.stdout.splitlines()[0],
            "\u2713 Created Bedrock integration 'uploads'",
        )
        self.assertIn(
            '  Model:      all foundation models and inference profiles, '
            'in any Region',
            run.stdout,
        )

    def test_bedrock_all_models_json_payload_reports_created(self):
        run = _run(
            _typed('bedrock'),
            parsed_globals=_globals(output='json'),
            config_response=_BEDROCK_ALL_MODELS_RESPONSE,
        )
        self.assertEqual(run.payload['action'], 'created')
        self.assertEqual(
            run.payload['integration']['resource'],
            {'Bedrock': {'RegionName': 'us-west-2'}},
        )

    def test_reference_only_type_without_identifier_creates(self):
        run = _run(
            _typed('custom'),
            args=_args(integ_env_var=['QUEUE_URL=https://example.com']),
            config_response=_CUSTOM_ENV_ONLY_RESPONSE,
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        _, kwargs = run.api.create_integration_configuration.call_args
        self.assertEqual(kwargs['resource_configuration'], {'Custom': {}})
        self.assertNotIn(
            'ResourceArn',
            kwargs['resource_configuration']['Custom'],
        )
        run.api.create_integration_connection.assert_called_once()

    def test_env_var_only_custom_reports_created(self):
        run = _run(
            _typed('custom'),
            args=_args(integ_env_var=['QUEUE_URL=https://example.com']),
            config_response=_CUSTOM_ENV_ONLY_RESPONSE,
        )
        self.assertEqual(
            run.stdout.splitlines()[0],
            "\u2713 Created Custom integration 'uploads'",
        )

    def test_env_var_only_custom_carries_the_env_vars(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = os.path.join(tmp, 'secrets.env')
            with open(env_file, 'w', encoding='utf-8') as handle:
                handle.write('API_KEY=abc123\n')
            run = _run(
                _typed('custom'),
                args=_args(
                    integ_env_var=['QUEUE_URL=https://example.com'],
                    integ_secret_env_var=['API_KEY'],
                    integ_secret_env_file=env_file,
                ),
                config_response=_CUSTOM_ENV_ONLY_RESPONSE,
            )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        _, kwargs = run.api.create_integration_configuration.call_args
        self.assertEqual(
            [entry['Key'] for entry in kwargs['environment_variables']],
            ['QUEUE_URL', 'API_KEY'],
        )
        self.assertIn(
            '  Env vars:   QUEUE_URL, API_KEY (secret)',
            run.stdout,
        )

    def test_env_var_only_custom_still_renders_full_mode_advisory(self):
        run = _run(
            _typed('custom'),
            args=_args(integ_env_var=['QUEUE_URL=https://example.com']),
            config_response=_CUSTOM_ENV_ONLY_RESPONSE,
        )
        self.assertIn('--role-permissions-mode full', run.stdout)

    def test_env_var_only_custom_prints_no_blank_arn_line(self):
        run = _run(
            _typed('custom'),
            args=_args(integ_env_var=['QUEUE_URL=https://example.com']),
            config_response=_CUSTOM_ENV_ONLY_RESPONSE,
        )
        self.assertNotIn('arn:', run.stdout)
        self.assertNotIn('service:', run.stdout)

    def test_env_var_only_custom_json_payload(self):
        run = _run(
            _typed('custom'),
            args=_args(integ_env_var=['QUEUE_URL=https://example.com']),
            parsed_globals=_globals(output='json'),
            config_response=_CUSTOM_ENV_ONLY_RESPONSE,
        )
        self.assertEqual(
            run.payload,
            {
                'integration': {
                    'name': 'uploads',
                    'type': 'custom',
                    'resource': {'Custom': {}},
                },
                'action': 'created',
                'connections': [
                    {'env': 'preview', 'status': 'connected'},
                ],
            },
        )

    def test_env_var_only_custom_rerun_refuses_to_drop_the_env_vars(self):
        # Reuse cannot apply env vars, and the record's stored values
        # are unreadable from here, so the rerun fails instead of
        # implying the supplied ones took effect.
        run = _run(
            _typed('custom'),
            args=_args(integ_env_var=['QUEUE_URL=https://example.com']),
            get_result=_CUSTOM_ENV_ONLY_RESPONSE,
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            unappliable_flags_error('uploads', ['--integ-env-var']),
            run.stderr,
        )
        run.api.create_integration_configuration.assert_not_called()

    def test_env_var_only_custom_rerun_without_flags_reuses(self):
        run = _run(
            _typed('custom'),
            get_result=_CUSTOM_ENV_ONLY_RESPONSE,
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        run.api.create_integration_configuration.assert_not_called()
        run.api.create_integration_connection.assert_called_once()


class TestLadderRow5BareMissing(unittest.TestCase):
    """No type + unknown name → pinned not-found error, RC 249."""

    def test_returns_rc_1_with_pinned_message(self):
        run = _run(_bare(), get_result=None)
        self.assertEqual(run.rc, SERVICE_NOT_FOUND_RC)
        self.assertIn(not_found_error('uploads'), run.stderr)
        self.assertEqual(run.stdout, '')
        run.api.create_integration_connection.assert_not_called()
        run.api.create_integration_configuration.assert_not_called()

    def test_message_names_the_typed_creation_form(self):
        self.assertEqual(
            not_found_error('uploads'),
            "Integration 'uploads' not found.\n"
            "\n"
            "To create it, pass the integration type:\n"
            "  aws amplifygen3 integ connect <type> --name uploads",
        )


# ---------------------------------------------------------------------
# Frame-resolved region
# ---------------------------------------------------------------------


class TestFrameRegionInjection(unittest.TestCase):
    """The frame supplies ``region`` only where the plugin accepts it."""

    def _captured_raw_config(self, shorthand, args=None, **run_kwargs):
        plugin = REGISTRY.get_by_shorthand(shorthand)
        build = plugin.build_resource_configuration_from_user_values
        with patch.object(
            plugin,
            'build_resource_configuration_from_user_values',
            wraps=build,
        ) as spy:
            run = _run(
                _typed(shorthand),
                args=args,
                **run_kwargs,
            )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        spy.assert_called_once()
        return spy.call_args[0][0], run

    def test_region_reaches_a_plugin_that_accepts_it(self):
        raw_config, run = self._captured_raw_config(
            'bedrock',
            config_response=_BEDROCK_ALL_MODELS_RESPONSE,
        )
        self.assertEqual(raw_config, {'region': 'us-west-2'})
        _, kwargs = run.api.create_integration_configuration.call_args
        self.assertEqual(
            kwargs['resource_configuration'],
            {'Bedrock': {'RegionName': 'us-west-2'}},
        )

    def test_explicit_region_flag_wins(self):
        raw_config, _ = self._captured_raw_config(
            'bedrock',
            parsed_globals=_globals(region='eu-west-1'),
            config_response=_BEDROCK_ALL_MODELS_RESPONSE,
        )
        self.assertEqual(raw_config, {'region': 'eu-west-1'})

    def test_no_region_for_plugins_that_do_not_accept_it(self):
        cases = [
            (
                's3',
                _args(id='my-bucket'),
                {},
                {
                    'S3': {
                        'BucketArn': _BUCKET_ARN,
                    }
                },
            ),
            (
                'dsql',
                _args(arn=_CLUSTER_ARN, database_user='app_reader'),
                {'config_response': _DSQL_RESPONSE},
                {
                    'Dsql': {
                        'ClusterArn': _CLUSTER_ARN,
                        'DatabaseUser': 'app_reader',
                    }
                },
            ),
            (
                'custom',
                _args(
                    integ_env_var=['QUEUE_URL=https://example.com'],
                ),
                {'config_response': _CUSTOM_ENV_ONLY_RESPONSE},
                {'Custom': {}},
            ),
        ]
        for shorthand, args, run_kwargs, resource_config in cases:
            with self.subTest(type=shorthand):
                self.assertNotIn(
                    'region',
                    REGISTRY.get_by_shorthand(
                        shorthand,
                    ).accepted_config_keys(),
                )
                raw_config, run = self._captured_raw_config(
                    shorthand,
                    args=args,
                    **run_kwargs,
                )
                self.assertNotIn('region', raw_config)
                _, kwargs = run.api.create_integration_configuration.call_args
                self.assertEqual(
                    kwargs['resource_configuration'],
                    resource_config,
                )


# ---------------------------------------------------------------------
# Re-run behavior
# ---------------------------------------------------------------------


class TestRerunBehavior(unittest.TestCase):
    def test_bare_rerun_is_idempotent_on_conflict_with_cause(self):
        run = _run(
            _bare(),
            get_result=_EXISTING_RECORD,
            connect_side_effect=_conflict_error(),
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        self.assertIn('\u2713 Connected to preview', run.stdout)
        self.assertEqual(run.stderr, '')

    def test_bare_rerun_is_idempotent_on_mapped_message_alone(self):
        # An error raised without a cause chain still carries the
        # API layer's mapped message.
        run = _run(
            _bare(),
            get_result=_EXISTING_RECORD,
            connect_side_effect=_conflict_error(with_cause=False),
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        self.assertIn('\u2713 Connected to preview', run.stdout)

    def test_conflict_maps_to_success_on_registration(self):
        run = _run(
            _typed('custom'),
            args=_args(integ_env_var=['QUEUE_URL=https://example.com']),
            config_response=_CUSTOM_ENV_ONLY_RESPONSE,
            connect_side_effect=_conflict_error(),
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        self.assertIn('\u2713 Connected to preview', run.stdout)

    def test_conflict_maps_to_success_with_an_identifier(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket'),
            connect_side_effect=_conflict_error(),
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        self.assertIn('\u2713 Connected to preview', run.stdout)

    def test_conflict_reports_connected_in_json(self):
        run = _run(
            _bare(),
            parsed_globals=_globals(output='json'),
            get_result=_EXISTING_RECORD,
            connect_side_effect=_conflict_error(),
        )
        self.assertEqual(
            run.payload['connections'],
            [{'env': 'preview', 'status': 'connected'}],
        )

    def test_other_conflict_codes_still_fail(self):
        run = _run(
            _bare(),
            get_result=_EXISTING_RECORD,
            connect_side_effect=_conflict_error(
                message='Environment has reached the limit of 100 '
                'connections.',
                code='TooManyRequestsException',
            ),
        )
        self.assertEqual(run.rc, GENERAL_ERROR_RC)
        self.assertIn('\u2717 preview:', run.stderr)

    def test_typed_rerun_after_a_successful_create_connects_the_record(self):
        first = _run(_typed('s3'), args=_args(id='my-bucket'))
        self.assertEqual(first.rc, 0, msg=first.stderr)
        self.assertIn("✓ Created S3 integration 'uploads'", first.stdout)
        # Second run: the name now resolves, so the typed invocation
        # wires that integration instead of registering a second one.
        second = _run(
            _typed('s3'),
            args=_args(id='my-bucket', env=['production']),
            get_result=_EXISTING_RECORD,
        )
        self.assertEqual(second.rc, 0, msg=second.stderr)
        self.assertIn(
            "✓ Connected existing S3 integration 'uploads'",
            second.stdout,
        )
        second.api.create_integration_configuration.assert_not_called()
        second.api.create_integration_connection.assert_called_once()


# ---------------------------------------------------------------------
# Environment parsing and fan-out
# ---------------------------------------------------------------------


class TestEnvParsing(unittest.TestCase):
    def test_omitted_env_defaults_to_preview(self):
        run = _run(_bare(), args=_args(env=None), get_result=_EXISTING_RECORD)
        self.assertEqual(run.rc, 0, msg=run.stderr)
        _, kwargs = run.api.create_integration_connection.call_args
        self.assertTrue(
            kwargs['environment_arn'].endswith('environment/preview'),
        )

    def test_comma_separated_value_is_rejected(self):
        run = _run(
            _bare(),
            args=_args(env=['preview,production']),
            get_result=_EXISTING_RECORD,
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            run.stderr,
            '--env takes one environment per flag; repeat -e/--env '
            "to target several (got 'preview,production').\n",
        )
        run.api.get_integration_configuration.assert_not_called()

    def test_comma_rejected_on_typed_before_any_service_call(self):
        run = _run(_typed('s3'), args=_args(env=['a,b']))
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        run.api.get_integration_configuration.assert_not_called()
        run.api.create_integration_configuration.assert_not_called()

    def test_duplicate_env_is_rejected(self):
        run = _run(
            _bare(),
            args=_args(env=['preview', 'preview']),
            get_result=_EXISTING_RECORD,
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            run.stderr,
            "--env contains duplicate environment 'preview'.\n",
        )

    def test_slash_in_env_is_rejected(self):
        run = _run(
            _bare(),
            args=_args(env=['pre/view']),
            get_result=_EXISTING_RECORD,
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            run.stderr,
            "--env must not contain '/' (got 'pre/view').\n",
        )

    def test_empty_env_value_is_rejected(self):
        run = _run(
            _bare(),
            args=_args(env=['  ']),
            get_result=_EXISTING_RECORD,
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            run.stderr,
            '--env must be a non-empty string.\n',
        )


class TestMultiEnvFanOut(unittest.TestCase):
    def _env_arn(self, env, app='my_app'):
        return (
            f'arn:aws:amplifygen3:us-west-2:123456789012:'
            f'app/{app}/environment/{env}'
        )

    def test_every_env_is_connected_in_order(self):
        run = _run(
            _bare(),
            args=_args(env=['preview', 'staging', 'prod']),
            get_result=_EXISTING_RECORD,
            connect_side_effect=[_CONNECTION_RESPONSE] * 3,
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        self.assertEqual(
            [
                call.kwargs['environment_arn']
                for call in run.api.create_integration_connection.call_args_list
            ],
            [
                self._env_arn('preview'),
                self._env_arn('staging'),
                self._env_arn('prod'),
            ],
        )
        for env in ('preview', 'staging', 'prod'):
            self.assertIn(f'\u2713 Connected to {env}', run.stdout)

    def test_partial_failure_returns_rc_1_and_attempts_all(self):
        run = _run(
            _bare(),
            args=_args(env=['preview', 'production']),
            get_result=_EXISTING_RECORD,
            connect_side_effect=[
                _CONNECTION_RESPONSE,
                AmplifyError('boom'),
            ],
        )
        self.assertEqual(run.rc, GENERAL_ERROR_RC)
        self.assertEqual(
            run.api.create_integration_connection.call_count,
            2,
        )
        self.assertIn('\u2713 Connected to preview', run.stdout)
        self.assertNotIn('production', run.stdout)
        self.assertEqual(run.stderr, '\u2717 production: boom\n')

    def test_partial_failure_after_registration_is_rc_1(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket', env=['preview', 'production']),
            connect_side_effect=[
                _CONNECTION_RESPONSE,
                AmplifyError('boom'),
            ],
        )
        self.assertEqual(run.rc, GENERAL_ERROR_RC)
        self.assertIn("\u2713 Created S3 integration 'uploads'", run.stdout)
        self.assertEqual(run.stderr, '\u2717 production: boom\n')

    def _telemetry(self, **run_kwargs):
        """Run; return the exit code and the outcome telemetry records."""
        with patch(
            'awscli.customizations.amplifygen3.base.TelemetryRecorder'
        ) as recorder_cls:
            run = _run(**run_kwargs)
        exit_code, exception = recorder_cls.return_value.record.call_args[0]
        return run, classify_outcome(exit_code, exception)

    def test_a_partial_failure_reports_the_failed_envs_error(self):
        throttled = AmplifyThrottledError('slow down')
        run, outcome = self._telemetry(
            cmd=_bare(),
            args=_args(env=['preview', 'production']),
            get_result=_EXISTING_RECORD,
            connect_side_effect=[_CONNECTION_RESPONSE, throttled],
        )
        self.assertEqual(run.rc, GENERAL_ERROR_RC)
        # Rendered once, by the command; not again as an error envelope.
        self.assertEqual(run.stderr, '\u2717 production: slow down\n')
        self.assertEqual(
            outcome,
            Outcome('Amplify/AmplifyThrottledError', SERVICE_ERROR),
        )

    def test_an_unparseable_arn_from_the_service_is_the_services(self):
        run, outcome = self._telemetry(
            cmd=_bare(),
            args=_args(env=['preview']),
            get_result={
                'IntegrationName': 'uploads',
                'IntegrationArn': 'not-an-arn',
            },
        )
        self.assertEqual(run.rc, GENERAL_ERROR_RC)
        self.assertEqual(
            outcome,
            Outcome('Amplify/UnexpectedResponseError', SERVICE_ERROR),
        )

    def test_app_override_reaches_the_environment_arn(self):
        run = _run(
            _bare(),
            args=_args(app='other_app'),
            get_result=_EXISTING_RECORD,
            app='other_app',
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        _, kwargs = run.api.create_integration_connection.call_args
        self.assertEqual(
            kwargs['environment_arn'],
            self._env_arn('preview', app='other_app'),
        )


# ---------------------------------------------------------------------
# Frame-level usage errors
# ---------------------------------------------------------------------


class TestUsageErrors(unittest.TestCase):
    def test_empty_name(self):
        run = _run(_bare(), args=_args(name='   '))
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(run.stderr, '--name must be a non-empty string.\n')
        run.api.get_integration_configuration.assert_not_called()

    def test_slash_in_name(self):
        run = _run(_bare(), args=_args(name='foo/bar'))
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            run.stderr,
            "--name must not contain '/' (got 'foo/bar').\n",
        )

    def test_name_over_140_chars(self):
        run = _run(_bare(), args=_args(name='a' * 141))
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            run.stderr,
            '--name exceeds the 140-character limit (got 141 chars).\n',
        )

    def test_unresolvable_app_is_rc_2_before_any_mutation(self):
        run = _run(
            _typed('s3'),
            app_side_effect=AmplifyError('malformed jsonc'),
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            run.stderr,
            'Could not resolve app name. Pass --app, run '
            "from a directory with amplify.jsonc, or run 'aws amplifygen3 "
            "create' first.\n",
        )
        run.api.create_integration_configuration.assert_not_called()

    def test_missing_credentials_is_rc_1(self):
        from botocore.exceptions import NoCredentialsError

        run = _run(
            _bare(session=_session(sts_raises=NoCredentialsError())),
            get_result=_EXISTING_RECORD,
        )
        self.assertEqual(run.rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(
            run.stderr,
            'AWS credentials not found. Configure credentials and '
            'try again.\n',
        )
        run.api.get_integration_configuration.assert_not_called()

    def test_preflight_error_propagates(self):
        run = _run(
            _bare(),
            get_side_effect=AmplifyError('Authentication failed: denied'),
        )
        self.assertEqual(run.rc, GENERAL_ERROR_RC)
        self.assertEqual(run.stderr, 'Authentication failed: denied\n')
        self.assertEqual(run.stdout, '')


# ---------------------------------------------------------------------
# Text output
# ---------------------------------------------------------------------


class TestTextOutput(unittest.TestCase):
    def test_registration_block_order(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket', prefix='UPLOADS', env=['preview']),
        )
        lines = run.stdout.splitlines()
        self.assertEqual(
            lines,
            [
                f"\u2713 Created S3 integration 'uploads' ({_BUCKET_ARN})",
                f'  Bucket:     {_BUCKET_ARN}',
                '  Env vars (renamed):',
                '    BUCKET_NAME \u2192 UPLOADS_BUCKET_NAME',
                '    BUCKET_REGION \u2192 UPLOADS_BUCKET_REGION',
                '\u2713 Connected to preview',
                '',
                *_REDEPLOY_NOTE_LINES,
                *_next_deploy_lines('preview'),
            ],
        )

    def test_customer_env_var_registration_block_order(self):
        # ``custom`` exercises the other two blocks: the env-var
        # summary and the FULL-permissions note.
        arn = 'arn:aws:sqs:us-west-2:123456789012:orders'
        run = _run(
            _typed('custom'),
            args=_args(
                arn=arn,
                env=['preview'],
                integ_env_var=['QUEUE_URL=https://example.com'],
            ),
            config_response={
                'IntegrationName': 'uploads',
                'IntegrationArn': _INTEGRATION_ARN,
                'IntegrationTypeId': 'custom',
                'ResourceConfiguration': {
                    'Custom': {'ResourceArn': arn},
                },
            },
        )
        lines = run.stdout.splitlines()
        self.assertEqual(
            lines,
            [
                f"\u2713 Created Custom integration 'uploads' ({arn})",
                f'  ARN:        {arn}',
                '  Service:    sqs',
                '  Env vars:   QUEUE_URL',
                '',
                "Note: apps can access a custom integration's "
                'resource only from environments whose role '
                'permissions mode is FULL.',
                '\u2713 Connected to preview',
                '',
                *_REDEPLOY_NOTE_LINES,
                '',
                'Next:',
                "  Set preview's role permissions mode to FULL:",
                '    aws amplifygen3 env edit --env preview '
                '--role-permissions-mode full',
                '  Deploy preview to apply it:',
                '    aws amplifygen3 deploy --env preview',
            ],
        )

    def test_registration_renders_the_resource_reference(self):
        run = _run(_typed('s3'), args=_args(id='my-bucket'))
        lines = run.stdout.splitlines()
        self.assertEqual(lines[1], f'  Bucket:     {_BUCKET_ARN}')
        self.assertIn('\u2713 Connected to preview', lines)

    def test_registration_ends_with_the_redeploy_note(self):
        """A new connection is only read at deploy time, so the
        headline is followed by the runnable ``deploy`` command."""
        run = _run(_typed('s3'), args=_args(id='my-bucket'))
        lines = run.stdout.splitlines()
        self.assertEqual(
            lines[-(len(_REDEPLOY_NOTE_LINES) + 4) :],
            [
                *_REDEPLOY_NOTE_LINES,
                *_next_deploy_lines('preview'),
            ],
        )

    def test_wiring_an_existing_integration_notes_the_redeploy(self):
        """Bare wiring changes what the next deployment picks up just
        as much as a typed registration does."""
        run = _run(_bare(), get_result=_EXISTING_RECORD)
        self.assertIn(
            '    aws amplifygen3 deploy --env preview',
            run.stdout.splitlines(),
        )

    def test_redeploy_note_names_every_connected_env(self):
        run = _run(
            _bare(),
            get_result=_EXISTING_RECORD,
            args=_args(env=['preview', 'production']),
        )
        lines = run.stdout.splitlines()
        self.assertIn('    aws amplifygen3 deploy --env preview', lines)
        self.assertIn('    aws amplifygen3 deploy --env production', lines)

    def test_redeploy_note_omits_envs_that_failed_to_connect(self):
        """A failed env has nothing to apply, so it must not be
        offered as a deploy target."""
        run = _run(
            _bare(),
            get_result=_EXISTING_RECORD,
            args=_args(env=['preview', 'production']),
            connect_side_effect=[
                {'ConnectionId': 'c-1'},
                AmplifyError('nope'),
            ],
        )
        lines = run.stdout.splitlines()
        self.assertIn('    aws amplifygen3 deploy --env preview', lines)
        self.assertNotIn(
            '    aws amplifygen3 deploy --env production',
            lines,
        )

    def test_no_redeploy_note_when_every_env_failed(self):
        """Nothing connected, so there is nothing to redeploy for."""
        run = _run(
            _bare(),
            get_result=_EXISTING_RECORD,
            connect_side_effect=AmplifyError('nope'),
        )
        self.assertNotIn('aws amplifygen3 deploy', run.stdout)
        self.assertNotIn('deployed again', run.stdout + run.stderr)

    def test_bare_wiring_has_no_detail_block(self):
        run = _run(_bare(), get_result=_EXISTING_RECORD)
        self.assertEqual(
            run.stdout.splitlines()[:2],
            [
                "\u2713 Connected integration 'uploads'",
                '\u2713 Connected to preview',
            ],
        )

    def test_prefix_rename_block_sits_before_the_env_lines(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket', prefix='UPLOADS'),
        )
        lines = run.stdout.splitlines()
        self.assertIn('  Env vars (renamed):', lines)
        self.assertIn(
            '    BUCKET_NAME \u2192 UPLOADS_BUCKET_NAME',
            lines,
        )
        self.assertLess(
            lines.index('  Env vars (renamed):'),
            lines.index('\u2713 Connected to preview'),
        )

    def test_no_rename_block_without_prefix(self):
        run = _run(_typed('s3'), args=_args(id='my-bucket'))
        self.assertNotIn('Env vars (renamed):', run.stdout)

    def test_full_mode_advisory_between_headline_and_env_lines(self):
        run = _run(
            _typed('custom'),
            args=_args(
                arn='arn:aws:sqs:us-west-2:123456789012:orders',
                env=['preview', 'production'],
                integ_env_var=['QUEUE_URL=https://example.com'],
            ),
            config_response={
                'IntegrationName': 'uploads',
                'IntegrationArn': _INTEGRATION_ARN,
                'IntegrationTypeId': 'custom',
                'ResourceConfiguration': {
                    'Custom': {
                        'ResourceArn': 'arn:aws:sqs:us-west-2:123456789012:orders',
                    },
                },
            },
            connect_side_effect=[_CONNECTION_RESPONSE] * 2,
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        lines = run.stdout.splitlines()
        self.assertIn('  Env vars:   QUEUE_URL', lines)
        advisory = next(
            i
            for i, line in enumerate(lines)
            if line.startswith('Note: apps can access')
        )
        self.assertLess(advisory, lines.index('\u2713 Connected to preview'))
        self.assertGreater(advisory, 0)
        # Its env edit commands are next steps, one per requested
        # environment, in the Next section after the env lines.
        for env in ('preview', 'production'):
            step = lines.index(
                f'    aws amplifygen3 env edit --env {env} '
                '--role-permissions-mode full'
            )
            self.assertGreater(step, lines.index('Next:'))
            self.assertGreater(step, lines.index(f'\u2713 Connected to {env}'))

    def test_no_full_mode_advisory_for_types_that_do_not_need_it(self):
        run = _run(_typed('s3'), args=_args(id='my-bucket'))
        self.assertNotIn('role-permissions-mode full', run.stdout)

    def test_secret_env_vars_are_flagged_in_the_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = os.path.join(tmp, 'secrets.env')
            with open(env_file, 'w', encoding='utf-8') as handle:
                handle.write('API_KEY=abc123\n')
            run = _run(
                _typed('custom'),
                args=_args(
                    arn='arn:aws:sqs:us-west-2:123456789012:orders',
                    integ_env_var=['QUEUE_URL=https://example.com'],
                    integ_secret_env_var=['API_KEY'],
                    integ_secret_env_file=env_file,
                ),
            )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        self.assertIn(
            '  Env vars:   QUEUE_URL, API_KEY (secret)',
            run.stdout,
        )
        self.assertNotIn('abc123', run.stdout)

    def test_failures_land_on_stderr_only(self):
        run = _run(
            _bare(),
            get_result=_EXISTING_RECORD,
            connect_side_effect=AmplifyError('nope'),
        )
        self.assertEqual(run.rc, GENERAL_ERROR_RC)
        self.assertEqual(
            run.stderr,
            "\u2717 Could not connect integration 'uploads' to any "
            'environment\n'
            '\u2717 preview: nope\n',
        )
        self.assertEqual(run.stdout, '')

    def test_total_failure_after_create_does_not_claim_success(self):
        """A custom integration connected into a SCOPED environment is
        created, refused by every environment, and must not print a
        check mark, the FULL-mode advisory, or a redeploy note. It must
        say the integration exists unconnected.
        """
        arn = 'arn:aws:sqs:us-west-2:123456789012:orders'
        run = _run(
            _typed('custom'),
            args=_args(
                arn=arn,
                env=['preview'],
                integ_env_var=['QUEUE_URL=https://example.com'],
            ),
            config_response={
                'IntegrationName': 'uploads',
                'IntegrationArn': _INTEGRATION_ARN,
                'IntegrationTypeId': 'custom',
                'ResourceConfiguration': {
                    'Custom': {'ResourceArn': arn},
                },
            },
            connect_side_effect=AmplifyError(
                "Integration type 'custom' does not support scoped "
                'permissions',
            ),
        )
        self.assertEqual(run.rc, GENERAL_ERROR_RC)
        # Nothing on stdout: the detail block follows the headline.
        self.assertEqual(run.stdout, '')
        self.assertNotIn('\u2713', run.stdout + run.stderr)
        self.assertNotIn('role-permissions-mode full', run.stdout)
        self.assertNotIn('deployed again', run.stdout + run.stderr)
        err_lines = run.stderr.splitlines()
        self.assertEqual(
            err_lines[0],
            f"\u2717 Created Custom integration 'uploads' ({arn}), but "
            'could not connect it to any environment',
        )
        self.assertIn(
            "\u2717 preview: Integration type 'custom' does not support "
            'scoped permissions',
            err_lines,
        )
        self.assertIn(
            '  aws amplifygen3 integ edit --name uploads --prefix <PREFIX>',
            err_lines,
        )
        self.assertIn(
            '  aws amplifygen3 integ connect --name uploads --env <env>',
            err_lines,
        )
        self.assertIn(
            '  aws amplifygen3 integ delete --name uploads', err_lines
        )

    def test_total_failure_on_reuse_omits_the_reuse_note(self):
        """A typed connect that reuses a stored integration and then
        fails everywhere must not say it "connected as-is"."""
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket'),
            get_result=_EXISTING_RECORD,
            connect_side_effect=AmplifyError('nope'),
        )
        self.assertEqual(run.rc, GENERAL_ERROR_RC)
        self.assertEqual(run.stdout, '')
        self.assertNotIn('connected as-is', run.stderr)
        self.assertEqual(
            run.stderr.splitlines()[0],
            "\u2717 Could not connect integration 'uploads' to any "
            'environment',
        )

    def test_partial_failure_keeps_the_success_headline(self):
        run = _run(
            _bare(),
            get_result=_EXISTING_RECORD,
            args=_args(env=['preview', 'production']),
            connect_side_effect=[
                {'ConnectionId': 'c-1'},
                AmplifyError('nope'),
            ],
        )
        self.assertEqual(run.rc, GENERAL_ERROR_RC)
        self.assertEqual(
            run.stdout.splitlines()[0],
            "\u2713 Connected integration 'uploads'",
        )
        self.assertEqual(run.stderr, '\u2717 production: nope\n')

    def test_full_mode_advisory_names_only_connected_envs(self):
        arn = 'arn:aws:sqs:us-west-2:123456789012:orders'
        run = _run(
            _typed('custom'),
            args=_args(
                arn=arn,
                env=['preview', 'production'],
                integ_env_var=['QUEUE_URL=https://example.com'],
            ),
            config_response={
                'IntegrationName': 'uploads',
                'IntegrationArn': _INTEGRATION_ARN,
                'IntegrationTypeId': 'custom',
                'ResourceConfiguration': {
                    'Custom': {'ResourceArn': arn},
                },
            },
            connect_side_effect=[
                _CONNECTION_RESPONSE,
                AmplifyError('scoped'),
            ],
        )
        self.assertIn(
            '    aws amplifygen3 env edit --env preview '
            '--role-permissions-mode full',
            run.stdout.splitlines(),
        )
        self.assertNotIn('--env production', run.stdout)

    def test_dsql_headline_uppercases_the_acronym(self):
        outcome = ConnectOutcome(
            action='created',
            name='orders',
            service_response={
                'ResourceConfiguration': {
                    'Dsql': {
                        'ClusterArn': 'arn:aws:dsql:::cluster/x',
                        'DatabaseUser': 'admin',
                    },
                },
            },
            plugin=REGISTRY.get_by_shorthand('dsql'),
            results=[],
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        render_connect_result(
            _globals(),
            outcome,
            session=_session(),
            stdout=stdout,
            stderr=stderr,
        )
        self.assertIn(
            "\u2713 Created DSQL integration 'orders' "
            "(arn:aws:dsql:::cluster/x)",
            stdout.getvalue(),
        )

    def test_headline_omits_the_parenthetical_without_an_arn(self):
        outcome = ConnectOutcome(
            action='created',
            name='orders',
            service_response={'ResourceConfiguration': {'S3': {}}},
            plugin=REGISTRY.get_by_shorthand('s3'),
            results=[],
        )
        stdout = io.StringIO()
        render_connect_result(
            _globals(),
            outcome,
            session=_session(),
            stdout=stdout,
            stderr=io.StringIO(),
        )
        self.assertIn(
            "\u2713 Created S3 integration 'orders'\n",
            stdout.getvalue(),
        )


# ---------------------------------------------------------------------
# JSON output
# ---------------------------------------------------------------------


class TestJsonOutput(unittest.TestCase):
    def test_created_shape(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket'),
            parsed_globals=_globals(output='json'),
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        self.assertEqual(
            run.payload,
            {
                'integration': {
                    'name': 'uploads',
                    'type': 's3',
                    'resource': {'S3': {'BucketArn': _BUCKET_ARN}},
                },
                'action': 'created',
                'connections': [
                    {'env': 'preview', 'status': 'connected'},
                ],
            },
        )

    def test_arn_backed_shape_is_also_created(self):
        run = _run(
            _typed('s3'),
            args=_args(arn=_BUCKET_ARN),
            parsed_globals=_globals(output='json'),
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        self.assertEqual(
            run.payload,
            {
                'integration': {
                    'name': 'uploads',
                    'type': 's3',
                    'resource': {'S3': {'BucketArn': _BUCKET_ARN}},
                },
                'action': 'created',
                'connections': [
                    {'env': 'preview', 'status': 'connected'},
                ],
            },
        )

    def test_no_invocation_reports_referenced(self):
        cases = [
            (_bare(), _args(), {'get_result': _EXISTING_RECORD}),
            (_typed('s3'), _args(id='my-bucket'), {}),
            (_typed('s3'), _args(arn=_BUCKET_ARN), {}),
            (
                _typed('dsql'),
                _args(arn=_CLUSTER_ARN),
                {'config_response': _DSQL_RESPONSE},
            ),
            (
                _typed('bedrock'),
                _args(arn=_MODEL_ARN),
                {'config_response': _BEDROCK_RESPONSE},
            ),
            (
                _typed('custom'),
                _args(integ_env_var=['A=1']),
                {'config_response': _CUSTOM_ENV_ONLY_RESPONSE},
            ),
        ]
        for cmd, args, kwargs in cases:
            with self.subTest(command=cmd.NAME, args=vars(args)):
                run = _run(
                    cmd,
                    args=args,
                    parsed_globals=_globals(output='json'),
                    **kwargs,
                )
                self.assertEqual(run.rc, 0, msg=run.stderr)
                self.assertIn(
                    run.payload['action'],
                    ('created', 'connected'),
                )

    def test_connected_shape_resolves_the_shorthand_from_the_record(self):
        run = _run(
            _bare(),
            parsed_globals=_globals(output='json'),
            get_result=_EXISTING_RECORD,
        )
        self.assertEqual(
            run.payload,
            {
                'integration': {
                    'name': 'uploads',
                    'type': 's3',
                    'resource': {'S3': {'BucketArn': _BUCKET_ARN}},
                },
                'action': 'connected',
                'connections': [
                    {'env': 'preview', 'status': 'connected'},
                ],
            },
        )

    def test_unregistered_type_falls_back_to_the_raw_value(self):
        run = _run(
            _bare(),
            parsed_globals=_globals(output='json'),
            get_result=dict(
                _EXISTING_RECORD, IntegrationTypeId='aws:future:thing'
            ),
        )
        self.assertEqual(
            run.payload['integration']['type'],
            'aws:future:thing',
        )

    def test_partial_failure_is_one_object_with_errors(self):
        run = _run(
            _bare(),
            args=_args(env=['preview', 'production']),
            parsed_globals=_globals(output='json'),
            get_result=_EXISTING_RECORD,
            connect_side_effect=[
                _CONNECTION_RESPONSE,
                AmplifyError('boom'),
            ],
        )
        self.assertEqual(run.rc, GENERAL_ERROR_RC)
        self.assertEqual(
            run.payload['connections'],
            [
                {'env': 'preview', 'status': 'connected'},
                {'env': 'production', 'status': 'failed', 'error': 'boom'},
            ],
        )

    def test_json_mode_emits_no_text_blocks(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket'),
            parsed_globals=_globals(output='json'),
        )
        self.assertNotIn('\u2713', run.stdout)
        self.assertNotIn('bucket:', run.stdout)
        # Exactly one JSON document on stdout.
        self.assertEqual(run.stdout.count('"action"'), 1)

    def test_payload_builder_omits_error_on_success(self):
        outcome = ConnectOutcome(
            action='connected',
            name='uploads',
            service_response=_EXISTING_RECORD,
            results=[{'env': 'preview', 'connection': None, 'error': None}],
        )
        self.assertEqual(
            build_connect_payload(outcome)['connections'],
            [{'env': 'preview', 'status': 'connected'}],
        )


# ---------------------------------------------------------------------
# Tags, prefix and customer env-var resolution
# ---------------------------------------------------------------------


class TestPrefixAndEnvVarResolution(unittest.TestCase):
    def test_malformed_tags_reject_before_the_service_call(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket', tags='bad-pair'),
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            "Invalid tag 'bad-pair'. Expected format: key=value.",
            run.stderr,
        )
        run.api.create_integration_configuration.assert_not_called()

    def test_tags_reach_service_verbatim(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket', tags='team=amplify'),
        )
        _, kwargs = run.api.create_integration_configuration.call_args
        self.assertEqual(kwargs['tags'], {'team': 'amplify'})

    def test_tags_default_to_empty(self):
        run = _run(_typed('s3'), args=_args(id='my-bucket'))
        _, kwargs = run.api.create_integration_configuration.call_args
        self.assertEqual(kwargs['tags'], {})

    def test_tag_flag_reaches_service(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket', tag=['team=amplify', 'tier=1']),
        )
        _, kwargs = run.api.create_integration_configuration.call_args
        self.assertEqual(kwargs['tags'], {'team': 'amplify', 'tier': '1'})

    def test_tags_and_tag_are_merged(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket', tags='team=amplify', tag=['tier=1']),
        )
        _, kwargs = run.api.create_integration_configuration.call_args
        self.assertEqual(kwargs['tags'], {'team': 'amplify', 'tier': '1'})

    def test_a_key_in_both_tags_and_tag_is_refused(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket', tags='team=a', tag=['team=b']),
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            "Tag key 'team' is given in both --tags and --tag.", run.stderr
        )
        run.api.create_integration_configuration.assert_not_called()

    def test_malformed_tag_rejects_before_the_service_call(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket', tag=['bad-pair']),
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn("--tag 'bad-pair' has no '='", run.stderr)
        run.api.create_integration_configuration.assert_not_called()

    def test_prefix_fetches_the_catalog_and_sends_overrides(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket', prefix='UPLOADS'),
        )
        run.api.list_integration_types.assert_called_once_with()
        _, kwargs = run.api.create_integration_configuration.call_args
        self.assertEqual(
            kwargs['environment_variables'],
            [
                {'Key': 'BUCKET_NAME', 'KeyOverride': 'UPLOADS_BUCKET_NAME'},
                {
                    'Key': 'BUCKET_REGION',
                    'KeyOverride': 'UPLOADS_BUCKET_REGION',
                },
            ],
        )

    def test_no_prefix_skips_the_catalog(self):
        run = _run(_typed('s3'), args=_args(id='my-bucket'))
        run.api.list_integration_types.assert_not_called()
        _, kwargs = run.api.create_integration_configuration.call_args
        self.assertIsNone(kwargs['environment_variables'])

    def test_malformed_prefix_is_rc_2_before_the_catalog_call(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket', prefix='lower'),
            catalog_side_effect=AmplifyError('should not be called'),
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('uppercase snake_case', run.stderr)
        run.api.list_integration_types.assert_not_called()

    def test_catalog_failure_under_prefix_is_rc_1(self):
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket', prefix='UPLOADS'),
            catalog_side_effect=AmplifyError(
                'Failed to list integration types: net down',
            ),
        )
        self.assertEqual(run.rc, GENERAL_ERROR_RC)
        self.assertIn('Failed to list integration types', run.stderr)
        run.api.create_integration_configuration.assert_not_called()

    def test_custom_env_vars_reach_service(self):
        run = _run(
            _typed('custom'),
            args=_args(
                arn='arn:aws:sqs:us-west-2:123456789012:orders',
                integ_env_var=[
                    'QUEUE_URL=https://example.com',
                    'BATCH_SIZE=10',
                ],
            ),
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        _, kwargs = run.api.create_integration_configuration.call_args
        self.assertEqual(
            kwargs['environment_variables'],
            [
                {
                    'Key': 'QUEUE_URL',
                    'Value': 'https://example.com',
                    'Type': 'PLAINTEXT',
                },
                {'Key': 'BATCH_SIZE', 'Value': '10', 'Type': 'PLAINTEXT'},
            ],
        )

    def test_custom_prefix_folds_into_the_deployed_key(self):
        run = _run(
            _typed('custom'),
            args=_args(
                arn='arn:aws:sqs:us-west-2:123456789012:orders',
                integ_env_var=['QUEUE_URL=https://example.com'],
                prefix='SQS',
            ),
        )
        _, kwargs = run.api.create_integration_configuration.call_args
        self.assertEqual(
            kwargs['environment_variables'],
            [
                {
                    'Key': 'QUEUE_URL',
                    'Value': 'https://example.com',
                    'Type': 'PLAINTEXT',
                    'KeyOverride': 'SQS_QUEUE_URL',
                }
            ],
        )

    def test_custom_never_fetches_the_catalog(self):
        run = _run(
            _typed('custom'),
            args=_args(
                arn='arn:aws:sqs:us-west-2:123456789012:orders',
                integ_env_var=['QUEUE_URL=https://example.com'],
            ),
        )
        run.api.list_integration_types.assert_not_called()

    def test_custom_prefix_alone_is_rejected(self):
        run = _run(
            _typed('custom'),
            args=_args(
                arn='arn:aws:sqs:us-west-2:123456789012:orders',
                prefix='SQS',
            ),
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            '--prefix alone cannot rename env vars',
            run.stderr,
        )
        run.api.create_integration_configuration.assert_not_called()

    def test_secret_value_comes_from_the_dotenv_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = os.path.join(tmp, 'secrets.env')
            with open(env_file, 'w', encoding='utf-8') as handle:
                handle.write('API_KEY=abc123\nIGNORED=nope\n')
            run = _run(
                _typed('custom'),
                args=_args(
                    arn='arn:aws:sqs:us-west-2:123456789012:orders',
                    integ_secret_env_var=['API_KEY'],
                    integ_secret_env_file=env_file,
                ),
            )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        _, kwargs = run.api.create_integration_configuration.call_args
        self.assertEqual(
            kwargs['environment_variables'],
            [{'Key': 'API_KEY', 'Value': 'abc123', 'Type': 'SENSITIVE'}],
        )

    def test_missing_dotenv_file_is_rc_2(self):
        run = _run(
            _typed('custom'),
            args=_args(
                arn='arn:aws:sqs:us-west-2:123456789012:orders',
                integ_secret_env_var=['API_KEY'],
                integ_secret_env_file='/nope/secrets.env',
            ),
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            '--integ-secret-env-file not found',
            run.stderr,
        )
        run.api.create_integration_configuration.assert_not_called()

    def test_secret_without_a_file_is_rc_2(self):
        run = _run(
            _typed('custom'),
            args=_args(
                arn='arn:aws:sqs:us-west-2:123456789012:orders',
                integ_secret_env_var=['API_KEY'],
            ),
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            '--integ-secret-env-var requires --integ-secret-env-file',
            run.stderr,
        )

    def test_secret_value_on_the_command_line_is_rc_2(self):
        run = _run(
            _typed('custom'),
            args=_args(
                arn='arn:aws:sqs:us-west-2:123456789012:orders',
                integ_secret_env_var=['API_KEY=abc'],
            ),
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            'Secret values are not accepted on the command line',
            run.stderr,
        )

    def test_duplicate_env_var_key_is_rc_2(self):
        run = _run(
            _typed('custom'),
            args=_args(
                arn='arn:aws:sqs:us-west-2:123456789012:orders',
                integ_env_var=['A=1', 'A=2'],
            ),
        )
        self.assertEqual(run.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn("Duplicate environment variable key 'A'", run.stderr)

    def test_malformed_dotenv_content_is_a_config_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = os.path.join(tmp, 'secrets.env')
            with open(env_file, 'w', encoding='utf-8') as handle:
                handle.write('not a key value line\n')
            run = _run(
                _typed('custom'),
                args=_args(
                    arn='arn:aws:sqs:us-west-2:123456789012:orders',
                    integ_secret_env_var=['API_KEY'],
                    integ_secret_env_file=env_file,
                ),
            )
        self.assertEqual(run.rc, CONFIGURATION_ERROR_RC)
        run.api.create_integration_configuration.assert_not_called()

    def test_custom_without_env_var_flags_sends_none(self):
        run = _run(
            _typed('custom'),
            args=_args(arn='arn:aws:sqs:us-west-2:123456789012:orders'),
        )
        self.assertEqual(run.rc, 0, msg=run.stderr)
        _, kwargs = run.api.create_integration_configuration.call_args
        self.assertIsNone(kwargs['environment_variables'])
        self.assertNotIn('Env vars:', run.stdout)


class TestParseTagsString(unittest.TestCase):
    """``parse_tags_string`` — the tag helper the connect core relies on.

    Parse ``k=v,k=v`` into a dict and reject malformed / empty /
    duplicate keys with exact messages.
    """

    def _call(self, tags_flag):
        from awscli.customizations.amplifygen3.integration.utils import (
            parse_tags_string,
        )

        return parse_tags_string(tags_flag)

    def test_empty_input_yields_no_tags(self):
        self.assertEqual(self._call(None), {})

    def test_empty_string_yields_no_tags(self):
        self.assertEqual(self._call(''), {})

    def test_single_pair(self):
        self.assertEqual(self._call('team=amplify'), {'team': 'amplify'})

    def test_multiple_pairs(self):
        self.assertEqual(
            self._call('team=amplify,env=prod'),
            {'team': 'amplify', 'env': 'prod'},
        )

    def test_values_are_stripped(self):
        self.assertEqual(self._call('team= amplify '), {'team': 'amplify'})

    def test_keys_are_stripped(self):
        self.assertEqual(self._call(' team =amplify'), {'team': 'amplify'})

    def test_malformed_pair_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            self._call('malformed')
        self.assertEqual(
            str(ctx.exception),
            "Invalid tag 'malformed'. Expected format: key=value.",
        )

    def test_malformed_second_pair_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            self._call('team=amplify,malformed')
        self.assertEqual(
            str(ctx.exception),
            "Invalid tag 'malformed'. Expected format: key=value.",
        )

    def test_empty_key_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            self._call('=value')
        self.assertEqual(str(ctx.exception), 'Tag key cannot be empty.')

    def test_whitespace_only_key_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            self._call('   =value')
        self.assertEqual(str(ctx.exception), 'Tag key cannot be empty.')

    def test_duplicate_key_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            self._call('team=amplify,team=other')
        self.assertEqual(
            str(ctx.exception),
            "Duplicate tag key: 'team'.",
        )


# ---------------------------------------------------------------------
# Signal handling
# ---------------------------------------------------------------------


class TestNoSigintHandler(unittest.TestCase):
    """``connect`` installs no SIGINT handler of its own."""

    def test_handler_is_untouched_by_a_successful_run(self):
        before = signal.getsignal(signal.SIGINT)
        run = _run(_typed('s3'), args=_args(id='my-bucket'))
        self.assertEqual(run.rc, 0, msg=run.stderr)
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_handler_is_untouched_by_a_failing_run(self):
        before = signal.getsignal(signal.SIGINT)
        run = _run(
            _typed('s3'),
            args=_args(id='my-bucket'),
            config_side_effect=AmplifyError('boom'),
        )
        self.assertEqual(run.rc, GENERAL_ERROR_RC)
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_the_command_module_holds_no_signal_reference(self):
        self.assertFalse(hasattr(connect_module, 'signal'))


# ---------------------------------------------------------------------
# connect_integration_to_envs helper
# ---------------------------------------------------------------------


class TestConnectIntegrationToEnvs(unittest.TestCase):
    def _call(self, side_effect, envs=('preview', 'staging'), **kwargs):
        api = MagicMock()
        api.create_integration_connection.side_effect = side_effect
        results, any_failure = connect_integration_to_envs(
            api,
            integration_arn=_INTEGRATION_ARN,
            region='us-west-2',
            account_id='123456789012',
            app_name='my_app',
            envs=list(envs),
            **kwargs,
        )
        return results, any_failure, api

    def test_all_success(self):
        first, second = _CONNECTION_RESPONSE, dict(_CONNECTION_RESPONSE)
        results, any_failure, api = self._call([first, second])
        self.assertFalse(any_failure)
        self.assertEqual(
            results,
            [
                {'env': 'preview', 'connection': first, 'error': None},
                {'env': 'staging', 'connection': second, 'error': None},
            ],
        )
        self.assertEqual(
            [
                call.kwargs['environment_arn']
                for call in api.create_integration_connection.call_args_list
            ],
            [
                'arn:aws:amplifygen3:us-west-2:123456789012:'
                'app/my_app/environment/preview',
                'arn:aws:amplifygen3:us-west-2:123456789012:'
                'app/my_app/environment/staging',
            ],
        )

    def test_partial_failure_attempts_every_env(self):
        results, any_failure, api = self._call(
            [_CONNECTION_RESPONSE, AmplifyError('boom')],
        )
        self.assertTrue(any_failure)
        self.assertEqual(
            api.create_integration_connection.call_count,
            2,
        )
        self.assertEqual(
            results[1],
            {'env': 'staging', 'connection': None, 'error': 'boom'},
        )

    def test_conflict_is_recorded_as_connected(self):
        results, any_failure, _ = self._call(
            [_conflict_error(), _CONNECTION_RESPONSE],
        )
        self.assertFalse(any_failure)
        self.assertIsNone(results[0]['error'])

    def test_non_conflict_errors_still_fail(self):
        results, any_failure, _ = self._call(
            [AmplifyError('boom'), _CONNECTION_RESPONSE],
        )
        self.assertTrue(any_failure)
        self.assertEqual(results[0]['error'], 'boom')


# ---------------------------------------------------------------------
# Real-argparse smoke tests
# ---------------------------------------------------------------------


class TestRealArgparseDispatch(unittest.TestCase):
    """Drive ``__call__`` with real argv so the parse path is exercised.

    Only the session and API layer are mocked: a flag whose
    ``argument_model`` is wrong (the ``action='append'`` class of bug)
    fails here and is invisible to tests built on hand-made
    ``parsed_args``.
    """

    def _call(self, argv, **kwargs):
        command = _bare()
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch(f'{_CONNECT_MODULE}.AmplifyApiClient') as api_cls,
            patch(
                f'{_CONNECT_MODULE}.resolve_app_name',
                return_value='my_app',
            ),
        ):
            api = api_cls.return_value
            api.get_integration_configuration.return_value = kwargs.get(
                'get_result'
            )
            api.create_integration_configuration.return_value = kwargs.get(
                'config_response', _CREATE_RESPONSE
            )
            api.create_integration_connection.return_value = (
                _CONNECTION_RESPONSE
            )
            api.list_integration_types.return_value = _S3_CATALOG
            with (
                patch('sys.stdout', stdout),
                patch(
                    'sys.stderr',
                    stderr,
                ),
            ):
                rc = command(argv, _globals())
        return rc, stdout.getvalue(), stderr.getvalue(), api

    def test_bare_connect_with_repeated_env(self):
        rc, stdout, stderr, api = self._call(
            ['--name', 'uploads', '-e', 'preview', '-e', 'production'],
            get_result=_EXISTING_RECORD,
        )
        self.assertEqual(rc, 0, msg=stderr)
        self.assertEqual(
            api.create_integration_connection.call_count,
            2,
        )
        self.assertIn('\u2713 Connected to production', stdout)

    def test_bare_connect_short_flags(self):
        rc, stdout, stderr, api = self._call(
            ['-n', 'uploads', '-a', 'my_app', '-c', 'amplify.jsonc'],
            get_result=_EXISTING_RECORD,
        )
        self.assertEqual(rc, 0, msg=stderr)
        api.get_integration_configuration.assert_called_once_with(
            'uploads',
        )

    def test_typed_s3_without_an_identifier_is_rejected(self):
        rc, stdout, stderr, api = self._call(
            ['s3', '--name', 'uploads'],
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(stderr, f'{_S3_NO_IDENTIFIER_ERROR}\n')
        self.assertEqual(stdout, '')
        api.create_integration_configuration.assert_not_called()

    def test_typed_s3_reference_with_id(self):
        rc, stdout, stderr, api = self._call(
            ['s3', '--name', 'uploads', '--id', 'my-bucket'],
        )
        self.assertEqual(rc, 0, msg=stderr)
        _, kwargs = api.create_integration_configuration.call_args
        self.assertEqual(
            kwargs['resource_configuration'],
            {'S3': {'BucketArn': _BUCKET_ARN}},
        )

    def test_typed_dsql_with_a_cluster_arn(self):
        rc, stdout, stderr, api = self._call(
            [
                'dsql',
                '--name',
                'orders',
                '--arn',
                _CLUSTER_ARN,
                '--database-user',
                'app_reader',
            ],
            config_response=dict(_DSQL_RESPONSE, IntegrationName='orders'),
        )
        self.assertEqual(rc, 0, msg=stderr)
        _, kwargs = api.create_integration_configuration.call_args
        self.assertEqual(
            kwargs['resource_configuration'],
            {
                'Dsql': {
                    'ClusterArn': _CLUSTER_ARN,
                    'DatabaseUser': 'app_reader',
                }
            },
        )
        self.assertIn("\u2713 Created DSQL integration 'orders'", stdout)

    def test_dsql_use_admin_user_flag_no_longer_parses(self):
        from awscli.customizations.exceptions import (
            ParamValidationError,
        )

        with self.assertRaises(ParamValidationError) as ctx:
            self._call(
                [
                    'dsql',
                    '--name',
                    'orders',
                    '--arn',
                    _CLUSTER_ARN,
                    '--use-admin-user',
                ],
            )
        self.assertEqual(
            str(ctx.exception),
            'Unknown options: --use-admin-user',
        )

    def test_typed_custom_append_flags_repeat(self):
        rc, stdout, stderr, api = self._call(
            [
                'custom',
                '--name',
                'orders-queue',
                '--arn',
                'arn:aws:sqs:us-west-2:123456789012:orders',
                '--integ-env-var',
                'QUEUE_URL=https://example.com',
                '--integ-env-var',
                'BATCH_SIZE=10',
            ],
            config_response={
                'IntegrationName': 'orders-queue',
                'IntegrationArn': _INTEGRATION_ARN,
                'IntegrationTypeId': 'custom',
                'ResourceConfiguration': {
                    'Custom': {
                        'ResourceArn': 'arn:aws:sqs:us-west-2:123456789012:orders',
                    },
                },
            },
        )
        self.assertEqual(rc, 0, msg=stderr)
        _, kwargs = api.create_integration_configuration.call_args
        self.assertEqual(
            [entry['Key'] for entry in kwargs['environment_variables']],
            ['QUEUE_URL', 'BATCH_SIZE'],
        )

    def test_typed_custom_without_arn_reaches_the_api_layer(self):
        rc, stdout, stderr, api = self._call(
            [
                'custom',
                '--name',
                'payments-api',
                '--integ-env-var',
                'PAYMENTS_URL=https://example.com',
            ],
            config_response={
                'IntegrationName': 'payments-api',
                'IntegrationArn': _INTEGRATION_ARN,
                'IntegrationTypeId': 'custom',
                'ResourceConfiguration': {'Custom': {}},
            },
        )
        self.assertEqual(rc, 0, msg=stderr)
        _, kwargs = api.create_integration_configuration.call_args
        self.assertEqual(kwargs['resource_configuration'], {'Custom': {}})
        self.assertIn(
            "\u2713 Created Custom integration 'payments-api'",
            stdout,
        )

    def test_typed_bedrock_with_a_model_arn(self):
        rc, stdout, stderr, api = self._call(
            ['bedrock', '--name', 'chat', '--arn', _MODEL_ARN],
            config_response=dict(_BEDROCK_RESPONSE, IntegrationName='chat'),
        )
        self.assertEqual(rc, 0, msg=stderr)
        self.assertIn(
            "\u2713 Created Bedrock integration 'chat'",
            stdout,
        )

    def test_bedrock_form_flags_no_longer_parse(self):
        from awscli.customizations.exceptions import (
            ParamValidationError,
        )

        for flag, value in (
            ('--id', _MODEL_ID),
            ('--use-case', 'Customer chat assistant'),
            ('--company-name', 'Example'),
            ('--company-website', 'https://example.com'),
            ('--intended-users', 'Employees'),
            ('--industry', 'Retail'),
            ('--other-industry', 'Other'),
        ):
            with self.subTest(flag=flag):
                with self.assertRaises(ParamValidationError) as ctx:
                    self._call(
                        [
                            'bedrock',
                            '--name',
                            'chat',
                            '--arn',
                            _MODEL_ARN,
                            flag,
                            value,
                        ],
                    )
                self.assertIn(flag, str(ctx.exception))

    def test_unknown_type_through_argv(self):
        rc, stdout, stderr, api = self._call(['s4', '--name', 'uploads'])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn("Unknown integration type 's4'", stderr)
        api.get_integration_configuration.assert_not_called()

    def test_trailing_type_token_is_rejected(self):
        # SubCommandArgParser would dispatch 's3' from any position,
        # silently upgrading a wiring call to create mode.
        rc, stdout, stderr, api = self._call(
            ['--name', 'uploads', 's3'],
            get_result=_EXISTING_RECORD,
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            stderr,
            "Integration type 's3' must be the first argument.\n"
            "\n"
            "Run:\n"
            "  aws amplifygen3 integ connect s3 --name <n>\n",
        )
        self.assertEqual(stdout, '')
        api.get_integration_configuration.assert_not_called()
        api.create_integration_configuration.assert_not_called()

    def test_trailing_unknown_type_token_is_the_pinned_error(self):
        rc, stdout, stderr, api = self._call(
            ['--name', 'uploads', 'bogus'],
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            stderr,
            "Unknown integration type 'bogus'.\n"
            "\n"
            "Available types: bedrock, custom, dsql, s3\n",
        )
        self.assertEqual(stdout, '')
        api.get_integration_configuration.assert_not_called()

    def test_equals_form_flag_still_leaves_the_type_misplaced(self):
        # '--name=uploads' consumes no following token, so 's3' is at
        # index 1 rather than index 0.
        rc, stdout, stderr, api = self._call(
            ['--name=uploads', 's3'],
            get_result=_EXISTING_RECORD,
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('must be the first argument', stderr)
        api.get_integration_configuration.assert_not_called()

    def test_attached_short_value_still_leaves_the_type_misplaced(self):
        # '-nx' carries its own value, so 's3' is at index 1 rather
        # than being skipped as the flag's value.
        rc, stdout, stderr, api = self._call(
            ['-nx', 's3'],
            get_result=_EXISTING_RECORD,
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('must be the first argument', stderr)
        api.get_integration_configuration.assert_not_called()

    def test_attached_short_value_with_unknown_token_is_intercepted(self):
        rc, stdout, stderr, api = self._call(
            ['-nx', 'bogus'],
            get_result=_EXISTING_RECORD,
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn("Unknown integration type 'bogus'", stderr)
        api.get_integration_configuration.assert_not_called()

    def test_shorthand_as_an_env_value_is_not_intercepted(self):
        rc, stdout, stderr, api = self._call(
            ['-e', 's3', '--name', 'uploads'],
            get_result=_EXISTING_RECORD,
        )
        self.assertEqual(rc, 0, msg=stderr)
        api.get_integration_configuration.assert_called_once_with(
            'uploads',
        )

    def test_name_valued_s3_through_argv(self):
        # The subcommand parser must not consume a flag value.
        rc, stdout, stderr, api = self._call(
            ['--name', 's3'],
            get_result=_EXISTING_RECORD,
        )
        self.assertEqual(rc, 0, msg=stderr)
        api.get_integration_configuration.assert_called_once_with('s3')

    def test_creation_flags_do_not_exist_on_the_bare_command(self):
        # ``--id`` is not declared on the bare frame, so the framework's
        # own parser rejects the invocation (surfacing as the CLI's
        # parse-error exit code) before the command body runs.
        from awscli.argparser import ArgParseException

        with self.assertRaises(ArgParseException):
            self._call(
                ['--name', 'uploads', '--id', 'my-bucket'],
                get_result=_EXISTING_RECORD,
            )


class TestTypeScopedHelp(unittest.TestCase):
    """``connect <type> help`` renders the plugin's own help page."""

    def _render(self, shorthand):
        command = _typed(shorthand)
        help_command = command.create_help_command()
        from awscli.customizations.commands import BasicDocHandler

        handler = BasicDocHandler(help_command)
        handler.doc_description(help_command=help_command)
        for name in help_command.arg_table:
            handler.doc_option(
                arg_name=name,
                help_command=help_command,
            )
        return help_command.doc.getvalue().decode('utf-8')

    def test_s3_help_is_scoped_to_s3(self):
        doc = self._render('s3')
        self.assertIn('existing S3 bucket', doc)
        self.assertIn('--id', doc)
        self.assertNotIn('--use-admin-user', doc)
        self.assertNotIn('--type-config', doc)

    def test_dsql_help_is_scoped_to_dsql(self):
        doc = self._render('dsql')
        self.assertIn('--database-user', doc)
        self.assertNotIn('--use-admin-user', doc)
        self.assertNotIn('--type-config', doc)

    def test_custom_help_documents_the_env_var_flags(self):
        doc = self._render('custom')
        self.assertIn('--integ-secret-env-file', doc)
        self.assertNotIn('--type-config', doc)

    def test_bedrock_help_is_scoped_to_bedrock(self):
        doc = self._render('bedrock')
        self.assertIn('--arn', doc)
        self.assertNotIn('--use-case', doc)
        self.assertNotIn('--company-name', doc)
        self.assertNotIn('--company-website', doc)
        self.assertNotIn('--use-admin-user', doc)
        self.assertNotIn('--integ-secret-env-file', doc)
        self.assertNotIn('--type-config', doc)

    def test_help_token_dispatches_to_the_subcommand(self):
        command = _bare()
        with patch.object(
            TypedConnectCommand,
            '_display_help',
        ) as display_help:
            command(['s3', 'help'], _globals())
        display_help.assert_called_once()


if __name__ == '__main__':
    unittest.main()
