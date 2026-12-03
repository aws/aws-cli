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
"""End-to-end argument-parsing tests for the ``aws amplifygen3 network`` leaves.

Every other module in this directory constructs a ``parsed_args`` object
by hand and calls ``_execute`` / ``_run_main`` directly. That is the right
shape for orchestration tests, but it skips the framework layer the real
CLI driver goes through -- and a whole class of bug lives *only* in that
layer. This module closes that hole: it drives each command the way the
driver does, ``command(argv, parsed_globals)``, so argparse runs and
``BasicCommand.__call__``'s unpack / schema-validation pass is reached
before ``_run_main``.

**The invariant being protected.** A repeatable flag is declared with
``action='append'``, which makes argparse produce a ``list``. A
``CustomArgument`` without ``nargs`` builds a **scalar-string**
``argument_model``, and ``BasicCommand.__call__`` validates the parsed
value against that model whenever ``argument_model is not None``. A list
against a string shape raises a botocore ``ParamValidationError``
("Invalid type for parameter input, value: ['subnet-...'], type: list,
valid types: str") *before* ``_run_main`` runs -- so the command is
unreachable from the command line even though its unit tests are green.
Clearing ``argument_model`` on the argument skips that step, exactly as
the framework does for ``nargs`` arguments, and the list reaches
``parsed_args`` untouched.

**What is covered.** All six repeatable flags in the group:

* ``create``: ``--subnet``, ``--security-group``
* ``edit``: ``--subnet``, ``--security-group``
* ``connect``: ``--stage``
* ``disconnect``: ``--stage``

each asserted to parse to a one-element list from a single occurrence and
to a multi-element list, in supply order, from repeated occurrences -- and
asserted to reach ``_execute`` without a ``ParamValidationError``
escaping. ``ParamValidationError`` is caught and reported explicitly
rather than left to surface as a generic non-zero RC, because a bare RC
tells a future reader nothing about *why* the command died.

The final test is the structural guard and the reason this module exists
at all: it walks **every** leaf in ``NetworkCommand.SUBCOMMANDS`` --
derived from the group, not hardcoded, so a newly added leaf is covered
automatically -- and asserts that every ``action='append'`` entry in its
arg table has ``argument_model is None``. That covers any repeatable flag
added later; the six per-flag tests above cover only the six that exist
today.

Mocking is at the ``AmplifyApiClient`` boundary (plus
``validate_aws_credentials`` and the app resolver) so no network call
happens: the subject here is the parsing layer, not the API.
"""

import contextlib
import io
import unittest
from unittest.mock import MagicMock, patch

from botocore.exceptions import ParamValidationError

from awscli.customizations.amplifygen3.network.command import NetworkCommand
from awscli.customizations.amplifygen3.network.connect import (
    NetworkConnectCommand,
)
from awscli.customizations.amplifygen3.network.create import (
    NetworkCreateCommand,
)
from awscli.customizations.amplifygen3.network.disconnect import (
    NetworkDisconnectCommand,
)
from awscli.customizations.amplifygen3.network.edit import NetworkEditCommand


_ACCOUNT = '123456789012'
_REGION = 'us-west-2'
_APP = 'my-app'
_CONNECTOR_ARN = (
    f'arn:aws:amplifygen3:{_REGION}:{_ACCOUNT}:network-connector/my-connector'
)
_ROLE_ARN = f'arn:aws:iam::{_ACCOUNT}:role/MyOperatorRole'

_CREATE_MODULE = 'awscli.customizations.amplifygen3.network.create'
_EDIT_MODULE = 'awscli.customizations.amplifygen3.network.edit'
_CONNECT_MODULE = 'awscli.customizations.amplifygen3.network.connect'
_DISCONNECT_MODULE = 'awscli.customizations.amplifygen3.network.disconnect'

# A representative ACTIVE connector, used as the ``GetNetworkConnector``
# response ``connect`` resolves --name through.
_CONNECTOR = {
    'NetworkConnectorName': 'my-connector',
    'NetworkConnectorArn': _CONNECTOR_ARN,
    'SubnetIds': ['subnet-0abc1234'],
    'SecurityGroupIds': ['sg-0abc1234'],
    'NetworkConnectorRoleArn': _ROLE_ARN,
    'Status': 'ACTIVE',
}

