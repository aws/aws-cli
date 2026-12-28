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
import json
import os
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ProfileNotFound

from awscli.customizations.agenttoolkit import state
from awscli.customizations.agenttoolkit.agents import (
    AgentConfig,
    collapse_home,
)
from awscli.customizations.agenttoolkit.configure import (
    AUTO_UPDATE_KEEP_PROMPT,
    AUTO_UPDATE_PROMPT,
    ConfigureAgentToolkitCommand,
)
from awscli.customizations.agenttoolkit.hooks import (
    CODEX_TRUST_NOTE,
    KIRO_AGENT_NOTE,
    KIRO_NO_AGENT_NOTE,
    KIRO_VERSION_NOTE,
    format_kiro_agent_manual_entry,
    format_manual_entry,
    hook_command,
    hook_shell_command,
)
from awscli.customizations.agenttoolkit.utils import AgentToolkitServiceError
from awscli.customizations.exceptions import ConfigurationError
from tests.unit.customizations.agenttoolkit.utils import (
    make_config,
    make_session,
    make_skill,
    make_skill_zip,
)


@pytest.fixture(autouse=True)
def state_file(tmp_path):
    path = tmp_path / 'agent-toolkit-state' / 'state.json'
    with patch.object(state, 'STATE_PATH', str(path)):
        yield path


def _make_agent_configs(tmp_path, count=2):
    configs = []
    for i in range(count):
        agent_dir = tmp_path / f'.agent-{i}'
        agent_dir.mkdir()
        configs.append(
            make_config(
                tmp_path,
                id=f'agent-{i}',
                display_name=f'Agent {i}',
                detection_path=str(agent_dir),
                mcp_config_path='mcp.json',
            )
        )
    return configs


def _make_client(skills=None):
    """Create a mock client that returns the given default skills."""
    if skills is None:
        skills = []
    client = MagicMock()
    paginator = MagicMock()
    paginator.paginate.return_value = [{'skills': skills}]
    client.get_paginator.return_value = paginator
    return client


def _run(
    agent_configs,
    yes_no_return=True,
    client=None,
    yes=False,
    prompts=None,
    no_auto_update=False,
    session_region=None,
    region=None,
):
    stream = StringIO()
    session = make_session()

    def get_config_variable(name):
        if name != 'region':
            return 'json'
        if isinstance(session_region, Exception):
            raise session_region
        return session_region

    session.get_config_variable.side_effect = get_config_variable
    if client is None:
        client = _make_client()
    cmd = ConfigureAgentToolkitCommand(
        session,
        stream=stream,
        agent_configs=agent_configs,
        client=client,
        region=region,
    )
    parsed_args = MagicMock()
    parsed_args.yes = yes
    parsed_args.no_auto_update = no_auto_update
    with (
        patch(
            'awscli.customizations.agenttoolkit.configure.multiselect_choice',
            side_effect=lambda msg, items, **kw: items,
        ),
        patch(
            'awscli.customizations.agenttoolkit.configure.yes_no_choice',
            return_value=yes_no_return,
        ) as yes_no,
    ):
        rc = cmd._run_main(parsed_args, None)
    if prompts is not None:
        prompts.extend(c.args[0] for c in yes_no.call_args_list)
    return rc, stream


def test_no_agents_detected_raises_error(tmp_path):
    configs = [
        AgentConfig(
            id='missing',
            display_name='Missing',
            detection_path=str(tmp_path / 'nonexistent'),
        )
    ]
    with pytest.raises(ConfigurationError):
        _run(configs)


def test_detection_output(tmp_path):
    configs = _make_agent_configs(tmp_path, count=1)
    configs.append(
        AgentConfig(
            id='missing',
            display_name='Missing Agent',
            detection_path=str(tmp_path / 'nope'),
        )
    )
    _, stream = _run(configs)
    output = stream.getvalue()
    assert '\u2713 Agent 0' in output
    assert '\u2717 Missing Agent' in output
    assert '(not found)' in output


def test_mcp_configured_on_yes(tmp_path):
    configs = _make_agent_configs(tmp_path, count=1)
    _run(configs, yes_no_return=True)
    mcp_path = tmp_path / '.agent-0' / 'mcp.json'
    assert mcp_path.exists()
    data = json.loads(mcp_path.read_text())
    assert 'aws-mcp' in data['mcpServers']
    assert data['mcpServers']['aws-mcp']['command'] == 'uvx'


def _mcp_url(tmp_path):
    data = json.loads((tmp_path / '.agent-0' / 'mcp.json').read_text())
    return data['mcpServers']['aws-mcp']['args'][1]


def test_mcp_defaults_to_us_east_1_without_region(tmp_path):
    configs = _make_agent_configs(tmp_path, count=1)
    _, stream = _run(configs, yes_no_return=True)
    assert _mcp_url(tmp_path) == 'https://aws-mcp.us-east-1.api.aws/mcp'
    output = stream.getvalue()
    assert 'updated (us-east-1)' in output
    assert 'not available in' not in output


