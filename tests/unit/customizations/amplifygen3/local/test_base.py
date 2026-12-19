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
"""Telemetry for the ``local`` commands: :class:`LocalBaseCommand`, and the
category each failure is recorded with."""

import argparse
import io
import json
import urllib.error
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from awscli.customizations.amplifygen3.error_category import (
    CLI_ERROR,
    CUSTOMER_ERROR,
)
from awscli.customizations.amplifygen3.exceptions import ReportedFailure
from awscli.customizations.amplifygen3.local import _base
from awscli.customizations.amplifygen3.local import reset as reset_mod
from awscli.customizations.amplifygen3.local import run as run_mod
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)
from awscli.customizations.amplifygen3.local.db import connect as connect_mod
from awscli.customizations.amplifygen3.local.migration import (
    apply as apply_mod,
)
from awscli.customizations.amplifygen3.telemetry.error_classifier import (
    Outcome,
    classify_outcome,
)


def _session():
    session = MagicMock()
    session.get_config_variable.return_value = None
    return session


# A script asks for JSON with --output json; stdout being a pipe does not.
_JSON = argparse.Namespace(output='json', query=None, color='auto')


class _Probe(_base.LocalBaseCommand):
    """A local leaf whose body is ``steps(out)``."""

    NAME = 'probe'
    ARG_TABLE = []

    def __init__(self, steps, **options):
        super().__init__(_session())
        self._steps = steps
        for name, value in options.items():
            setattr(self, name, value)

    def _run(self, parsed_args, parsed_globals, out):
        self.out = out
        return self._steps(out)


@pytest.fixture
def recorder():
    """The telemetry recorder each command run starts."""
    with (
        patch(
            'awscli.customizations.amplifygen3.base.TelemetryRecorder'
        ) as cls,
        patch('awscli.customizations.amplifygen3.base.ApiCallTracker'),
    ):
        yield cls.return_value


def _recorded(recorder):
    """The telemetry outcome of the one command the recorder recorded."""
    recorder.record.assert_called_once()
    exit_code, exception = recorder.record.call_args.args
    return exit_code, classify_outcome(exit_code, exception)


def _run(command, parsed_args=None, parsed_globals=None):
    return command._run_main(
        parsed_args or argparse.Namespace(), parsed_globals
    )


# --- LocalCommandExit.reported --------------------------------------------


def test_an_error_exit_is_a_failure_named_by_its_kind():
    reported = LocalCommandExit(
        253, kind='not_running', category=CUSTOMER_ERROR
    ).reported()
    assert isinstance(reported, ReportedFailure)
    assert reported.exit_code == 253
    assert classify_outcome(253, reported) == Outcome(
        'Local/not_running', CUSTOMER_ERROR
    )


def test_an_error_exit_with_nothing_known_is_the_clis():
    reported = LocalCommandExit(255).reported()
    assert classify_outcome(255, reported) == Outcome('Local/error', CLI_ERROR)


def test_output_error_carries_its_kinds_category_unless_told():
    out = Output(json_mode=True)
    with patch('sys.stderr', io.StringIO()):
        with pytest.raises(LocalCommandExit) as raised:
            out.error('apply_error', 'boom')
        assert (raised.value.kind, raised.value.category) == (
            'apply_error',
            CLI_ERROR,
        )
        with pytest.raises(LocalCommandExit) as raised:
            out.error('apply_error', 'boom', category=CUSTOMER_ERROR)
        assert raised.value.category == CUSTOMER_ERROR


# --- LocalBaseCommand -------------------------------------------------------


def test_a_command_that_succeeds_records_success(recorder, capsys):
    rc = _run(_Probe(lambda out: out.success('done')), parsed_globals=_JSON)
    assert rc == 0
    assert _recorded(recorder) == (0, Outcome('Success', None))
    assert json.loads(capsys.readouterr().out)['ok'] is True


