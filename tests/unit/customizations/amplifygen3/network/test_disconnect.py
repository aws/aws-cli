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
"""Unit tests for ``NetworkDisconnectCommand`` (``aws amplifygen3 network
disconnect``) -- argument surface, ``UpdateEnvironment`` orchestration,
the idempotent no-op, and error surfacing.

**``UpdateEnvironment`` orchestration**:

* Detach -- the connector param of **every requested** stage is sent as
  ``''`` (the service's "remove" semantics; omitting a param would mean "leave
  unchanged"), which clears that stage's ``BuildNetworkConnectorArn`` /
  ``ComputeNetworkConnectorArn`` on the wire.
  With no ``--stage`` both stages are requested, so the default
  invocation clears the pair.
* Pre-check -- ``get_environment`` runs on **every** invocation, before
  the write, and judges each requested stage on **its own** field: absent
  / ``None`` / ``''`` / whitespace-only is clear. When
  **every** requested stage is already clear the command prints a no-op
  and returns RC 0 **without** calling ``update_environment``.
* Mixed attachment -- one requested stage attached and one already clear
  still produces a single write sending ``''`` for both, but only the
  pre-check-attached stage is reported as cleared.
* Success output -- confirmation naming the stages cleared and the
  requested stages that were already clear, plus the next-deploy
  revert-to-public-egress note; ``--output json`` carries ``stages`` /
  ``detachedStages`` (``build`` before ``runtime``), the ``''`` value of
  each **requested** stage only, and ``detached`` on every RC 0 path.

**Error surfacing**: a
``ResourceNotFoundException`` from either service call -- the
``GetEnvironment`` pre-check or the ``UpdateEnvironment`` write -- means
the resolved app or the named environment does not exist, so the
command surfaces it at RC 1 with a message naming both plus the
``--app`` / ``--config`` overrides. ``disconnect`` resolves no
connector name, so a 404 has no other possible subject. Non-404 service
failures take the same RC 1 path with the service reason preserved. A pre-check
failure never reaches the write, so no state changes; a write
failure after a successful pre-check exits RC 1 with every requested stage
exactly as the pre-check found it, because the write is the only
state-changing call. No path writes ``amplify.jsonc``.

**Argument surface**:

* Exactly four options, in order: ``env``, ``stage``, ``app``,
  ``config``.
* There is **no** ``--name``: an environment has at most one connector per
  deployment stage, so ``--env`` plus the requested stages identify what
  to remove.
* ``--stage`` is optional and repeatable over the closed token set
  ``{build, runtime}``; omitting it clears both stages.
* Short forms ``-e`` / ``-p`` / ``-c`` are aliases of the long forms and
  land on the same argparse dest, matching the other env-scoped amplify
  commands (``amplifygen3 network connect``, the ``amplifygen3 env`` leaves).
* ``--env`` is not required at the argparse layer, so a missing value can
  be prompted for or headless-rejected in
  ``_execute``; ``--app`` / ``--config`` are optional overrides.
* Help text states the no-``--name`` and next-deploy semantics and that
  ``amplify.jsonc`` is not modified.

The *field-absence* assertions for an unrequested stage -- that its param
is missing from the ``UpdateEnvironment`` request body rather than sent as
``''`` -- live in the omission-vs-remove checks at the end of
this module (``TestUnrequestedStageSurvivesTheDetach``,
``TestDefaultPathBackwardCompatibility``,
``TestInvalidStageCostsZeroApiCalls``), separate from the per-stage write
tests: an unrequested field asserted to equal ``''`` would pass while the
command detaches a stage the caller never named.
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
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.customizations.amplifygen3.network.disconnect import (
    NetworkDisconnectCommand,
)
from awscli.customizations.amplifygen3.network.utils import Stage

_MODULE = 'awscli.customizations.amplifygen3.network.disconnect'

_CONNECTOR_ARN = (
    'arn:aws:amplifygen3:us-west-2:123456789012:network-connector/my-connector'
)

# Sentinel to distinguish "use the default" from "pass this value".
_DEFAULT = object()

# Sentinel meaning "omit this stage's field from the GetEnvironment
# response entirely" -- distinct from ``None``, which is the field present
# but null. Both count as clear.
_ABSENT = object()

# The ``GetEnvironment`` **read** field each stage's attachment lives in.
# Spelled out here rather than imported from the command module so the
# suite independently pins the model field names; the token -> *write*
# param mapping is taken from the ``Stage`` enum (``wire_param``) so it
# cannot drift from its single source of truth.
_STAGE_READ_FIELDS = {
    Stage.BUILD: 'BuildNetworkConnectorArn',
    Stage.RUNTIME: 'ComputeNetworkConnectorArn',
}

# ``--output json`` key each stage's cleared connector field is reported
# under.
_STAGE_JSON_KEYS = {
    Stage.BUILD: 'buildNetworkConnectorArn',
    Stage.RUNTIME: 'computeNetworkConnectorArn',
}

# Text-output labels for the two reported stage lists.
_CLEARED_LABEL = 'Stages cleared'
_ALREADY_CLEAR_LABEL = 'Stages already clear'


def _make_command():
    return NetworkDisconnectCommand(MagicMock())


def _make_parsed_args(env='production', stage=None, app=None, config=None):
    args = MagicMock()
    args.env = env
    # argparse's append action leaves --stage as None when never supplied,
    # which _execute resolves to both stages.
    args.stage = stage
    args.app = app
    args.config = config
    return args


def _other(stage):
    """Return the stage that is not ``stage``."""
    return next(other for other in Stage if other is not stage)


def _environment(build=_ABSENT, runtime=_ABSENT):
    """A ``GetEnvironment`` response with the given per-stage field values.

    ``_ABSENT`` (the default) omits that stage's field entirely, the shape
    a never-attached environment comes back as. Any other value -- ``None``,
    ``''``, whitespace, or an ARN -- is written to the field verbatim so the
    per-stage clear/attached rule can be exercised directly.

    Both connector fields live under the environment's ``NetworkConfig``, so
    that is where they are written here.
    """
    network_config = {}
    for stage, value in ((Stage.BUILD, build), (Stage.RUNTIME, runtime)):
        if value is not _ABSENT:
            network_config[_STAGE_READ_FIELDS[stage]] = value
    response = {'EnvironmentName': 'production'}
    if network_config:
        response['NetworkConfig'] = network_config
    return response


def _environment_with_only(stage, arn=_CONNECTOR_ARN):
    """A response where only ``stage`` carries an attachment."""
    return _environment(
        build=arn if stage is Stage.BUILD else '',
        runtime=arn if stage is Stage.RUNTIME else '',
    )


def _stage_tokens(stdout, label):
    """Return the stage tokens the text output lists under ``label``."""
    prefix = f'{label}:'
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith(prefix):
            return [
                token.strip()
                for token in stripped[len(prefix) :].split(',')
                if token.strip()
            ]
    return []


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


def _attached_environment(arn=_CONNECTOR_ARN):
    """A ``GetEnvironment`` response for an environment with a connector.

    Both per-phase fields carry the same ARN, which is what ``connect``
    writes, so the pre-check finds an attachment and the update
    path runs.
    """
    return {
        'EnvironmentName': 'production',
        # Both connector fields live under NetworkConfig on the environment.
        'NetworkConfig': {
            'BuildNetworkConnectorArn': arn,
            'ComputeNetworkConnectorArn': arn,
        },
    }


def _run(
    cmd,
    parsed_args=None,
    parsed_globals=None,
    *,
    get_env_result=_DEFAULT,
    get_env_side_effect=None,
    update_side_effect=None,
    app='my-app',
    resolve_app=True,
):
    """Drive ``cmd._run_main`` with patched collaborators.

    Returns ``(rc, stdout_str, stderr_str, mock_api_cls)``.

    Patches applied (in the disconnect module namespace):
    * ``AmplifyApiClient`` -- the service client (``get_environment`` for the
      no-op pre-check, ``update_environment`` for the detach).
    * ``validate_aws_credentials`` -- no-op credential check.
    * ``_resolve_app_or_exit`` -- returns ``app`` (pass
      ``resolve_app=False`` to let the real resolution run, e.g. for
      the ``amplify.jsonc``-untouched test).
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
        if get_env_side_effect is not None:
            api.get_environment.side_effect = get_env_side_effect
        elif get_env_result is _DEFAULT:
            api.get_environment.return_value = _attached_environment()
        else:
            api.get_environment.return_value = get_env_result

        if update_side_effect is not None:
            api.update_environment.side_effect = update_side_effect
        else:
            api.update_environment.return_value = {
                'EnvironmentName': 'production',
            }

        stdout, stderr = io.StringIO(), io.StringIO()
        stack.enter_context(patch('sys.stdout', stdout))
        stack.enter_context(patch('sys.stderr', stderr))

        rc = cmd._run_main(parsed_args, parsed_globals)

    return rc, stdout.getvalue(), stderr.getvalue(), mock_api_cls


