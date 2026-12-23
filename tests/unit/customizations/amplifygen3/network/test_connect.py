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
"""Unit tests for ``NetworkConnectCommand`` (``aws amplifygen3 network connect``).

**Argument surface**:

* Exactly four options, in order: ``name``, ``env``, ``app``,
  ``config``.
* Short forms ``-n`` / ``-e`` / ``-p`` / ``-c`` are aliases of the long
  forms and land on the same argparse dest, matching the other env-scoped
  amplify commands (``amplifygen3 integration connect``, the ``amplifygen3 env`` leaves).
* Neither ``--name`` nor ``--env`` is required at the argparse layer, so a
  missing value can be prompted for or headless-rejected
  in ``_execute``; ``--app`` / ``--config`` are optional
  overrides.
* Help text states the single-attachment / replacement and next-deploy
  semantics.

**``UpdateEnvironment`` orchestration**:

* Name -> ARN resolution -- ``get_network_connector(--name)`` supplies the
  ``NetworkConnectorArn`` that the shipped service model expects on the
  environment fields; the command sends that **ARN** (never the
  bare name) to the connector param of each requested stage --
  ``build_network_connector_name`` for ``build`` and
  ``compute_network_connector_name`` for ``runtime`` -- which map to the
  ``BuildNetworkConnectorArn`` / ``ComputeNetworkConnectorArn`` wire
  fields. With no ``--stage`` both stages are requested,
  so both fields carry the ARN exactly as before.
* Replacement -- a requested stage's field is written with no read of the
  environment's prior state, so an attach overwrites whatever that stage
  carried before.
* Routing summary -- subnets and security groups from the resolved
  connector are printed on success, plus the next-deploy note; RC 0.
* Connector not found / unusable -- the ``GetNetworkConnector`` failure
  surfaces at RC 1 and nothing is attached.
* Environment / app not found -- the ``UpdateEnvironment`` 404
  surfaces at RC 1 naming the environment and resolved app.
* ``amplify.jsonc`` is left untouched.

**Per-stage writes**:

* A requested stage's connector param carries the resolved ARN; the
  ``--stage`` values are an unordered set, so supply order, repetition,
  and surrounding whitespace all collapse to the same
  ``UpdateEnvironment`` body.
* Exactly one ``GetNetworkConnector``, ordered before
  ``UpdateEnvironment``, with no post-update fetch; a response
  with no ARN fails RC 1 without any write.
* Text names the attached stages on one line, ``build`` before
  ``runtime``; JSON carries ``stages`` plus only the requested stages'
  ``...Arn`` keys.
* The unrequested stage's *field-absence* assertions live in the
  omission-vs-``''`` checks at the end of this module
  (``TestUnrequestedStageIsOmittedNotCleared``,
  ``TestDefaultPathBackwardCompatibility``,
  ``TestInvalidStageCostsZeroApiCalls``), separate from the per-stage
  write tests: an unrequested field asserted to equal ``''`` would pass
  while the command detaches a stage the caller never named.
"""