def test_a_command_on_a_pipe_prints_for_a_person(recorder, capsys):
    rc = _run(_Probe(lambda out: out.success('done')))
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == '\u2713 done\n'
    assert captured.err == ''


def test_an_error_keeps_its_output_and_exit_code_and_is_recorded_once(
    recorder, capsys
):
    def steps(out):
        out.error(
            'not_running', 'Local stack is not running.', resolution='Run it'
        )

    rc = _run(_Probe(steps), parsed_globals=_JSON)
    assert rc == 253
    assert _recorded(recorder) == (
        253,
        Outcome('Local/not_running', CUSTOMER_ERROR),
    )
    captured = capsys.readouterr()
    # The JSON error agents read is the one the leaf wrote, and nothing more.
    assert json.loads(captured.err)['error'] == {
        'kind': 'not_running',
        'message': 'Local stack is not running.',
        'resolution': 'Run it',
    }
    assert captured.out == ''


def test_a_call_site_category_is_recorded(recorder, capsys):
    rc = _run(
        _Probe(
            lambda out: out.error('connection_error', 'x', category=CLI_ERROR)
        )
    )
    assert (rc, _recorded(recorder)) == (
        255,
        (255, Outcome('Local/connection_error', CLI_ERROR)),
    )


@pytest.mark.parametrize(
    'kind, rc',
    [
        # The AWS CLI's return codes: a parameter, the environment or
        # configuration, anything else.
        ('invalid_type', 252),
        ('not_running', 253),
        ('sql_error', 255),
    ],
)
def test_an_error_exits_with_its_kinds_code(recorder, capsys, kind, rc):
    assert _run(_Probe(lambda out: out.error(kind, 'boom'))) == rc
    assert _recorded(recorder)[0] == rc


# --- the --yes gate, as the cloud delete commands have it ------------------
#
# CI=true turns the prompt off. conftest's _isolate_agentic_and_ci_env
# clears CI before each test, so these tests don't need to.


class _Tty(io.StringIO):
    def isatty(self):
        return True


def _destructive(steps_after):
    """A leaf that confirms a destroy, then runs ``steps_after``."""

    def steps(out):
        if out.confirm_destructive(
            yes=False,
            command='aws amplifygen3 local destroy',
            description='This will permanently delete ALL local data.',
            declined='Nothing was destroyed.',
            changes=['Remove the container'],
        ):
            steps_after()

    return _Probe(steps)


def test_an_error_on_a_pipe_is_text_on_stderr(recorder, capsys):
    def steps(out):
        out.error(
            'not_running', 'Local stack is not running.', resolution='Run it'
        )

    rc = _run(_Probe(steps))
    assert rc == 253
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err == (
        '\u2717 Local stack is not running.\n  Hint: Run it\n'
    )


def test_without_yes_on_a_pipe_fails_252_in_text_and_asks_nothing(
    recorder, capsys
):
    destroy = MagicMock()
    with patch('builtins.input') as prompt:
        rc = _run(_destructive(destroy))
    assert rc == 252
    prompt.assert_not_called()
    destroy.assert_not_called()
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err.startswith(
        '\u2717 Confirmation required: This will permanently delete ALL '
        'local data.\n'
    )
    assert (
        "Hint: Run 'aws amplifygen3 local destroy --yes' to confirm"
        in captured.err
    )
    assert 'Remove the container' in captured.err


def test_without_yes_where_it_cannot_ask_it_fails_252(recorder, capsys):
    destroy = MagicMock()
    with patch('builtins.input') as prompt:
        rc = _run(_destructive(destroy), parsed_globals=_JSON)
    assert rc == 252
    prompt.assert_not_called()
    destroy.assert_not_called()
    assert _recorded(recorder) == (
        252,
        Outcome('Local/confirmation_required', CUSTOMER_ERROR),
    )
    captured = capsys.readouterr()
    assert captured.out == ''
    assert json.loads(captured.err) == {
        'ok': False,
        'error': {
            'kind': 'confirmation_required',
            'message': 'Confirmation required: This will permanently delete '
            'ALL local data.',
            'resolution': "Run 'aws amplifygen3 local destroy --yes' to confirm",
        },
        'data': {'changes': ['Remove the container']},
    }