# ---------------------------------------------------------------------------
# Command identity
# ---------------------------------------------------------------------------


class TestCommandIdentity(unittest.TestCase):
    """The leaf is named ``disconnect`` and is an amplify base command."""

    def test_name_is_disconnect(self):
        self.assertEqual(NetworkDisconnectCommand.NAME, 'disconnect')

    def test_is_an_amplify_base_command(self):
        self.assertTrue(
            issubclass(NetworkDisconnectCommand, AmplifyBaseCommand)
        )

    def test_description_states_no_name_is_needed(self):
        # No --name flag; --env identifies the
        # attachment.
        self.assertIn(
            'no connector name is needed',
            NetworkDisconnectCommand.DESCRIPTION.lower(),
        )

    def test_description_states_next_deploy_semantics(self):
        # Reverts on the next deploy; running
        # deployments are unaffected.
        self.assertIn(
            'next deploy', NetworkDisconnectCommand.DESCRIPTION.lower()
        )

    def test_description_states_no_config_write(self):
        # The attachment is server-side; amplify.jsonc is not
        # modified.
        self.assertIn('amplify.jsonc', NetworkDisconnectCommand.DESCRIPTION)


# ---------------------------------------------------------------------------
# Arg-table structure
# ---------------------------------------------------------------------------


class TestArgTable(unittest.TestCase):
    """-e/--env and --stage, plus --app / --config."""

    def setUp(self):
        self.arg_table = _make_command().arg_table

    def test_declares_exactly_the_four_options_in_order(self):
        self.assertEqual(
            list(self.arg_table), ['env', 'stage', 'app', 'config']
        )

    def test_no_name_flag(self):
        # An environment has at most one connector per stage, so removal
        # needs no connector name.
        self.assertNotIn('name', self.arg_table)

    def test_short_aliases(self):
        # --stage has no short alias: it is a plain CustomArgument.
        expected = {'env': '-e', 'app': '-a', 'config': '-c'}
        actual = {
            key: arg._short_name
            for key, arg in self.arg_table.items()
            if hasattr(arg, '_short_name')
        }
        self.assertEqual(actual, expected)

    def test_stage_is_repeatable_and_optional(self):
        # Repeatable, the same append pattern connect uses;
        # Optional, defaulting to both stages (resolved in
        # _execute, not by argparse).
        self.assertEqual(self.arg_table['stage']._action, 'append')
        self.assertFalse(self.arg_table['stage'].required)

    def test_stage_has_no_argparse_choices(self):
        # Validation stays client-side so an
        # invalid token exits RC 1 (not argparse's RC 2), reports every
        # rejected value, and trims whitespace.
        self.assertFalse(self.arg_table['stage'].choices)

    def test_stage_help_documents_tokens_default_and_removal_target(self):
        # Accepted values, repeatable, --env plus the
        # requested stages identify what to remove, and omitting --stage
        # clears both stages.
        help_text = self.arg_table['stage'].documentation
        self.assertIn(str(Stage.BUILD), help_text)
        self.assertIn(str(Stage.RUNTIME), help_text)
        self.assertIn('Repeatable', help_text)
        self.assertIn('--env plus the requested stages', help_text)
        self.assertIn('both stages', help_text)

    def test_env_not_required_at_argparse_layer(self):
        # Resolved in _execute (prompt / headless fail-fast) so argparse
        # must not abort first.
        self.assertFalse(self.arg_table['env'].required)

    def test_app_and_config_are_optional(self):
        self.assertFalse(self.arg_table['app'].required)
        self.assertFalse(self.arg_table['config'].required)

    def test_no_watch_flag(self):
        # Detachment is not an async provisioning operation: it takes
        # effect on the next deploy, so there is nothing to poll.
        self.assertNotIn('watch', self.arg_table)

    def test_every_option_has_help_text(self):
        for key, arg in self.arg_table.items():
            self.assertTrue(arg.documentation, msg=f'{key} has no help text')

    def test_env_help_states_no_name_and_next_deploy(self):
        help_text = self.arg_table['env'].documentation.lower()
        self.assertIn('no connector name is needed', help_text)
        self.assertIn('deploy', help_text)

    def test_app_help_documents_resolution_order(self):
        # Resolved the same way as for connect:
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
            '--env',
            'production',
            '--app',
            'my-app',
            '--config',
            'custom/amplify.jsonc',
        )
        self.assertEqual(ns.env, 'production')
        self.assertEqual(ns.app, 'my-app')
        self.assertEqual(ns.config, 'custom/amplify.jsonc')

    def test_short_form(self):
        ns = self._parse(
            '-e',
            'production',
            '-a',
            'my-app',
            '-c',
            'custom/amplify.jsonc',
        )
        self.assertEqual(ns.env, 'production')
        self.assertEqual(ns.app, 'my-app')
        self.assertEqual(ns.config, 'custom/amplify.jsonc')

    def test_all_options_default_to_none_when_omitted(self):
        # Nothing is enforced by argparse: --env is resolved in _execute,
        # --stage resolves to both stages there, and --app /
        # --config fall back to the standard app resolution.
        ns = self._parse()
        self.assertIsNone(ns.env)
        self.assertIsNone(ns.stage)
        self.assertIsNone(ns.app)
        self.assertIsNone(ns.config)

    def test_stage_appends_each_occurrence(self):
        # repeatable: argparse collects the raw tokens and
        # _execute resolves them (no argparse-level validation).
        ns = self._parse(
            '--env',
            'production',
            '--stage',
            str(Stage.BUILD),
            '--stage',
            str(Stage.RUNTIME),
        )
        self.assertEqual(ns.stage, [str(Stage.BUILD), str(Stage.RUNTIME)])

    def test_mixed_long_and_short_forms(self):
        ns = self._parse('-e', 'preview', '--app', 'my-app')
        self.assertEqual(ns.env, 'preview')
        self.assertEqual(ns.app, 'my-app')

    def test_name_flag_is_rejected(self):
        parser = argparse.ArgumentParser()
        for arg in _make_command().arg_table.values():
            arg.add_to_parser(parser)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(['--name', 'my-connector'])