def test_mcp_uses_supported_session_region(tmp_path):
    configs = _make_agent_configs(tmp_path, count=1)
    _, stream = _run(configs, yes_no_return=True, session_region='eu-west-2')
    assert _mcp_url(tmp_path) == 'https://aws-mcp.eu-west-2.api.aws/mcp'
    output = stream.getvalue()
    assert 'updated (eu-west-2)' in output
    assert 'not available in' not in output


def test_mcp_falls_back_to_us_east_1_for_unsupported_region(tmp_path):
    configs = _make_agent_configs(tmp_path, count=1)
    _, stream = _run(configs, yes_no_return=True, session_region='sa-east-1')
    assert _mcp_url(tmp_path) == 'https://aws-mcp.us-east-1.api.aws/mcp'
    output = stream.getvalue()
    assert 'updated (us-east-1)' in output
    assert (
        'The AWS MCP server is not available in sa-east-1, '
        'so us-east-1 was used instead.'
    ) in output


def test_mcp_falls_back_when_profile_not_found(tmp_path):
    configs = _make_agent_configs(tmp_path, count=1)
    _, stream = _run(
        configs,
        yes_no_return=True,
        session_region=ProfileNotFound(profile='missing'),
    )
    assert _mcp_url(tmp_path) == 'https://aws-mcp.us-east-1.api.aws/mcp'
    assert 'not available in' not in stream.getvalue()


def test_mcp_no_fallback_note_when_nothing_newly_configured(tmp_path):
    configs = _make_agent_configs(tmp_path, count=1)
    mcp_path = tmp_path / '.agent-0' / 'mcp.json'
    mcp_path.write_text(
        json.dumps({'mcpServers': {'aws-mcp': {'command': 'custom'}}})
    )
    _, stream = _run(configs, yes_no_return=True, session_region='sa-east-1')
    assert 'not available in' not in stream.getvalue()


def test_mcp_region_argument_overrides_session_region(tmp_path):
    configs = _make_agent_configs(tmp_path, count=1)
    _run(
        configs,
        yes_no_return=True,
        session_region='us-east-1',
        region='ap-northeast-1',
    )
    assert _mcp_url(tmp_path) == 'https://aws-mcp.ap-northeast-1.api.aws/mcp'


def test_mcp_already_configured_keeps_existing_region(tmp_path):
    # Re-running the wizard does not migrate an existing AWS MCP server entry
    # to the newly configured region.
    configs = _make_agent_configs(tmp_path, count=1)
    mcp_path = tmp_path / '.agent-0' / 'mcp.json'
    existing = {
        'command': 'uvx',
        'args': [
            'mcp-proxy-for-aws-cli@latest',
            'https://aws-mcp.us-east-1.api.aws/mcp',
        ],
    }
    mcp_path.write_text(json.dumps({'mcpServers': {'aws-mcp': existing}}))
    _run(configs, yes_no_return=True, session_region='eu-west-1')
    data = json.loads(mcp_path.read_text())
    assert data['mcpServers']['aws-mcp'] == existing


def test_mcp_unreadable_config_reported_and_others_configured(tmp_path):
    # One agent's unreadable MCP config must not abort the command or stop
    # the remaining agents from being configured. Its path and the reason
    # are reported and the file is left unchanged (#10732).
    configs = _make_agent_configs(tmp_path, count=2)
    agent0_config = tmp_path / '.agent-0' / 'mcp.json'
    agent0_config.write_text('{\n  // theme for the terminal UI\n}\n')
    rc, stream = _run(configs, yes=True)
    output = stream.getvalue()
    # The command completes and the later agent is still configured.
    agent1_mcp = tmp_path / '.agent-1' / 'mcp.json'
    assert agent1_mcp.exists()
    assert 'updated (us-east-1)' in output
    # The unreadable config is reported with the path and the reason.
    assert 'MCP config could not be read' in output
    assert '.agent-0' in output
    assert 'Expecting property name' in output
    # The file is left unchanged.
    assert '//' in agent0_config.read_text()


def test_mcp_skipped_on_no(tmp_path):
    configs = _make_agent_configs(tmp_path, count=1)
    _run(configs, yes_no_return=False)
    mcp_path = tmp_path / '.agent-0' / 'mcp.json'
    assert not mcp_path.exists()


def test_mcp_already_configured_not_overwritten(tmp_path):
    configs = _make_agent_configs(tmp_path, count=1)
    mcp_path = tmp_path / '.agent-0' / 'mcp.json'
    mcp_path.write_text(
        json.dumps(
            {'mcpServers': {'aws-mcp': {'command': 'custom', 'args': []}}}
        )
    )
    _, stream = _run(configs, yes_no_return=True)
    data = json.loads(mcp_path.read_text())
    assert data['mcpServers']['aws-mcp']['command'] == 'custom'
    assert 'already configured' in stream.getvalue()