def test_ci_mode_does_not_ask_on_a_terminal_either(recorder):
    destroy = MagicMock()
    with (
        patch.dict('os.environ', {'CI': 'true'}),
        patch('sys.stdout', _Tty()),
        patch('sys.stderr', io.StringIO()),
        patch('builtins.input') as prompt,
    ):
        rc = _run(_destructive(destroy))
    assert rc == 252
    prompt.assert_not_called()
    destroy.assert_not_called()


@pytest.mark.parametrize('answer', ['n', '', 'nope'])
def test_a_no_on_a_terminal_changes_nothing_and_exits_0(recorder, answer):
    destroy, stdout = MagicMock(), _Tty()
    with (
        patch('sys.stdout', stdout),
        patch('builtins.input', return_value=answer),
    ):
        rc = _run(_destructive(destroy))
    assert rc == 0
    destroy.assert_not_called()
    assert _recorded(recorder) == (0, Outcome('Success', None))
    assert stdout.getvalue().splitlines()[-1] == 'Nothing was destroyed.'


def test_a_no_with_output_json_is_a_result_that_deleted_nothing(recorder):
    stdout = _Tty()
    globals_ = argparse.Namespace(output='json', query=None, color='auto')
    with (
        patch('sys.stdout', stdout),
        patch('sys.stderr', io.StringIO()),
        patch('builtins.input', return_value='n'),
    ):
        rc = _run(_destructive(MagicMock()), parsed_globals=globals_)
    assert rc == 0
    assert json.loads(stdout.getvalue()) == {
        'ok': True,
        'data': {'deleted': False, 'message': 'Nothing was destroyed.'},
    }


def test_a_yes_on_a_terminal_goes_ahead(recorder):
    destroy = MagicMock()
    with (
        patch('sys.stdout', _Tty()),
        patch('builtins.input', return_value='y'),
    ):
        assert _run(_destructive(destroy)) == 0
    destroy.assert_called_once()


def test_yes_goes_ahead_without_asking():
    out = Output(json_mode=True)
    with patch('builtins.input') as prompt:
        assert (
            out.confirm_destructive(
                yes=True,
                command='x',
                description='y',
                declined='z',
            )
            is True
        )
    prompt.assert_not_called()


def test_the_runtime_is_checked_first_when_the_command_needs_it(
    recorder, capsys
):
    steps = MagicMock()

    def no_runtime(out):
        out.error('container_runtime_not_found', 'No Docker')

    with patch.object(
        _base, 'require_runtime', side_effect=no_runtime
    ) as check:
        rc = _run(_Probe(steps, REQUIRES_RUNTIME=True))
    # No container runtime is the environment: 253.
    assert rc == 253
    check.assert_called_once()
    steps.assert_not_called()
    assert _recorded(recorder)[1] == Outcome(
        'Local/container_runtime_not_found',
        CUSTOMER_ERROR,
    )


def test_the_runtime_is_not_checked_when_the_command_does_not_need_it(
    recorder,
):
    with patch.object(_base, 'require_runtime') as check:
        assert _run(_Probe(lambda out: None)) == 0
    check.assert_not_called()


def test_output_options_reach_the_output(recorder):
    command = _Probe(lambda out: None, OUTPUT_OPTIONS={'defer_warnings': True})
    with patch.object(_base, 'Output', wraps=Output) as output:
        _run(command, parsed_globals='globals')
    assert output.call_args.kwargs == {
        'parsed_globals': 'globals',
        'session': command._session,
        'defer_warnings': True,
    }