# An environment with both stages attached, so ``disconnect`` takes its
# real write path rather than the idempotent no-op.
_ENVIRONMENT = {
    # Both connector fields live under Web on the environment.
    'Web': {
        'BuildNetworkConnectorArn': _CONNECTOR_ARN,
        'ComputeNetworkConnectorArn': _CONNECTOR_ARN,
    },
}


def _make_session():
    """Build a session mock ``BasicCommand.__call__`` can be driven with.

    ``__call__`` routes every arg-table value through
    ``session.emit_first_non_none_response`` (the plugin-override hook).
    Returning ``None`` opts each argument out of that hook so argparse's
    own value is what the command sees -- a ``MagicMock`` return would be
    treated as a plugin-supplied conversion and silently replace it.

    The STS stub keeps ``create``'s best-effort operator-role
    account-match pre-check from tripping on the mock: it reports
    the same account the test's role ARN names.
    """
    session = MagicMock()
    session.emit_first_non_none_response.return_value = None
    session.user_agent_extra = ''
    session.create_client.return_value.get_caller_identity.return_value = {
        'Account': _ACCOUNT,
    }
    return session


def _make_parsed_globals():
    pg = MagicMock()
    pg.region = _REGION
    pg.endpoint_url = None
    pg.output = 'text'
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    pg.query = None
    pg.color = 'off'
    return pg


class _RepeatableFlag:
    """A repeatable flag under test on one command.

    ``cli_name`` is the flag as typed (``subnet`` -> ``--subnet``),
    ``dest`` the argparse destination it lands on, and ``values`` two
    distinct valid values so the single- and multi-occurrence cases can
    both be built from one declaration.
    """

    def __init__(self, cli_name, dest, values):
        self.cli_name = cli_name
        self.dest = dest
        self.values = values


class _CommandCase:
    """One network leaf plus everything needed to invoke it end to end.

    ``base_argv`` carries the command's non-repeatable required flags.
    ``repeatables`` are the ``action='append'`` flags; every one of them is
    supplied on every invocation (at one occurrence unless it is the flag
    under test), because these commands require them -- omitting one would
    divert into the prompt / headless-rejection path instead of exercising
    parsing. ``api_responses`` stubs the ``AmplifyApiClient`` methods the
    command calls, and ``patches_app`` marks the env-scoped leaves
    whose app resolution must be short-circuited so the test does not
    depend on the cwd.
    """

    def __init__(
        self,
        name,
        command_class,
        module,
        base_argv,
        repeatables,
        api_responses,
        patches_app=False,
    ):
        self.name = name
        self.command_class = command_class
        self.module = module
        self.base_argv = base_argv
        self.repeatables = repeatables
        self.api_responses = api_responses
        self.patches_app = patches_app

    def argv(self, flag_under_test, occurrences):
        """Build an ``argv`` list repeating ``flag_under_test`` N times.

        Every other repeatable flag appears exactly once so the command
        reaches ``_execute`` on its normal path.
        """
        argv = list(self.base_argv)
        for flag in self.repeatables:
            count = occurrences if flag is flag_under_test else 1
            for value in flag.values[:count]:
                argv.extend([f'--{flag.cli_name}', value])
        return argv


