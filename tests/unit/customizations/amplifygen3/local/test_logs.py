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
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.local import _runtime
from awscli.customizations.amplifygen3.local import logs as logs_mod
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)
from tests.unit.customizations.amplifygen3.local import runtime_stderr


_CONFIG = {'project': {'name': 'demo'}}
_CONTAINER = 'amplify_demo'


class Args:
    def __init__(
        self, log_type='container', tail='100', follow=False, request_id=None
    ):
        self.log_type = log_type
        self.tail = tail
        self.follow = follow
        self.request_id = request_id


def _access_line(request_id, status=200):
    return json.dumps(
        {
            'record_type': 'access',
            'request_id': request_id,
            'status_code': status,
            'path': '/rest/v1/notes',
        }
    )


class _Docker:
    """Records docker invocations and answers them like a running stack.

    ``files`` maps an in-container path to its content; a path that is not
    there makes ``test -f`` fail, as on an image without the log sinks.
    ``running=False`` is no stack container at all, refused with ``missing``.
    ``stopped`` makes it a stopped one, whose ``exec`` is refused with that text.
    """

    def __init__(self, files=None, running=True, missing=None, stopped=None):
        self.files = files or {}
        self.running = running
        self.missing = missing or f'Error: No such container: {_CONTAINER}'
        self.stopped = stopped
        self.calls = []
        # Lines a streamed `tail -F` yields after the file's current content.
        self.streamed = []
        self.stream_returncode = 0

    def popen(self, cmd, **kwargs):
        self.calls.append(cmd)
        content = self.files.get(cmd[-1], '') + ''.join(self.streamed)
        proc = MagicMock()
        proc.stdout = io.StringIO(content)
        proc.wait.return_value = self.stream_returncode
        proc.returncode = self.stream_returncode
        return proc

    @staticmethod
    def _refused(cmd, text, kwargs):
        # A call that merges stderr into stdout reads the refusal from stdout.
        if kwargs.get('stderr') is subprocess.STDOUT:
            return subprocess.CompletedProcess(
                cmd, 1, stdout=text, stderr=None
            )
        return subprocess.CompletedProcess(cmd, 1, stdout='', stderr=text)

    def run(self, cmd, **kwargs):
        self.calls.append(cmd)
        exists = self.running or self.stopped is not None
        if cmd[1:3] == ['ps', '-a']:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=f'{_CONTAINER}\n' if exists else '',
                stderr='',
            )
        if cmd[1] == 'inspect':
            running = self.running and self.stopped is None
            return subprocess.CompletedProcess(
                cmd,
                0 if exists else 1,
                stdout='true\n' if running else 'false\n',
                stderr='',
            )
        if self.stopped is not None and cmd[1] == 'exec':
            return self._refused(cmd, self.stopped, kwargs)
        if not self.running:
            return self._refused(cmd, self.missing, kwargs)
        if cmd[:2] == ['docker', 'exec'] and cmd[3:5] == ['test', '-f']:
            code = 0 if cmd[5] in self.files else 1
            return subprocess.CompletedProcess(cmd, code, stdout='', stderr='')
        if cmd[:2] == ['docker', 'exec'] and cmd[3:5] == ['ls', '-1']:
            prefix = cmd[5].rstrip('/') + '/'
            names = [
                p[len(prefix) :] for p in self.files if p.startswith(prefix)
            ]
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=''.join(n + '\n' for n in names),
                stderr='',
            )
        if cmd[:2] == ['docker', 'exec'] and cmd[3:6] == ['grep', '-F', '-e']:
            needle, path = cmd[6], cmd[7]
            if path not in self.files:
                return subprocess.CompletedProcess(
                    cmd,
                    2,
                    stdout='',
                    stderr=f'grep: {path}: No such file or directory',
                )
            hits = [
                line
                for line in self.files[path].splitlines(keepends=True)
                if needle in line
            ]
            return subprocess.CompletedProcess(
                cmd,
                0 if hits else 1,
                stdout=''.join(hits),
                stderr='',
            )
        if cmd[:2] == ['docker', 'exec'] and cmd[3] == 'tail':
            path = cmd[-1]
            if path not in self.files:
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout='',
                    stderr=f"tail: cannot open '{path}' for reading: No such file or directory",
                )
            lines = self.files[path].splitlines(keepends=True)
            count = cmd[cmd.index('-n') + 1]
            if not count.startswith('+'):
                lines = lines[-int(count) :] if int(count) else []
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=''.join(lines),
                stderr='',
            )
        return subprocess.CompletedProcess(
            cmd, 0, stdout='docker log\n', stderr=''
        )