import argparse
import contextlib
import inspect
import io
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.api import UNSET, AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.exceptions import (
    ConfigError,
    AmplifyError,
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.customizations.amplifygen3.network.connect import (
    NetworkConnectCommand,
)
from awscli.customizations.amplifygen3.network.utils import Stage

_MODULE = 'awscli.customizations.amplifygen3.network.connect'

_ACCOUNT = '123456789012'
_CONNECTOR_ARN = (
    f'arn:aws:amplifygen3:us-west-2:{_ACCOUNT}:network-connector/my-connector'
)
_OTHER_CONNECTOR_ARN = f'arn:aws:amplifygen3:us-west-2:{_ACCOUNT}:network-connector/other-connector'
_ROLE_ARN = f'arn:aws:iam::{_ACCOUNT}:role/MyOperatorRole'

# Sentinel to distinguish "use the default" from "pass this value".
_DEFAULT = object()


def _make_command():
    return NetworkConnectCommand(MagicMock())


def _make_parsed_args(
    name='my-connector',
    env='production',
    stage=None,
    app=None,
    config=None,
):
    args = MagicMock()
    args.name = name
    args.env = env
    # argparse's append action leaves --stage as None when never supplied,
    # which _execute resolves to both stages.
    args.stage = stage
    args.app = app
    args.config = config
    return args


def _make_parsed_globals(region='us-west-2', endpoint_url=None, output=None):
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    pg.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    pg.query = None
    pg.color = 'off'
    return pg


def _connector_response(name='my-connector', arn=_CONNECTOR_ARN, **overrides):
    """A representative ACTIVE ``GetNetworkConnector`` response.

    Carries the botocore ``ResponseMetadata`` envelope a real call returns
    so the ``--output json`` test can assert it is stripped, and two
    subnets / two security groups so the routing summary exercises list
    rendering.
    """
    response = {
        'NetworkConnectorName': name,
        'NetworkConnectorArn': arn,
        'SubnetIds': ['subnet-0abc1234', 'subnet-0def5678'],
        'SecurityGroupIds': ['sg-0abc1234', 'sg-0def5678'],
        'NetworkConnectorRoleArn': _ROLE_ARN,
        'Status': 'ACTIVE',
        'CreatedAt': '2025-01-01T00:00:00Z',
        'ResponseMetadata': {
            'RequestId': 'abcd-1234',
            'HTTPStatusCode': 200,
            'RetryAttempts': 0,
        },
    }
    response.update(overrides)
    return response


def _run(
    cmd,
    parsed_args=None,
    parsed_globals=None,
    *,
    get_result=_DEFAULT,
    get_side_effect=None,
    update_result=_DEFAULT,
    update_side_effect=None,
    app='my-app',
    resolve_app=True,
    environ=None,
    input_values=None,
):
    """Drive ``cmd._run_main`` with patched collaborators.

    Returns ``(rc, stdout_str, stderr_str, mock_api_cls)``.

    Patches applied (in the connect module namespace):
    * ``AmplifyApiClient`` -- the service client (``get_network_connector`` for
      the name -> ARN resolution, ``update_environment`` for the attach).
    * ``validate_aws_credentials`` -- no-op credential check.
    * ``_resolve_app_or_exit`` -- returns ``app`` (pass
      ``resolve_app=False`` to let the real resolution run, e.g. for
      the ``amplify.jsonc``-untouched test).

    The real name validator, prompting helper, and rendering helpers run
    unpatched so the tests assert on the output a user actually sees.
    """
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with contextlib.ExitStack() as stack:
        mock_api_cls = stack.enter_context(
            patch(f'{_MODULE}.AmplifyApiClient')
        )
        stack.enter_context(patch(f'{_MODULE}.validate_aws_credentials'))
        if resolve_app:
            stack.enter_context(
                patch(
                    f'{_MODULE}._resolve_app_or_exit',
                    return_value=app,
                )
            )

        api = mock_api_cls.return_value
        if get_side_effect is not None:
            api.get_network_connector.side_effect = get_side_effect
        elif get_result is _DEFAULT:
            api.get_network_connector.return_value = _connector_response()
        else:
            api.get_network_connector.return_value = get_result

        if update_side_effect is not None:
            api.update_environment.side_effect = update_side_effect
        elif update_result is _DEFAULT:
            api.update_environment.return_value = {
                'EnvironmentName': 'production',
            }
        else:
            api.update_environment.return_value = update_result

        stack.enter_context(
            patch.dict(
                os.environ,
                environ if environ is not None else {'CI': ''},
                clear=False,
            )
        )
        if input_values is not None:
            replies = iter(input_values)
            stack.enter_context(
                patch('builtins.input', lambda *a, **k: next(replies))
            )

        stdout, stderr = io.StringIO(), io.StringIO()
        stack.enter_context(patch('sys.stdout', stdout))
        stack.enter_context(patch('sys.stderr', stderr))

        rc = cmd._run_main(parsed_args, parsed_globals)

    return rc, stdout.getvalue(), stderr.getvalue(), mock_api_cls


# ---------------------------------------------------------------------------
# Command identity
# ---------------------------------------------------------------------------


class TestCommandIdentity(unittest.TestCase):
    """The leaf is named ``connect`` and is an amplify base command."""

    def test_name_is_connect(self):
        self.assertEqual(NetworkConnectCommand.NAME, 'connect')

    def test_is_an_amplify_base_command(self):
        self.assertTrue(issubclass(NetworkConnectCommand, AmplifyBaseCommand))

    def test_description_states_replacement_semantics(self):
        # Attaching replaces any existing connector.
        self.assertIn('replac', NetworkConnectCommand.DESCRIPTION.lower())

    def test_description_states_next_deploy_semantics(self):
        # The change applies on the next deploy;
        # running deployments are unaffected.
        description = NetworkConnectCommand.DESCRIPTION.lower()
        self.assertIn('next deploy', description)

    def test_description_states_no_config_write(self):
        # The attachment is server-side; amplify.jsonc is not
        # modified.
        self.assertIn('amplify.jsonc', NetworkConnectCommand.DESCRIPTION)


# ---------------------------------------------------------------------------
# Arg-table structure
# ---------------------------------------------------------------------------


class TestArgTable(unittest.TestCase):
    """-n/--name, -e/--env, --stage, plus --app / --config."""

    def setUp(self):
        self.arg_table = _make_command().arg_table

    def test_declares_exactly_the_five_options_in_order(self):
        self.assertEqual(
            list(self.arg_table),
            ['name', 'env', 'stage', 'app', 'config'],
        )

    def test_short_aliases(self):
        # --stage has no short alias: it is a plain CustomArgument.
        expected = {
            'name': '-n',
            'env': '-e',
            'app': '-a',
            'config': '-c',
        }
        actual = {
            key: arg._short_name
            for key, arg in self.arg_table.items()
            if hasattr(arg, '_short_name')
        }
        self.assertEqual(actual, expected)

    def test_stage_is_repeatable_and_optional(self):
        # Repeatable, same append pattern create/edit use for
        # --subnet / --security-group; optional, defaulting to
        # both stages (resolved in _execute, not by argparse).
        self.assertEqual(self.arg_table['stage']._action, 'append')
        self.assertFalse(self.arg_table['stage'].required)

    def test_stage_has_no_argparse_choices(self):
        # Validation stays client-side so an
        # invalid token exits RC 1 (not argparse's RC 2), reports every
        # rejected value, and trims whitespace.
        self.assertFalse(self.arg_table['stage'].choices)

    def test_stage_help_documents_tokens_default_and_name_scope(self):
        # Accepted values, repeatable, defaults to both
        # stages, and --name applies to every requested stage.
        help_text = self.arg_table['stage'].documentation
        self.assertIn('build', help_text)
        self.assertIn('runtime', help_text)
        self.assertIn('Repeatable', help_text)
        self.assertIn('both stages', help_text)
        self.assertIn('--name', help_text)

    def test_name_not_required_at_argparse_layer(self):
        # Resolved in _execute (prompt / headless fail-fast) so argparse
        # must not abort first -- matches the other network
        # leaves.
        self.assertFalse(self.arg_table['name'].required)

    def test_env_not_required_at_argparse_layer(self):
        self.assertFalse(self.arg_table['env'].required)

    def test_app_and_config_are_optional(self):
        self.assertFalse(self.arg_table['app'].required)
        self.assertFalse(self.arg_table['config'].required)

    def test_no_watch_flag(self):
        # Attachment is not an async provisioning operation: it takes
        # effect on the next deploy, so there is nothing to poll.
        self.assertNotIn('watch', self.arg_table)

    def test_every_option_has_help_text(self):
        for key, arg in self.arg_table.items():
            self.assertTrue(arg.documentation, msg=f'{key} has no help text')

    def test_env_help_mentions_replacement_and_next_deploy(self):
        help_text = self.arg_table['env'].documentation.lower()
        self.assertIn('replac', help_text)
        self.assertIn('deploy', help_text)

    def test_app_help_documents_resolution_order(self):
        # amplify.jsonc -> package.json -> cwd basename.
        help_text = self.arg_table['app'].documentation
        self.assertIn('amplify.jsonc', help_text)
        self.assertIn('package.json', help_text)

    def test_config_help_documents_the_default_path(self):
        self.assertIn('amplify.jsonc', self.arg_table['config'].documentation)


# ---------------------------------------------------------------------------
# Long / short form parsing
# ---------------------------------------------------------------------------


class TestFlagParsing(unittest.TestCase):
    """Both option strings of each pair populate the same dest."""

    def _parse(self, *argv):
        parser = argparse.ArgumentParser()
        for arg in _make_command().arg_table.values():
            arg.add_to_parser(parser)
        return parser.parse_args(list(argv))

    def test_long_form(self):
        ns = self._parse(
            '--name',
            'my-connector',
            '--env',
            'production',
            '--app',
            'my-app',
            '--config',
            'custom/amplify.jsonc',
        )
        self.assertEqual(ns.name, 'my-connector')
        self.assertEqual(ns.env, 'production')
        self.assertEqual(ns.app, 'my-app')
        self.assertEqual(ns.config, 'custom/amplify.jsonc')

    def test_short_form(self):
        ns = self._parse(
            '-n',
            'my-connector',
            '-e',
            'production',
            '-a',
            'my-app',
            '-c',
            'custom/amplify.jsonc',
        )
        self.assertEqual(ns.name, 'my-connector')
        self.assertEqual(ns.env, 'production')
        self.assertEqual(ns.app, 'my-app')
        self.assertEqual(ns.config, 'custom/amplify.jsonc')

    def test_all_options_default_to_none_when_omitted(self):
        # Nothing is enforced by argparse: --name / --env are resolved in
        # _execute, and --app / --config fall back to the standard
        # app resolution.
        ns = self._parse()
        self.assertIsNone(ns.name)
        self.assertIsNone(ns.env)
        self.assertIsNone(ns.app)
        self.assertIsNone(ns.config)

    def test_mixed_long_and_short_forms(self):
        ns = self._parse('-n', 'my-connector', '--env', 'preview')
        self.assertEqual(ns.name, 'my-connector')
        self.assertEqual(ns.env, 'preview')


# ---------------------------------------------------------------------------
# Name -> ARN resolution + UpdateEnvironment body
# ---------------------------------------------------------------------------


class TestUpdateEnvironmentBody(unittest.TestCase):
    """Both connector fields carry the resolved connector ARN."""

    def setUp(self):
        cmd = _make_command()
        self.rc, self.stdout, self.stderr, self.mock_api_cls = _run(cmd)
        self.api = self.mock_api_cls.return_value

    def test_exits_zero_with_clean_stderr(self):
        self.assertEqual(self.rc, 0)
        self.assertEqual(self.stderr, '')

    def test_connector_resolved_once_by_name(self):
        # The CLI keeps its --name UX and
        # resolves the ARN itself via a single GetNetworkConnector call.
        self.api.get_network_connector.assert_called_once_with('my-connector')

    def test_update_environment_called_once_with_both_fields(self):
        self.api.update_environment.assert_called_once_with(
            'my-app',
            'production',
            build_network_connector_name=_CONNECTOR_ARN,
            compute_network_connector_name=_CONNECTOR_ARN,
        )

    def test_both_fields_carry_the_same_resolved_arn(self):
        # One attachment covers build and compute, so the two
        # fields must never diverge.
        kwargs = self.api.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['build_network_connector_name'],
            kwargs['compute_network_connector_name'],
        )
        self.assertEqual(
            kwargs['build_network_connector_name'], _CONNECTOR_ARN
        )

    def test_fields_carry_the_arn_not_the_bare_name(self):
        # The shipped model expects an ARN; sending 'my-connector' would be
        # rejected by the service.
        kwargs = self.api.update_environment.call_args.kwargs
        self.assertNotEqual(
            kwargs['build_network_connector_name'], 'my-connector'
        )
        self.assertNotEqual(
            kwargs['compute_network_connector_name'], 'my-connector'
        )

    def test_app_and_env_are_positional_targets(self):
        args = self.api.update_environment.call_args.args
        self.assertEqual(args, ('my-app', 'production'))

    def test_resolution_precedes_the_update(self):
        # Ordering matters: the ARN must exist before the environment is
        # touched, so a bad connector never produces a partial attach.
        names = [
            call[0]
            for call in self.api.mock_calls
            if call[0] in ('get_network_connector', 'update_environment')
        ]
        self.assertEqual(
            names, ['get_network_connector', 'update_environment']
        )

    def test_no_other_service_calls_are_made(self):
        # connect is exactly two calls: resolve, then attach. In
        # particular it does not create or edit the connector.
        self.api.create_network_connector.assert_not_called()
        self.api.update_network_connector.assert_not_called()

    def test_arn_reaches_the_arn_wire_fields(self):
        """The recorded params serialize to ``...Arn`` on the wire.

        The command layer speaks the request builder's ``..._name`` param
        names; those must map to
        ``BuildNetworkConnectorArn`` / ``ComputeNetworkConnectorArn``.
        Replaying the exact recorded call through a real
        ``AmplifyApiClient`` (botocore client mocked) closes the loop from
        ``--name`` to the request body.
        """
        args = self.api.update_environment.call_args.args
        kwargs = self.api.update_environment.call_args.kwargs

        client = AmplifyApiClient(MagicMock())
        client._client = MagicMock()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(*args, **kwargs)

        body = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            body['NetworkConfig']['BuildNetworkConnectorArn'], _CONNECTOR_ARN
        )
        self.assertEqual(
            body['NetworkConfig']['ComputeNetworkConnectorArn'], _CONNECTOR_ARN
        )
        self.assertNotIn('BuildNetworkConnectorName', body)
        self.assertNotIn('ComputeNetworkConnectorName', body)
        self.assertEqual(body['AppName'], 'my-app')
        self.assertEqual(body['EnvironmentName'], 'production')

    def test_app_override_is_used_as_the_update_target(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(app='other-app'),
            app='other-app',
        )
        self.assertEqual(rc, 0)
        args = mock_api_cls.return_value.update_environment.call_args.args
        self.assertEqual(args, ('other-app', 'production'))

    def test_missing_connector_arn_in_response_aborts_before_update(self):
        # Defensive: without an ARN there is nothing valid to send, so the
        # command fails rather than attaching an empty value (which the
        # request builder would read as "remove").
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd, get_result={'NetworkConnectorName': 'my-connector'}
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')
        self.assertIn('my-connector', stderr)
        mock_api_cls.return_value.update_environment.assert_not_called()