def test_default_skills_installed(tmp_path):
    configs = _make_agent_configs(tmp_path, count=1)
    zip_bytes, checksum = make_skill_zip()
    client = _make_client(skills=[{'name': 'aws-serverless'}])
    with patch(
        'awscli.customizations.agenttoolkit.configure.get_skill_download',
        return_value=(zip_bytes, checksum, 'v1'),
    ):
        _, stream = _run(configs, yes_no_return=True, client=client)
    skill_path = (
        tmp_path / '.agent-0' / 'skills' / 'aws-serverless' / 'SKILL.md'
    )
    assert skill_path.exists()
    assert '[1/1] aws-serverless' in stream.getvalue()


def test_default_skills_skipped_on_no(tmp_path):
    configs = _make_agent_configs(tmp_path, count=1)
    client = _make_client(skills=[{'name': 'aws-serverless'}])
    _run(configs, yes_no_return=False, client=client)
    skill_path = tmp_path / '.agent-0' / 'skills' / 'aws-serverless'
    assert not skill_path.exists()


def test_wizard_hides_universal_row_from_detection(tmp_path):
    universal_dir = tmp_path / '.agents' / 'skills'
    universal_dir.mkdir(parents=True)
    real_dir = tmp_path / '.codex'
    real_dir.mkdir()
    configs = [
        AgentConfig(
            id='codex',
            display_name='Codex',
            detection_path=str(real_dir),
            skills_path_override=str(universal_dir),
            mcp_config_path='mcp.json',
        ),
        AgentConfig(
            id='universal',
            display_name='Universal (Codex)',
            detection_path=str(tmp_path / '.agents'),
        ),
    ]
    _, stream = _run(configs)
    output = stream.getvalue()
    assert '✓ Codex' in output
    assert 'Universal' not in output


def test_wizard_credits_universal_row_for_shared_path_install(tmp_path):
    universal_dir = tmp_path / '.agents' / 'skills'
    universal_dir.mkdir(parents=True)
    real_dir = tmp_path / '.codex'
    real_dir.mkdir()
    configs = [
        AgentConfig(
            id='codex',
            display_name='Codex',
            detection_path=str(real_dir),
            skills_path_override=str(universal_dir),
            mcp_config_path='mcp.json',
        ),
        AgentConfig(
            id='universal',
            display_name='Universal (Codex)',
            detection_path=str(tmp_path / '.agents'),
        ),
    ]
    zip_bytes, checksum = make_skill_zip()
    client = _make_client(skills=[{'name': 'aws-cdk'}])
    with patch(
        'awscli.customizations.agenttoolkit.configure.get_skill_download',
        return_value=(zip_bytes, checksum, 'v1'),
    ):
        _, stream = _run(configs, yes_no_return=True, client=client)
    output = stream.getvalue()
    assert 'Universal (Codex)' in output
    assert (universal_dir / 'aws-cdk' / 'SKILL.md').exists()


def test_yes_skips_all_prompts(tmp_path):
    configs = _make_agent_configs(tmp_path, count=1)
    zip_bytes, checksum = make_skill_zip()
    client = _make_client(skills=[{'name': 'aws-serverless'}])
    with (
        patch(
            'awscli.customizations.agenttoolkit.configure.get_skill_download',
            return_value=(zip_bytes, checksum, 'v1'),
        ),
        patch(
            'awscli.customizations.agenttoolkit.configure.multiselect_choice',
        ) as multiselect_mock,
        patch(
            'awscli.customizations.agenttoolkit.configure.yes_no_choice',
        ) as yes_no_mock,
    ):
        stream = StringIO()
        cmd = ConfigureAgentToolkitCommand(
            make_session(),
            stream=stream,
            agent_configs=configs,
            client=client,
        )
        parsed_args = MagicMock()
        parsed_args.yes = True
        parsed_args.no_auto_update = False
        cmd._run_main(parsed_args, None)
    multiselect_mock.assert_not_called()
    yes_no_mock.assert_not_called()
    skill_path = (
        tmp_path / '.agent-0' / 'skills' / 'aws-serverless' / 'SKILL.md'
    )
    assert skill_path.exists()
    mcp_path = tmp_path / '.agent-0' / 'mcp.json'
    assert mcp_path.exists()


def test_skill_checksum_failure_reported(tmp_path):
    configs = _make_agent_configs(tmp_path, count=1)
    zip_bytes, _ = make_skill_zip()
    client = _make_client(skills=[{'name': 'aws-bad'}])
    with patch(
        'awscli.customizations.agenttoolkit.configure.get_skill_download',
        return_value=(zip_bytes, 'bad' * 21 + 'x', 'v1'),
    ):
        _, stream = _run(configs, yes_no_return=True, client=client)
    assert '[1/1] aws-bad' in stream.getvalue()
    skill_path = tmp_path / '.agent-0' / 'skills' / 'aws-bad'
    assert not skill_path.exists()


