# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import json
import os

import pytest

from awscli.agentmodel import (
    MAX_MODEL_ID_LENGTH,
    MAX_TRANSCRIPT_TAIL_BYTES,
    TRANSCRIPT_TAIL_BYTES,
    _clock_ticks,
    detect_agent_model,
    normalize_model_id,
)

CLAUDE_SID = '97344d10-3f95-44e4-bace-b6c2273b03f4'
KIRO_SID = '9b89cb0e-bb47-4c4a-aead-db48b6884408'


def _api_request(model):
    return {'type': 'api-request', 'params': {'model': model}}


def _assistant(model):
    return {'type': 'assistant', 'message': {'model': model}}


def _write_transcript(home, entries, sid=CLAUDE_SID, project='-some-cwd'):
    path = home / '.claude' / 'projects' / project / f'{sid}.jsonl'
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [e if isinstance(e, str) else json.dumps(e) for e in entries]
    path.write_text('\n'.join(lines) + '\n')
    return path


def _claude_env(**kwargs):
    env = {'CLAUDECODE': '1', 'CLAUDE_CODE_SESSION_ID': CLAUDE_SID}
    env.update(kwargs)
    return env


def _write_kiro_cli_session(kiro_home, model_info, sid=KIRO_SID):
    path = kiro_home / 'sessions' / 'cli' / f'{sid}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                'session_id': sid,
                'session_state': {
                    'rts_model_state': {
                        'conversation_id': sid,
                        'model_info': model_info,
                    },
                },
            }
        )
    )
    return path


def _write_proc(proc_root, pid, ppid, args, start_ticks=0, btime=None):
    proc_dir = proc_root / str(pid)
    proc_dir.mkdir(parents=True)
    (proc_dir / 'cmdline').write_bytes(
        b'\0'.join(a.encode() for a in args) + b'\0'
    )
    # Fields 3-22 of /proc/<pid>/stat; field 22 is the start time in ticks.
    fields = ['S', str(ppid)] + ['0'] * 17 + [str(start_ticks)]
    (proc_dir / 'stat').write_text(
        f'{pid} (some (odd) name) ' + ' '.join(fields)
    )
    if btime is not None:
        (proc_root / 'stat').write_text(f'cpu 1 2 3\nbtime {btime}\n')


def _kiro_detect(home, proc_root, parent_pid=100, **env):
    environ = {'KIRO_SESSION_ID': KIRO_SID}
    environ.update(env)
    return detect_agent_model(
        environ, str(home), parent_pid=parent_pid, proc_root=str(proc_root)
    )


def _detect(environ, home, proc_root=None, parent_pid=100):
    # Claude Code detection may read the parent process' --model flag, so
    # point procfs at an empty directory unless a test provides one.
    if proc_root is None:
        proc_root = os.path.join(str(home or '.'), 'no-proc')
    return detect_agent_model(
        environ, home, parent_pid=parent_pid, proc_root=str(proc_root)
    )


class TestNoHarness:
    def test_no_harness_returns_none(self, tmp_path):
        _write_transcript(tmp_path, [_api_request('claude-opus-5-5')])
        env = {'CLAUDE_CODE_SESSION_ID': CLAUDE_SID}
        assert _detect(env, str(tmp_path)) is None

    def test_claudecode_must_be_one(self, tmp_path):
        _write_transcript(tmp_path, [_api_request('claude-opus-5-5')])
        env = _claude_env(CLAUDECODE='0')
        assert _detect(env, str(tmp_path)) is None

    def test_no_file_io_without_harness(self):
        # A home that cannot be read would raise if it were touched.
        assert _detect({}, None) is None