# ---------------------------------------------------------------------------
# Replacement of a prior attachment
# ---------------------------------------------------------------------------


class TestReplacement(unittest.TestCase):
    """Attaching overwrites whatever was attached before."""

    def test_second_attach_overwrites_both_fields_with_the_new_arn(self):
        cmd = _make_command()
        rc, _, _, first = _run(cmd)
        self.assertEqual(rc, 0)
        self.assertEqual(
            first.return_value.update_environment.call_args.kwargs,
            {
                'build_network_connector_name': _CONNECTOR_ARN,
                'compute_network_connector_name': _CONNECTOR_ARN,
            },
        )

        # Same environment, different connector: the new ARN lands in both
        # fields, which is what makes the attachment single-valued.
        cmd = _make_command()
        rc, _, _, second = _run(
            cmd,
            parsed_args=_make_parsed_args(name='other-connector'),
            get_result=_connector_response(
                name='other-connector', arn=_OTHER_CONNECTOR_ARN
            ),
        )
        self.assertEqual(rc, 0)
        kwargs = second.return_value.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs,
            {
                'build_network_connector_name': _OTHER_CONNECTOR_ARN,
                'compute_network_connector_name': _OTHER_CONNECTOR_ARN,
            },
        )

    def test_no_environment_read_precedes_the_overwrite(self):
        # The overwrite is unconditional -- connect does not inspect the
        # environment's current connector fields (unlike disconnect, whose
        # idempotent no-op needs a GetEnvironment pre-check).
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(cmd)
        self.assertEqual(rc, 0)
        mock_api_cls.return_value.get_environment.assert_not_called()

    def test_neither_field_is_ever_omitted_or_cleared(self):
        # On the default (no --stage) path both stages are requested, so
        # both fields are sent with a real ARN: omitting one would leave a
        # stale prior value (UNSET = leave unchanged) and sending '' would
        # remove it instead of replacing it.
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(cmd)
        self.assertEqual(rc, 0)
        kwargs = mock_api_cls.return_value.update_environment.call_args.kwargs
        self.assertIn('build_network_connector_name', kwargs)
        self.assertIn('compute_network_connector_name', kwargs)
        self.assertNotEqual(kwargs['build_network_connector_name'], '')
        self.assertNotEqual(kwargs['compute_network_connector_name'], '')