def _auto_update_prompts(prompts):
    return [
        p
        for p in prompts
        if p in (AUTO_UPDATE_PROMPT, AUTO_UPDATE_KEEP_PROMPT)
    ]


def _write_state(state_file, data):
    state_file.parent.mkdir(parents=True)
    state_file.write_text(json.dumps(data))


def _make_agent_with_skill(tmp_path):
    configs = _make_agent_configs(tmp_path, count=1)
    make_skill(tmp_path, '.agent-0', 'aws-serverless')
    return configs


def test_auto_update_prompt_mentions_core_skills():
    assert 'new core AWS skills' in AUTO_UPDATE_PROMPT


def test_auto_update_enabled_on_yes(tmp_path, state_file):
    configs = _make_agent_with_skill(tmp_path)
    prompts = []
    _, stream = _run(configs, yes_no_return=True, prompts=prompts)
    assert _auto_update_prompts(prompts) == [AUTO_UPDATE_PROMPT]
    assert json.loads(state_file.read_text()) == {
        'agent_toolkit_auto_update': True
    }
    assert 'Automatic skill updates enabled.' in stream.getvalue()


def test_auto_update_declined_writes_nothing(tmp_path, state_file):
    configs = _make_agent_with_skill(tmp_path)
    _, stream = _run(configs, yes_no_return=False)
    assert not state_file.exists()
    assert 'Automatic skill updates' not in stream.getvalue()


def test_auto_update_enabled_without_prompt_on_yes_flag(tmp_path, state_file):
    configs = _make_agent_with_skill(tmp_path)
    prompts = []
    _run(configs, yes=True, prompts=prompts)
    assert prompts == []
    assert state.is_auto_update_enabled()


def test_auto_update_asks_to_keep_when_enabled(tmp_path, state_file):
    _write_state(
        state_file, {'agent_toolkit_auto_update': True, 'hint_dismissed': True}
    )
    configs = _make_agent_with_skill(tmp_path)
    prompts = []
    _, stream = _run(configs, yes_no_return=True, prompts=prompts)
    assert _auto_update_prompts(prompts) == [AUTO_UPDATE_KEEP_PROMPT]
    assert 'Automatic skill updates' not in stream.getvalue()
    assert json.loads(state_file.read_text()) == {
        'agent_toolkit_auto_update': True,
        'hint_dismissed': True,
    }


def test_auto_update_kept_does_not_rewrite_state(tmp_path, state_file):
    _write_state(state_file, {'agent_toolkit_auto_update': True})
    configs = _make_agent_with_skill(tmp_path)
    with patch(
        'awscli.customizations.agenttoolkit.configure.set_auto_update'
    ) as set_auto_update:
        _run(configs, yes_no_return=True)
    assert not set_auto_update.called


def test_auto_update_turned_off_on_no_when_enabled(tmp_path, state_file):
    _write_state(
        state_file, {'agent_toolkit_auto_update': True, 'hint_dismissed': True}
    )
    configs = _make_agent_with_skill(tmp_path)
    prompts = []
    _, stream = _run(configs, yes_no_return=False, prompts=prompts)
    assert _auto_update_prompts(prompts) == [AUTO_UPDATE_KEEP_PROMPT]
    assert 'Automatic skill updates turned off.' in stream.getvalue()
    assert json.loads(state_file.read_text()) == {
        'agent_toolkit_auto_update': False,
        'hint_dismissed': True,
    }


def test_auto_update_yes_flag_keeps_it_enabled(tmp_path, state_file):
    _write_state(state_file, {'agent_toolkit_auto_update': True})
    configs = _make_agent_with_skill(tmp_path)
    prompts = []
    _, stream = _run(configs, yes=True, prompts=prompts)
    assert prompts == []
    assert state.is_auto_update_enabled()
    assert 'turned off' not in stream.getvalue()


def test_no_auto_update_flag_with_yes_leaves_it_off(tmp_path, state_file):
    configs = _make_agent_with_skill(tmp_path)
    prompts = []
    _, stream = _run(configs, yes=True, no_auto_update=True, prompts=prompts)
    assert prompts == []
    assert not state_file.exists()
    assert not state.is_auto_update_enabled()
    assert 'Automatic skill updates' not in stream.getvalue()


def test_no_auto_update_flag_with_yes_turns_it_off(tmp_path, state_file):
    _write_state(state_file, {'agent_toolkit_auto_update': True})
    configs = _make_agent_with_skill(tmp_path)
    prompts = []
    _, stream = _run(configs, yes=True, no_auto_update=True, prompts=prompts)
    assert prompts == []
    assert not state.is_auto_update_enabled()
    assert 'Automatic skill updates turned off.' in stream.getvalue()