class TestLocalLogs(unittest.TestCase):
    def setUp(self):
        self.out = Output(json_mode=True)

    def _logs(self, args, docker):
        stdout = io.StringIO()
        with (
            patch.object(logs_mod, 'load_config', return_value=_CONFIG),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(logs_mod.subprocess, 'run', side_effect=docker.run),
            patch.object(
                logs_mod.subprocess, 'Popen', side_effect=docker.popen
            ),
            redirect_stdout(stdout),
        ):
            logs_mod.cmd_logs(args, self.out)
        return stdout.getvalue()

    def test_default_is_unchanged_docker_logs(self):
        docker = _Docker()
        self._logs(Args(), docker)
        self.assertEqual(
            docker.calls, [['docker', 'logs', '--tail', '100', _CONTAINER]]
        )

    def test_backend_access_tails_the_access_log_file(self):
        path = logs_mod.BACKEND_TELEMETRY_FILES['backend-access']
        docker = _Docker(files={path: _access_line('req-1') + '\n'})
        output = self._logs(Args(log_type='backend-access'), docker)
        self.assertIn(
            ['docker', 'exec', _CONTAINER, 'tail', '-n', '100', path],
            docker.calls,
        )
        self.assertIn('req-1', output)

    def test_database_tails_the_pg_log_file(self):
        path = logs_mod.BACKEND_TELEMETRY_FILES['database']
        docker = _Docker(files={path: '{"error_severity": "ERROR"}\n'})
        self._logs(Args(log_type='database', tail='20'), docker)
        self.assertIn(
            ['docker', 'exec', _CONTAINER, 'tail', '-n', '20', path],
            docker.calls,
        )

    def test_file_paths_match_the_runtime_sinks(self):
        # The backend gateway writes these under its default telemetry dir.
        self.assertEqual(
            logs_mod.BACKEND_TELEMETRY_FILES,
            {
                'backend-access': '/var/log/amplify/telemetry/backend-access-log.ndjson',
                'database': '/var/log/amplify/telemetry/database-log.ndjson',
            },
        )

    def test_rotated_files_alone_do_not_stand_in_for_the_live_file(self):
        # Rotation keeps the live file's name, so a missing live file means
        # no logs yet, even if rotated files remain.
        rotated = '/var/log/amplify/telemetry/backend-access-log.20261005T143012Z.ndjson'
        docker = _Docker(files={rotated: _access_line('req-1') + '\n'})
        output = self._logs(Args(log_type='backend-access'), docker)
        self.assertNotIn('req-1', output)
        self.assertFalse(any(rotated in c for c in docker.calls))

    def test_missing_file_warns_and_exits_0(self):
        docker = _Docker(files={})
        output = self._logs(Args(log_type='database'), docker)
        # Customer-facing: the fact only, no internal path or explanation.
        self.assertEqual(
            json.loads(output),
            {'ok': True, 'warning': 'No database logs yet.'},
        )
        self.assertFalse(any(c[3] == 'tail' for c in docker.calls))

    def test_docker_failure_is_an_error_not_a_missing_file(self):
        # docker exits 1 when the daemon is down, the same code test -f uses
        # for a missing file, but only docker prints a message.
        for code, message in (
            (
                1,
                'Cannot connect to the Docker daemon at unix:///var/run/docker.sock.',
            ),
            (126, 'OCI runtime exec failed: permission denied'),
            # "not found" alone must not read as a stopped stack.
            (
                127,
                'OCI runtime exec failed: exec: "test": executable file not found in $PATH',
            ),
        ):
            with self.subTest(code=code):
                running = _Docker()

                def run(cmd, **kwargs):
                    # Only the probe fails: the stack runs, so this is no stopped stack.
                    if cmd[1] == 'exec':
                        return subprocess.CompletedProcess(
                            cmd, code, stdout=message, stderr=''
                        )
                    return running.run(cmd, **kwargs)

                calls = []
                docker = _Docker()
                docker.run = lambda cmd, **kw: (
                    calls.append(cmd),
                    run(cmd, **kw),
                )[1]
                with self.assertRaises(LocalCommandExit):
                    self._logs(Args(log_type='database'), docker)
                # A docker failure is reported, not retried.
                self.assertEqual(len([c for c in calls if c[1] == 'exec']), 1)

    def test_stopped_container_warns_the_backend_is_not_running(self):
        # Docker says "is not running", Finch "cannot exec in a stopped state".
        for runtime in runtime_stderr.STDERR:
            with self.subTest(runtime=runtime):
                stopped = runtime_stderr.stderr(
                    runtime, 'exec_stopped', _CONTAINER
                )
                try:
                    output = self._logs(
                        Args(log_type='database'), _Docker(stopped=stopped)
                    )
                except LocalCommandExit:
                    self.fail(
                        f"logs failed on {runtime}'s stopped-container wording: {stopped!r}"
                    )
                self.assertIn('The local backend is not running', output)

    def test_a_container_logs_failure_on_an_existing_or_unknown_stack_fails(
        self,
    ):
        for ps_code, listed in ((0, f'{_CONTAINER}\n'), (1, '')):
            with self.subTest(ps_code=ps_code):
                running = _Docker()

                def run(cmd, **kwargs):
                    if cmd[1] == 'logs':
                        return subprocess.CompletedProcess(
                            cmd, 1, stdout='error from daemon', stderr=None
                        )
                    if cmd[1:3] == ['ps', '-a']:
                        return subprocess.CompletedProcess(
                            cmd, ps_code, stdout=listed, stderr=''
                        )
                    return running.run(cmd, **kwargs)

                docker = _Docker()
                docker.run = run
                with self.assertRaises(LocalCommandExit):
                    self._logs(Args(), docker)

    def test_a_missing_stack_warns_whatever_the_runtime_prints(self):
        for runtime in runtime_stderr.STDERR:
            for log_type in ('container', 'database'):
                with self.subTest(runtime=runtime, log_type=log_type):
                    missing = runtime_stderr.stderr(
                        runtime, 'logs', _CONTAINER
                    )
                    docker = _Docker(running=False, missing=missing)
                    try:
                        output = self._logs(Args(log_type=log_type), docker)
                    except LocalCommandExit:
                        self.fail(
                            f"logs failed on {runtime}'s missing-container wording: {missing!r}"
                        )
                    self.assertIn('The local backend is not running', output)

    def test_stopped_stack_warns_like_container_logs(self):
        output = self._logs(Args(log_type='database'), _Docker(running=False))
        self.assertIn('The local backend is not running', output)

    def test_follow_streams_with_tail_follow_name(self):
        path = logs_mod.BACKEND_TELEMETRY_FILES['backend-access']
        docker = _Docker(files={path: ''})
        self._logs(Args(log_type='backend-access', follow=True), docker)
        self.assertIn(
            ['docker', 'exec', _CONTAINER, 'tail', '-n', '100', '-F', path],
            docker.calls,
        )

    def test_request_id_prints_only_matching_lines(self):
        path = logs_mod.BACKEND_TELEMETRY_FILES['backend-access']
        content = (
            '\n'.join(
                [
                    _access_line('req-1'),
                    _access_line('req-2', 404),
                    'not json',
                ]
            )
            + '\n'
        )
        docker = _Docker(files={path: content})
        output = self._logs(
            Args(log_type='backend-access', request_id='req-2'),
            docker,
        )
        self.assertIn('req-2', output)
        self.assertNotIn('req-1', output)
        self.assertNotIn('not json', output)

    def test_request_id_searches_the_whole_file_inside_the_container(self):
        # An agent looking up one id should not miss it for being older than
        # the --tail window, and the files can total hundreds of MiB, so only
        # lines containing the id leave the container.
        path = logs_mod.BACKEND_TELEMETRY_FILES['backend-access']
        docker = _Docker(files={path: _access_line('req-1') + '\n'})
        self._logs(Args(log_type='backend-access', request_id='req-1'), docker)
        self.assertIn(
            ['docker', 'exec', _CONTAINER, 'grep', '-F', '-e', 'req-1', path],
            docker.calls,
        )
        self.assertFalse(any(c[3] == 'tail' for c in docker.calls))

    def test_request_id_matches_the_field_not_a_substring(self):
        path = logs_mod.BACKEND_TELEMETRY_FILES['backend-access']
        docker = _Docker(
            files={
                path: '\n'.join(
                    [
                        _access_line('req-30'),
                        json.dumps({'request_id': 'other', 'path': '/req-3'}),
                        _access_line('req-3'),
                    ]
                )
                + '\n'
            }
        )
        output = self._logs(
            Args(log_type='backend-access', request_id='req-3'),
            docker,
        )
        self.assertEqual(len(output.splitlines()), 1)
        self.assertEqual(json.loads(output)['request_id'], 'req-3')

    def test_request_id_lookup_reports_a_grep_failure(self):
        path = logs_mod.BACKEND_TELEMETRY_FILES['backend-access']
        docker = _Docker(files={path: ''})
        run = docker.run

        def failing_grep(cmd, **kwargs):
            if cmd[3:4] == ['grep']:
                return subprocess.CompletedProcess(
                    cmd, 2, stdout='', stderr='grep: read error'
                )
            return run(cmd, **kwargs)

        docker.run = failing_grep
        with self.assertRaises(LocalCommandExit):
            self._logs(
                Args(log_type='backend-access', request_id='req-1'), docker
            )

    def test_request_id_no_match_warns(self):
        path = logs_mod.BACKEND_TELEMETRY_FILES['backend-access']
        docker = _Docker(files={path: _access_line('req-1') + '\n'})
        output = self._logs(
            Args(log_type='backend-access', request_id='req-9'),
            docker,
        )
        self.assertIn('req-9', output)

    def test_request_id_rejected_for_database_like_any_other_type(self):
        docker = _Docker()
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(LocalCommandExit):
            self._logs(Args(log_type='database', request_id='req-1'), docker)
        self.assertIn(
            '--request-id requires --log-type backend-access.',
            stderr.getvalue(),
        )
        self.assertNotIn('Beta', stderr.getvalue())
        self.assertEqual(docker.calls, [])

    def test_request_id_rejected_for_container_logs(self):
        docker = _Docker()
        with self.assertRaises(LocalCommandExit):
            self._logs(Args(log_type='container', request_id='req-1'), docker)
        self.assertEqual(docker.calls, [])

    def test_request_id_with_follow_prints_history_then_streams_matches(self):
        live = logs_mod.BACKEND_TELEMETRY_FILES['backend-access']
        rotated = '/var/log/amplify/telemetry/backend-access-log.20261005T100000Z.ndjson'
        docker = _Docker(
            files={
                rotated: _access_line('req-2', 404)
                + '\n'
                + _access_line('req-1')
                + '\n',
                live: _access_line('req-1')
                + '\n'
                + _access_line('req-2', 200)
                + '\n',
            }
        )
        docker.streamed = [_access_line('req-2', 503) + '\n', 'not json\n']
        output = self._logs(
            Args(log_type='backend-access', request_id='req-2', follow=True),
            docker,
        )
        statuses = [
            json.loads(line)['status_code'] for line in output.splitlines()
        ]
        self.assertEqual(statuses, [404, 200, 503])
        # History comes from the rotated files; the live file is streamed
        # from its first line, so nothing falls between the two.
        self.assertIn(
            ['docker', 'exec', _CONTAINER, 'tail', '-n', '+1', '-F', live],
            docker.calls,
        )
        self.assertFalse(
            any(c[3] == 'grep' and c[-1] == live for c in docker.calls)
        )

    def test_request_id_follow_stream_failure_is_an_error(self):
        live = logs_mod.BACKEND_TELEMETRY_FILES['backend-access']
        docker = _Docker(files={live: ''})
        docker.stream_returncode = 1
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(LocalCommandExit):
            self._logs(
                Args(
                    log_type='backend-access', request_id='req-1', follow=True
                ),
                docker,
            )
        self.assertIn('Failed to stream logs', stderr.getvalue())

    _DIR = '/var/log/amplify/telemetry'

    def _rotated(self, stamp, stem='backend-access-log'):
        return f'{self._DIR}/{stem}.{stamp}.ndjson'

    def test_rotated_files_are_listed_oldest_first(self):
        live = logs_mod.BACKEND_TELEMETRY_FILES['backend-access']
        docker = _Docker(
            files={
                live: '',
                self._rotated('20261006T090000Z'): '',
                self._rotated('20261005T100000Z-1'): '',
                self._rotated('20261005T100000Z'): '',
                # Not rotated backend-access files:
                self._rotated('20261005T100000Z', stem='database-log'): '',
                f'{self._DIR}/backend-access-log.ndjson.tmp': '',
                f'{self._DIR}/backend-access-log.bogus.ndjson': '',
            }
        )
        with patch.object(logs_mod.subprocess, 'run', side_effect=docker.run):
            files = logs_mod._rotated_files(_CONTAINER, live)
        self.assertEqual(
            files,
            [
                self._rotated('20261005T100000Z'),
                self._rotated('20261005T100000Z-1'),
                self._rotated('20261006T090000Z'),
            ],
        )

    def test_request_id_searches_rotated_files_too(self):
        live = logs_mod.BACKEND_TELEMETRY_FILES['backend-access']
        docker = _Docker(
            files={
                live: _access_line('req-3') + '\n',
                self._rotated('20261006T090000Z'): _access_line('req-2')
                + '\n',
                self._rotated('20261005T100000Z'): _access_line('req-2', 404)
                + '\n',
            }
        )
        output = self._logs(
            Args(log_type='backend-access', request_id='req-2'),
            docker,
        )
        lines = output.splitlines()
        self.assertEqual(len(lines), 2)
        # Oldest file first.
        self.assertIn('404', lines[0])
        self.assertIn('200', lines[1])

    def test_tail_continues_into_rotated_files(self):
        live = logs_mod.BACKEND_TELEMETRY_FILES['database']
        docker = _Docker(
            files={
                live: 'l4\nl5\n',
                self._rotated(
                    '20261006T090000Z', stem='database-log'
                ): 'l2\nl3\n',
                self._rotated(
                    '20261005T100000Z', stem='database-log'
                ): 'l0\nl1\n',
            }
        )
        output = self._logs(Args(log_type='database', tail='5'), docker)
        self.assertEqual(output.splitlines(), ['l1', 'l2', 'l3', 'l4', 'l5'])

    def test_tail_met_by_the_live_file_reads_no_rotated_file(self):
        live = logs_mod.BACKEND_TELEMETRY_FILES['backend-access']
        rotated = self._rotated('20261005T100000Z')
        docker = _Docker(files={live: 'a\nb\n', rotated: 'old\n'})
        output = self._logs(Args(log_type='backend-access', tail='2'), docker)
        self.assertEqual(output.splitlines(), ['a', 'b'])
        self.assertFalse(any(c[3] == 'ls' for c in docker.calls))

    def test_rotated_file_pruned_before_it_is_read_is_skipped(self):
        live = logs_mod.BACKEND_TELEMETRY_FILES['backend-access']
        gone = self._rotated('20261005T100000Z')
        docker = _Docker(files={live: _access_line('req-1') + '\n', gone: ''})
        run = docker.run

        def prune_then_run(cmd, **kwargs):
            result = run(cmd, **kwargs)
            if cmd[3:5] == ['ls', '-1']:
                del docker.files[gone]
            return result

        docker.run = prune_then_run
        output = self._logs(
            Args(log_type='backend-access', request_id='req-1'),
            docker,
        )
        self.assertIn('req-1', output)

    def test_non_numeric_tail_is_a_usage_error(self):
        live = logs_mod.BACKEND_TELEMETRY_FILES['backend-access']
        for tail in ('all', '-3'):
            for follow in (False, True):
                with self.subTest(tail=tail, follow=follow):
                    docker = _Docker(files={live: 'a\n'})
                    stderr = io.StringIO()
                    with (
                        redirect_stderr(stderr),
                        self.assertRaises(LocalCommandExit),
                    ):
                        self._logs(
                            Args(
                                log_type='backend-access',
                                tail=tail,
                                follow=follow,
                            ),
                            docker,
                        )
                    self.assertIn('--tail', stderr.getvalue())
                    self.assertFalse(any(c[3] == 'tail' for c in docker.calls))

    def test_follow_reads_only_the_live_file(self):
        # tail -F reopens the live name after a rotation, so a stream needs
        # no listing.
        live = logs_mod.BACKEND_TELEMETRY_FILES['backend-access']
        docker = _Docker(
            files={live: '', self._rotated('20261005T100000Z'): 'x\n'}
        )
        self._logs(Args(log_type='backend-access', follow=True), docker)
        self.assertFalse(any(c[3] == 'ls' for c in docker.calls))

    def test_help_text_says_nothing_about_internals(self):
        names = {a['name']: a for a in logs_mod.LocalLogsCommand.ARG_TABLE}
        text = names['request-id']['help_text']
        self.assertNotIn('carry no', text)
        self.assertNotIn('Beta', text)

    def test_arg_table_offers_the_new_options(self):
        names = {
            arg['name']: arg for arg in logs_mod.LocalLogsCommand.ARG_TABLE
        }
        self.assertEqual(
            names['log-type']['choices'],
            ['container', 'backend-access', 'database'],
        )
        self.assertEqual(names['log-type']['default'], 'container')
        self.assertIn('request-id', names)


if __name__ == '__main__':
    unittest.main()