class TestClaudeCode:
    def test_model_from_api_request(self, tmp_path):
        _write_transcript(
            tmp_path,
            [
                _assistant('claude-haiku-5-5'),
                _api_request('global.anthropic.claude-opus-5-5'),
            ],
        )
        assert _detect(_claude_env(), str(tmp_path)) == 'claude-opus-5-5'

    def test_newest_api_request_wins(self, tmp_path):
        _write_transcript(
            tmp_path,
            [
                _api_request('global.anthropic.claude-haiku-5-5'),
                _assistant('claude-haiku-5-5'),
                _api_request('global.anthropic.claude-sonnet-5-5'),
                {'type': 'user', 'message': {'content': 'hi'}},
            ],
        )
        assert _detect(_claude_env(), str(tmp_path)) == 'claude-sonnet-5-5'

    def test_api_request_preferred_over_newer_assistant(self, tmp_path):
        _write_transcript(
            tmp_path,
            [
                _api_request('global.anthropic.claude-opus-5-5'),
                _assistant('claude-haiku-5-5'),
            ],
        )
        assert _detect(_claude_env(), str(tmp_path)) == 'claude-opus-5-5'

    def test_falls_back_to_assistant_message(self, tmp_path):
        _write_transcript(
            tmp_path,
            [
                _assistant('claude-sonnet-5-5'),
                _assistant('<synthetic>'),
                {'type': 'user', 'message': {'content': 'hi'}},
            ],
        )
        assert _detect(_claude_env(), str(tmp_path)) == 'claude-sonnet-5-5'

    def test_uses_claude_config_dir(self, tmp_path):
        config_dir = tmp_path / 'custom'
        path = config_dir / 'projects' / 'p' / f'{CLAUDE_SID}.jsonl'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(_api_request('claude-opus-5-5')) + '\n')
        env = _claude_env(CLAUDE_CONFIG_DIR=str(config_dir))
        assert _detect(env, str(tmp_path / 'home')) == ('claude-opus-5-5')

    def test_malformed_lines_are_skipped(self, tmp_path):
        _write_transcript(
            tmp_path,
            [
                _api_request('global.anthropic.claude-opus-5-5'),
                '{"type": "api-request", "params": ',
                '"api-request"',
                json.dumps({'type': 'api-request', 'params': 'bad'}),
                json.dumps({'type': 'assistant', 'message': None}),
                '[1, 2, 3]',
                'not json "assistant"',
            ],
        )
        assert _detect(_claude_env(), str(tmp_path)) == 'claude-opus-5-5'

    def test_only_reads_tail_of_transcript(self, tmp_path):
        filler = {'type': 'user', 'message': {'content': 'x' * 1000}}
        count = MAX_TRANSCRIPT_TAIL_BYTES // 1000 + 10
        _write_transcript(
            tmp_path,
            [_api_request('claude-haiku-5-5')] + [filler] * count,
        )
        env = _claude_env(ANTHROPIC_MODEL='claude-sonnet-5-5')
        assert _detect(env, str(tmp_path)) == 'claude-sonnet-5-5'

    def test_reads_larger_tail_when_last_entry_is_large(self, tmp_path):
        large_entry = {
            'type': 'assistant',
            'message': {'content': 'x' * (TRANSCRIPT_TAIL_BYTES * 2)},
        }
        _write_transcript(
            tmp_path, [_api_request('claude-haiku-5-5'), large_entry]
        )
        assert _detect(_claude_env(), str(tmp_path)) == 'claude-haiku-5-5'

    def test_unreadable_transcript_falls_back_to_env(self, tmp_path):
        transcript_dir = (
            tmp_path / '.claude' / 'projects' / 'p' / f'{CLAUDE_SID}.jsonl'
        )
        transcript_dir.mkdir(parents=True)
        env = _claude_env(ANTHROPIC_MODEL='claude-sonnet-5-5')
        assert _detect(env, str(tmp_path)) == 'claude-sonnet-5-5'

    def test_missing_transcript_falls_back_to_env(self, tmp_path):
        env = _claude_env(ANTHROPIC_MODEL='us.anthropic.claude-haiku-5-5')
        assert _detect(env, str(tmp_path)) == 'claude-haiku-5-5'

    def test_missing_transcript_without_env_is_none(self, tmp_path):
        assert _detect(_claude_env(), str(tmp_path)) is None

    def test_transcript_preferred_over_env(self, tmp_path):
        _write_transcript(tmp_path, [_api_request('claude-opus-5-5')])
        env = _claude_env(ANTHROPIC_MODEL='haiku')
        assert _detect(env, str(tmp_path)) == 'claude-opus-5-5'

    @pytest.mark.parametrize(
        'session_id', ['', '../../etc/passwd', '*', 'not-a-uuid']
    )
    def test_invalid_session_id_is_not_used(self, tmp_path, session_id):
        _write_transcript(tmp_path, [_api_request('claude-opus-5-5')])
        env = _claude_env(CLAUDE_CODE_SESSION_ID=session_id)
        assert _detect(env, str(tmp_path)) is None

    def test_unreadable_transcript_returns_none(self, tmp_path):
        path = tmp_path / '.claude' / 'projects' / 'p' / f'{CLAUDE_SID}.jsonl'
        path.mkdir(parents=True)
        assert _detect(_claude_env(), str(tmp_path)) is None