def test_no_auto_update_flag_skips_prompt_interactively(tmp_path, state_file):
    _write_state(state_file, {'agent_toolkit_auto_update': True})
    configs = _make_agent_with_skill(tmp_path)
    prompts = []
    _run(configs, yes_no_return=True, no_auto_update=True, prompts=prompts)
    assert _auto_update_prompts(prompts) == []
    assert not state.is_auto_update_enabled()


def test_auto_update_prompted_again_when_previously_declined(
    tmp_path, state_file
):
    _write_state(state_file, {'agent_toolkit_auto_update': False})
    configs = _make_agent_with_skill(tmp_path)
    prompts = []
    _run(configs, yes_no_return=True, prompts=prompts)
    assert _auto_update_prompts(prompts) == [AUTO_UPDATE_PROMPT]
    assert state.is_auto_update_enabled()


def test_auto_update_preserves_other_state_keys(tmp_path, state_file):
    state_file.parent.mkdir(parents=True)
    state_file.write_text(json.dumps({'hint_dismissed': True}))
    configs = _make_agent_with_skill(tmp_path)
    _run(configs, yes_no_return=True)
    assert json.loads(state_file.read_text()) == {
        'agent_toolkit_auto_update': True,
        'hint_dismissed': True,
    }


def test_auto_update_corrupt_state_file_is_replaced(tmp_path, state_file):
    state_file.parent.mkdir(parents=True)
    state_file.write_text('{ not valid json')
    configs = _make_agent_with_skill(tmp_path)
    rc, stream = _run(configs, yes_no_return=True)
    assert rc == 0
    assert json.loads(state_file.read_text()) == {
        'agent_toolkit_auto_update': True
    }
    assert 'Automatic skill updates enabled.' in stream.getvalue()


def test_auto_update_write_failure_is_reported(tmp_path, state_file):
    configs = _make_agent_with_skill(tmp_path)
    with patch(
        'awscli.customizations.agenttoolkit.configure.set_auto_update',
        side_effect=state.StateFileError('/x/state.json: disk full'),
    ):
        rc, stream = _run(configs, yes_no_return=True)
    assert rc == 0
    assert (
        'Could not save the automatic skill update setting to '
        '/x/state.json: disk full\n' in stream.getvalue()
    )
    assert 'Automatic skill updates enabled' not in stream.getvalue()


def test_auto_update_not_prompted_when_no_agents_selected(
    tmp_path, state_file
):
    configs = _make_agent_with_skill(tmp_path)
    stream = StringIO()
    cmd = ConfigureAgentToolkitCommand(
        make_session(),
        stream=stream,
        agent_configs=configs,
        client=MagicMock(),
    )
    parsed_args = MagicMock()
    parsed_args.yes = False
    parsed_args.no_auto_update = False
    with (
        patch(
            'awscli.customizations.agenttoolkit.configure.multiselect_choice',
            return_value=[],
        ),
        patch(
            'awscli.customizations.agenttoolkit.configure.yes_no_choice'
        ) as yes_no,
    ):
        cmd._run_main(parsed_args, None)
    assert not yes_no.called
    assert not state_file.exists()


def test_auto_update_not_prompted_when_skills_declined(tmp_path, state_file):
    configs = _make_agent_configs(tmp_path, count=1)
    client = _make_client(skills=[{'name': 'aws-serverless'}])
    prompts = []
    _run(configs, yes_no_return=False, client=client, prompts=prompts)
    assert _auto_update_prompts(prompts) == []
    assert not state_file.exists()


def test_auto_update_not_enabled_when_all_installs_fail(tmp_path, state_file):
    configs = _make_agent_configs(tmp_path, count=1)
    client = _make_client(skills=[{'name': 'aws-bad'}])
    prompts = []
    with patch(
        'awscli.customizations.agenttoolkit.configure.get_skill_download',
        side_effect=AgentToolkitServiceError('download failed'),
    ):
        _run(configs, yes=True, client=client, prompts=prompts)
    assert prompts == []
    assert not state_file.exists()


def test_auto_update_prompted_after_skills_installed(tmp_path, state_file):
    configs = _make_agent_configs(tmp_path, count=1)
    zip_bytes, checksum = make_skill_zip()
    client = _make_client(skills=[{'name': 'aws-serverless'}])
    prompts = []
    with patch(
        'awscli.customizations.agenttoolkit.configure.get_skill_download',
        return_value=(zip_bytes, checksum, 'v1'),
    ):
        _run(configs, yes_no_return=True, client=client, prompts=prompts)
    assert _auto_update_prompts(prompts) == [AUTO_UPDATE_PROMPT]
    assert state.is_auto_update_enabled()


