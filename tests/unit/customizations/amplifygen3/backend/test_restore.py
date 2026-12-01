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
"""Unit tests for ``aws amplifygen3 backend restore`` / ``restore-window``."""

import datetime
import io
import json
import unittest
from unittest.mock import MagicMock, patch

import jmespath

from awscli.customizations.amplifygen3.backend import restore as restore_mod
from awscli.customizations.amplifygen3.backend.restore import (
    BackendRestoreCommand,
    BackendRestoreWindowCommand,
    PRODUCTION_BRANCH,
    PRODUCTION_ENVIRONMENT,
    _print_restore_started,
    _print_window,
    _resolve_production_branch_arn,
    parse_restore_to_time,
)
from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
)

_APP = 'my-app'
_BRANCH_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/environment/'
    'production/branch/production'
)
_RESTORED_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/environment/'
    'production/branch/production-1762400000'
)
_EARLIEST = '2026-11-01T00:00:00Z'
_LATEST = '2026-11-06T12:00:00Z'


def _args(app=_APP, config=None, branch_arn=None, restore_to_time=None):
    args = MagicMock()
    args.app = app
    args.config = config
    args.branch_arn = branch_arn
    args.restore_to_time = restore_to_time
    return args


def _globals(output=None, query=None):
    pg = MagicMock()
    pg.region = 'us-east-1'
    pg.endpoint_url = None
    pg.output = output
    pg.query = query
    pg.color = 'off'
    return pg


def _session():
    """A session mock whose ``output`` config resolves to a real format."""
    session = MagicMock()
    session.get_config_variable.return_value = 'json'
    return session


def _api(window=None, branch_arn=_BRANCH_ARN, restored=_RESTORED_ARN):
    api = MagicMock()
    api.get_branch.return_value = (
        {'BranchArn': branch_arn} if branch_arn else {}
    )
    payload = {'ResponseMetadata': {'RequestId': 'r1'}}
    payload.update(
        window
        if window is not None
        else {
            'EarliestRestorableTime': _EARLIEST,
            'LatestRestorableTime': _LATEST,
        }
    )
    api.get_restore_window.return_value = payload
    api.restore_branch.return_value = {
        'BranchArn': restored,
        'ResponseMetadata': {'RequestId': 'r2'},
    }
    return api


def _run(command_cls, api, args=None, globals_=None):
    """Run a restore leaf; return ``(rc, stdout)``."""
    cmd = command_cls(_session())
    out = io.StringIO()
    with (
        patch.object(restore_mod, 'AmplifyApiClient', return_value=api),
        patch.object(restore_mod, 'validate_aws_credentials'),
        patch('sys.stdout', out),
        patch('awscli.customizations.amplifygen3.base.TelemetryRecorder'),
    ):
        rc = cmd._run_main(args or _args(), globals_ or _globals())
    return rc, out.getvalue()