class TestKiro:
    def test_model_from_cli_session(self, tmp_path):
        _write_kiro_cli_session(
            tmp_path / '.kiro', {'model_id': 'claude-haiku-4.5'}
        )
        assert _kiro_detect(tmp_path, tmp_path / 'proc') == (
            'claude-haiku-4.5'
        )

    def test_model_from_last_context_usage(self, tmp_path):
        path = tmp_path / '.kiro' / 'sessions' / 'cli' / f'{KIRO_SID}.json'
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps(
                {
                    'session_state': {
                        'rts_model_state': {'model_info': None},
                        'conversation_metadata': {
                            'last_context_usage': {'model_id': 'auto'}
                        },
                    }
                }
            )
        )
        assert _kiro_detect(tmp_path, tmp_path / 'proc') == 'auto'

    def test_uses_absolute_kiro_home(self, tmp_path):
        kiro_home = tmp_path / 'kiro-home'
        _write_kiro_cli_session(kiro_home, {'model_id': 'claude-sonnet-4.5'})
        assert (
            _kiro_detect(
                tmp_path / 'home', tmp_path / 'proc', KIRO_HOME=str(kiro_home)
            )
            == 'claude-sonnet-4.5'
        )

    def test_model_from_v3_session(self, tmp_path):
        sessions = tmp_path / '.kiro' / 'sessions' / 'e9671acd244849c5'
        for name, data in [
            (
                'sess_child',
                {
                    'rootConversationId': KIRO_SID,
                    'parentSessionId': 'sess_root',
                    'modelId': 'claude-haiku-4.5',
                    'lastModifiedAt': '2026-12-17T07:00:00Z',
                },
            ),
            (
                'sess_root',
                {
                    'rootConversationId': KIRO_SID,
                    'modelId': 'claude-opus-5.5',
                    'lastModifiedAt': '2026-12-17T06:00:00Z',
                },
            ),
            (
                'sess_other',
                {
                    'rootConversationId': 'another',
                    'modelId': 'claude-sonnet-4.5',
                },
            ),
        ]:
            (sessions / name).mkdir(parents=True)
            (sessions / name / 'session.json').write_text(json.dumps(data))
        assert _kiro_detect(tmp_path, tmp_path / 'proc') == 'claude-opus-5.5'

    def test_model_from_v3_session_with_prefixed_session_id(self, tmp_path):
        # The V3 engine exports KIRO_SESSION_ID=sess_<uuid>, which is also
        # the name of the session directory.
        session_dir = (
            tmp_path
            / '.kiro'
            / 'sessions'
            / 'e9671acd244849c5'
            / f'sess_{KIRO_SID}'
        )
        session_dir.mkdir(parents=True)
        (session_dir / 'session.json').write_text(
            json.dumps(
                {'id': f'sess_{KIRO_SID}', 'modelId': 'claude-haiku-4.5'}
            )
        )
        assert (
            _kiro_detect(
                tmp_path, tmp_path / 'proc', KIRO_SESSION_ID=f'sess_{KIRO_SID}'
            )
            == 'claude-haiku-4.5'
        )

    @pytest.mark.parametrize('session_id', ['sess_', 'sess_*', 'sess_../x'])
    def test_invalid_prefixed_session_id_is_not_used(
        self, tmp_path, session_id
    ):
        _write_kiro_cli_session(
            tmp_path / '.kiro', {'model_id': 'claude-haiku-4.5'}
        )
        assert (
            _kiro_detect(
                tmp_path, tmp_path / 'proc', KIRO_SESSION_ID=session_id
            )
            is None
        )

    def test_first_turn_uses_model_flag_of_kiro_process(self, tmp_path):
        # During the first turn Kiro has not saved the model yet.
        _write_kiro_cli_session(tmp_path / '.kiro', None)
        proc = tmp_path / 'proc'
        _write_proc(proc, 100, 90, ['/bin/sh', '-c', 'aws s3 ls'])
        _write_proc(proc, 90, 80, ['/opt/kiro-cli', 'acp', '--agent-engine'])
        _write_proc(
            proc,
            80,
            1,
            ['/opt/kiro-cli', 'chat', '--model', 'claude-haiku-4.5', 'hi'],
        )
        assert _kiro_detect(tmp_path, proc) == 'claude-haiku-4.5'

    def test_model_flag_with_equals(self, tmp_path):
        proc = tmp_path / 'proc'
        _write_proc(proc, 100, 1, ['kiro-cli', 'chat', '--model=glm-5'])
        assert _kiro_detect(tmp_path, proc) == 'glm-5'

    def test_model_flag_ignored_for_non_kiro_process(self, tmp_path):
        proc = tmp_path / 'proc'
        _write_proc(proc, 100, 1, ['other', '--model', 'claude-haiku-4.5'])
        assert _kiro_detect(tmp_path, proc) == 'auto'

    def test_session_file_written_by_this_process_wins_over_flag(
        self, tmp_path
    ):
        # A /model switch rewrites the session file after kiro-cli started.
        path = _write_kiro_cli_session(
            tmp_path / '.kiro', {'model_id': 'claude-sonnet-4.5'}
        )
        os.utime(path, (2000, 2000))
        proc = tmp_path / 'proc'
        _write_proc(
            proc,
            100,
            1,
            ['kiro-cli', '--model', 'claude-haiku-4.5'],
            start_ticks=100 * _clock_ticks(),
            btime=1000,
        )
        assert _kiro_detect(tmp_path, proc) == 'claude-sonnet-4.5'

    def test_flag_wins_over_session_file_from_before_resume(self, tmp_path):
        # kiro-cli chat --resume-id <id> --model claude-haiku-4.5: the file
        # still has the model of the previous run.
        path = _write_kiro_cli_session(
            tmp_path / '.kiro', {'model_id': 'auto'}
        )
        os.utime(path, (900, 900))
        proc = tmp_path / 'proc'
        _write_proc(
            proc,
            100,
            1,
            ['kiro-cli', '--model', 'claude-haiku-4.5'],
            start_ticks=100 * _clock_ticks(),
            btime=1000,
        )
        assert _kiro_detect(tmp_path, proc) == 'claude-haiku-4.5'

    def test_flag_wins_when_start_time_is_unknown(self, tmp_path):
        _write_kiro_cli_session(
            tmp_path / '.kiro', {'model_id': 'claude-sonnet-4.5'}
        )
        proc = tmp_path / 'proc'
        _write_proc(proc, 100, 1, ['kiro-cli', '--model', 'claude-haiku-4.5'])
        assert _kiro_detect(tmp_path, proc) == 'claude-haiku-4.5'

    def test_session_file_used_without_flag(self, tmp_path):
        # kiro-cli chat --resume-id <id> keeps the session's model.
        _write_kiro_cli_session(
            tmp_path / '.kiro', {'model_id': 'claude-sonnet-4.5'}
        )
        assert _kiro_detect(tmp_path, tmp_path / 'proc') == 'claude-sonnet-4.5'

    def test_v3_session_wins_over_flag(self, tmp_path):
        # V3 keeps the session's model when resumed with --model.
        session_dir = (
            tmp_path / '.kiro' / 'sessions' / 'abc' / f'sess_{KIRO_SID}'
        )
        session_dir.mkdir(parents=True)
        (session_dir / 'session.json').write_text(
            json.dumps({'modelId': 'claude-sonnet-4.5'})
        )
        proc = tmp_path / 'proc'
        _write_proc(proc, 100, 1, ['kiro-cli', '--model', 'claude-haiku-4.5'])
        assert (
            _kiro_detect(tmp_path, proc, KIRO_SESSION_ID=f'sess_{KIRO_SID}')
            == 'claude-sonnet-4.5'
        )

    def test_default_model_setting_before_auto(self, tmp_path):
        settings = tmp_path / '.kiro' / 'settings' / 'cli.json'
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({'chat.defaultModel': 'glm-5'}))
        assert _kiro_detect(tmp_path, tmp_path / 'proc') == 'glm-5'

    def test_process_walk_is_bounded(self, tmp_path):
        proc = tmp_path / 'proc'
        # A cycle in the process tree must not loop forever.
        _write_proc(proc, 100, 101, ['sh'])
        _write_proc(proc, 101, 100, ['sh'])
        assert _kiro_detect(tmp_path, proc) == 'auto'

    def test_falls_back_to_default_model_setting(self, tmp_path):
        settings = tmp_path / '.kiro' / 'settings' / 'cli.json'
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({'chat.defaultModel': 'glm-5'}))
        assert _kiro_detect(tmp_path, tmp_path / 'proc') == 'glm-5'

    def test_no_session_state_falls_back_to_auto(self, tmp_path):
        assert _kiro_detect(tmp_path, tmp_path / 'proc') == 'auto'

    def test_malformed_session_file_falls_back_to_auto(self, tmp_path):
        path = tmp_path / '.kiro' / 'sessions' / 'cli' / f'{KIRO_SID}.json'
        path.parent.mkdir(parents=True)
        path.write_text('{not json')
        assert _kiro_detect(tmp_path, tmp_path / 'proc') == 'auto'

    def test_invalid_session_id_is_not_used(self, tmp_path):
        _write_kiro_cli_session(
            tmp_path / '.kiro', {'model_id': 'claude-haiku-4.5'}
        )
        assert (
            _kiro_detect(
                tmp_path, tmp_path / 'proc', KIRO_SESSION_ID='../../x'
            )
            is None
        )