def test_auto_update_keep_prompt_shown_without_installed_skills(
    tmp_path, state_file
):
    _write_state(state_file, {'agent_toolkit_auto_update': True})
    configs = _make_agent_configs(tmp_path, count=1)
    prompts = []
    _run(configs, yes_no_return=False, prompts=prompts)
    assert _auto_update_prompts(prompts) == [AUTO_UPDATE_KEEP_PROMPT]
    assert not state.is_auto_update_enabled()


def test_no_auto_update_flag_applied_before_skill_fetch_fails(
    tmp_path, state_file
):
    _write_state(state_file, {'agent_toolkit_auto_update': True})
    configs = _make_agent_with_skill(tmp_path)
    client = _make_client()
    client.get_paginator.return_value.paginate.side_effect = RuntimeError(
        'network down'
    )
    with pytest.raises(RuntimeError):
        _run(configs, yes=True, no_auto_update=True, client=client)
    assert not state.is_auto_update_enabled()


def _hook_agent_configs(tmp_path, agent_ids, detected=True):
    configs = []
    for agent_id in agent_ids:
        agent_dir = tmp_path / f'.{agent_id}'
        if detected:
            # An installed skill, so the wizard offers automatic updates.
            make_skill(tmp_path, f'.{agent_id}', 'aws-serverless')
        configs.append(
            make_config(
                tmp_path,
                id=agent_id,
                display_name=agent_id.title(),
                detection_path=str(agent_dir),
            )
        )
    return configs


def _hook_file(tmp_path, agent_id):
    return (
        tmp_path
        / f'.{agent_id}'
        / {
            'claude-code': 'settings.json',
            'codex': 'hooks.json',
            'cursor': 'hooks.json',
        }.get(agent_id, os.path.join('hooks', 'aws-agent-toolkit.json'))
    )


def _collapse(path):
    return collapse_home(str(path))


def _run_selecting(configs, selected_ids, yes_no_return=True):
    stream = StringIO()
    cmd = ConfigureAgentToolkitCommand(
        make_session(),
        stream=stream,
        agent_configs=configs,
        client=_make_client(),
    )
    parsed_args = MagicMock()
    parsed_args.yes = False
    parsed_args.no_auto_update = False
    with (
        patch(
            'awscli.customizations.agenttoolkit.configure.multiselect_choice',
            side_effect=lambda msg, items, **kw: [
                a for a in items if a.config.id in selected_ids
            ],
        ),
        patch(
            'awscli.customizations.agenttoolkit.configure.yes_no_choice',
            return_value=yes_no_return,
        ),
    ):
        cmd._run_main(parsed_args, None)
    return stream.getvalue()


def test_auto_update_installs_hooks_for_selected_agents(tmp_path):
    configs = _hook_agent_configs(
        tmp_path, ['claude-code', 'codex', 'kiro', 'cline']
    )
    _, stream = _run(configs, yes_no_return=True)
    output = stream.getvalue()
    for agent_id in ('claude-code', 'codex', 'kiro'):
        path = _hook_file(tmp_path, agent_id)
        assert hook_command(agent_id) in path.read_text()
        assert (
            f'  ✓ {agent_id.title()} — {_collapse(path)}: hook installed\n'
        ) in output
    assert '  ✗ Cline (automatic updates not supported yet)\n' in output
    assert f'    {CODEX_TRUST_NOTE}\n' in output
    assert f'    {KIRO_VERSION_NOTE}\n' in output
    assert os.listdir(tmp_path / '.cline') == ['skills']


def test_auto_update_kept_reports_already_installed(tmp_path, state_file):
    _write_state(state_file, {'agent_toolkit_auto_update': True})
    configs = _hook_agent_configs(tmp_path, ['claude-code'])
    _run(configs, yes_no_return=True)
    path = _hook_file(tmp_path, 'claude-code')
    before = path.read_bytes()
    _, stream = _run(configs, yes_no_return=True)
    assert path.read_bytes() == before
    assert f'{_collapse(path)}: already installed\n' in stream.getvalue()


def _change_claude_hook(path):
    data = json.loads(path.read_text())
    data['hooks']['SessionStart'][0]['matcher'] = '*'
    path.write_text(json.dumps(data, indent=2) + '\n')
    return path.read_bytes()


def test_auto_update_keeps_our_hook_changed_by_customer(tmp_path, state_file):
    _write_state(state_file, {'agent_toolkit_auto_update': True})
    configs = _hook_agent_configs(tmp_path, ['claude-code'])
    _run(configs, yes_no_return=True)
    path = _hook_file(tmp_path, 'claude-code')
    before = _change_claude_hook(path)
    _, stream = _run(configs, yes_no_return=True)
    assert path.read_bytes() == before
    assert f'{_collapse(path)}: already installed\n' in stream.getvalue()