class TestParseRestoreToTime(unittest.TestCase):
    def test_trailing_z_is_utc(self):
        parsed = parse_restore_to_time('2026-11-03T14:30:00Z')
        self.assertEqual(parsed.tzinfo, datetime.timezone.utc)
        self.assertEqual(parsed.hour, 14)

    def test_lowercase_z_is_accepted(self):
        parsed = parse_restore_to_time('2026-11-03T14:30:00z')
        self.assertEqual(parsed.tzinfo, datetime.timezone.utc)

    def test_explicit_utc_offset(self):
        parsed = parse_restore_to_time('2026-11-03T14:30:00+00:00')
        self.assertEqual(parsed.utcoffset(), datetime.timedelta(0))

    def test_non_utc_offset_is_preserved(self):
        parsed = parse_restore_to_time('2026-11-03T14:30:00+05:30')
        self.assertEqual(
            parsed.utcoffset(),
            datetime.timedelta(hours=5, minutes=30),
        )

    def test_naive_value_is_read_as_utc(self):
        """A bare timestamp must not take the host's zone.

        The same string would otherwise mean different instants on two
        machines.
        """
        parsed = parse_restore_to_time('2026-11-03T14:30:00')
        self.assertEqual(parsed.tzinfo, datetime.timezone.utc)

    def test_surrounding_whitespace_is_tolerated(self):
        parsed = parse_restore_to_time('  2026-11-03T14:30:00Z  ')
        self.assertEqual(parsed.hour, 14)

    def test_empty_is_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_restore_to_time('')
        self.assertIn('must not be empty', str(ctx.exception))

    def test_whitespace_only_is_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_restore_to_time('   ')
        self.assertIn('must not be empty', str(ctx.exception))

    def test_none_is_rejected(self):
        with self.assertRaises(ValidationError):
            parse_restore_to_time(None)

    def test_garbage_is_rejected_with_an_iso_hint(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_restore_to_time('not-a-timestamp')
        self.assertIn('is not a valid timestamp', str(ctx.exception))
        self.assertIn('2026-11-03T14:30:00Z', ctx.exception.hint)

    def test_rejected_value_is_echoed_verbatim(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_restore_to_time('03/11/2026')
        self.assertIn('03/11/2026', str(ctx.exception))

    def test_pre_epoch_is_rejected(self):
        """No window can contain it, and it has no valid branch name."""
        with self.assertRaises(ValidationError) as ctx:
            parse_restore_to_time('1969-07-20T20:17:00Z')
        self.assertIn('before 1970-01-01', str(ctx.exception))

    def test_epoch_itself_is_allowed(self):
        # Only a negative timestamp is refused, so the boundary passes
        # the shape check and the service decides.
        parsed = parse_restore_to_time('1970-01-01T00:00:00Z')
        self.assertEqual(parsed.timestamp(), 0)


class TestResolveProductionBranchArn(unittest.TestCase):
    def test_explicit_branch_arn_wins_and_costs_no_call(self):
        api = _api()
        arn = _resolve_production_branch_arn(
            api,
            _args(branch_arn=_BRANCH_ARN),
            _APP,
        )
        self.assertEqual(arn, _BRANCH_ARN)
        api.get_branch.assert_not_called()

    def test_lookup_targets_production_branch_in_production_env(self):
        api = _api()
        arn = _resolve_production_branch_arn(api, _args(), _APP)
        self.assertEqual(arn, _BRANCH_ARN)
        api.get_branch.assert_called_once_with(
            _APP,
            PRODUCTION_ENVIRONMENT,
            PRODUCTION_BRANCH,
        )

    def test_branch_without_an_arn_is_a_validation_error(self):
        api = _api(branch_arn=None)
        with self.assertRaises(ValidationError) as ctx:
            _resolve_production_branch_arn(api, _args(), _APP)
        self.assertIn('nothing to restore from', str(ctx.exception))
        self.assertIn('--branch-arn', ctx.exception.hint)

    def test_missing_branch_is_a_validation_error(self):
        api = _api()
        api.get_branch.return_value = None
        with self.assertRaises(ValidationError):
            _resolve_production_branch_arn(api, _args(), _APP)


class TestRestoreWindowCall(unittest.TestCase):
    def test_calls_get_restore_window_with_the_resolved_arn(self):
        api = _api()
        rc, _ = _run(BackendRestoreWindowCommand, api)
        self.assertEqual(rc, 0)
        api.get_restore_window.assert_called_once_with(_BRANCH_ARN)

    def test_explicit_branch_arn_skips_the_lookup(self):
        api = _api()
        _run(
            BackendRestoreWindowCommand,
            api,
            args=_args(branch_arn='arn:aws:amplifygen3:::app/x/b'),
        )
        api.get_branch.assert_not_called()
        api.get_restore_window.assert_called_once_with(
            'arn:aws:amplifygen3:::app/x/b',
        )


class TestRestoreWindowHumanOutput(unittest.TestCase):
    def test_both_bounds_are_rendered(self):
        _, out = _run(BackendRestoreWindowCommand, _api())
        self.assertIn(
            f"Restore window for the production branch of app '{_APP}'", out
        )
        self.assertIn(f'Earliest: {format_timestamp(_EARLIEST)}', out)
        self.assertIn(f'Latest:   {format_timestamp(_LATEST)}', out)

    def test_points_at_the_restore_command_next(self):
        _, out = _run(BackendRestoreWindowCommand, _api())
        self.assertIn('aws amplifygen3 backend restore --restore-to-time', out)

    def test_no_window_is_reported_as_such_not_as_an_error(self):
        rc, out = _run(BackendRestoreWindowCommand, _api(window={}))
        self.assertEqual(rc, 0)
        self.assertIn('has no restorable window yet', out)
        self.assertIn('continuous backups', out)

    def test_no_window_does_not_render_a_range(self):
        _, out = _run(BackendRestoreWindowCommand, _api(window={}))
        self.assertNotIn('Earliest:', out)

    def test_one_bound_alone_reports_what_came_back(self):
        """Both bounds move together by contract.

        One alone means the contract moved, so the command renders what
        it got rather than inventing the other half.
        """
        _, out = _run(
            BackendRestoreWindowCommand,
            _api(window={'EarliestRestorableTime': _EARLIEST}),
        )
        self.assertIn('Restore window', out)
        self.assertIn(format_timestamp(_EARLIEST), out)
        self.assertNotIn('no restorable window yet', out)

    def test_print_window_writes_to_the_given_stream(self):
        out = io.StringIO()
        _print_window(
            {
                'EarliestRestorableTime': _EARLIEST,
                'LatestRestorableTime': _LATEST,
            },
            _APP,
            stream=out,
        )
        self.assertIn('Restore window', out.getvalue())


class TestRestoreWindowStructuredOutput(unittest.TestCase):
    def test_json_carries_both_bounds(self):
        _, out = _run(
            BackendRestoreWindowCommand,
            _api(),
            globals_=_globals(output='json'),
        )
        payload = json.loads(out)
        self.assertEqual(payload['EarliestRestorableTime'], _EARLIEST)
        self.assertEqual(payload['LatestRestorableTime'], _LATEST)

    def test_json_strips_response_metadata(self):
        _, out = _run(
            BackendRestoreWindowCommand,
            _api(),
            globals_=_globals(output='json'),
        )
        self.assertNotIn('ResponseMetadata', json.loads(out))

    def test_json_omits_the_human_view(self):
        _, out = _run(
            BackendRestoreWindowCommand,
            _api(),
            globals_=_globals(output='json'),
        )
        self.assertNotIn('Restore window for', out)

    def test_empty_window_json_emits_nothing_rather_than_a_message(self):
        """No window under ``--output json`` prints no payload at all.

        ``JSONFormatter._format_response`` suppresses an empty dict
        (``awscli/formatter.py``: ``if response != {}``), so this emits
        an empty stream rather than ``{}``. Asserted as the behavior
        callers actually get -- a script piping this to a JSON parser
        has nothing to read. The suppression is shared AWS CLI
        behavior, not this command's, so it is pinned here rather than
        worked around.

        What matters for this leaf is the negative: the human
        "no restorable window yet" sentence must not leak into a
        structured read.
        """
        _, out = _run(
            BackendRestoreWindowCommand,
            _api(window={}),
            globals_=_globals(output='json'),
        )
        self.assertEqual(out, '')
        self.assertNotIn('no restorable window yet', out)


class TestRestoreWindowArgTable(unittest.TestCase):
    def test_offers_app_config_and_branch_arn_only(self):
        table = BackendRestoreWindowCommand(_session())._build_arg_table()
        self.assertIn('app', table)
        self.assertIn('config', table)
        self.assertIn('branch-arn', table)

    def test_offers_no_env_or_name(self):
        """Restore applies to exactly one branch.

        Naming another would only invite the error the service returns.
        """
        table = BackendRestoreWindowCommand(_session())._build_arg_table()
        self.assertNotIn('env', table)
        self.assertNotIn('name', table)


class TestRestoreCall(unittest.TestCase):
    def test_calls_restore_branch_with_arn_and_parsed_time(self):
        api = _api()
        rc, _ = _run(
            BackendRestoreCommand,
            api,
            args=_args(restore_to_time='2026-11-03T14:30:00Z'),
        )
        self.assertEqual(rc, 0)
        api.restore_branch.assert_called_once()
        arn, when = api.restore_branch.call_args.args
        self.assertEqual(arn, _BRANCH_ARN)
        self.assertEqual(
            when,
            datetime.datetime(
                2026,
                11,
                3,
                14,
                30,
                tzinfo=datetime.timezone.utc,
            ),
        )

    def test_a_datetime_is_sent_not_the_raw_string(self):
        api = _api()
        _run(
            BackendRestoreCommand,
            api,
            args=_args(restore_to_time='2026-11-03T14:30:00Z'),
        )
        _, when = api.restore_branch.call_args.args
        self.assertIsInstance(when, datetime.datetime)

    def test_bad_timestamp_is_refused_before_any_call(self):
        """Parsing comes first, so a typo costs no credential check."""
        api = _api()
        cmd = BackendRestoreCommand(_session())
        with (
            patch.object(restore_mod, 'AmplifyApiClient', return_value=api),
            patch.object(restore_mod, 'validate_aws_credentials') as validate,
            patch('sys.stdout', io.StringIO()),
            patch('awscli.customizations.amplifygen3.base.TelemetryRecorder'),
        ):
            with self.assertRaises(ValidationError):
                cmd._execute(
                    _args(restore_to_time='nope'),
                    _globals(),
                )
        validate.assert_not_called()
        api.restore_branch.assert_not_called()
        api.get_branch.assert_not_called()


class TestRestoreHumanOutput(unittest.TestCase):
    def test_reports_the_new_branch_name_not_the_arn(self):
        """Every follow-up command takes the name."""
        _, out = _run(
            BackendRestoreCommand,
            _api(),
            args=_args(restore_to_time='2026-11-03T14:30:00Z'),
        )
        self.assertIn('New branch: production-1762400000', out)

    def test_says_production_is_unchanged(self):
        _, out = _run(
            BackendRestoreCommand,
            _api(),
            args=_args(restore_to_time='2026-11-03T14:30:00Z'),
        )
        self.assertIn('production is unchanged', out)
        self.assertIn('no deployment uses the new branch', out)

    def test_renders_the_targeted_point_in_time(self):
        _, out = _run(
            BackendRestoreCommand,
            _api(),
            args=_args(restore_to_time='2026-11-03T14:30:00Z'),
        )
        expected = format_timestamp(
            datetime.datetime(
                2026,
                11,
                3,
                14,
                30,
                tzinfo=datetime.timezone.utc,
            )
        )
        self.assertIn(expected, out)

    def test_offers_branch_get_next(self):
        _, out = _run(
            BackendRestoreCommand,
            _api(),
            args=_args(restore_to_time='2026-11-03T14:30:00Z'),
        )
        self.assertIn('aws amplifygen3 branch get', out)
        self.assertIn(f'--env {PRODUCTION_ENVIRONMENT}', out)
        # Deleting the branch is cleanup, not the next step.
        self.assertNotIn('aws amplifygen3 branch delete', out)

    def test_says_branch_get_shows_the_restore_status(self):
        _, out = _run(
            BackendRestoreCommand,
            _api(),
            args=_args(restore_to_time='2026-11-03T14:30:00Z'),
        )
        self.assertIn('CREATING while it restores, READY when done', out)

    def test_falls_back_to_the_arn_when_there_is_no_name_segment(self):
        out = io.StringIO()
        _print_restore_started(
            {'BranchArn': 'noslashes'},
            datetime.datetime(2026, 11, 3, tzinfo=datetime.timezone.utc),
            stream=out,
        )
        self.assertIn('New branch: noslashes', out.getvalue())

    def test_placeholder_when_the_response_carries_no_arn(self):
        out = io.StringIO()
        _print_restore_started(
            {},
            datetime.datetime(2026, 11, 3, tzinfo=datetime.timezone.utc),
            stream=out,
        )
        self.assertIn('<branch>', out.getvalue())


class TestRestoreStructuredOutput(unittest.TestCase):
    def test_json_carries_the_new_branch_arn(self):
        _, out = _run(
            BackendRestoreCommand,
            _api(),
            args=_args(restore_to_time='2026-11-03T14:30:00Z'),
            globals_=_globals(output='json'),
        )
        self.assertEqual(json.loads(out)['BranchArn'], _RESTORED_ARN)

    def test_json_strips_response_metadata(self):
        _, out = _run(
            BackendRestoreCommand,
            _api(),
            args=_args(restore_to_time='2026-11-03T14:30:00Z'),
            globals_=_globals(output='json'),
        )
        self.assertNotIn('ResponseMetadata', json.loads(out))

    def test_json_omits_the_human_banner(self):
        _, out = _run(
            BackendRestoreCommand,
            _api(),
            args=_args(restore_to_time='2026-11-03T14:30:00Z'),
            globals_=_globals(output='json'),
        )
        self.assertNotIn('New branch:', out)

    def test_query_alone_selects_structured_output(self):
        _, out = _run(
            BackendRestoreCommand,
            _api(),
            args=_args(restore_to_time='2026-11-03T14:30:00Z'),
            globals_=_globals(query=jmespath.compile('BranchArn')),
        )
        self.assertNotIn('New branch:', out)
        self.assertIn(_RESTORED_ARN, out)


class TestRestoreArgTable(unittest.TestCase):
    def test_restore_to_time_is_documented_as_required(self):
        # Not required at the argparse layer, so an interactive run can be
        # asked for it; the help still shows [required].
        table = BackendRestoreCommand(_session())._build_arg_table()
        self.assertIn('restore-to-time', table)
        self.assertFalse(table['restore-to-time'].required)
        self.assertTrue(table['restore-to-time']._DOCUMENT_AS_REQUIRED)


class TestRestoreToTimePrompt(unittest.TestCase):
    """Without --restore-to-time an interactive run shows the window and asks
    for the time; a headless one is refused before any call."""

    def _run(self, api, replies=('2026-11-03T14:30:00Z',), ci=False):
        cmd = BackendRestoreCommand(_session())
        out, err = io.StringIO(), io.StringIO()
        replies = iter(replies)
        with (
            patch.object(restore_mod, 'AmplifyApiClient', return_value=api),
            patch.object(restore_mod, 'validate_aws_credentials') as validate,
            patch.dict('os.environ', {'CI': 'true'} if ci else {}),
            patch('builtins.input', lambda *a: next(replies)),
            patch('sys.stdout', out),
            patch('sys.stderr', err),
            patch('awscli.customizations.amplifygen3.base.TelemetryRecorder'),
        ):
            rc = cmd._run_main(_args(), _globals())
        return rc, out.getvalue(), err.getvalue(), validate

    def test_shows_the_window_then_restores_to_the_time_typed(self):
        api = _api()
        rc, out, err, _ = self._run(api)
        self.assertEqual(rc, 0)
        api.get_restore_window.assert_called_once_with(_BRANCH_ARN)
        self.assertIn(f'Earliest: {format_timestamp(_EARLIEST)}', err)
        self.assertIn(f'Latest:   {format_timestamp(_LATEST)}', err)
        self.assertIn('Enter the point in time to restore to', err)
        _, when = api.restore_branch.call_args.args
        self.assertEqual(
            when,
            datetime.datetime(
                2026,
                11,
                3,
                14,
                30,
                tzinfo=datetime.timezone.utc,
            ),
        )
        self.assertIn('Restoring the production branch', out)

    def test_an_unreadable_window_still_asks(self):
        api = _api()
        api.get_restore_window.side_effect = restore_mod.AmplifyError('denied')
        rc, _, err, _ = self._run(api)
        self.assertEqual(rc, 0)
        self.assertNotIn('Earliest', err)
        api.restore_branch.assert_called_once()

    def test_a_typed_time_that_is_not_a_timestamp_is_refused(self):
        api = _api()
        rc, _, err, _ = self._run(api, replies=('yesterday',))
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn("'yesterday' is not a valid timestamp", err)
        api.restore_branch.assert_not_called()

    def test_ci_is_refused_before_any_call(self):
        api = _api()
        rc, _, err, validate = self._run(api, ci=True)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--restore-to-time is required', err)
        validate.assert_not_called()
        api.get_branch.assert_not_called()
        api.restore_branch.assert_not_called()

    def test_offers_branch_arn_but_no_env(self):
        table = BackendRestoreCommand(_session())._build_arg_table()
        self.assertIn('branch-arn', table)
        self.assertNotIn('env', table)

    def test_description_says_production_is_untouched(self):
        self.assertIn(
            'Production itself is left untouched',
            BackendRestoreCommand.DESCRIPTION,
        )

    def test_description_says_restoring_twice_is_idempotent(self):
        self.assertIn(
            'returns the same branch', BackendRestoreCommand.DESCRIPTION
        )