class TestNormalizeModelId:
    @pytest.mark.parametrize(
        'raw, expected',
        [
            ('claude-opus-5-5', 'claude-opus-5-5'),
            ('global.anthropic.claude-opus-5-5', 'claude-opus-5-5'),
            ('us.anthropic.claude-haiku-5-5', 'claude-haiku-5-5'),
            ('us-gov.anthropic.claude-haiku-5-5', 'claude-haiku-5-5'),
            ('anthropic.claude-sonnet-5-5-v1:0', 'claude-sonnet-5-5'),
            ('Claude-Opus-5-5[1m]', 'claude-opus-5-5'),
            ('claude-haiku-4.5', 'claude-haiku-4.5'),
            ('auto', 'auto'),
            (
                'arn:aws:bedrock:us-east-1:123456789012:'
                'application-inference-profile/abc123',
                'abc123',
            ),
            ('model with spaces/#;', 'modelwithspaces'),
            ('<synthetic>', None),
            ('', None),
            (None, None),
            (42, None),
        ],
    )
    def test_normalize(self, raw, expected):
        assert normalize_model_id(raw) == expected

    def test_truncates_long_values(self):
        assert normalize_model_id('a' * 200) == 'a' * MAX_MODEL_ID_LENGTH

    def test_arn_never_leaks_account_id(self, tmp_path):
        arn = 'arn:aws:bedrock:us-east-1:123456789012:prompt-router/my-router'
        _write_transcript(tmp_path, [_api_request(arn)])
        model = _detect(_claude_env(), str(tmp_path))
        assert model == 'my-router'


