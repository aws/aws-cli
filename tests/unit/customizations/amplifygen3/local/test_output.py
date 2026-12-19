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
import argparse
import contextlib
import io
import json
import os
import tempfile
import unittest
import unittest.mock

from awscli.customizations.amplifygen3.local import _runtime
from awscli.customizations.amplifygen3.local import init as init_mod
from awscli.customizations.amplifygen3.local import _shared
from awscli.customizations.amplifygen3.local import status as status_mod
from awscli.customizations.amplifygen3.local._config import (
    not_initialized_error,
)
from awscli.customizations.amplifygen3.output import NextStep
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
    label,
)


def _session():
    """A botocore session double for running a leaf through ``_run_main``,
    which registers telemetry handlers and reads config off it."""
    session = unittest.mock.MagicMock()
    session.get_config_variable.return_value = None
    return session


# A script asks for JSON with --output json; stdout being a pipe does not.
_JSON_GLOBALS = argparse.Namespace(output='json', query=None, color='auto')


class InitArgs:
    def __init__(self, **kwargs):
        self.app = kwargs.get('app')
        self.type = kwargs.get('type')
        self.config = kwargs.get('config', 'amplify.jsonc')
        self.force = kwargs.get('force', False)


class _TmpCwd(unittest.TestCase):
    def _in_tmp_dir(self):
        # LIFO cleanup: restore cwd before removing the dir (Windows-safe).
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, cwd)
        os.chdir(tmp.name)
        return tmp.name


class TestDeferredWarnings(unittest.TestCase):
    def _capture(self, fn):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            try:
                fn()
            except LocalCommandExit:
                pass
        return stdout.getvalue(), stderr.getvalue()

    def test_default_prints_warning_as_its_own_line(self):
        out = Output(json_mode=True)
        stdout, _ = self._capture(
            lambda: (out.warn('w'), out.success('done', data={'a': 1}))
        )
        self.assertEqual(len(stdout.splitlines()), 2)

    def test_deferred_warning_folds_into_success(self):
        out = Output(json_mode=True, defer_warnings=True)
        stdout, _ = self._capture(
            lambda: (
                out.warn('w1'),
                out.warn('w2'),
                out.success('done', data={'a': 1}),
            )
        )
        payload = json.loads(stdout)
        self.assertEqual(payload['warnings'], ['w1', 'w2'])
        self.assertEqual(payload['data'], {'a': 1})

    def test_deferred_warning_folds_into_error(self):
        out = Output(json_mode=True, defer_warnings=True)
        stdout, stderr = self._capture(
            lambda: (out.warn('w'), out.error('boom', 'bad'))
        )
        self.assertEqual(stdout, '')
        self.assertEqual(json.loads(stderr)['warnings'], ['w'])

    def test_error_carries_data_beside_it(self):
        out = Output(json_mode=True)
        _, stderr = self._capture(
            lambda: out.error('boom', 'bad', data={'endpoint': 'http://x'})
        )
        payload = json.loads(stderr)
        self.assertIs(payload['ok'], False)
        self.assertEqual(payload['error'], {'kind': 'boom', 'message': 'bad'})
        self.assertEqual(payload['data'], {'endpoint': 'http://x'})

    def test_error_without_data_has_no_data_key(self):
        out = Output(json_mode=True)
        _, stderr = self._capture(lambda: out.error('boom', 'bad'))
        self.assertNotIn('data', json.loads(stderr))

    def test_human_error_lists_its_data(self):
        out = Output(json_mode=False)
        _, stderr = self._capture(
            lambda: out.error(
                'boom', 'bad', resolution='fix', data={'endpoint': 'http://x'}
            )
        )
        self.assertEqual(
            stderr.splitlines(),
            ['✗ bad', '  Hint: fix', '  Endpoint: http://x'],
        )

    def test_no_warnings_key_when_none_raised(self):
        out = Output(json_mode=True, defer_warnings=True)
        stdout, _ = self._capture(lambda: out.success('done'))
        self.assertNotIn('warnings', json.loads(stdout))