# ---------------------------------------------------------------------------
# Per-stage writes
# ---------------------------------------------------------------------------


class TestPerStageWrite(unittest.TestCase):
    """``--stage`` narrows the write to the stage(s) the caller named.

    Each stage's connector param is taken from the ``Stage`` enum
    (``wire_param``) rather than re-spelled here, so the token -> param
    mapping cannot drift from the single source of truth in
    ``network/utils.py``.

    The requested stage carries the resolved ARN; the ``--stage`` values
    are an unordered set, so mixed order, repetition, and padded tokens
    all produce the same request body as the default invocation. Whether
    the *unrequested* stage's field is absent (rather than ``''``) is
    asserted by the omission-vs-remove checks at the end of this
    module.
    """

    def _update_call(self, stage=None, **kwargs):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls = _run(
            cmd, parsed_args=_make_parsed_args(stage=stage), **kwargs
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api = mock_api_cls.return_value
        api.update_environment.assert_called_once()
        return api.update_environment.call_args

    def test_each_stage_writes_the_arn_to_its_own_wire_param(self):
        # Build -> build_network_connector_name,
        # runtime -> compute_network_connector_name.
        for stage in Stage:
            with self.subTest(stage=stage.value):
                kwargs = self._update_call(stage=[stage.value]).kwargs
                self.assertEqual(kwargs[stage.wire_param], _CONNECTOR_ARN)

    def test_build_only_writes_a_single_connector_field(self):
        kwargs = self._update_call(stage=[Stage.BUILD.value]).kwargs
        self.assertEqual(kwargs, {Stage.BUILD.wire_param: _CONNECTOR_ARN})

    def test_runtime_only_writes_a_single_connector_field(self):
        kwargs = self._update_call(stage=[Stage.RUNTIME.value]).kwargs
        self.assertEqual(kwargs, {Stage.RUNTIME.wire_param: _CONNECTOR_ARN})

    def test_single_stage_still_targets_the_resolved_app_and_env(self):
        for stage in Stage:
            with self.subTest(stage=stage.value):
                args = self._update_call(stage=[stage.value]).args
                self.assertEqual(args, ('my-app', 'production'))

    def test_single_stage_sends_the_arn_not_the_bare_name(self):
        # The shipped model identifies the connector by ARN; a
        # narrowed write must not shortcut that.
        for stage in Stage:
            with self.subTest(stage=stage.value):
                kwargs = self._update_call(stage=[stage.value]).kwargs
                self.assertNotEqual(kwargs[stage.wire_param], 'my-connector')

    def test_single_stage_write_replaces_that_stage_only(self):
        # Replacement is per stage: re-attaching a different
        # connector to one stage writes the new ARN to that stage's field.
        kwargs = self._update_call(
            stage=[Stage.BUILD.value],
            get_result=_connector_response(
                name='my-connector', arn=_OTHER_CONNECTOR_ARN
            ),
        ).kwargs
        self.assertEqual(kwargs[Stage.BUILD.wire_param], _OTHER_CONNECTOR_ARN)

    def test_no_environment_read_precedes_a_single_stage_write(self):
        # connect never inspects the environment's current fields, on any
        # stage set: the write is unconditional.
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(stage=[Stage.BUILD.value]),
        )
        self.assertEqual(rc, 0)
        mock_api_cls.return_value.get_environment.assert_not_called()

    def test_both_stages_explicit_matches_the_default_body(self):
        # Naming both stages is the default.
        default = self._update_call()
        explicit = self._update_call(
            stage=[Stage.BUILD.value, Stage.RUNTIME.value]
        )
        self.assertEqual(explicit.args, default.args)
        self.assertEqual(explicit.kwargs, default.kwargs)

    def test_supply_order_and_duplicates_match_the_default_body(self):
        # The values are an unordered set: order is
        # irrelevant, repetition has no extra effect, and whitespace
        # trimming makes padded tokens equivalent too.
        default = self._update_call()
        for supplied in (
            [Stage.RUNTIME.value, Stage.BUILD.value],
            [Stage.BUILD.value, Stage.BUILD.value, Stage.RUNTIME.value],
            [
                Stage.RUNTIME.value,
                Stage.BUILD.value,
                Stage.RUNTIME.value,
            ],
            [f' {Stage.RUNTIME.value} ', f'\t{Stage.BUILD.value}'],
        ):
            with self.subTest(stage=supplied):
                call = self._update_call(stage=supplied)
                self.assertEqual(call.args, default.args)
                self.assertEqual(call.kwargs, default.kwargs)

    def test_repeating_one_stage_matches_supplying_it_once(self):
        for stage in Stage:
            with self.subTest(stage=stage.value):
                once = self._update_call(stage=[stage.value])
                twice = self._update_call(
                    stage=[stage.value, f' {stage.value}']
                )
                self.assertEqual(twice.args, once.args)
                self.assertEqual(twice.kwargs, once.kwargs)

    def test_single_stage_body_serializes_to_the_arn_wire_field(self):
        """A narrowed write reaches the right ``...Arn`` wire field.

        Replays the recorded per-stage call through a real
        ``AmplifyApiClient`` (botocore client mocked) so the ``..._name``
        param the command layer speaks is proven to serialize to
        ``BuildNetworkConnectorArn`` / ``ComputeNetworkConnectorArn``.
        """
        wire_fields = {
            Stage.BUILD: 'BuildNetworkConnectorArn',
            Stage.RUNTIME: 'ComputeNetworkConnectorArn',
        }
        for stage, wire_field in wire_fields.items():
            with self.subTest(stage=stage.value):
                call = self._update_call(stage=[stage.value])

                client = AmplifyApiClient(MagicMock())
                client._client = MagicMock()
                client._client.update_environment = MagicMock(return_value={})
                client.update_environment(*call.args, **call.kwargs)

                body = client._client.update_environment.call_args.kwargs
                self.assertEqual(
                    body['NetworkConfig'][wire_field], _CONNECTOR_ARN
                )
                self.assertEqual(body['AppName'], 'my-app')
                self.assertEqual(body['EnvironmentName'], 'production')