def test_an_interrupt_is_recorded_as_cancelled(recorder, capsys):
    def steps(out):
        raise KeyboardInterrupt

    assert _run(_Probe(steps)) == 130
    assert _recorded(recorder) == (130, Outcome('UserCancelled', None))


# --- child processes whose exit code becomes the command's -----------------


def _run_args():
    return argparse.Namespace()


def test_a_dev_server_that_exits_non_zero_is_the_customers(recorder):
    globals_ = argparse.Namespace(region='us-west-2', endpoint_url=None)
    with (
        patch.object(_base, 'require_runtime'),
        patch.object(_base, 'Output', wraps=Output) as output,
        patch.object(run_mod, 'cmd_run', return_value=7) as cmd_run,
    ):
        command = run_mod.LocalRunCommand(_session())
        rc = command._run_main(_run_args(), globals_)
    assert rc == 7
    assert _recorded(recorder) == (
        7,
        Outcome('DevServerExited', CUSTOMER_ERROR),
    )
    args = cmd_run.call_args.args[0]
    # The globals still reach the ported command body.
    assert (args.region, args.endpoint_url, args.session) == (
        'us-west-2',
        None,
        command._session,
    )
    assert output.call_args.kwargs['grouped'] is True


def test_a_run_that_ends_cleanly_is_a_success(recorder):
    with (
        patch.object(_base, 'require_runtime'),
        patch.object(run_mod, 'cmd_run', return_value=0),
    ):
        rc = run_mod.LocalRunCommand(_session())._run_main(_run_args(), None)
    assert rc == 0
    assert _recorded(recorder) == (0, Outcome('Success', None))


@pytest.mark.parametrize(
    'psql_code, reason',
    [(0, 'Success'), (2, 'PsqlConnectionFailed'), (3, 'PsqlExited')],
)
def test_db_connect_exits_with_psqls_code(recorder, psql_code, reason):
    with (
        patch.object(_base, 'require_runtime'),
        patch.object(connect_mod, 'cmd_db_connect', return_value=psql_code),
    ):
        rc = connect_mod.LocalDbConnectCommand(_session())._run_main(
            argparse.Namespace(),
            None,
        )
    assert rc == psql_code
    category = None if psql_code == 0 else CUSTOMER_ERROR
    assert _recorded(recorder) == (psql_code, Outcome(reason, category))


# --- call sites whose kind covers more than one cause ----------------------


def _raised(fn, *args, **kwargs):
    """Run ``fn``, which must fail through ``out.error``; return the exit."""
    with (
        patch('sys.stderr', io.StringIO()),
        patch('sys.stdout', io.StringIO()),
    ):
        with pytest.raises(LocalCommandExit) as raised:
            fn(*args, **kwargs)
    return raised.value