def test_auto_update_off_removes_our_hook_changed_by_customer(
    tmp_path, state_file
):
    _write_state(state_file, {'agent_toolkit_auto_update': True})
    configs = _hook_agent_configs(tmp_path, ['claude-code'])
    _run(configs, yes_no_return=True)
    path = _hook_file(tmp_path, 'claude-code')
    _change_claude_hook(path)
    _, stream = _run(configs, yes_no_return=False)
    assert json.loads(path.read_text()) == {}
    assert (
        f'  ✓ Claude-Code — {_collapse(path)}: hook removed\n'
    ) in stream.getvalue()


def test_auto_update_yes_flag_installs_hooks(tmp_path):
    configs = _hook_agent_configs(tmp_path, ['cursor'])
    _run(configs, yes=True)
    assert hook_command('cursor') in _hook_file(tmp_path, 'cursor').read_text()


def test_auto_update_installs_only_for_selected_agents(tmp_path):
    configs = _hook_agent_configs(tmp_path, ['claude-code', 'cursor'])
    _run_selecting(configs, {'cursor'})
    assert _hook_file(tmp_path, 'cursor').exists()
    assert not _hook_file(tmp_path, 'claude-code').exists()


def test_auto_update_unreadable_file_prints_manual_entry(tmp_path):
    configs = _hook_agent_configs(tmp_path, ['claude-code'])
    path = _hook_file(tmp_path, 'claude-code')
    path.write_text('{\n  // my settings\n}\n')
    _, stream = _run(configs, yes_no_return=True)
    output = stream.getvalue()
    assert path.read_text() == '{\n  // my settings\n}\n'
    assert f'  ✗ Claude-Code — {_collapse(path)}: could not' in (output)
    assert format_manual_entry('claude-code', _collapse(path)) in output


def test_auto_update_hook_error_is_reported(tmp_path):
    configs = _hook_agent_configs(tmp_path, ['claude-code', 'codex'])
    with patch(
        'awscli.customizations.agenttoolkit.hooks.write_file_atomic',
        side_effect=[OSError('disk full'), None],
    ):
        rc, stream = _run(configs, yes_no_return=True)
    assert rc == 0
    path = _hook_file(tmp_path, 'claude-code')
    assert (
        f'  ✗ Claude-Code — {_collapse(path)}: could not install '
        'the hook (disk full)\n'
    ) in stream.getvalue()
    assert 'Codex —' in stream.getvalue()


def test_auto_update_off_removes_hooks_only_from_selected_agents(
    tmp_path, state_file
):
    _write_state(state_file, {'agent_toolkit_auto_update': True})
    configs = _hook_agent_configs(tmp_path, ['claude-code', 'kiro', 'cline'])
    _run(configs, yes_no_return=True)
    settings = _hook_file(tmp_path, 'claude-code')
    kiro_hook = _hook_file(tmp_path, 'kiro')
    kiro_before = kiro_hook.read_bytes()

    output = _run_selecting(
        configs, {'claude-code', 'cline'}, yes_no_return=False
    )

    assert not state.is_auto_update_enabled()
    assert json.loads(settings.read_text()) == {}
    assert kiro_hook.read_bytes() == kiro_before
    assert (
        f'  ✓ Claude-Code — {_collapse(settings)}: hook removed\n'
    ) in output
    after = output.split('Automatic skill updates turned off.')[1]
    assert 'Kiro —' not in after
    assert 'Cline' not in after


def test_auto_update_declined_prints_nothing_without_hooks(tmp_path):
    configs = _hook_agent_configs(tmp_path, ['claude-code'])
    settings = _hook_file(tmp_path, 'claude-code')
    settings.write_text('{\n  // comments\n}\n')
    _, stream = _run(configs, yes_no_return=False)
    assert 'hook' not in stream.getvalue()
    assert settings.read_text() == '{\n  // comments\n}\n'


def test_auto_update_state_error_changes_no_hooks(tmp_path, state_file):
    configs = _hook_agent_configs(tmp_path, ['claude-code'])
    with patch(
        'awscli.customizations.agenttoolkit.configure.set_auto_update',
        side_effect=state.StateFileError('/x/state.json: disk full'),
    ):
        _, stream = _run(configs, yes_no_return=True)
    assert not _hook_file(tmp_path, 'claude-code').exists()
    assert 'hook' not in stream.getvalue()


def test_auto_update_state_error_keeps_hooks_when_disabling(
    tmp_path, state_file
):
    _write_state(state_file, {'agent_toolkit_auto_update': True})
    configs = _hook_agent_configs(tmp_path, ['claude-code'])
    _run(configs, yes_no_return=True)
    with patch(
        'awscli.customizations.agenttoolkit.configure.set_auto_update',
        side_effect=state.StateFileError('/x/state.json: disk full'),
    ):
        _run(configs, yes_no_return=False)
    assert hook_command('claude-code') in (
        _hook_file(tmp_path, 'claude-code').read_text()
    )