class TestNextSteps(unittest.TestCase):
    """A terminal prints each step's purpose, then its command under it; JSON
    keeps the text ``next_steps`` carried before."""

    _STEPS = [
        NextStep(None, None, json_text='Edit x.sql with your SQL'),
        NextStep(
            'Edit x.sql with your SQL, then apply it',
            'aws amplifygen3 local migration apply',
        ),
        NextStep(
            'Start it again',
            'aws amplifygen3 local run',
            json_text='aws amplifygen3 local run  (restart)',
        ),
    ]

    def _print(self, json_mode):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            Output(json_mode=json_mode).success('Done', next_steps=self._STEPS)
        return stdout.getvalue()

    def test_a_terminal_gets_the_purpose_then_the_command(self):
        self.assertEqual(
            self._print(json_mode=False).splitlines(),
            [
                '✓ Done',
                '',
                'Next:',
                '  Edit x.sql with your SQL, then apply it:',
                '    aws amplifygen3 local migration apply',
                '  Start it again:',
                '    aws amplifygen3 local run',
            ],
        )

    def test_json_keeps_the_next_steps_text(self):
        self.assertEqual(
            json.loads(self._print(json_mode=True))['next_steps'],
            [
                'Edit x.sql with your SQL',
                'aws amplifygen3 local migration apply',
                'aws amplifygen3 local run  (restart)',
            ],
        )

    def test_json_leaves_out_a_terminal_only_step(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            Output(json_mode=True).success(
                'Done',
                next_steps=[
                    NextStep(
                        'Check it',
                        'aws amplifygen3 local status',
                        in_json=False,
                    ),
                ],
            )
        self.assertNotIn('next_steps', json.loads(stdout.getvalue()))


class TestFooter(unittest.TestCase):
    """A footer prints last in a terminal, in a block of its own after the
    next steps; in JSON mode it goes to stderr, and stdout holds only the
    document it held before."""

    _FOOTER = 'Tip for you:\n  echo tip\n'
    _STEPS = [NextStep('Start it', 'aws amplifygen3 local run')]

    def _print(self, json_mode, footer=_FOOTER):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            Output(json_mode=json_mode).success(
                'Done',
                next_steps=self._STEPS,
                footer=footer,
            )
        return stdout.getvalue(), stderr.getvalue()

    def test_a_terminal_prints_it_after_the_next_steps(self):
        stdout, stderr = self._print(json_mode=False)
        self.assertEqual(
            stdout,
            '✓ Done\n'
            '\n'
            'Next:\n'
            '  Start it:\n'
            '    aws amplifygen3 local run\n'
            '\n'
            'Tip for you:\n'
            '  echo tip\n',
        )
        self.assertEqual(stderr, '')

    def test_json_mode_puts_it_on_stderr_and_keeps_the_document(self):
        stdout, stderr = self._print(json_mode=True)
        without, _ = self._print(json_mode=True, footer=None)
        self.assertEqual(stdout, without)
        json.loads(stdout)
        self.assertEqual(stderr, self._FOOTER)


class TestHumanSymbols(unittest.TestCase):
    """No emoji in a terminal: the CLI's check mark before the
    text and the word "Warning"."""

    def _human(self, fn, json_mode=False):
        stdout = io.StringIO()
        with (
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            try:
                fn(Output(json_mode=json_mode))
            except LocalCommandExit:
                pass
        return stdout.getvalue().splitlines()

    def test_success_puts_the_check_mark_before_the_message(self):
        lines = self._human(lambda out: out.success('Created x'))
        self.assertEqual(lines, ['✓ Created x'])

    def test_the_block_starts_two_spaces_in_from_the_message(self):
        # The mark moves the message right by two, so its block moves too.
        lines = self._human(
            lambda out: out.success('Created x', data={'app': 'demo'})
        )
        self.assertEqual(lines, ['✓ Created x', '    App: demo'])

    def test_without_a_mark_the_block_stays_at_two(self):
        lines = self._human(
            lambda out: out.success(
                'Status: Stopped', data={'app': 'demo'}, mark=False
            )
        )
        self.assertEqual(lines, ['Status: Stopped', '  App: demo'])

    def test_a_warning_starts_with_the_word(self):
        lines = self._human(lambda out: out.warn('careful'))
        self.assertEqual(lines, ['Warning: careful'])

    def test_a_confirmation_starts_with_the_word(self):
        def confirm(out):
            # The y/N is asked only on a terminal.
            with (
                unittest.mock.patch('sys.stdout.isatty', return_value=True),
                unittest.mock.patch('builtins.input', return_value='n'),
            ):
                out.confirm_destructive(
                    yes=False,
                    command='aws x',
                    description='This deletes y',
                    declined='Nothing was deleted.',
                )

        lines = self._human(confirm)
        self.assertEqual(
            lines, ['Warning: This deletes y', 'Nothing was deleted.']
        )

    def test_json_mode_is_unchanged(self):
        lines = self._human(
            lambda out: out.success('Created x', data={'a': 1}, mark=False),
            json_mode=True,
        )
        self.assertEqual(json.loads(lines[0]), {'ok': True, 'data': {'a': 1}})


class TestAlignedBlocks(unittest.TestCase):
    """A block's values start in one column, one space after its longest label,
    and a line outside a group starts at column 0."""

    def _human(self, fn):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            with contextlib.suppress(LocalCommandExit):
                fn(Output(json_mode=False))
        return stdout.getvalue().splitlines(), stderr.getvalue().splitlines()

    def test_success_lines_its_values_up_after_the_longest_label(self):
        lines, _ = self._human(
            lambda out: out.success(
                'Initialized fullstack app: demo',
                data={
                    'app': 'demo',
                    'type': 'fullstack',
                    'config': 'amplify.jsonc',
                },
            )
        )
        self.assertEqual(
            lines,
            [
                '✓ Initialized fullstack app: demo',
                '    App:    demo',
                '    Type:   fullstack',
                '    Config: amplify.jsonc',
            ],
        )

    def test_a_value_of_several_lines_continues_in_the_value_column(self):
        _, lines = self._human(
            lambda out: out.error(
                'k',
                'Migration failed',
                data={
                    'file': 'a.sql',
                    'migrations_error': 'syntax error\nLINE 1: SELEC',
                },
            )
        )
        self.assertEqual(
            lines[1:],
            [
                '  File:             a.sql',
                '  Migrations error: syntax error',
                '                    LINE 1: SELEC',
            ],
        )

    def test_a_progress_line_outside_a_group_starts_at_column_0(self):
        def run(out):
            out.info('Dropping schema...')
            out.info('Copied', data={'file': 'a.sql'}, style='done')
            out.success(
                'Database reset complete',
                data={'migrations': 1, 'seeded': True},
            )

        lines, _ = self._human(run)
        self.assertEqual(
            lines,
            [
                'Dropping schema...',
                '✓ Copied',
                '    File: a.sql',
                '✓ Database reset complete',
                '    Migrations: 1',
                '    Seeded:     True',
            ],
        )

    def test_a_grouped_command_keeps_lines_outside_a_group_beside_its_titles(
        self,
    ):
        # local run's layout: its groups' titles sit at column 2, so a line
        # printed before the first group does too.
        def run(out):
            out.info("No amplify.local.json found; initializing app 'demo'...")
            out.info('Starting the local backend (demo)...', style='group')
            out.info('Pulled the image')

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            run(Output(json_mode=False, grouped=True))
        self.assertEqual(
            stdout.getvalue().splitlines(),
            [
                "  No amplify.local.json found; initializing app 'demo'...",
                '',
                '  Starting the local backend (demo)...',
                '    · Pulled the image',
            ],
        )

    def test_data_lines_edge_cases(self):
        from awscli.customizations.amplifygen3.output import data_lines

        self.assertEqual(data_lines({}), [])
        # A key that is not a str, and values that are not either.
        self.assertEqual(
            data_lines({1: None, 'ok': True}), ['1:  None', 'Ok: True']
        )
        # A trailing newline adds no line; CRLF ends a line as LF does.
        self.assertEqual(
            data_lines({'sql': 'create table t (\r\n  id int\r\n);\n'}),
            [
                'SQL: create table t (',
                '       id int',
                '     );',
            ],
        )
        self.assertEqual(
            data_lines({'gui_url': 'http://x'}, '  '),
            ['  Local console: http://x'],
        )
        # A list prints one item per line in the value column, and an empty
        # one as the CLI's empty value, never as a Python list.
        self.assertEqual(
            data_lines({'files': ['a.csv', 'b.csv'], 'skipped': []}),
            ['Files:   a.csv', '         b.csv', 'Skipped: -'],
        )

    def test_a_group_keeps_its_title_and_bullets_indented(self):
        def run(out):
            out.info('Starting the local backend...', style='group')
            out.info('Pulled the image')
            out.info('Local backend is running', style='done')

        lines, _ = self._human(run)
        self.assertEqual(
            lines,
            [
                '',
                '  Starting the local backend...',
                '    · Pulled the image',
                '    ✓ Local backend is running',
            ],
        )


class TestDataLabels(unittest.TestCase):
    """Human-mode ``data`` labels use the CLI's sentence case; JSON keys don't change."""

    def _capture(self, fn):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            with contextlib.suppress(LocalCommandExit):
                fn()
        return stdout.getvalue(), stderr.getvalue()

    def test_snake_case_keys_become_sentence_case_labels(self):
        for key, shown in (
            ('app', 'App'),
            ('path', 'Path'),
            ('filename', 'File name'),
            ('client_sdk', 'Client SDK'),
            ('publishable_key', 'Publishable key'),
            ('migrations_error', 'Migrations error'),
            ('migrations_dir', 'Migrations directory'),
            ('db_url', 'DB URL'),
            ('uri', 'URI'),
        ):
            with self.subTest(key=key):
                self.assertEqual(label(key), shown)

    def test_keys_already_spelled_for_people_print_as_given(self):
        for key in (
            'AMPLIFY_BACKEND_URL',
            'Endpoint',
            'local.endpoint',
            'x-api-key',
            '',
        ):
            with self.subTest(key=key):
                self.assertEqual(label(key), key)

    def test_success_info_and_error_print_labels(self):
        out = Output(json_mode=False)
        stdout, _ = self._capture(
            lambda: out.success('Done', data={'client_sdk': 'installed'})
        )
        # Under "✓ Done", two spaces in from "Done".
        self.assertIn('    Client SDK: installed', stdout.splitlines())
        stdout, _ = self._capture(
            lambda: out.info('Step', data={'file_name': 'a.sql'})
        )
        self.assertIn('  File name: a.sql', stdout.splitlines())
        _, stderr = self._capture(
            lambda: out.error('k', 'Bad', data={'migrations_error': 'syntax'})
        )
        self.assertIn('  Migrations error: syntax', stderr.splitlines())

    def test_json_mode_keeps_the_keys(self):
        out = Output(json_mode=True)
        stdout, _ = self._capture(
            lambda: out.success('Done', data={'client_sdk': 'installed'})
        )
        self.assertEqual(
            json.loads(stdout)['data'], {'client_sdk': 'installed'}
        )


class _Terminal:
    """What a pipe reader such as `2>&1 | tail` receives: stdout is block-buffered
    and reaches it only on flush; stderr reaches it at once."""

    def __init__(self):
        self.received = []
        self._pending = []
        terminal = self

        class _Stdout(io.StringIO):
            def write(self, text):
                terminal._pending.append(text)
                return len(text)

            def flush(self):
                terminal.received.extend(terminal._pending)
                terminal._pending = []

        class _Stderr(io.StringIO):
            def write(self, text):
                terminal.received.append(text)
                return len(text)

        self.stdout = _Stdout()
        self.stderr = _Stderr()


class TestErrorFollowsProgress(unittest.TestCase):
    """An error prints after the progress lines before it, so a reader of the merged
    streams does not see an `ok` line as the last word."""

    def test_progress_printed_before_an_error_reaches_the_reader_first(self):
        terminal = _Terminal()
        out = Output(json_mode=True)
        with (
            contextlib.redirect_stdout(terminal.stdout),
            contextlib.redirect_stderr(terminal.stderr),
        ):
            out.info("Starting the local backend (demo)...")
            with self.assertRaises(LocalCommandExit):
                out.error(
                    "stack_exited", "The local stack stopped while starting."
                )
        received = [
            json.loads(line)
            for line in "".join(terminal.received).splitlines()
        ]
        self.assertEqual(
            [payload["ok"] for payload in received], [True, False]
        )

    def test_each_event_reaches_the_reader_when_it_is_printed(self):
        terminal = _Terminal()
        with contextlib.redirect_stdout(terminal.stdout):
            out = Output(json_mode=True)
            out.info("Pulling the local backend image...")
            out.warn("Using the cached image.")
            self.assertEqual(
                [
                    json.loads(line)
                    for line in "".join(terminal.received).splitlines()
                ],
                [
                    {"ok": True, "info": "Pulling the local backend image..."},
                    {"ok": True, "warning": "Using the cached image."},
                ],
            )

    def test_a_reader_that_went_away_does_not_stop_the_events(self):
        class _GoneStdout(io.StringIO):
            def flush(self):
                raise BrokenPipeError(32, "Broken pipe")

        with contextlib.redirect_stdout(_GoneStdout()):
            Output(json_mode=True).info("Starting the local backend (demo)...")

    def test_a_reader_that_went_away_does_not_cost_the_error(self):
        class _GoneStdout(io.StringIO):
            def flush(self):
                raise BrokenPipeError(32, "Broken pipe")

        stderr = io.StringIO()
        with (
            contextlib.redirect_stdout(_GoneStdout()),
            contextlib.redirect_stderr(stderr),
        ):
            with self.assertRaises(LocalCommandExit) as raised:
                Output(json_mode=True).error(
                    "stack_exited", "The local stack stopped."
                )
        self.assertEqual(raised.exception.code, 255)
        self.assertEqual(
            json.loads(stderr.getvalue())["error"]["kind"], "stack_exited"
        )


class TestProgressLinesAreNotResults(unittest.TestCase):
    """A reader of stdout can tell a progress line from a result: progress carries its
    text as `info`, a warning as `warning`, and a result line has neither."""

    def test_a_failed_command_leaves_only_marked_progress_on_stdout(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        out = Output(json_mode=True)
        with (
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            out.info("Pulling the local backend image...")
            out.warn("Image pull failed; using the cached image.")
            with self.assertRaises(LocalCommandExit):
                out.error(
                    "pull_failed",
                    "The local backend image could not be pulled.",
                )
        lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(
            lines,
            [
                {"ok": True, "info": "Pulling the local backend image..."},
                {
                    "ok": True,
                    "warning": "Image pull failed; using the cached image.",
                },
            ],
        )
        self.assertEqual(
            json.loads(stderr.getvalue())["error"]["kind"], "pull_failed"
        )

    def test_the_result_carries_no_info(self):
        stdout = io.StringIO()
        out = Output(json_mode=True)
        with contextlib.redirect_stdout(stdout):
            out.info("Starting the local backend (demo)...", data={"step": 1})
            out.success(
                "Local backend is running",
                data={"endpoint": "http://localhost:3001"},
            )
        progress, result = [
            json.loads(line) for line in stdout.getvalue().splitlines()
        ]
        self.assertEqual(
            progress,
            {
                "ok": True,
                "info": "Starting the local backend (demo)...",
                "data": {"step": 1},
            },
        )
        self.assertNotIn("info", result)


class TestInitSingleJsonDocument(_TmpCwd):
    def test_rerun_emits_one_parseable_document(self):
        """Re-running init keeps existing scaffold files; in JSON mode the
        whole run must still be one json.loads-able document."""
        self._in_tmp_dir()
        args = InitArgs(app='g', type='fullstack')
        init_mod.cmd_init(args, Output(json_mode=True))
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            # --output json puts _run_main's Output in JSON mode.
            rc = init_mod.LocalInitCommand(_session())._run_main(
                args, _JSON_GLOBALS
            )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout.getvalue())
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['data']['app'], 'g')
        self.assertEqual(
            sorted(
                f for f in os.listdir('.') if f.endswith(('.jsonc', '.yaml'))
            ),
            ['amplify.jsonc'],
        )


class TestNotInitializedError(_TmpCwd):
    def _error(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(LocalCommandExit) as ctx:
                not_initialized_error(Output(json_mode=True))
        self.assertEqual(ctx.exception.code, 253)
        return json.loads(stderr.getvalue())['error']

    def test_missing_file(self):
        self._in_tmp_dir()
        err = self._error()
        self.assertEqual(err['kind'], 'not_initialized')
        self.assertIn('No amplify.local.json found', err['message'])

    def test_corrupt_file_is_not_reported_as_missing(self):
        """init leaves a malformed amplify.local.json untouched, so pointing an
        agent at plain init would not recover; the resolution must say to fix
        or delete the file first."""
        self._in_tmp_dir()
        with open('amplify.local.json', 'w') as f:
            f.write('{ this is not valid json')
        err = self._error()
        self.assertEqual(err['kind'], 'not_initialized')
        self.assertIn('not valid app config', err['message'])
        self.assertIn('delete it', err['resolution'])

    def test_status_on_corrupt_file(self):
        self._in_tmp_dir()
        with open('amplify.local.json', 'w') as f:
            f.write('[]')
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(LocalCommandExit):
                status_mod.cmd_status(None, Output(json_mode=True))
        self.assertIn(
            'not valid app config',
            json.loads(stderr.getvalue())['error']['message'],
        )


class TestInitTypeDefaultMessaging(_TmpCwd):
    """--type defaults to frontend-only even on a re-run (by design); a bare
    re-run that comments out an active backend must say so."""

    def _rerun(self, **kwargs):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = init_mod.LocalInitCommand(_session())._run_main(
                InitArgs(app='g', **kwargs), _JSON_GLOBALS
            )
        self.assertEqual(rc, 0)
        return json.loads(stdout.getvalue())

    def _backend_warnings(self, payload):
        return [w for w in payload.get('warnings', []) if '--type' in w]

    def test_bare_rerun_on_backend_project_warns_and_stays_default(self):
        self._in_tmp_dir()
        init_mod.cmd_init(
            InitArgs(app='g', type='fullstack'), Output(json_mode=True)
        )
        payload = self._rerun()
        self.assertEqual(payload['data']['type'], 'frontend-only')
        self.assertEqual(len(self._backend_warnings(payload)), 1)

    def test_type_arg_has_no_parser_default(self):
        # The warning keys off an unset --type; an argparse default would make
        # every bare re-run look explicit and silence it.
        spec = next(
            a
            for a in init_mod.LocalInitCommand.ARG_TABLE
            if a['name'] == 'type'
        )
        self.assertNotIn('default', spec)

    def test_explicit_type_does_not_warn(self):
        self._in_tmp_dir()
        init_mod.cmd_init(
            InitArgs(app='g', type='fullstack'), Output(json_mode=True)
        )
        payload = self._rerun(type='frontend-only')
        self.assertEqual(self._backend_warnings(payload), [])

    def test_bare_rerun_on_frontend_project_does_not_warn(self):
        self._in_tmp_dir()
        init_mod.cmd_init(InitArgs(app='g'), Output(json_mode=True))
        self.assertEqual(self._backend_warnings(self._rerun()), [])

    def test_not_initialized_resolutions_name_a_backend_type(self):
        """A bare 'init' would not recreate amplify.local.json, so both
        resolutions must name --type fullstack."""
        self._in_tmp_dir()
        for corrupt in (False, True):
            if corrupt:
                with open('amplify.local.json', 'w') as f:
                    f.write('{ nope')
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                with self.assertRaises(LocalCommandExit):
                    not_initialized_error(Output(json_mode=True))
            resolution = json.loads(stderr.getvalue())['error']['resolution']
            self.assertIn('--type fullstack', resolution)


class TestStatusNextSteps(unittest.TestCase):
    """``local status`` points at the obvious next command for the state."""

    _CONFIG = {'project': {'name': 'demo'}, 'local': {'endpoint': 'x'}}

    def _status(self, container, services=None):
        stdout = io.StringIO()
        inspect = unittest.mock.MagicMock(
            returncode=0, stdout=f'{container}\n'
        )
        with (
            unittest.mock.patch.object(
                status_mod, 'load_config', return_value=self._CONFIG
            ),
            unittest.mock.patch.object(
                _runtime.shutil, 'which', return_value='/bin/docker'
            ),
            unittest.mock.patch.object(
                _shared.subprocess, 'run', return_value=inspect
            ),
            unittest.mock.patch.object(
                status_mod, 'check_local_health', return_value=services
            ),
            unittest.mock.patch.object(
                status_mod, 'mail_status', return_value={'status': 'running'}
            ),
            contextlib.redirect_stdout(stdout),
        ):
            status_mod.cmd_status(None, Output(json_mode=True))
        return json.loads(stdout.getvalue()).get('next_steps')

    def test_stopped_stack_suggests_local_run(self):
        self.assertEqual(self._status('exited'), ['aws amplifygen3 local run'])

    def test_unhealthy_subsystem_suggests_logs(self):
        steps = self._status(
            'running',
            {'gateway': 'healthy', 'db': 'unreachable', 'auth': 'healthy'},
        )
        self.assertEqual(
            steps,
            ['aws amplifygen3 local logs'] + status_mod.STACK_RESTART_STEPS,
        )

    def test_healthy_stack_shows_how_to_call_the_data_api(self):
        steps = self._status(
            'running',
            {'gateway': 'healthy', 'db': 'healthy', 'auth': 'disabled'},
        )
        self.assertEqual(len(steps), 2, steps)
        self.assertIn('apikey: hpk_v1.local', steps[0])
        self.assertIn('--aws-sigv4', steps[1])


class TestHumanGroups(unittest.TestCase):
    """Groups, held lines and the human-only options change only the terminal
    output: a JSON reader gets the same events."""

    def _print(self, json_mode, fn):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            fn(Output(json_mode=json_mode))
        return buf.getvalue()

    @staticmethod
    def _steps(out):
        out.info(
            "Starting the local backend (app)...",
            style="group",
            json_event=False,
        )
        out.info("Pulling the local backend image...")
        out.info(
            "Verified the local backend image 0.5.0 (sha256:ab)",
            data={"image": {"digest": "sha256:ab"}},
            show_data=False,
        )
        out.warn("Not verifying the local backend image's signature")
        out.info(
            "Local backend is running",
            data={"endpoint": "http://localhost:3001"},
            show_data=False,
            style="done",
        )
        out.info("Starting the local backend (app)...", human=False)

    def test_a_group_prints_its_lines_as_bullets_under_its_title(self):
        self.assertEqual(
            self._print(False, self._steps),
            (
                "\n"
                "  Starting the local backend (app)...\n"
                "    · Pulling the local backend image...\n"
                "    · Verified the local backend image 0.5.0 (sha256:ab)\n"
                "    Warning: Not verifying the local backend image's signature\n"
                "    ✓ Local backend is running\n"
            ),
        )

    def test_json_gets_one_event_per_line_whatever_its_human_options(self):
        lines = [
            json.loads(line)
            for line in self._print(True, self._steps).splitlines()
        ]
        self.assertEqual(
            lines,
            [
                {"ok": True, "info": "Pulling the local backend image..."},
                {
                    "ok": True,
                    "info": "Verified the local backend image 0.5.0 (sha256:ab)",
                    "data": {"image": {"digest": "sha256:ab"}},
                },
                {
                    "ok": True,
                    "warning": "Not verifying the local backend image's signature",
                },
                {
                    "ok": True,
                    "info": "Local backend is running",
                    "data": {"endpoint": "http://localhost:3001"},
                },
                {"ok": True, "info": "Starting the local backend (app)..."},
            ],
        )

    def test_held_lines_print_in_the_group_that_releases_them(self):
        def steps(out):
            out.hold()
            out.info("Passing PORT=3000 to your dev script.")
            out.warn("Port 0 lets the dev server pick its own port")
            out.info(
                "Starting the local backend (app)...",
                style="group",
                json_event=False,
            )
            out.info("Local backend is running", style="done")
            out.info(
                "Starting the frontend dev server...",
                style="group",
                json_event=False,
            )
            out.release()

        self.assertEqual(
            self._print(False, steps),
            (
                "\n"
                "  Starting the local backend (app)...\n"
                "    ✓ Local backend is running\n"
                "\n"
                "  Starting the frontend dev server...\n"
                "    · Passing PORT=3000 to your dev script.\n"
                "    Warning: Port 0 lets the dev server pick its own port\n"
            ),
        )

    def test_an_error_still_prints_the_held_lines(self):
        out = Output(json_mode=False)
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            out.hold()
            out.info("Using port 3000 from the dev script")
            with self.assertRaises(LocalCommandExit):
                out.error("port_in_use", "Port 3000 is the backend's")
        self.assertIn("Using port 3000 from the dev script", stdout.getvalue())
        self.assertIn("Port 3000 is the backend's", stderr.getvalue())

    def test_hold_is_a_no_op_in_json_mode(self):
        def steps(out):
            out.hold()
            out.info("Passing PORT=3000", data={"port": 3000})

        self.assertEqual(
            json.loads(self._print(True, steps)),
            {"ok": True, "info": "Passing PORT=3000", "data": {"port": 3000}},
        )

    def test_success_can_leave_out_what_the_terminal_already_showed(self):
        out_text = self._print(
            False,
            lambda out: out.success(
                "Local backend is running",
                data={"endpoint": "x"},
                next_steps=["aws amplifygen3 local status"],
                show_message=False,
                show_data=False,
            ),
        )
        self.assertEqual(out_text, "\nNext:\n  aws amplifygen3 local status\n")
        json_text = self._print(
            True,
            lambda out: out.success(
                "Local backend is running",
                data={"endpoint": "x"},
                show_message=False,
                show_data=False,
            ),
        )
        self.assertEqual(
            json.loads(json_text), {"ok": True, "data": {"endpoint": "x"}}
        )


if __name__ == '__main__':
    unittest.main()