# ---------------------------------------------------------------------------
# Call sequence: one pre-attach fetch, no post-attach fetch
# ---------------------------------------------------------------------------


class TestCallSequence(unittest.TestCase):
    """Exactly one ``GetNetworkConnector``, before the write.

    Ordering the single resolution call ahead of ``UpdateEnvironment``, and
    reusing its response for the routing summary, removes the "attach
    succeeded but the summary fetch failed" state entirely: there is no
    post-attach fetch that can fail. The other end -- a
    resolved response with no ARN must fail before any write, since an
    empty value on the connector field means *remove*.
    """

    _SERVICE_METHODS = (
        'get_network_connector',
        'update_environment',
        'get_environment',
        'create_network_connector',
        'update_network_connector',
        'delete_network_connector',
        'list_network_connectors',
        'get_environments_for_network_connector',
    )

    def _service_call_names(self, mock_api_cls):
        """The service methods invoked on the client, in call order."""
        return [
            call[0]
            for call in mock_api_cls.return_value.mock_calls
            if call[0] in self._SERVICE_METHODS
        ]

    def _stage_sets(self):
        return (
            None,
            [Stage.BUILD.value],
            [Stage.RUNTIME.value],
            [Stage.RUNTIME.value, Stage.BUILD.value],
        )

    def test_exactly_two_service_calls_resolve_then_write(self):
        # True for every stage set, including the single-stage
        # ones: narrowing the write does not add or drop a call.
        for stage in self._stage_sets():
            with self.subTest(stage=stage):
                cmd = _make_command()
                rc, _, stderr, mock_api_cls = _run(
                    cmd, parsed_args=_make_parsed_args(stage=stage)
                )
                self.assertEqual(rc, 0)
                self.assertEqual(stderr, '')
                self.assertEqual(
                    self._service_call_names(mock_api_cls),
                    ['get_network_connector', 'update_environment'],
                )

    def test_the_resolution_call_happens_exactly_once(self):
        for stage in self._stage_sets():
            with self.subTest(stage=stage):
                cmd = _make_command()
                rc, _, _, mock_api_cls = _run(
                    cmd, parsed_args=_make_parsed_args(stage=stage)
                )
                self.assertEqual(rc, 0)
                mock_api_cls.return_value.get_network_connector.assert_called_once_with(
                    'my-connector'
                )

    def test_no_post_update_fetch_follows_the_write(self):
        # The summary comes from the pre-attach fetch, so
        # the write is the LAST service call the command makes.
        cmd = _make_command()
        rc, stdout, _, mock_api_cls = _run(cmd)
        self.assertEqual(rc, 0)
        names = self._service_call_names(mock_api_cls)
        self.assertEqual(names[-1], 'update_environment')
        self.assertEqual(names.count('get_network_connector'), 1)
        # The summary was still rendered from that single fetch.
        self.assertIn('subnet-0abc1234', stdout)

    def test_no_arn_in_the_resolved_response_skips_the_write(self):
        # Fail RC 1 naming the connector, with no write, on
        # every stage set. An empty value would read as "remove".
        for stage in self._stage_sets():
            with self.subTest(stage=stage):
                cmd = _make_command()
                rc, stdout, stderr, mock_api_cls = _run(
                    cmd,
                    parsed_args=_make_parsed_args(stage=stage),
                    get_result={'NetworkConnectorName': 'my-connector'},
                )
                self.assertEqual(rc, GENERAL_ERROR_RC)
                self.assertEqual(stdout, '')
                self.assertIn('my-connector', stderr)
                self.assertIn('did not return a connector ARN', stderr)
                # The write was skipped, so say so rather than leaving
                # the caller to guess whether the env was touched.
                self.assertIn('nothing was changed', stderr)
                # And give a next step, since the caller cannot act on
                # "the service did not return an ARN" by itself.
                self.assertIn(
                    "Hint: Run 'aws amplifygen3 network get --name "
                    "my-connector'",
                    stderr,
                )
                self.assertEqual(
                    self._service_call_names(mock_api_cls),
                    ['get_network_connector'],
                )

    def test_empty_resolved_response_also_skips_the_write(self):
        # A None / empty response is the same case: no ARN.
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(cmd, get_result=None)
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')
        self.assertIn('did not return a connector ARN', stderr)
        mock_api_cls.return_value.update_environment.assert_not_called()


# ---------------------------------------------------------------------------
# Routing summary + next-deploy note
# ---------------------------------------------------------------------------