def _kiro_default_agent(tmp_path, content=None):
    settings = tmp_path / '.kiro' / 'settings' / 'cli.json'
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({'chat.defaultAgent': 'my-agent'}))
    path = tmp_path / '.kiro' / 'agents' / 'my-agent.json'
    path.parent.mkdir()
    if content is None:
        content = json.dumps({'name': 'my-agent'}, indent=2) + '\n'
    path.write_text(content)
    return path


def test_auto_update_adds_hook_to_kiro_default_agent(tmp_path):
    configs = _hook_agent_configs(tmp_path, ['kiro'])
    agent_file = _kiro_default_agent(tmp_path)
    _, stream = _run(configs, yes_no_return=True)
    output = stream.getvalue()
    assert json.loads(agent_file.read_text())['hooks'] == {
        'agentSpawn': [
            {'command': hook_shell_command('kiro'), 'timeout_ms': 60000}
        ]
    }
    assert (
        f'  ✓ Kiro — {_collapse(_hook_file(tmp_path, "kiro"))}: '
        'hook installed\n'
        f'    {KIRO_VERSION_NOTE}\n'
        f'  ✓ Kiro — {_collapse(agent_file)}: hook installed\n'
        f'    {KIRO_AGENT_NOTE}\n'
    ) in output


def test_auto_update_kiro_without_default_agent_prints_manual_entry(
    tmp_path,
):
    configs = _hook_agent_configs(tmp_path, ['kiro'])
    _, stream = _run(configs, yes_no_return=True)
    output = stream.getvalue()
    assert f'  ✗ Kiro — {KIRO_NO_AGENT_NOTE}\n' in output
    assert (
        format_kiro_agent_manual_entry(
            _collapse(tmp_path / '.kiro' / 'agents' / '<agent>.json')
        )
        in output
    )
    assert not (tmp_path / '.kiro' / 'agents').exists()


def test_auto_update_kiro_agent_with_comments_prints_manual_entry(
    tmp_path,
):
    configs = _hook_agent_configs(tmp_path, ['kiro'])
    content = '{\n  // mine\n  "name": "my-agent"\n}\n'
    agent_file = _kiro_default_agent(tmp_path, content)
    _, stream = _run(configs, yes_no_return=True)
    output = stream.getvalue()
    assert agent_file.read_text() == content
    assert f'  ✗ Kiro — {_collapse(agent_file)}: could not' in output
    assert format_kiro_agent_manual_entry(_collapse(agent_file)) in output


def test_auto_update_off_removes_hook_from_kiro_agents(tmp_path, state_file):
    _write_state(state_file, {'agent_toolkit_auto_update': True})
    configs = _hook_agent_configs(tmp_path, ['kiro'])
    agent_file = _kiro_default_agent(tmp_path)
    before = agent_file.read_text()
    _run(configs, yes_no_return=True)
    _, stream = _run(configs, yes_no_return=False)
    assert agent_file.read_text() == before
    assert f'  ✓ Kiro — {_collapse(agent_file)}: hook removed\n' in (
        stream.getvalue()
    )


@pytest.mark.parametrize('yes', [True, False])
def test_no_auto_update_flag_removes_hooks(tmp_path, state_file, yes):
    configs = _hook_agent_configs(tmp_path, ['claude-code', 'kiro'])
    agent_file = _kiro_default_agent(tmp_path)
    settings = _hook_file(tmp_path, 'claude-code')
    settings.write_text(json.dumps({'theme': 'dark'}))
    _run(configs, yes=True)
    assert hook_command('claude-code') in settings.read_text()
    assert hook_command('kiro') in agent_file.read_text()

    prompts = []
    _, stream = _run(
        configs,
        yes=yes,
        yes_no_return=True,
        no_auto_update=True,
        prompts=prompts,
    )
    output = stream.getvalue()
    assert _auto_update_prompts(prompts) == []
    assert not state.is_auto_update_enabled()
    assert json.loads(settings.read_text()) == {'theme': 'dark'}
    assert json.loads(agent_file.read_text()) == {'name': 'my-agent'}
    assert not _hook_file(tmp_path, 'kiro').exists()
    assert f'  ✓ Claude-Code — {_collapse(settings)}: hook removed\n' in output
    assert f'  ✓ Kiro — {_collapse(agent_file)}: hook removed\n' in output
    assert 'hook installed' not in output


def test_no_auto_update_flag_without_hooks_prints_nothing(
    tmp_path, state_file
):
    configs = _hook_agent_configs(tmp_path, ['claude-code'])
    _, stream = _run(configs, yes=True, no_auto_update=True)
    assert 'hook' not in stream.getvalue()
    assert not _hook_file(tmp_path, 'claude-code').exists()