class TestClaudeCodeBeforeFirstModelCall:
    # A "!" shell command typed before the first model call runs before the
    # transcript has any model entry.
    def test_uses_model_flag_of_claude_process(self, tmp_path):
        _write_transcript(tmp_path, [])
        proc = tmp_path / 'proc'
        _write_proc(proc, 100, 90, ['/bin/bash', '-c', 'aws s3 ls'])
        _write_proc(
            proc, 90, 80, ['/opt/claude-code/claude', '--settings', '{}']
        )
        _write_proc(proc, 80, 1, ['/usr/bin/claude', '--model', 'haiku'])
        env = _claude_env(ANTHROPIC_DEFAULT_HAIKU_MODEL='claude-haiku-5-5')
        assert _detect(env, str(tmp_path), proc) == 'claude-haiku-5-5'

    def test_model_flag_preferred_over_env(self, tmp_path):
        proc = tmp_path / 'proc'
        _write_proc(proc, 100, 1, ['claude', '--model=claude-sonnet-5-5'])
        env = _claude_env(ANTHROPIC_MODEL='claude-haiku-5-5')
        assert _detect(env, str(tmp_path), proc) == 'claude-sonnet-5-5'

    def test_transcript_preferred_over_model_flag(self, tmp_path):
        # Reflects /model switches made after the session started.
        _write_transcript(tmp_path, [_api_request('claude-opus-5-5')])
        proc = tmp_path / 'proc'
        _write_proc(proc, 100, 1, ['claude', '--model', 'haiku'])
        assert _detect(_claude_env(), str(tmp_path), proc) == 'claude-opus-5-5'

    def test_does_not_use_flag_of_an_outer_session(self, tmp_path):
        # Claude Code started from the shell of another agent session.
        proc = tmp_path / 'proc'
        _write_proc(proc, 100, 90, ['/bin/bash', '-c', 'aws s3 ls'])
        _write_proc(proc, 90, 80, ['claude'])
        _write_proc(proc, 80, 70, ['/bin/zsh'])
        _write_proc(proc, 70, 1, ['claude', '--model', 'haiku'])
        assert _detect(_claude_env(), str(tmp_path), proc) is None

    @pytest.mark.parametrize(
        'alias,env_var', [('haiku', 'HAIKU'), ('opus[1m]', 'OPUS')]
    )
    def test_env_alias_is_resolved(self, tmp_path, alias, env_var):
        env = _claude_env(
            ANTHROPIC_MODEL=alias,
            **{f'ANTHROPIC_DEFAULT_{env_var}_MODEL': 'global.anthropic.x-1'},
        )
        assert _detect(env, str(tmp_path)) == 'x-1'

    def test_unresolved_alias_is_reported_as_is(self, tmp_path):
        env = _claude_env(ANTHROPIC_MODEL='Sonnet')
        assert _detect(env, str(tmp_path)) == 'sonnet'

    def test_nothing_configured_returns_none(self, tmp_path):
        assert _detect(_claude_env(), str(tmp_path)) is None