class TestRoutingSummary(unittest.TestCase):
    """Print the connector's subnets / SGs on success."""

    def setUp(self):
        cmd = _make_command()
        self.rc, self.stdout, self.stderr, _ = _run(cmd)

    def test_success_line_names_connector_env_and_app(self):
        self.assertEqual(self.rc, 0)
        self.assertIn('my-connector', self.stdout)
        self.assertIn('production', self.stdout)
        self.assertIn('my-app', self.stdout)

    def test_does_not_render_a_vpc_line(self):
        self.assertNotIn('VPC:', self.stdout)

    def test_renders_every_subnet(self):
        self.assertIn('Subnets:', self.stdout)
        self.assertIn('subnet-0abc1234', self.stdout)
        self.assertIn('subnet-0def5678', self.stdout)

    def test_renders_every_security_group(self):
        self.assertIn('Security groups:', self.stdout)
        self.assertIn('sg-0abc1234', self.stdout)
        self.assertIn('sg-0def5678', self.stdout)

    def test_next_deploy_note_is_printed(self):
        # The change is not retroactive and running
        # deployments are unaffected.
        self.assertIn('next deploy', self.stdout)
        self.assertIn('unaffected', self.stdout)

    def test_a_blank_line_sets_the_note_apart(self):
        lines = self.stdout.splitlines()
        note = next(i for i, line in enumerate(lines) if 'Note:' in line)
        self.assertEqual(lines[note - 1], '')

    def test_summary_is_not_written_to_stderr(self):
        self.assertEqual(self.stderr, '')

    def test_json_output_carries_both_arns_and_the_connector(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd, parsed_globals=_make_parsed_globals(output='json')
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        payload = json.loads(stdout)
        self.assertEqual(payload['app'], 'my-app')
        self.assertEqual(payload['env'], 'production')
        self.assertEqual(payload['buildNetworkConnectorArn'], _CONNECTOR_ARN)
        self.assertEqual(payload['computeNetworkConnectorArn'], _CONNECTOR_ARN)
        self.assertEqual(payload['appliesOn'], 'next-deploy')
        self.assertEqual(
            payload['connector']['SubnetIds'],
            ['subnet-0abc1234', 'subnet-0def5678'],
        )
        self.assertNotIn('ResponseMetadata', payload['connector'])

    def test_summary_is_suppressed_when_the_attach_fails(self):
        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd,
            update_side_effect=AmplifyError('BadRequestException: nope'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# Per-stage success output
# ---------------------------------------------------------------------------


class TestPerStageOutput(unittest.TestCase):
    """The report names exactly the stages the command wrote.

    Text: every attached stage on a single line, always ordered ``build``
    then ``runtime`` whatever order the flags were supplied in. JSON: a
    ``stages`` list in the same order plus an ``...Arn`` key for the
    requested stages **only**, so the payload records what was written
    rather than a value the command never wrote.

    Assertions use the ``Stage`` enum's tokens rather than re-hardcoding
    the spellings, so a token change cannot silently pass.
    """

    def _stage_lines(self, stdout):
        return [
            line
            for line in stdout.splitlines()
            if line.strip().startswith('Stages:')
        ]

    def _text_stages(self, stage=None):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd, parsed_args=_make_parsed_args(stage=stage)
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        lines = self._stage_lines(stdout)
        # A single line, so a reader sees the whole set at once.
        self.assertEqual(len(lines), 1)
        return [
            token.strip()
            for token in lines[0].split('Stages:', 1)[1].split(',')
        ]

    def _json_payload(self, stage=None):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(stage=stage),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        return json.loads(stdout)

    def test_text_default_names_both_stages_in_order(self):
        self.assertEqual(
            self._text_stages(),
            [Stage.BUILD.value, Stage.RUNTIME.value],
        )

    def test_text_orders_build_first_whatever_the_supply_order(self):
        for supplied in (
            [Stage.BUILD.value, Stage.RUNTIME.value],
            [Stage.RUNTIME.value, Stage.BUILD.value],
            [Stage.RUNTIME.value, Stage.BUILD.value, Stage.RUNTIME.value],
        ):
            with self.subTest(stage=supplied):
                self.assertEqual(
                    self._text_stages(stage=supplied),
                    [Stage.BUILD.value, Stage.RUNTIME.value],
                )

    def test_text_names_only_the_requested_stage(self):
        for stage in Stage:
            with self.subTest(stage=stage.value):
                self.assertEqual(
                    self._text_stages(stage=[stage.value]), [stage.value]
                )

    def test_json_default_lists_both_stages_and_both_arns(self):
        payload = self._json_payload()
        self.assertEqual(
            payload['stages'], [Stage.BUILD.value, Stage.RUNTIME.value]
        )
        self.assertEqual(payload['buildNetworkConnectorArn'], _CONNECTOR_ARN)
        self.assertEqual(payload['computeNetworkConnectorArn'], _CONNECTOR_ARN)

    def test_json_build_only_omits_the_compute_arn(self):
        payload = self._json_payload(stage=[Stage.BUILD.value])
        self.assertEqual(payload['stages'], [Stage.BUILD.value])
        self.assertEqual(payload['buildNetworkConnectorArn'], _CONNECTOR_ARN)
        self.assertNotIn('computeNetworkConnectorArn', payload)

    def test_json_runtime_only_omits_the_build_arn(self):
        payload = self._json_payload(stage=[Stage.RUNTIME.value])
        self.assertEqual(payload['stages'], [Stage.RUNTIME.value])
        self.assertEqual(payload['computeNetworkConnectorArn'], _CONNECTOR_ARN)
        self.assertNotIn('buildNetworkConnectorArn', payload)

    def test_json_stages_are_deduplicated_and_ordered(self):
        payload = self._json_payload(
            stage=[
                f'  {Stage.RUNTIME.value} ',
                Stage.BUILD.value,
                Stage.RUNTIME.value,
            ]
        )
        self.assertEqual(
            payload['stages'], [Stage.BUILD.value, Stage.RUNTIME.value]
        )

    def test_json_stage_tokens_are_the_user_facing_spelling(self):
        # No wire spelling leaks into output, so a token from
        # the payload can be fed straight back to --stage.
        payload = self._json_payload()
        self.assertEqual(payload['stages'], ['build', 'runtime'])


# ---------------------------------------------------------------------------
# Connector not found / unusable
# ---------------------------------------------------------------------------


class TestConnectorNotFound(unittest.TestCase):
    """A bad connector fails at RC 1 and attaches nothing."""

    def test_not_found_returns_rc1_and_skips_the_update(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            get_side_effect=AmplifyResourceNotFoundError(
                "Network connector 'my-connector' not found."
            ),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertEqual(stdout, '')
        self.assertIn('my-connector', stderr)
        self.assertIn('not found', stderr)
        mock_api_cls.return_value.update_environment.assert_not_called()

    def test_not_found_message_states_nothing_was_attached(self):
        cmd = _make_command()
        _, _, stderr, _ = _run(
            cmd,
            get_side_effect=AmplifyResourceNotFoundError('not found'),
        )
        self.assertIn('Nothing was attached', stderr)
        self.assertIn('production', stderr)

    def test_unusable_connector_reason_is_preserved(self):
        # A BadRequestException (e.g. the connector is FAILED / deleting)
        # keeps the service reason and gains locating context.
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            get_side_effect=AmplifyError(
                'BadRequestException: connector is not usable'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')
        self.assertIn('connector is not usable', stderr)
        self.assertIn('my-connector', stderr)
        mock_api_cls.return_value.update_environment.assert_not_called()

    def test_connector_failure_leaves_the_environment_untouched(self):
        # Nothing partial: the environment is never contacted when the
        # connector cannot be resolved.
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(
            cmd, get_side_effect=AmplifyError('throttled')
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        api = mock_api_cls.return_value
        api.update_environment.assert_not_called()
        api.get_environment.assert_not_called()

    def test_a_classified_failure_keeps_its_code_through_the_rewording(self):
        # The handler adds locating context to the message and keeps the
        # code the API layer assigned (248 for a conflict, not 255).
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            get_side_effect=AmplifyResourceConflictError(
                'The connector is being deleted.'
            ),
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertEqual(stdout, '')
        # Both the resolved reason and the added context survive.
        self.assertIn('The connector is being deleted.', stderr)
        self.assertIn('my-connector', stderr)

    def test_the_wire_envelope_survives_the_rewording(self):
        # request_id and wire_code are what make a failure correlatable
        # service-side; rebuilding the exception dropped them.
        cmd = _make_command()
        original = AmplifyResourceConflictError(
            'in use',
            request_id='req-42',
            wire_code='ResourceConflictException',
            status=409,
        )
        captured = {}

        def _capture(error, *args, **kwargs):
            captured['error'] = error

        with patch(
            'awscli.customizations.amplifygen3.base.write_amplify_error',
            side_effect=_capture,
        ):
            _run(cmd, get_side_effect=original)

        surfaced = captured['error']
        self.assertEqual(surfaced.request_id, 'req-42')
        self.assertEqual(surfaced.wire_code, 'ResourceConflictException')
        self.assertEqual(surfaced.status, 409)
        self.assertIsInstance(surfaced, AmplifyResourceConflictError)


# ---------------------------------------------------------------------------
# Environment / app not found
# ---------------------------------------------------------------------------


class TestEnvironmentNotFound(unittest.TestCase):
    """An UpdateEnvironment 404 surfaces at RC 1."""

    def setUp(self):
        cmd = _make_command()
        self.rc, self.stdout, self.stderr, self.mock_api_cls = _run(
            cmd,
            update_side_effect=AmplifyResourceNotFoundError(
                'Not found: environment.'
            ),
        )

    def test_returns_rc1_with_nothing_on_stdout(self):
        self.assertEqual(self.rc, SERVICE_NOT_FOUND_RC)
        self.assertEqual(self.stdout, '')

    def test_message_names_the_environment_and_app(self):
        # The connector already resolved, so a 404 here is about the
        # environment / app -- the message must say so rather than
        # repeating the ambiguous service reason.
        self.assertIn('production', self.stderr)
        self.assertIn('my-app', self.stderr)
        self.assertIn('not found', self.stderr.lower())

    def test_message_points_at_the_app_resolution_overrides(self):
        self.assertIn('--app', self.stderr)
        self.assertIn('--config', self.stderr)

    def test_service_reason_is_preserved(self):
        self.assertIn('Not found: environment.', self.stderr)

    def test_the_resolution_call_still_happened_once(self):
        self.mock_api_cls.return_value.get_network_connector.assert_called_once_with(
            'my-connector'
        )

    def test_other_update_failures_also_surface_rc1(self):
        # Quota / auth / throttling take the same path.
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            update_side_effect=AmplifyError('Authentication failed: expired'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')
        self.assertIn('Authentication failed', stderr)

    def test_app_resolution_failure_surfaces_rc1(self):
        cmd = _make_command()
        with patch(
            f'{_MODULE}._resolve_app_or_exit',
            side_effect=ConfigError('Could not determine the app name.'),
        ):
            rc, stdout, stderr, mock_api_cls = _run(cmd, resolve_app=False)
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(stdout, '')
        self.assertIn('Could not determine the app name.', stderr)
        mock_api_cls.return_value.update_environment.assert_not_called()


# ---------------------------------------------------------------------------
# amplify.jsonc is untouched
# ---------------------------------------------------------------------------


class TestConfigUntouched(unittest.TestCase):
    """The attachment is server-side; no app config write."""

    def test_amplify_jsonc_unchanged_after_connect(self):
        original = '{\n  "name": "my-app"\n}\n'
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = os.path.join(tmpdir, 'amplify.jsonc')
            with open(config_path, 'w', encoding='utf-8') as f:
                f.write(original)
            try:
                os.chdir(tmpdir)
                cmd = _make_command()
                # Real app resolution: reads amplify.jsonc, never writes.
                rc, _, _, mock_api_cls = _run(cmd, resolve_app=False)
            finally:
                os.chdir(cwd)

            self.assertEqual(rc, 0)
            args = mock_api_cls.return_value.update_environment.call_args.args
            self.assertEqual(args, ('my-app', 'production'))
            with open(config_path, encoding='utf-8') as f:
                self.assertEqual(f.read(), original)


# ---------------------------------------------------------------------------
# Omission vs '' and the default request
# ---------------------------------------------------------------------------

# The ``UpdateEnvironment`` wire field each stage's ARN is written to.
# Spelled out here rather than derived from the command module so the suite
# independently pins the field names an absence assertion is about.
_STAGE_WIRE_FIELDS = {
    Stage.BUILD: 'BuildNetworkConnectorArn',
    Stage.RUNTIME: 'ComputeNetworkConnectorArn',
}

# The request body with no ``--stage``: both connector fields set to the
# resolved ARN, and nothing else beyond the two targets.
_LEGACY_BOTH_STAGE_BODY = {
    'AppName': 'my-app',
    'EnvironmentName': 'production',
    'NetworkConfig': {
        'BuildNetworkConnectorArn': _CONNECTOR_ARN,
        'ComputeNetworkConnectorArn': _CONNECTOR_ARN,
    },
}


def _other_stage(stage):
    """Return the stage that is not ``stage``."""
    return next(other for other in Stage if other is not stage)


def _client_param_default(param):
    """Return ``AmplifyApiClient.update_environment``'s default for ``param``.

    A param the command leaves out falls back to this default, so the
    default is what decides whether an unrequested stage's field is
    *omitted* or *removed*. Read from the real signature so the guard
    tracks the client contract instead of restating it.
    """
    return (
        inspect.signature(AmplifyApiClient.update_environment)
        .parameters[param]
        .default
    )


class TestUnrequestedStageIsOmittedNotCleared(unittest.TestCase):
    """The stage the caller did not name is **absent** from the body.

    ``OptionalNetworkConnectorArn`` has three cases: omit leaves the
    assignment unchanged, an ARN assigns, and ``''`` **removes**. So a
    per-stage attach must leave the unrequested stage's param at the
    client's ``UNSET`` default and drop its wire field entirely; sending
    ``''`` there would silently detach a stage the caller never named.

    This is why the assertions below are about *field absence* rather than
    a value: an assertion that the other field equals ``''`` passes on the
    data-destroying implementation. The absence is checked twice -- on the
    kwargs the command recorded, and on the serialized request body the
    real request builder produces from them -- because only the second
    proves ``UNSET`` actually drops the wire key.
    """

    def _recorded_call(self, stage=None):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls = _run(
            cmd, parsed_args=_make_parsed_args(stage=stage)
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api = mock_api_cls.return_value
        api.update_environment.assert_called_once()
        return api.update_environment.call_args

    def _request_body(self, stage=None):
        """Serialize the recorded call through the real request builder.

        Replaying the command's exact call through an ``AmplifyApiClient``
        with only the botocore client mocked turns "the param was left
        out" into the assertion that matters: the wire key is not in the
        request body.
        """
        call = self._recorded_call(stage=stage)
        client = AmplifyApiClient(MagicMock())
        client._client = MagicMock()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(*call.args, **call.kwargs)
        return client._client.update_environment.call_args.kwargs

    def test_unrequested_stage_param_is_not_passed_at_all(self):
        for stage in Stage:
            with self.subTest(requested=stage.value):
                kwargs = self._recorded_call(stage=[stage.value]).kwargs
                self.assertNotIn(_other_stage(stage).wire_param, kwargs)

    def test_unrequested_stage_param_falls_back_to_unset_not_empty(self):
        # The absent param takes the client's declared default, and that
        # default must be the omit sentinel -- never '' (remove).
        for stage in Stage:
            with self.subTest(requested=stage.value):
                other = _other_stage(stage)
                kwargs = self._recorded_call(stage=[stage.value]).kwargs
                effective = kwargs.get(
                    other.wire_param, _client_param_default(other.wire_param)
                )
                self.assertIs(effective, UNSET)
                self.assertNotEqual(effective, '')

    def test_single_stage_body_omits_the_other_stages_wire_field(self):
        # The key assertion: ABSENT, not ''.
        for stage in Stage:
            with self.subTest(requested=stage.value):
                other_field = _STAGE_WIRE_FIELDS[_other_stage(stage)]
                body = self._request_body(stage=[stage.value])
                self.assertNotIn(other_field, body.get('NetworkConfig', {}))
                self.assertEqual(
                    body['NetworkConfig'][_STAGE_WIRE_FIELDS[stage]],
                    _CONNECTOR_ARN,
                )

    def test_single_stage_body_carries_exactly_the_requested_stage(self):
        # Exact key set, so a field creeping back in (as '' or anything
        # else) fails here rather than passing a laxer per-key check.
        for stage in Stage:
            with self.subTest(requested=stage.value):
                body = self._request_body(stage=[stage.value])
                self.assertEqual(
                    body,
                    {
                        'AppName': 'my-app',
                        'EnvironmentName': 'production',
                        'NetworkConfig': {
                            _STAGE_WIRE_FIELDS[stage]: _CONNECTOR_ARN,
                        },
                    },
                )

    def test_no_connector_field_is_ever_sent_empty_on_a_per_stage_attach(self):
        # '' on either connector field means remove; attach never removes.
        for stage in Stage:
            with self.subTest(requested=stage.value):
                body = self._request_body(stage=[stage.value])
                self.assertNotIn('', body.get('NetworkConfig', {}).values())


class TestDefaultPathBackwardCompatibility(unittest.TestCase):
    """No ``--stage`` still writes both fields, unchanged.

    Scripts call ``connect`` without ``--stage``, so the default path's
    request body is pinned byte for byte.
    """

    def _request_body(self, stage=None):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls = _run(
            cmd, parsed_args=_make_parsed_args(stage=stage)
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        call = mock_api_cls.return_value.update_environment.call_args

        client = AmplifyApiClient(MagicMock())
        client._client = MagicMock()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(*call.args, **call.kwargs)
        return client._client.update_environment.call_args.kwargs

    def test_default_body_matches_the_pre_stage_both_fields_body(self):
        self.assertEqual(self._request_body(), _LEGACY_BOTH_STAGE_BODY)

    def test_naming_both_stages_reproduces_the_default_body(self):
        # And every unordered / duplicated / padded
        # spelling of "both" is the same request as the default one.
        for supplied in (
            [Stage.BUILD.value, Stage.RUNTIME.value],
            [Stage.RUNTIME.value, Stage.BUILD.value],
            [Stage.BUILD.value, Stage.BUILD.value, Stage.RUNTIME.value],
            [f' {Stage.RUNTIME.value} ', f'\t{Stage.BUILD.value}'],
        ):
            with self.subTest(stage=supplied):
                self.assertEqual(
                    self._request_body(stage=supplied),
                    _LEGACY_BOTH_STAGE_BODY,
                )


class TestInvalidStageCostsZeroApiCalls(unittest.TestCase):
    """A rejected token fails before any round-trip.

    Asserting the mocked client was never *constructed* (let alone
    called) is what proves the validation precedes
    ``GetNetworkConnector``: nothing was resolved, so nothing could have
    been attached.
    """

    def _reject(self, stage):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd, parsed_args=_make_parsed_args(stage=stage)
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(stdout, '')
        return stderr, mock_api_cls

    def test_invalid_token_makes_no_service_call(self):
        stderr, mock_api_cls = self._reject(['bogus'])
        self.assertIn('bogus', stderr)
        mock_api_cls.assert_not_called()
        self.assertEqual(mock_api_cls.return_value.mock_calls, [])

    def test_case_only_mismatch_makes_no_service_call(self):
        # Matching is case-sensitive, so 'BUILD' is rejected --
        # and rejected before the connector is resolved.
        stderr, mock_api_cls = self._reject([Stage.BUILD.value.upper()])
        self.assertIn(Stage.BUILD.value.upper(), stderr)
        self.assertEqual(mock_api_cls.return_value.mock_calls, [])

    def test_one_invalid_token_beside_a_valid_one_still_attaches_nothing(self):
        # A partially valid list must not attach the valid half.
        stderr, mock_api_cls = self._reject([Stage.BUILD.value, 'bogus'])
        self.assertIn('bogus', stderr)
        api = mock_api_cls.return_value
        api.get_network_connector.assert_not_called()
        api.update_environment.assert_not_called()
        self.assertEqual(api.mock_calls, [])


class TestHumanLayout(unittest.TestCase):
    """The connector is a section of its own, a blank line below the
    result (fnf 11/16: "Include a space between the connector sections")."""

    def test_a_blank_line_separates_the_connector(self):
        rc, stdout, _, _ = _run(_make_command())
        self.assertEqual(rc, 0)
        lines = stdout.splitlines()
        self.assertTrue(lines[1].startswith('  Stages: '), lines)
        self.assertEqual(lines[2], '')
        self.assertTrue(lines[3].startswith('Connector: '), lines)


if __name__ == '__main__':
    unittest.main()