_CASES = [
    _CommandCase(
        name='create',
        command_class=NetworkCreateCommand,
        module=_CREATE_MODULE,
        base_argv=[
            '-n',
            'my-connector',
            '--operator-role-arn',
            _ROLE_ARN,
        ],
        repeatables=[
            _RepeatableFlag(
                'subnet',
                'subnet',
                ['subnet-0abc1234', 'subnet-0def5678'],
            ),
            _RepeatableFlag(
                'security-group',
                'security_group',
                ['sg-0abc1234', 'sg-0def5678'],
            ),
        ],
        api_responses={
            'create_network_connector': {
                'NetworkConnectorArn': _CONNECTOR_ARN,
                'Status': 'CREATING',
            },
        },
    ),
    _CommandCase(
        name='edit',
        command_class=NetworkEditCommand,
        module=_EDIT_MODULE,
        base_argv=['-n', 'my-connector'],
        repeatables=[
            _RepeatableFlag(
                'subnet',
                'subnet',
                ['subnet-0abc1234', 'subnet-0def5678'],
            ),
            _RepeatableFlag(
                'security-group',
                'security_group',
                ['sg-0abc1234', 'sg-0def5678'],
            ),
        ],
        api_responses={
            'update_network_connector': {'Status': 'UPDATING'},
        },
    ),
    _CommandCase(
        name='connect',
        command_class=NetworkConnectCommand,
        module=_CONNECT_MODULE,
        base_argv=['-n', 'my-connector', '-e', 'production'],
        repeatables=[
            _RepeatableFlag('stage', 'stage', ['build', 'runtime']),
        ],
        api_responses={
            'get_network_connector': dict(_CONNECTOR),
            'update_environment': {},
        },
        patches_app=True,
    ),
    _CommandCase(
        name='disconnect',
        command_class=NetworkDisconnectCommand,
        module=_DISCONNECT_MODULE,
        base_argv=['-e', 'production'],
        repeatables=[
            _RepeatableFlag('stage', 'stage', ['build', 'runtime']),
        ],
        api_responses={
            'get_environment': dict(_ENVIRONMENT),
            'update_environment': {},
        },
        patches_app=True,
    ),
]


class _Invocation:
    """The observable result of one end-to-end command invocation."""

    def __init__(self, rc, parsed_args, stdout, stderr):
        self.rc = rc
        self.parsed_args = parsed_args
        self.stdout = stdout
        self.stderr = stderr


def _invoke(case, argv):
    """Drive ``case``'s command through the real ``__call__`` path.

    Only the outward-facing collaborators are patched -- the API client,
    the credential check, the app resolver, and the telemetry recorder
    (which would otherwise attempt an HTTP emit). Argparse, the unpack /
    schema-validation pass, and the command's own validators all run for
    real, which is the point: this is the layer under test.

    The command's bound ``_execute`` is wrapped in a recorder that keeps
    delegating to the real implementation, so the test can inspect the
    exact ``parsed_args`` the command received *and* still exercise the
    full path through to the API call.
    """
    command = case.command_class(_make_session())
    recorded = {}
    real_execute = command._execute

    def _recording_execute(parsed_args, parsed_globals):
        recorded['parsed_args'] = parsed_args
        return real_execute(parsed_args, parsed_globals)

    command._execute = _recording_execute

    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.ExitStack() as stack:
        api_cls = stack.enter_context(patch(f'{case.module}.AmplifyApiClient'))
        stack.enter_context(patch(f'{case.module}.validate_aws_credentials'))
        stack.enter_context(
            patch('awscli.customizations.amplifygen3.base.TelemetryRecorder')
        )
        if case.patches_app:
            stack.enter_context(
                patch(
                    f'{case.module}._resolve_app_or_exit',
                    return_value=_APP,
                )
            )
        for method, response in case.api_responses.items():
            getattr(api_cls.return_value, method).return_value = response
        stack.enter_context(contextlib.redirect_stdout(stdout))
        stack.enter_context(contextlib.redirect_stderr(stderr))
        rc = command(argv, _make_parsed_globals())

    return _Invocation(
        rc,
        recorded.get('parsed_args'),
        stdout.getvalue(),
        stderr.getvalue(),
    )