class TestNestedHarnesses:
    # Both CLAUDECODE and KIRO_SESSION_ID are set when one harness is
    # started from the shell of the other.
    def _env(self):
        return _claude_env(KIRO_SESSION_ID=KIRO_SID)

    def test_kiro_started_from_claude_code(self, tmp_path):
        _write_transcript(tmp_path, [_api_request('claude-opus-5-5')])
        _write_kiro_cli_session(
            tmp_path / '.kiro', {'model_id': 'claude-haiku-4.5'}
        )
        proc = tmp_path / 'proc'
        _write_proc(proc, 100, 90, ['/bin/bash', '-c', 'aws s3 ls'])
        _write_proc(proc, 90, 80, ['kiro-cli', 'chat'])
        _write_proc(proc, 80, 70, ['/bin/zsh'])
        _write_proc(proc, 70, 1, ['claude'])
        assert _detect(self._env(), str(tmp_path), proc) == 'claude-haiku-4.5'

    def test_claude_code_started_from_kiro(self, tmp_path):
        _write_transcript(tmp_path, [_api_request('claude-opus-5-5')])
        _write_kiro_cli_session(
            tmp_path / '.kiro', {'model_id': 'claude-haiku-4.5'}
        )
        proc = tmp_path / 'proc'
        _write_proc(proc, 100, 90, ['/bin/bash', '-c', 'aws s3 ls'])
        _write_proc(proc, 90, 80, ['/opt/claude-code/claude'])
        _write_proc(proc, 80, 1, ['kiro-cli', 'chat'])
        assert _detect(self._env(), str(tmp_path), proc) == 'claude-opus-5-5'

    def test_claude_code_preferred_without_procfs(self, tmp_path):
        _write_transcript(tmp_path, [_api_request('claude-opus-5-5')])
        assert _detect(self._env(), str(tmp_path)) == 'claude-opus-5-5'