# ---------------------------------------------------------------------------
# Pre-check + UpdateEnvironment body
# ---------------------------------------------------------------------------


class TestUpdateEnvironmentBody(unittest.TestCase):
    """Both connector fields are cleared with ``''``."""

    def setUp(self):
        cmd = _make_command()
        self.rc, self.stdout, self.stderr, self.mock_api_cls = _run(cmd)
        self.api = self.mock_api_cls.return_value

    def test_exits_zero_with_clean_stderr(self):
        self.assertEqual(self.rc, 0)
        self.assertEqual(self.stderr, '')

    def test_precheck_reads_the_environment_once(self):
        # The read is what makes the no-op path honest.
        self.api.get_environment.assert_called_once_with(
            'my-app', 'production'
        )

    def test_update_environment_called_once_clearing_both_fields(self):
        self.api.update_environment.assert_called_once_with(
            'my-app',
            'production',
            build_network_connector_name='',
            compute_network_connector_name='',
        )

    def test_both_fields_are_empty_strings_not_omitted(self):
        # Omitting a field means "leave unchanged", so a detach
        # must send '' explicitly for both fields.
        kwargs = self.api.update_environment.call_args.kwargs
        self.assertIn('build_network_connector_name', kwargs)
        self.assertIn('compute_network_connector_name', kwargs)
        self.assertEqual(kwargs['build_network_connector_name'], '')
        self.assertEqual(kwargs['compute_network_connector_name'], '')

    def test_no_connector_name_is_resolved(self):
        # Removal needs no name -> ARN resolution, so disconnect
        # never calls GetNetworkConnector.
        self.api.get_network_connector.assert_not_called()

    def test_app_and_env_are_positional_targets(self):
        args = self.api.update_environment.call_args.args
        self.assertEqual(args, ('my-app', 'production'))

    def test_read_precedes_the_write(self):
        names = [
            call[0]
            for call in self.api.mock_calls
            if call[0] in ('get_environment', 'update_environment')
        ]
        self.assertEqual(names, ['get_environment', 'update_environment'])

    def test_connector_resource_is_not_touched(self):
        # The connector survives the detach and stays available for other
        # environments -- deletion is 'amplifygen3 network delete'.
        self.api.delete_network_connector.assert_not_called()
        self.api.update_network_connector.assert_not_called()

    def test_empty_strings_reach_the_arn_wire_fields(self):
        """The recorded params serialize to empty ``...Arn`` values.

        The command layer speaks the request builder's ``..._name`` param
        names; replaying the exact recorded call through a real
        ``AmplifyApiClient`` (botocore client mocked) closes the loop from
        ``--env`` to the ``BuildNetworkConnectorArn`` /
        ``ComputeNetworkConnectorArn`` remove semantics.
        """
        args = self.api.update_environment.call_args.args
        kwargs = self.api.update_environment.call_args.kwargs

        client = AmplifyApiClient(MagicMock())
        client._client = MagicMock()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(*args, **kwargs)

        body = client._client.update_environment.call_args.kwargs
        self.assertEqual(body['NetworkConfig']['BuildNetworkConnectorArn'], '')
        self.assertEqual(
            body['NetworkConfig']['ComputeNetworkConnectorArn'], ''
        )
        self.assertEqual(body['AppName'], 'my-app')
        self.assertEqual(body['EnvironmentName'], 'production')

    def test_app_override_is_used_for_both_calls(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(app='other-app'),
            app='other-app',
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.get_environment.assert_called_once_with('other-app', 'production')
        self.assertEqual(
            api.update_environment.call_args.args, ('other-app', 'production')
        )


# ---------------------------------------------------------------------------
# Partial attachment still clears both fields
# ---------------------------------------------------------------------------


class TestPartialAttachment(unittest.TestCase):
    """On the default path one attached stage is enough to write.

    Both stages are requested when ``--stage`` is absent, so a
    single attached stage makes the write worthwhile and every requested
    stage's field is sent ``''``. Treating a half-attached
    environment as "not attached" would leave a live connector in place
    while reporting success. Which stages the report then *counts* as
    cleared is asserted in :class:`TestMixedAttachment`.
    """

    def _detach(self, environment):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd, get_env_result=environment
        )
        return rc, stdout, stderr, mock_api_cls.return_value

    def test_build_only_attachment_is_cleared(self):
        rc, stdout, stderr, api = self._detach(
            {
                'EnvironmentName': 'production',
                'NetworkConfig': {
                    'BuildNetworkConnectorArn': _CONNECTOR_ARN,
                    'ComputeNetworkConnectorArn': '',
                },
            }
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api.update_environment.assert_called_once_with(
            'my-app',
            'production',
            build_network_connector_name='',
            compute_network_connector_name='',
        )
        self.assertIn('Detached', stdout)

    def test_compute_only_attachment_is_cleared(self):
        rc, stdout, stderr, api = self._detach(
            {
                'EnvironmentName': 'production',
                'NetworkConfig': {
                    'ComputeNetworkConnectorArn': _CONNECTOR_ARN,
                },
            }
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api.update_environment.assert_called_once_with(
            'my-app',
            'production',
            build_network_connector_name='',
            compute_network_connector_name='',
        )
        self.assertIn('Detached', stdout)


# ---------------------------------------------------------------------------
# Idempotent no-op when already unattached
# ---------------------------------------------------------------------------


class TestIdempotentNoOp(unittest.TestCase):
    """already-public egress succeeds without an update."""

    def setUp(self):
        cmd = _make_command()
        self.rc, self.stdout, self.stderr, self.mock_api_cls = _run(
            cmd,
            get_env_result={
                'EnvironmentName': 'production',
                'NetworkConfig': {
                    'BuildNetworkConnectorArn': '',
                    'ComputeNetworkConnectorArn': '',
                },
            },
        )
        self.api = self.mock_api_cls.return_value

    def test_returns_rc0_with_clean_stderr(self):
        self.assertEqual(self.rc, 0)
        self.assertEqual(self.stderr, '')

    def test_no_update_call_is_made(self):
        # The distinguishing behavior: an environment with nothing attached
        # is not written to at all.
        self.api.update_environment.assert_not_called()

    def test_the_precheck_read_still_happened(self):
        self.api.get_environment.assert_called_once_with(
            'my-app', 'production'
        )

    def test_message_says_nothing_to_do_rather_than_claiming_a_detach(self):
        self.assertIn('no network connector attached', self.stdout)
        self.assertIn('nothing to do', self.stdout)
        self.assertIn('production', self.stdout)
        self.assertIn('my-app', self.stdout)

    def test_no_op_does_not_print_the_next_deploy_note(self):
        # Nothing changed, so there is nothing to apply on the next deploy.
        self.assertNotIn('next deploy', self.stdout)

    def test_unset_fields_are_treated_as_unattached(self):
        # GetEnvironment omits the fields entirely for a never-attached
        # environment.
        for environment in (
            {'EnvironmentName': 'production'},
            {},
            None,
            {
                'NetworkConfig': {
                    'BuildNetworkConnectorArn': None,
                    'ComputeNetworkConnectorArn': None,
                },
            },
            {
                'NetworkConfig': {
                    'BuildNetworkConnectorArn': '   ',
                    'ComputeNetworkConnectorArn': '',
                },
            },
        ):
            with self.subTest(environment=environment):
                cmd = _make_command()
                rc, stdout, stderr, mock_api_cls = _run(
                    cmd, get_env_result=environment
                )
                self.assertEqual(rc, 0)
                self.assertEqual(stderr, '')
                self.assertIn('nothing to do', stdout)
                mock_api_cls.return_value.update_environment.assert_not_called()

    def test_repeating_a_detach_is_a_no_op(self):
        # Idempotency end to end: the first call clears the attachment, and
        # a second call against the now-empty environment does not update.
        cmd = _make_command()
        rc, stdout, _, first = _run(cmd)
        self.assertEqual(rc, 0)
        first.return_value.update_environment.assert_called_once()
        self.assertIn('Detached', stdout)

        cmd = _make_command()
        rc, stdout, _, second = _run(
            cmd,
            get_env_result={
                'NetworkConfig': {
                    'BuildNetworkConnectorArn': '',
                    'ComputeNetworkConnectorArn': '',
                },
            },
        )
        self.assertEqual(rc, 0)
        self.assertIn('nothing to do', stdout)
        second.return_value.update_environment.assert_not_called()

    def test_json_output_marks_the_no_op(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            parsed_globals=_make_parsed_globals(output='json'),
            get_env_result={
                'NetworkConfig': {
                    'BuildNetworkConnectorArn': '',
                    'ComputeNetworkConnectorArn': '',
                },
            },
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        payload = json.loads(stdout)
        self.assertFalse(payload['detached'])
        self.assertEqual(payload['reason'], 'NotAttached')
        self.assertNotIn('appliesOn', payload)
        mock_api_cls.return_value.update_environment.assert_not_called()


# ---------------------------------------------------------------------------
# Success output + next-deploy revert note
# ---------------------------------------------------------------------------


class TestDetachOutput(unittest.TestCase):
    """Confirm the detach and state when it takes effect."""

    def setUp(self):
        cmd = _make_command()
        self.rc, self.stdout, self.stderr, _ = _run(cmd)

    def test_success_line_names_the_env_and_app(self):
        self.assertEqual(self.rc, 0)
        self.assertIn('Detached', self.stdout)
        self.assertIn('production', self.stdout)
        self.assertIn('my-app', self.stdout)

    def test_next_deploy_revert_to_public_egress_note_is_printed(self):
        # Not retroactive; running deployments keep
        # their current configuration.
        self.assertIn('next deploy', self.stdout)
        self.assertIn('public internet egress', self.stdout)
        self.assertIn('unaffected', self.stdout)

    def test_a_blank_line_sets_the_note_apart(self):
        lines = self.stdout.splitlines()
        note = next(i for i, line in enumerate(lines) if 'Note:' in line)
        self.assertEqual(lines[note - 1], '')

    def test_output_states_the_connector_was_not_deleted(self):
        self.assertIn('not deleted', self.stdout)
        self.assertIn('amplifygen3 network delete', self.stdout)

    def test_nothing_is_written_to_stderr(self):
        self.assertEqual(self.stderr, '')

    def test_json_output_carries_the_cleared_fields(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd, parsed_globals=_make_parsed_globals(output='json')
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        payload = json.loads(stdout)
        self.assertEqual(payload['app'], 'my-app')
        self.assertEqual(payload['env'], 'production')
        self.assertEqual(payload['buildNetworkConnectorArn'], '')
        self.assertEqual(payload['computeNetworkConnectorArn'], '')
        self.assertTrue(payload['detached'])
        self.assertEqual(payload['appliesOn'], 'next-deploy')


# ---------------------------------------------------------------------------
# Mandatory per-invocation pre-check
# ---------------------------------------------------------------------------

# Every stage set the pre-check must behave identically for: the default
# (absent --stage -> both stages), each single stage, and both
# named explicitly in reverse order.
_STAGE_SETS = (
    None,
    [Stage.BUILD.value],
    [Stage.RUNTIME.value],
    [Stage.RUNTIME.value, Stage.BUILD.value],
)


def _detach(stage=None, environment=_DEFAULT, **kwargs):
    """Run one ``disconnect`` with ``stage`` requested against ``environment``.

    Returns ``(rc, stdout, stderr, api)`` -- the mock service client itself
    rather than its class, since every per-stage assertion is about the
    calls made on it.
    """
    rc, stdout, stderr, mock_api_cls = _run(
        _make_command(),
        parsed_args=_make_parsed_args(stage=stage),
        get_env_result=environment,
        **kwargs,
    )
    return rc, stdout, stderr, mock_api_cls.return_value


class TestPerStagePrecheck(unittest.TestCase):
    """``GetEnvironment`` runs on **every** invocation.

    Narrowing the write with ``--stage`` must not skip the read: the
    pre-check is what lets the command report which requested stages it
    actually cleared instead of claiming a detach it did not perform. The
    other half: a failed pre-check never reaches the write, so nothing can
    change.
    """

    def test_precheck_runs_once_for_every_stage_set(self):
        for stage in _STAGE_SETS:
            with self.subTest(stage=stage):
                rc, _, stderr, api = _detach(stage=stage)
                self.assertEqual(rc, 0)
                self.assertEqual(stderr, '')
                api.get_environment.assert_called_once_with(
                    'my-app', 'production'
                )

    def test_precheck_precedes_the_write_for_every_stage_set(self):
        for stage in _STAGE_SETS:
            with self.subTest(stage=stage):
                _, _, _, api = _detach(stage=stage)
                names = [
                    call[0]
                    for call in api.mock_calls
                    if call[0] in ('get_environment', 'update_environment')
                ]
                self.assertEqual(
                    names, ['get_environment', 'update_environment']
                )

    def test_precheck_failure_never_reaches_the_write(self):
        # True for a single-stage request too: the read is the
        # only thing that ran, so no environment state changed.
        for stage in _STAGE_SETS:
            with self.subTest(stage=stage):
                rc, stdout, stderr, api = _detach(
                    stage=stage,
                    get_env_side_effect=AmplifyError('InternalServerError'),
                )
                self.assertEqual(rc, GENERAL_ERROR_RC)
                self.assertEqual(stdout, '')
                self.assertIn('InternalServerError', stderr)
                api.update_environment.assert_not_called()


# ---------------------------------------------------------------------------
# Per-stage write
# ---------------------------------------------------------------------------


class TestPerStageWrite(unittest.TestCase):
    """``--stage`` narrows the removal to the stage(s) the caller named.

    Each stage's connector param comes from the ``Stage`` enum
    (``wire_param``) rather than being re-spelled here, so the token ->
    param mapping cannot drift from its single source of truth in
    ``network/utils.py``.

    Every **requested** stage is sent ``''`` -- the service's remove semantics
    -- including one the pre-check found already clear, which keeps
    the detach to a single call. Whether the *unrequested*
    stage's field is absent rather than ``''`` is asserted by the
    omission-vs-remove checks at the end of this module.
    """

    def _update_call(self, stage=None, environment=_DEFAULT):
        rc, _, stderr, api = _detach(stage=stage, environment=environment)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api.update_environment.assert_called_once()
        return api.update_environment.call_args

    def test_each_stage_clears_its_own_wire_param(self):
        # Build -> build_network_connector_name,
        # runtime -> compute_network_connector_name.
        for stage in Stage:
            with self.subTest(stage=stage.value):
                kwargs = self._update_call(stage=[stage.value]).kwargs
                self.assertEqual(kwargs[stage.wire_param], '')

    def test_single_stage_still_targets_the_resolved_app_and_env(self):
        for stage in Stage:
            with self.subTest(stage=stage.value):
                args = self._update_call(stage=[stage.value]).args
                self.assertEqual(args, ('my-app', 'production'))

    def test_both_stages_explicit_matches_the_default_body(self):
        # Naming both stages is exactly the default.
        default = self._update_call()
        explicit = self._update_call(
            stage=[Stage.BUILD.value, Stage.RUNTIME.value]
        )
        self.assertEqual(explicit.args, default.args)
        self.assertEqual(explicit.kwargs, default.kwargs)

    def test_supply_order_and_duplicates_match_the_default_body(self):
        # The values are an unordered set: order is irrelevant,
        # repetition has no extra effect, and whitespace trimming makes
        # padded tokens equivalent too.
        default = self._update_call()
        for supplied in (
            [Stage.RUNTIME.value, Stage.BUILD.value],
            [Stage.BUILD.value, Stage.BUILD.value, Stage.RUNTIME.value],
            [f' {Stage.RUNTIME.value} ', f'\t{Stage.BUILD.value}'],
        ):
            with self.subTest(stage=supplied):
                call = self._update_call(stage=supplied)
                self.assertEqual(call.args, default.args)
                self.assertEqual(call.kwargs, default.kwargs)

    def test_a_requested_but_already_clear_stage_is_still_sent_empty(self):
        # re-asserting '' on an already-clear field changes
        # nothing and keeps the detach to one call.
        for stage in Stage:
            with self.subTest(attached=stage.value):
                kwargs = self._update_call(
                    environment=_environment_with_only(stage)
                ).kwargs
                self.assertEqual(kwargs[stage.wire_param], '')
                self.assertEqual(kwargs[_other(stage).wire_param], '')

    def test_single_stage_body_serializes_to_the_arn_wire_field(self):
        """A narrowed removal reaches the right ``...Arn`` wire field.

        Replays the recorded per-stage call through a real
        ``AmplifyApiClient`` (botocore client mocked) so the ``..._name``
        param the command layer speaks is proven to serialize to an empty
        ``BuildNetworkConnectorArn`` / ``ComputeNetworkConnectorArn`` --
        the service's remove semantics.
        """
        for stage, wire_field in _STAGE_READ_FIELDS.items():
            with self.subTest(stage=stage.value):
                call = self._update_call(stage=[stage.value])

                client = AmplifyApiClient(MagicMock())
                client._client = MagicMock()
                client._client.update_environment = MagicMock(return_value={})
                client.update_environment(*call.args, **call.kwargs)

                body = client._client.update_environment.call_args.kwargs
                self.assertEqual(body['NetworkConfig'][wire_field], '')
                self.assertEqual(body['AppName'], 'my-app')
                self.assertEqual(body['EnvironmentName'], 'production')


# ---------------------------------------------------------------------------
# Per-stage no-op
# ---------------------------------------------------------------------------


class TestPerStageNoOp(unittest.TestCase):
    """The no-op is judged on the **requested** stages only.

    "Already detached" is judged per stage, not once for the environment:
    requesting a clear stage is a no-op even while the
    other stage carries a live connector, and the other stage must not be
    touched to make that determination.
    """

    def test_requesting_a_clear_stage_is_a_no_op(self):
        for stage in Stage:
            with self.subTest(stage=stage.value):
                rc, stdout, stderr, api = _detach(
                    stage=[stage.value],
                    environment=_environment_with_only(_other(stage)),
                )
                self.assertEqual(rc, 0)
                self.assertEqual(stderr, '')
                self.assertIn('nothing to do', stdout)
                api.update_environment.assert_not_called()

    def test_no_op_text_lists_the_requested_stage_as_already_clear(self):
        for stage in Stage:
            with self.subTest(stage=stage.value):
                _, stdout, _, _ = _detach(
                    stage=[stage.value],
                    environment=_environment_with_only(_other(stage)),
                )
                self.assertEqual(
                    _stage_tokens(stdout, _ALREADY_CLEAR_LABEL),
                    [stage.value],
                )
                self.assertEqual(_stage_tokens(stdout, _CLEARED_LABEL), [])

    def test_no_op_json_shape_for_a_single_stage(self):
        # Stages, an empty detachedStages,
        # detached: false, reason: NotAttached, and the '' value of the
        # requested stage only.
        for stage in Stage:
            with self.subTest(stage=stage.value):
                rc, stdout, stderr, api = _detach(
                    stage=[stage.value],
                    environment=_environment_with_only(_other(stage)),
                    parsed_globals=_make_parsed_globals(output='json'),
                )
                self.assertEqual(rc, 0)
                self.assertEqual(stderr, '')
                payload = json.loads(stdout)
                self.assertEqual(payload['stages'], [stage.value])
                self.assertEqual(payload['detachedStages'], [])
                self.assertFalse(payload['detached'])
                self.assertEqual(payload['reason'], 'NotAttached')
                self.assertNotIn('appliesOn', payload)
                self.assertEqual(payload[_STAGE_JSON_KEYS[stage]], '')
                self.assertNotIn(_STAGE_JSON_KEYS[_other(stage)], payload)
                api.update_environment.assert_not_called()


# ---------------------------------------------------------------------------
# What counts as "clear" for one stage
# ---------------------------------------------------------------------------


class TestPerStageClearDetection(unittest.TestCase):
    """A stage is attached only on a non-whitespace value.

    Absent, ``None``, ``''``, and whitespace-only all mean clear, judged
    per stage: a whitespace-only ``build`` alongside a real ``runtime`` ARN
    is a genuinely mixed environment, not an attached one.
    """

    _CLEAR_VALUES = (_ABSENT, None, '', '   ', '\t\n')

    def test_every_clear_form_makes_that_stage_a_no_op(self):
        for stage in Stage:
            for value in self._CLEAR_VALUES:
                with self.subTest(stage=stage.value, value=value):
                    rc, stdout, stderr, api = _detach(
                        stage=[stage.value],
                        environment=_environment(**{stage.value: value}),
                    )
                    self.assertEqual(rc, 0)
                    self.assertEqual(stderr, '')
                    self.assertIn('nothing to do', stdout)
                    api.update_environment.assert_not_called()

    def test_a_padded_arn_still_counts_as_attached(self):
        # One non-whitespace character is enough, so a value the service
        # padded is not mistaken for a clear field.
        for stage in Stage:
            with self.subTest(stage=stage.value):
                rc, stdout, _, api = _detach(
                    stage=[stage.value],
                    environment=_environment(
                        **{stage.value: f'  {_CONNECTOR_ARN}  '}
                    ),
                )
                self.assertEqual(rc, 0)
                api.update_environment.assert_called_once()
                self.assertEqual(
                    _stage_tokens(stdout, _CLEARED_LABEL), [stage.value]
                )

    def test_whitespace_build_and_real_runtime_is_a_mixed_environment(self):
        # The mixed pair the spec calls out: one write clearing both
        # requested stages, but only runtime reported as cleared.
        rc, stdout, stderr, api = _detach(
            environment=_environment(build='   ', runtime=_CONNECTOR_ARN)
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api.update_environment.assert_called_once_with(
            'my-app',
            'production',
            build_network_connector_name='',
            compute_network_connector_name='',
        )
        self.assertEqual(
            _stage_tokens(stdout, _CLEARED_LABEL), [Stage.RUNTIME.value]
        )
        self.assertEqual(
            _stage_tokens(stdout, _ALREADY_CLEAR_LABEL),
            [Stage.BUILD.value],
        )


# ---------------------------------------------------------------------------
# Mixed attachment: one write, only the attached stage reported
# ---------------------------------------------------------------------------


class TestMixedAttachment(unittest.TestCase):
    """Report exactly what was cleared.

    ``build`` attached and ``runtime`` already clear, both stages
    requested: a single write sends ``''`` for both, but only ``build``
    counts as cleared. Claiming ``runtime`` was detached (or reporting
    "nothing to do" when ``build`` was in fact cleared) are both failures.
    """

    def setUp(self):
        self.environment = _environment_with_only(Stage.BUILD)
        self.rc, self.stdout, self.stderr, self.api = _detach(
            environment=self.environment
        )

    def test_exits_zero_with_clean_stderr(self):
        self.assertEqual(self.rc, 0)
        self.assertEqual(self.stderr, '')

    def test_a_single_write_clears_every_requested_stage(self):
        self.api.update_environment.assert_called_once_with(
            'my-app',
            'production',
            build_network_connector_name='',
            compute_network_connector_name='',
        )

    def test_text_reports_only_the_attached_stage_as_cleared(self):
        self.assertIn('Detached', self.stdout)
        self.assertEqual(
            _stage_tokens(self.stdout, _CLEARED_LABEL),
            [Stage.BUILD.value],
        )

    def test_text_reports_the_already_clear_requested_stage(self):
        self.assertEqual(
            _stage_tokens(self.stdout, _ALREADY_CLEAR_LABEL),
            [Stage.RUNTIME.value],
        )

    def test_text_still_carries_the_next_deploy_note(self):
        # Something was cleared, so the revert note applies.
        self.assertIn('next deploy', self.stdout)

    def test_json_detached_stages_lists_only_the_attached_stage(self):
        rc, stdout, stderr, _ = _detach(
            environment=self.environment,
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        payload = json.loads(stdout)
        self.assertEqual(
            payload['stages'], [Stage.BUILD.value, Stage.RUNTIME.value]
        )
        self.assertEqual(payload['detachedStages'], [Stage.BUILD.value])
        self.assertTrue(payload['detached'])
        self.assertEqual(payload['appliesOn'], 'next-deploy')
        self.assertNotIn('reason', payload)
        # Both stages were requested, so both carry the '' the write sent.
        self.assertEqual(payload[_STAGE_JSON_KEYS[Stage.BUILD]], '')
        self.assertEqual(payload[_STAGE_JSON_KEYS[Stage.RUNTIME]], '')

    def test_the_reverse_pairing_reports_the_other_stage(self):
        # Symmetry: runtime attached, build already clear.
        rc, stdout, stderr, api = _detach(
            environment=_environment_with_only(Stage.RUNTIME)
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api.update_environment.assert_called_once()
        self.assertEqual(
            _stage_tokens(stdout, _CLEARED_LABEL), [Stage.RUNTIME.value]
        )
        self.assertEqual(
            _stage_tokens(stdout, _ALREADY_CLEAR_LABEL),
            [Stage.BUILD.value],
        )

    def test_single_stage_request_reports_only_that_stage(self):
        # Requesting just the attached stage: cleared names it and there is
        # no already-clear line, because the other stage was not requested.
        rc, stdout, _, api = _detach(
            stage=[Stage.BUILD.value], environment=self.environment
        )
        self.assertEqual(rc, 0)
        api.update_environment.assert_called_once()
        self.assertEqual(
            _stage_tokens(stdout, _CLEARED_LABEL), [Stage.BUILD.value]
        )
        self.assertEqual(_stage_tokens(stdout, _ALREADY_CLEAR_LABEL), [])


# ---------------------------------------------------------------------------
# Deterministic build-before-runtime ordering
# ---------------------------------------------------------------------------


class TestStageOrdering(unittest.TestCase):
    """``build`` before ``runtime`` in text and JSON alike.

    Assertions use the ``Stage`` enum's tokens rather than re-hardcoding
    the spellings, except for the one check that pins the user-facing
    spelling itself.
    """

    _SUPPLY_ORDERS = (
        None,
        [Stage.BUILD.value, Stage.RUNTIME.value],
        [Stage.RUNTIME.value, Stage.BUILD.value],
        [Stage.RUNTIME.value, Stage.BUILD.value, Stage.RUNTIME.value],
    )

    def test_text_cleared_stages_are_ordered(self):
        for supplied in self._SUPPLY_ORDERS:
            with self.subTest(stage=supplied):
                rc, stdout, _, _ = _detach(stage=supplied)
                self.assertEqual(rc, 0)
                self.assertEqual(
                    _stage_tokens(stdout, _CLEARED_LABEL),
                    [Stage.BUILD.value, Stage.RUNTIME.value],
                )

    def test_text_already_clear_stages_are_ordered(self):
        # The no-op path lists the requested stages in the same order.
        for supplied in self._SUPPLY_ORDERS:
            with self.subTest(stage=supplied):
                rc, stdout, _, _ = _detach(
                    stage=supplied, environment=_environment()
                )
                self.assertEqual(rc, 0)
                self.assertEqual(
                    _stage_tokens(stdout, _ALREADY_CLEAR_LABEL),
                    [Stage.BUILD.value, Stage.RUNTIME.value],
                )

    def test_json_stage_lists_are_ordered(self):
        for supplied in self._SUPPLY_ORDERS:
            with self.subTest(stage=supplied):
                rc, stdout, _, _ = _detach(
                    stage=supplied,
                    parsed_globals=_make_parsed_globals(output='json'),
                )
                self.assertEqual(rc, 0)
                payload = json.loads(stdout)
                self.assertEqual(
                    payload['stages'],
                    [Stage.BUILD.value, Stage.RUNTIME.value],
                )
                self.assertEqual(
                    payload['detachedStages'],
                    [Stage.BUILD.value, Stage.RUNTIME.value],
                )

    def test_output_tokens_are_the_user_facing_spelling(self):
        # No wire spelling leaks into output, so a token from
        # the report can be fed straight back to --stage.
        rc, stdout, _, _ = _detach(
            parsed_globals=_make_parsed_globals(output='json')
        )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload['stages'], ['build', 'runtime'])
        self.assertEqual(payload['detachedStages'], ['build', 'runtime'])


# ---------------------------------------------------------------------------
# Write failure after a successful pre-check
# ---------------------------------------------------------------------------


class TestWriteFailureAfterPrecheck(unittest.TestCase):
    """RC 1 with every stage as the pre-check found it.

    The write is the only state-changing call and it is attempted exactly
    once, so a rejection leaves the environment untouched -- and the
    command must not print a detach confirmation for a detach that did not
    happen.
    """

    def test_write_failure_exits_rc1_for_every_stage_set(self):
        for stage in _STAGE_SETS:
            with self.subTest(stage=stage):
                rc, stdout, stderr, api = _detach(
                    stage=stage,
                    update_side_effect=AmplifyError('InternalServerError'),
                )
                self.assertEqual(rc, GENERAL_ERROR_RC)
                self.assertEqual(stdout, '')
                self.assertIn('InternalServerError', stderr)
                api.get_environment.assert_called_once_with(
                    'my-app', 'production'
                )
                api.update_environment.assert_called_once()

    def test_failure_message_says_the_connector_is_still_attached(self):
        _, _, stderr, _ = _detach(
            stage=[Stage.BUILD.value],
            update_side_effect=AmplifyError('InternalServerError'),
        )
        self.assertIn('still has its connector attached', stderr)
        self.assertIn('production', stderr)
        self.assertIn('my-app', stderr)

    def test_no_retry_or_second_write_is_attempted(self):
        _, _, _, api = _detach(
            update_side_effect=AmplifyError('InternalServerError'),
        )
        self.assertEqual(api.update_environment.call_count, 1)


# ---------------------------------------------------------------------------
# Environment / app not found on the pre-check read
# ---------------------------------------------------------------------------


class TestEnvironmentNotFoundOnRead(unittest.TestCase):
    """A ``GetEnvironment`` 404 surfaces at RC 1."""

    def setUp(self):
        cmd = _make_command()
        self.rc, self.stdout, self.stderr, self.mock_api_cls = _run(
            cmd,
            get_env_side_effect=AmplifyResourceNotFoundError(
                'Not found: environment.'
            ),
        )

    def test_returns_rc1_with_nothing_on_stdout(self):
        self.assertEqual(self.rc, SERVICE_NOT_FOUND_RC)
        self.assertEqual(self.stdout, '')

    def test_message_names_the_environment_and_app(self):
        # The service reason alone does not say which of the two is missing, and
        # the app is usually inferred rather than typed.
        self.assertIn('production', self.stderr)
        self.assertIn('my-app', self.stderr)
        self.assertIn('not found', self.stderr.lower())

    def test_message_points_at_the_app_resolution_overrides(self):
        self.assertIn('--app', self.stderr)
        self.assertIn('--config', self.stderr)

    def test_message_states_nothing_was_detached(self):
        self.assertIn('nothing was detached', self.stderr.lower())

    def test_service_reason_is_preserved(self):
        self.assertIn('Not found: environment.', self.stderr)

    def test_no_update_is_attempted(self):
        # The read failed, so the no-op pre-check never ran and the write
        # must not be reached: no partial state.
        self.mock_api_cls.return_value.update_environment.assert_not_called()

    def test_other_read_failures_also_surface_rc1(self):
        # Auth / quota / throttling take the same path with the
        # service reason preserved.
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            get_env_side_effect=AmplifyError('Authentication failed: expired'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')
        self.assertIn('Authentication failed', stderr)
        self.assertIn('production', stderr)
        mock_api_cls.return_value.update_environment.assert_not_called()


# ---------------------------------------------------------------------------
# Environment / app not found on the update
# ---------------------------------------------------------------------------


class TestEnvironmentNotFoundOnUpdate(unittest.TestCase):
    """An ``UpdateEnvironment`` 404 surfaces at RC 1.

    Reached when the environment disappears between the pre-check read and
    the write.
    """

    def setUp(self):
        cmd = _make_command()
        self.rc, self.stdout, self.stderr, self.mock_api_cls = _run(
            cmd,
            update_side_effect=AmplifyResourceNotFoundError(
                'Not found: environment.'
            ),
        )

    def test_returns_rc1_with_nothing_on_stdout(self):
        # No detach confirmation is printed for a failed detach.
        self.assertEqual(self.rc, SERVICE_NOT_FOUND_RC)
        self.assertEqual(self.stdout, '')

    def test_message_names_the_environment_and_app(self):
        self.assertIn('production', self.stderr)
        self.assertIn('my-app', self.stderr)
        self.assertIn('not found', self.stderr.lower())

    def test_message_points_at_the_app_resolution_overrides(self):
        self.assertIn('--app', self.stderr)
        self.assertIn('--config', self.stderr)

    def test_service_reason_is_preserved(self):
        self.assertIn('Not found: environment.', self.stderr)

    def test_the_precheck_read_still_happened_once(self):
        self.mock_api_cls.return_value.get_environment.assert_called_once_with(
            'my-app', 'production'
        )

    def test_other_update_failures_also_surface_rc1(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            update_side_effect=AmplifyError('TooManyRequestsException'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')
        self.assertIn('TooManyRequestsException', stderr)
        self.assertIn('production', stderr)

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
        api = mock_api_cls.return_value
        api.get_environment.assert_not_called()
        api.update_environment.assert_not_called()


# ---------------------------------------------------------------------------
# amplify.jsonc is untouched
# ---------------------------------------------------------------------------


class TestConfigUntouched(unittest.TestCase):
    """The attachment is server-side; no app config write."""

    def _write_config(self, tmpdir, contents):
        config_path = os.path.join(tmpdir, 'amplify.jsonc')
        with open(config_path, 'w', encoding='utf-8') as f:
            f.write(contents)
        return config_path

    def _run_in(self, tmpdir, **kwargs):
        cwd = os.getcwd()
        try:
            os.chdir(tmpdir)
            # Real app resolution: reads amplify.jsonc, never writes.
            return _run(_make_command(), resolve_app=False, **kwargs)
        finally:
            os.chdir(cwd)

    def test_amplify_jsonc_unchanged_after_a_successful_detach(self):
        original = '{\n  "name": "my-app"\n}\n'
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = self._write_config(tmpdir, original)
            rc, _, _, mock_api_cls = self._run_in(tmpdir)

            self.assertEqual(rc, 0)
            args = mock_api_cls.return_value.update_environment.call_args.args
            self.assertEqual(args, ('my-app', 'production'))
            with open(config_path, encoding='utf-8') as f:
                self.assertEqual(f.read(), original)

    def test_amplify_jsonc_unchanged_after_a_not_found_failure(self):
        original = '{\n  "name": "my-app"\n}\n'
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = self._write_config(tmpdir, original)
            rc, _, _, _ = self._run_in(
                tmpdir,
                get_env_side_effect=AmplifyResourceNotFoundError(
                    'Not found: environment.'
                ),
            )

            self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
            with open(config_path, encoding='utf-8') as f:
                self.assertEqual(f.read(), original)


# ---------------------------------------------------------------------------
# Omission vs '' and the default request
# ---------------------------------------------------------------------------

# The request body with no ``--stage``: both connector fields sent ''
# (remove), and nothing else beyond the two targets.
_LEGACY_BOTH_STAGE_BODY = {
    'AppName': 'my-app',
    'EnvironmentName': 'production',
    'NetworkConfig': {
        'BuildNetworkConnectorArn': '',
        'ComputeNetworkConnectorArn': '',
    },
}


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


def _request_body(call):
    """Serialize a recorded ``update_environment`` call to a request body.

    Replaying the command's exact call through a real ``AmplifyApiClient``
    with only the botocore client mocked turns "the param was left out"
    into the assertion that matters: the wire key is not in the body.
    """
    client = AmplifyApiClient(MagicMock())
    client._client = MagicMock()
    client._client.update_environment = MagicMock(return_value={})
    client.update_environment(*call.args, **call.kwargs)
    return client._client.update_environment.call_args.kwargs


class TestUnrequestedStageSurvivesTheDetach(unittest.TestCase):
    """The stage the caller did not name is **absent** from the body.

    ``OptionalNetworkConnectorArn`` has three cases: omit leaves the
    assignment unchanged, an ARN assigns, and ``''`` **removes**. A
    per-stage detach therefore leaves the unrequested stage's param at the
    client's ``UNSET`` default so its wire field is dropped; sending ``''``
    there would clear a stage the caller never named.

    This is why the assertions below are about *field absence* rather than
    a value: an assertion that the other field equals ``''`` passes on the
    data-destroying implementation -- ``''`` is exactly the value that
    destroys it here. The absence is checked twice, on the kwargs the
    command recorded and on the serialized request body the real request
    builder produces from them, because only the second proves ``UNSET``
    drops the wire key.
    """

    def _update_call(self, stage, environment=_DEFAULT):
        rc, _, stderr, api = _detach(stage=stage, environment=environment)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api.update_environment.assert_called_once()
        return api.update_environment.call_args

    def test_unrequested_stage_param_is_not_passed_at_all(self):
        for stage in Stage:
            with self.subTest(requested=stage.value):
                kwargs = self._update_call([stage.value]).kwargs
                self.assertNotIn(_other(stage).wire_param, kwargs)

    def test_unrequested_stage_param_falls_back_to_unset_not_empty(self):
        # The absent param takes the client's declared default, and that
        # default must be the omit sentinel -- never '' (remove).
        for stage in Stage:
            with self.subTest(requested=stage.value):
                other = _other(stage)
                kwargs = self._update_call([stage.value]).kwargs
                effective = kwargs.get(
                    other.wire_param, _client_param_default(other.wire_param)
                )
                self.assertIs(effective, UNSET)
                self.assertNotEqual(effective, '')

    def test_single_stage_body_omits_the_other_stages_wire_field(self):
        # The key assertion: ABSENT, not ''.
        for stage in Stage:
            with self.subTest(requested=stage.value):
                other_field = _STAGE_READ_FIELDS[_other(stage)]
                body = _request_body(self._update_call([stage.value]))
                self.assertNotIn(other_field, body.get('NetworkConfig', {}))
                self.assertEqual(
                    body['NetworkConfig'][_STAGE_READ_FIELDS[stage]], ''
                )

    def test_single_stage_body_carries_exactly_the_requested_stage(self):
        # Exact key set, so a field creeping back in -- as '' or anything
        # else -- fails here rather than passing a laxer per-key check.
        for stage in Stage:
            with self.subTest(requested=stage.value):
                body = _request_body(self._update_call([stage.value]))
                self.assertEqual(
                    body,
                    {
                        'AppName': 'my-app',
                        'EnvironmentName': 'production',
                        'NetworkConfig': {_STAGE_READ_FIELDS[stage]: ''},
                    },
                )

    def test_the_other_stages_live_connector_is_never_cleared(self):
        # The data-destroying case in full: both stages carry a live
        # connector and only one is requested. The unrequested stage's
        # field must not appear in the body at all, so its attachment
        # survives the detach.
        for stage in Stage:
            with self.subTest(requested=stage.value):
                body = _request_body(
                    self._update_call(
                        [stage.value], environment=_attached_environment()
                    )
                )
                self.assertNotIn(
                    _STAGE_READ_FIELDS[_other(stage)],
                    body.get('NetworkConfig', {}),
                )

    def test_the_other_stages_absent_attachment_is_left_absent(self):
        # The mirror case: the unrequested stage has no attachment, and
        # its field is still omitted rather than re-asserted as '' -- the
        # command reports and touches only what it was asked to.
        for stage in Stage:
            with self.subTest(requested=stage.value):
                body = _request_body(
                    self._update_call(
                        [stage.value],
                        environment=_environment_with_only(stage),
                    )
                )
                self.assertNotIn(
                    _STAGE_READ_FIELDS[_other(stage)],
                    body.get('NetworkConfig', {}),
                )
                self.assertEqual(
                    body['NetworkConfig'][_STAGE_READ_FIELDS[stage]], ''
                )


class TestDefaultPathBackwardCompatibility(unittest.TestCase):
    """No ``--stage`` still clears both fields, unchanged.

    Scripts call ``disconnect`` without ``--stage``, so the default path's
    request body is pinned byte for byte.
    """

    def _body(self, stage=None):
        rc, _, stderr, api = _detach(stage=stage)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        api.update_environment.assert_called_once()
        return _request_body(api.update_environment.call_args)

    def test_default_body_matches_the_pre_stage_both_fields_body(self):
        self.assertEqual(self._body(), _LEGACY_BOTH_STAGE_BODY)

    def test_naming_both_stages_reproduces_the_default_body(self):
        # Every unordered, duplicated, and padded
        # spelling of "both" is the same request as the default one.
        for supplied in (
            [Stage.BUILD.value, Stage.RUNTIME.value],
            [Stage.RUNTIME.value, Stage.BUILD.value],
            [Stage.BUILD.value, Stage.BUILD.value, Stage.RUNTIME.value],
            [f' {Stage.RUNTIME.value} ', f'\t{Stage.BUILD.value}'],
        ):
            with self.subTest(stage=supplied):
                self.assertEqual(
                    self._body(stage=supplied), _LEGACY_BOTH_STAGE_BODY
                )


class TestInvalidStageCostsZeroApiCalls(unittest.TestCase):
    """An invalid --stage is rejected before every round-trip.

    Asserting the mocked client was never *constructed* (let alone called)
    is what proves the validation runs ahead of the mandatory
    ``GetEnvironment`` pre-check: no read happened, so no write could
    follow and nothing was detached.
    """

    def _reject(self, stage):
        rc, stdout, stderr, mock_api_cls = _run(
            _make_command(), parsed_args=_make_parsed_args(stage=stage)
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
        # Matching is case-sensitive, so 'RUNTIME' is rejected --
        # and rejected before the pre-check read.
        stderr, mock_api_cls = self._reject([Stage.RUNTIME.value.upper()])
        self.assertIn(Stage.RUNTIME.value.upper(), stderr)
        self.assertEqual(mock_api_cls.return_value.mock_calls, [])

    def test_one_invalid_token_beside_a_valid_one_detaches_nothing(self):
        # A partially valid list must not detach the valid half.
        stderr, mock_api_cls = self._reject([Stage.BUILD.value, 'bogus'])
        self.assertIn('bogus', stderr)
        api = mock_api_cls.return_value
        api.get_environment.assert_not_called()
        api.update_environment.assert_not_called()
        self.assertEqual(api.mock_calls, [])


if __name__ == '__main__':
    unittest.main()