class TestChangedConfigCheck:
    """``local run``'s check that a changed config boots: the image failing is
    the CLI's; the customer's runtime, files or ports are theirs."""

    def _check(
        self,
        *,
        returncode=0,
        state=None,
        first_error=None,
        free_port=None,
        fingerprints=({}, {}),
    ):
        fingerprints = iter(fingerprints)
        with (
            patch.object(run_mod, 'remove_config_check'),
            patch.object(
                run_mod,
                'config_fingerprint',
                side_effect=lambda: next(fingerprints),
            ),
            patch.object(
                run_mod,
                '_find_free_port',
                side_effect=free_port,
                return_value=4001,
            ),
            patch.object(run_mod, 'ensure_mailpit_network'),
            patch.object(run_mod, 'runtime_cli', return_value='docker'),
            patch.object(
                run_mod.subprocess,
                'run',
                return_value=SimpleNamespace(returncode=returncode),
            ),
            patch.object(
                run_mod, '_runtime_error', return_value='docker said no'
            ),
            patch.object(run_mod, '_poll_stack', return_value=state),
            patch.object(
                run_mod, '_first_error_line', return_value=first_error
            ),
        ):
            return _raised(
                run_mod._check_changed_config_boots,
                Output(json_mode=True),
                'demo',
                'image',
                [],
                {},
                ['amplify.jsonc'],
                4000,
            )

    def test_the_runtime_refusing_the_check_is_the_customers(self):
        exit_ = self._check(returncode=125)
        assert (exit_.kind, exit_.category) == (
            'config_not_applied',
            CUSTOMER_ERROR,
        )

    def test_the_image_stopping_is_the_clis(self):
        exit_ = self._check(state=run_mod._EXITED, first_error='panic: boom')
        assert (exit_.kind, exit_.category) == (
            'config_not_applied',
            CLI_ERROR,
        )

    def test_the_auth_server_refusing_the_config_is_the_customers(self):
        exit_ = self._check(
            state=run_mod._EXITED,
            first_error=f'{run_mod.AUTH_FATAL_MARKER} bad client',
        )
        assert (exit_.kind, exit_.category) == (
            'config_not_applied',
            CUSTOMER_ERROR,
        )

    def test_the_image_never_becoming_healthy_is_the_clis(self):
        exit_ = self._check(state=run_mod._TIMED_OUT)
        assert exit_.category == CLI_ERROR

    def test_files_edited_during_the_check_are_the_customers(self):
        exit_ = self._check(
            state=run_mod._HEALTHY,
            fingerprints=({}, {'amplify.jsonc': 'new'}),
        )
        assert exit_.category == CUSTOMER_ERROR

    def test_no_free_port_is_the_customers(self):
        exit_ = self._check(free_port=RuntimeError('no free port'))
        assert exit_.category == CUSTOMER_ERROR


def test_a_running_stack_that_never_passes_its_health_check_is_the_clis():
    with (
        patch.object(run_mod, '_running_port', return_value=3001),
        patch.object(run_mod, '_poll_stack', return_value=run_mod._TIMED_OUT),
    ):
        exit_ = _raised(
            run_mod._fail_unless_running_stack_answers,
            Output(json_mode=True),
            'demo-local',
            {},
            {'endpoint': 'http://localhost:3001'},
        )
    assert (exit_.kind, exit_.category) == ('connection_error', CLI_ERROR)


@pytest.mark.parametrize(
    'apply_kind, category',
    [
        ('apply_error', CLI_ERROR),
        ('http_500', CLI_ERROR),
        ('http_400', CUSTOMER_ERROR),
        ('out_of_order', CUSTOMER_ERROR),
    ],
)
def test_a_failed_migration_is_blamed_on_the_applys_own_kind(
    apply_kind, category
):
    error = apply_mod.MigrationError(
        apply_kind, 'boom', migration='0001_a.sql'
    )
    exit_ = _raised(
        run_mod._migration_failed,
        Output(json_mode=True),
        error,
        'http://localhost:3001',
        {},
        'aws amplifygen3 local migration apply',
    )
    assert (exit_.kind, exit_.category) == ('migration_failed', category)


def _http_error(code):
    return urllib.error.HTTPError(
        'http://localhost:3001/mgmt/apply',
        code,
        'error',
        {},
        io.BytesIO(b'{}'),
    )


@pytest.mark.parametrize(
    'side_effect, category',
    [
        (_http_error(400), CUSTOMER_ERROR),
        (_http_error(500), CLI_ERROR),
        (json.JSONDecodeError('x', '', 0), CLI_ERROR),
        (ValueError('unknown url type'), CUSTOMER_ERROR),
    ],
)
def test_a_failed_reset_is_blamed_by_what_the_backend_answered(
    side_effect, category
):
    with patch.object(
        reset_mod._apply, '_post_apply', side_effect=side_effect
    ):
        exit_ = _raised(
            reset_mod._apply_or_error,
            Output(json_mode=True),
            'http://localhost:3001',
            'select 1',
            '__reset__',
            on_failure='retry',
        )
    assert (exit_.kind, exit_.category) == ('reset_failed', category)