class TestRepeatableFlagsParseToLists(unittest.TestCase):
    """Repeatable flags must survive ``BasicCommand.__call__`` as lists.

    Each test drives the real driver path, so a scalar-string
    ``argument_model`` left on an ``action='append'`` argument fails here
    -- which is exactly what the hand-built-``parsed_args`` tests in the
    sibling modules cannot see.
    """

    def test_single_occurrence_parses_to_one_element_list(self):
        """One occurrence yields a one-element list, not a bare string.

        The one-occurrence case is the one that broke in the field: it is
        the shape a user reaches for first, and a list of length one is
        still a list as far as schema validation is concerned.
        """
        for case in _CASES:
            for flag in case.repeatables:
                with self.subTest(command=case.name, flag=flag.cli_name):
                    result = _invoke(case, case.argv(flag, 1))
                    self.assertEqual(
                        result.rc,
                        0,
                        f'--{flag.cli_name} on "network {case.name}" exited '
                        f'{result.rc}; stderr: {result.stderr}',
                    )
                    self.assertEqual(
                        getattr(result.parsed_args, flag.dest),
                        flag.values[:1],
                    )

    def test_repeated_occurrences_parse_to_list_in_supply_order(self):
        """Repeated occurrences accumulate in the order supplied.

        Order is asserted rather than membership: ``append`` semantics are
        part of the documented contract ("pass the flag once per value"),
        and a switch to ``nargs`` -- the other way to dodge the scalar
        model -- would change the CLI surface instead of preserving it.
        """
        for case in _CASES:
            for flag in case.repeatables:
                with self.subTest(command=case.name, flag=flag.cli_name):
                    result = _invoke(case, case.argv(flag, 2))
                    self.assertEqual(
                        result.rc,
                        0,
                        f'--{flag.cli_name} on "network {case.name}" exited '
                        f'{result.rc}; stderr: {result.stderr}',
                    )
                    self.assertEqual(
                        getattr(result.parsed_args, flag.dest),
                        flag.values[:2],
                    )

    def test_no_param_validation_error_escapes(self):
        """A failure must be *loud* here, not a bare non-zero RC.

        ``ParamValidationError`` is raised inside
        ``BasicCommand.__call__``, before ``_run_main``, so the amplify base
        command's error envelope never sees it and it propagates straight
        out of the driver. Catching it here names the flag and the command
        that broke, instead of leaving a future reader with an
        unexplained RC.
        """
        for case in _CASES:
            for flag in case.repeatables:
                for occurrences in (1, 2):
                    with self.subTest(
                        command=case.name,
                        flag=flag.cli_name,
                        occurrences=occurrences,
                    ):
                        try:
                            _invoke(case, case.argv(flag, occurrences))
                        except ParamValidationError as e:
                            self.fail(
                                f'"network {case.name}" rejected '
                                f'--{flag.cli_name} supplied {occurrences} '
                                f'time(s) before _run_main: {e}. The '
                                f"argument's argument_model must be "
                                f'cleared so the appended list skips '
                                f'scalar schema validation.'
                            )


class TestAppendArgumentsClearTheirArgumentModel(unittest.TestCase):
    """Structural guard over the whole group, present and future.

    The per-flag tests above pin the six repeatable flags that exist
    today. This one pins the *rule*: any ``action='append'`` argument in
    any network leaf must carry ``argument_model is None``. The leaf list
    comes from ``NetworkCommand.SUBCOMMANDS``, so a leaf added later is
    walked without touching this file -- and a new repeatable flag added
    without the fix fails here rather than in a customer's terminal.
    """

    def test_every_append_argument_has_no_argument_model(self):
        session = MagicMock()
        subcommands = NetworkCommand(session).SUBCOMMANDS
        # Sanity check on the derivation itself: an empty or unresolvable
        # SUBCOMMANDS list would make this guard vacuously pass.
        self.assertTrue(subcommands)

        checked = []
        for subcommand in subcommands:
            name = subcommand['name']
            arg_table = subcommand['command_class'](session)._build_arg_table()
            for cli_name, argument in arg_table.items():
                # ``_action`` is the only record of the declared argparse
                # action on a CustomArgument; there is no public accessor.
                if getattr(argument, '_action', None) != 'append':
                    continue
                checked.append(f'{name} --{cli_name}')
                with self.subTest(command=name, flag=cli_name):
                    self.assertIsNone(
                        argument.argument_model,
                        f'"network {name} --{cli_name}" is repeatable '
                        f"(action='append') but kept its scalar-string "
                        f'argument_model. BasicCommand.__call__ will '
                        f'validate the appended list against that scalar '
                        f'shape and raise ParamValidationError before '
                        f'_run_main runs. Set argument_model = None on '
                        f'the argument.',
                    )

        # The seven known repeatable flags must all have been reached; a
        # rename or a silent drop of one would otherwise shrink this
        # guard's coverage unnoticed.
        self.assertEqual(
            sorted(checked),
            [
                'connect --stage',
                'create --security-group',
                'create --subnet',
                'create --tag',
                'disconnect --stage',
                'edit --security-group',
                'edit --subnet',
            ],
        )


if __name__ == '__main__':
    unittest.main()
