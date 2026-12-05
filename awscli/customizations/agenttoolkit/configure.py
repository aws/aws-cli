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
import os
import sys

from awscli.customizations.agenttoolkit.agents import (
    AGENT_CONFIGS,
    UNIVERSAL_ROW_ID,
    McpConfigureAction,
    Scope,
    collapse_home,
    universal_first,
)
from awscli.customizations.agenttoolkit.hooks import (
    CODEX_TRUST_NOTE,
    KIRO_AGENT_NOTE,
    KIRO_NO_AGENT_NOTE,
    KIRO_VERSION_NOTE,
    HookAction,
    format_kiro_agent_manual_entry,
    format_manual_entry,
    hook_config_path,
    install_hook,
    install_kiro_agent_hook,
    is_hook_supported,
    kiro_default_agent_path,
    remove_hook,
    remove_kiro_agent_hooks,
)
from awscli.customizations.agenttoolkit.state import (
    StateFileError,
    is_auto_update_enabled,
    set_auto_update,
)
from awscli.customizations.agenttoolkit.utils import (
    AgentToolkitServiceError,
    create_client,
    get_skill_download,
    install_skill,
    list_core_skills,
    resolve_scopes,
)
from awscli.customizations.commands import BasicCommand
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.prompts import multiselect_choice, yes_no_choice
from awscli.customizations.utils import uni_print

AUTO_UPDATE_PROMPT = (
    '\nKeep AWS skills up to date automatically? Each time your agent '
    'starts, AWS skills installed globally and in the project it starts in '
    'are updated, and new core AWS skills are added wherever AWS skills are '
    'already installed. This applies to global skills and all projects. '
    '[Y/n]: '
)

AUTO_UPDATE_KEEP_PROMPT = (
    '\nAutomatic skill updates are on for global skills and all projects. '
    'Keep them on? [Y/n]: '
)

HOME_PROJECT_NOTE = (
    "\nThe home directory's project skills are the global ones, so setting "
    'up globally.\n'
)

PROJECT_SCOPE_PROMPT = (
    '\nSet up AWS skills and the AWS MCP server for the current directory '
    '({}) only? Otherwise they are set up globally. [y/N]: '
)


_INSTALL_STATUS = {
    HookAction.INSTALLED: 'hook installed',
    HookAction.ALREADY_INSTALLED: 'already installed',
}


class ConfigureAgentToolkitCommand(BasicCommand):
    NAME = 'agent-toolkit'
    DESCRIPTION = (
        'Set up AI coding agents with AWS skills and the AWS MCP Server.\n\n'
        'Supported agents are determined by the presence of configuration '
        'directories, such as ``~/.kiro``. By default skills are installed '
        'globally in those configuration directories. Use ``--project`` to '
        'install skills and configure the AWS MCP server for the current '
        'directory only, such as in ``.claude/skills`` and ``.mcp.json``. '
        'Without ``--project`` or ``--global``, you are asked which one to '
        'set up. Automatic update hooks are only added to the global '
        'configuration of each agent, never to project files. They also '
        'update the project-level skills of the directory the agent starts '
        'in.'
    )
    SYNOPSIS = 'aws configure agent-toolkit'
    ARG_TABLE = [
        {
            'name': 'yes',
            'help_text': (
                'Skip all interactive prompts and accept defaults: '
                'select all detected agents, install default skills, '
                'configure the AWS MCP server, and enable automatic skill '
                'updates.'
            ),
            'default': False,
            'action': 'store_true',
        },
        {
            'name': 'no-auto-update',
            'help_text': (
                'Turn off automatic skill updates without prompting. This '
                'applies to global skills and all projects, including with '
                '``--project``.'
            ),
            'default': False,
            'action': 'store_true',
        },
        {
            'name': 'project',
            'help_text': (
                'Set up the agent toolkit for the current directory only: '
                'install default skills into its project skills '
                'directories and configure the AWS MCP server in its '
                'project MCP config.'
            ),
            'action': 'store_true',
        },
        {
            'name': 'global',
            'help_text': (
                'Set up the agent toolkit globally, in the configuration '
                'directory of each agent, without asking.'
            ),
            'action': 'store_true',
        },
    ]

    def __init__(self, session, stream=None, agent_configs=None, client=None):
        super().__init__(session)
        self._stream = stream or sys.stdout
        self._agent_configs = (
            agent_configs if agent_configs is not None else AGENT_CONFIGS
        )
        self._client = client

    def _run_main(self, parsed_args, parsed_globals):
        yes = getattr(parsed_args, 'yes', False)
        no_auto_update = getattr(parsed_args, 'no_auto_update', False)
        scope, project_dir = self._resolve_scope(parsed_args, yes)
        if no_auto_update:
            # Apply the opt-out up front so a failure in a later step
            # cannot leave automatic updates enabled.
            self._save_auto_update(False)
        if scope is Scope.PROJECT:
            uni_print(
                '\nSetting up the agent toolkit for '
                f'{collapse_home(project_dir)}.\n',
                self._stream,
            )
        uni_print('\nDetecting installed AI coding agents...\n', self._stream)
        wizard_configs = [
            c for c in self._agent_configs if c.id != UNIVERSAL_ROW_ID
        ]
        universal_agent = next(
            (
                c.detect(scope, project_dir)
                for c in self._agent_configs
                if c.id == UNIVERSAL_ROW_ID
            ),
            None,
        )

        detected = []
        for config in wizard_configs:
            agent = config.detect(scope, project_dir)
            if agent:
                # Use the DetectedAgent's label so any env-overridden
                # paths (e.g. CLAUDE_CONFIG_DIR) display the resolved
                # location instead of the config-time literal.
                uni_print(f'  \u2713 {agent.display_label}\n', self._stream)
                detected.append(agent)
            else:
                # Agents are detected in the home directory in either
                # scope, so a project path would be misleading here.
                label = (
                    config.display_name
                    if scope is Scope.PROJECT
                    else config.display_label
                )
                uni_print(f'  \u2717 {label} (not found)\n', self._stream)

        if not detected:
            raise ConfigurationError(
                'No supported AI coding agents found. '
                'Supported agents: '
                f'{", ".join(c.display_name for c in wizard_configs)}. '
                'Install one and re-run \'aws configure agent-toolkit\'.'
            )

        selected_agents = (
            detected
            if yes
            else multiselect_choice(
                '\nSelect agents to configure',
                detected,
                display_format=lambda a: a.display_label,
            )
        )

        if not selected_agents:
            uni_print('No agents selected.\n', self._stream)
            return 0

        install_targets = list(selected_agents)
        if universal_agent and any(
            a.skills_path == universal_agent.skills_path
            for a in selected_agents
        ):
            install_targets.append(universal_agent)

        client = self._client or create_client(self._session, parsed_globals)
        self._install_default_skills(install_targets, client, yes=yes)
        self._configure_mcp(selected_agents, yes=yes)
        if no_auto_update:
            self._remove_hooks(selected_agents)
        else:
            self._configure_auto_update(
                selected_agents, install_targets, scope, yes=yes
            )

        uni_print(
            '\nYou can discover additional skills with '
            '\'aws agent-toolkit search-skills --search-query <text>\'\n',
            self._stream,
        )
        if scope is Scope.PROJECT:
            uni_print(
                'Add them to this project with '
                '\'aws agent-toolkit add-skill --skill-name <name> '
                '--project\'\n',
                self._stream,
            )
        return 0

    def _resolve_scope(self, parsed_args, yes):
        """Return the ``(scope, project_dir)`` to set up.

        Without a scope flag, the customer is asked, except with ``--yes``,
        which keeps the global setup.
        """
        scopes = resolve_scopes(parsed_args, both_by_default=not yes)
        scope, project_dir = scopes[-1]
        if scope is Scope.PROJECT and self._is_global_in(project_dir):
            if len(scopes) == 1:
                uni_print(HOME_PROJECT_NOTE, self._stream)
            return Scope.GLOBAL, None
        if len(scopes) == 2 and not yes_no_choice(
            PROJECT_SCOPE_PROMPT.format(collapse_home(project_dir)),
            default=False,
        ):
            return scopes[0]
        return scope, project_dir

    def _is_global_in(self, project_dir):
        """Whether ``project_dir`` is the home directory and every agent's
        project-level skills there are its global ones.

        An environment override such as ``CLAUDE_CONFIG_DIR`` can move an
        agent's global skills out of the home directory, so its project
        skills there are distinct.
        """
        if not _is_home_dir(project_dir):
            return False
        for config in self._agent_configs:
            agent = config.detect()
            if agent is None:
                continue
            project_agent = config.detect(Scope.PROJECT, project_dir)
            if _path_keys(agent.skills_paths) != _path_keys(
                project_agent.skills_paths
            ):
                return False
        return True

    def _install_default_skills(self, selected_agents, client, yes=False):
        uni_print('\nFetching default AWS skills...\n', self._stream)
        default_skills = list_core_skills(client)

        if not default_skills:
            return

        names = ', '.join(s['name'] for s in default_skills)
        uni_print(f'  Found: {names}\n', self._stream)

        if not yes and not yes_no_choice(
            f'\nInstall {len(default_skills)} default AWS skills? [Y/n]: ',
            default=True,
        ):
            return

        uni_print(
            f'\nInstalling {len(default_skills)} default AWS skills...\n',
            self._stream,
        )

        installed_count = 0
        for i, skill in enumerate(default_skills, 1):
            name = skill['name']
            try:
                zip_bytes, checksum, version = get_skill_download(client, name)
                install_skill(
                    name,
                    version,
                    zip_bytes,
                    checksum,
                    selected_agents,
                )
                installed_count += 1
                uni_print(
                    f'  [{i}/{len(default_skills)}] {name}\n',
                    self._stream,
                )
            except AgentToolkitServiceError as e:
                uni_print(
                    f'  [{i}/{len(default_skills)}] {name}: {e}\n',
                    self._stream,
                )

        if installed_count:
            uni_print('\nSkills installed to:\n', self._stream)
            seen_paths = set()
            for agent in universal_first(selected_agents):
                if agent.skills_path in seen_paths:
                    continue
                seen_paths.add(agent.skills_path)
                uni_print(
                    f'  {agent.display_label}\n',
                    self._stream,
                )
        else:
            uni_print(
                '\nNo skills were installed successfully.\n', self._stream
            )

    def _configure_auto_update(self, agents, skill_targets, scope, yes=False):
        # This wizard is the only place allowed to change the setting, so a
        # global setup asks whenever it is on, letting customers opt out as
        # well as in.
        currently_enabled = is_auto_update_enabled()
        if not currently_enabled and not any(
            agent.get_installed_skills() for agent in skill_targets
        ):
            # Nothing to keep up to date
            return
        # The global hooks already update project skills, so don't ask in
        # project scope.
        if yes or (currently_enabled and scope is Scope.PROJECT):
            enabled = True
        else:
            prompt = (
                AUTO_UPDATE_KEEP_PROMPT
                if currently_enabled
                else AUTO_UPDATE_PROMPT
            )
            enabled = yes_no_choice(prompt, default=True)
        if not self._save_auto_update(enabled):
            return
        if enabled:
            self._install_hooks(agents)
        else:
            self._remove_hooks(agents)

    def _save_auto_update(self, enabled):
        if enabled == is_auto_update_enabled():
            return True
        try:
            set_auto_update(enabled)
        except StateFileError as e:
            uni_print(
                f'\nCould not save the automatic skill update setting to {e}\n',
                self._stream,
            )
            return False
        if enabled:
            uni_print('\nAutomatic skill updates enabled.\n', self._stream)
        else:
            uni_print('\nAutomatic skill updates turned off.\n', self._stream)
        return True

    def _install_hooks(self, agents):
        uni_print('\nAutomatic update hooks:\n', self._stream)
        unsupported = []
        for agent in agents:
            if not is_hook_supported(agent.config.id):
                unsupported.append(agent)
                continue
            try:
                action, path = install_hook(agent)
            except OSError as e:
                path = hook_config_path(agent.config, agent.base_dir)
                self._print_hook_line(
                    '\u2717', agent, path, f'could not install the hook ({e})'
                )
                continue
            if action is HookAction.UNREADABLE:
                self._print_hook_line(
                    '\u2717',
                    agent,
                    path,
                    'could not be updated because it is not plain JSON',
                )
                uni_print(
                    format_manual_entry(agent.config.id, collapse_home(path)),
                    self._stream,
                )
                continue
            self._print_hook_line(
                '\u2713', agent, path, _INSTALL_STATUS[action]
            )
            if agent.config.id == 'codex':
                uni_print(f'    {CODEX_TRUST_NOTE}\n', self._stream)
            elif agent.config.id == 'kiro':
                uni_print(f'    {KIRO_VERSION_NOTE}\n', self._stream)
                self._install_kiro_agent_hook(agent)
        for agent in unsupported:
            uni_print(
                f'  \u2717 {agent.display_name} '
                '(automatic updates not supported yet)\n',
                self._stream,
            )

    def _install_kiro_agent_hook(self, agent):
        try:
            action, path = install_kiro_agent_hook(agent)
        except OSError as e:
            path = kiro_default_agent_path(agent) or os.path.join(
                agent.base_dir, 'agents'
            )
            self._print_hook_line(
                '\u2717', agent, path, f'could not install the hook ({e})'
            )
            return
        if path is None:
            uni_print(
                f'  \u2717 {agent.display_name} \u2014 {KIRO_NO_AGENT_NOTE}\n'
                + format_kiro_agent_manual_entry(
                    collapse_home(
                        os.path.join(agent.base_dir, 'agents', '<agent>.json')
                    )
                ),
                self._stream,
            )
            return
        if action is HookAction.UNREADABLE:
            self._print_hook_line(
                '\u2717',
                agent,
                path,
                'could not be updated because it is not plain JSON',
            )
            uni_print(
                format_kiro_agent_manual_entry(collapse_home(path)),
                self._stream,
            )
        elif action is HookAction.NOT_NEEDED:
            self._print_hook_line(
                '\u2713', agent, path, 'not needed for V3 agents'
            )
            return
        else:
            self._print_hook_line(
                '\u2713', agent, path, _INSTALL_STATUS[action]
            )
        uni_print(f'    {KIRO_AGENT_NOTE}\n', self._stream)

    def _remove_hooks(self, agents):
        lines = []
        for agent in agents:
            config = agent.config
            if not is_hook_supported(config.id):
                continue
            try:
                results = [remove_hook(agent)]
            except OSError as e:
                path = hook_config_path(agent.config, agent.base_dir)
                lines.append(
                    ('\u2717', agent, path, f'could not remove the hook ({e})')
                )
                continue
            if config.id == 'kiro':
                try:
                    results.extend(remove_kiro_agent_hooks(agent))
                except OSError as e:
                    path = os.path.join(agent.base_dir, 'agents')
                    lines.append(
                        (
                            '\u2717',
                            agent,
                            path,
                            f'could not remove the hook ({e})',
                        )
                    )
            for action, path in results:
                if action is HookAction.REMOVED:
                    lines.append(('\u2713', agent, path, 'hook removed'))
                elif action is HookAction.UNREADABLE:
                    lines.append(
                        (
                            '\u2717',
                            agent,
                            path,
                            'could not be updated; remove the "aws '
                            'agent-toolkit update-skill" hook from it by hand',
                        )
                    )
        if not lines:
            return
        uni_print('\nAutomatic update hooks:\n', self._stream)
        for line in lines:
            self._print_hook_line(*line)

    def _print_hook_line(self, mark, agent, path, status):
        uni_print(
            f'  {mark} {agent.display_name} \u2014 '
            f'{collapse_home(path)}: {status}\n',
            self._stream,
        )

    def _configure_mcp(self, agents, yes=False):
        if not yes and not yes_no_choice(
            '\nConfigure AWS MCP server connection? [Y/n]: ', default=True
        ):
            return

        uni_print('\nAWS MCP server configured for:\n', self._stream)
        skipped = []
        for agent in agents:
            action, detail = agent.configure_mcp_server()
            if action is McpConfigureAction.SKIPPED:
                skipped.append((agent, detail))
            elif action is McpConfigureAction.ALREADY_CONFIGURED:
                uni_print(
                    f'  \u2713 {agent.display_name} \u2014 '
                    f'{collapse_home(detail)}: already configured\n',
                    self._stream,
                )
            else:
                uni_print(
                    f'  \u2713 {agent.display_name} \u2014 '
                    f'{collapse_home(detail)}: updated\n',
                    self._stream,
                )

        if not skipped:
            return
        if skipped[0][0].scope is Scope.PROJECT:
            header = (
                '\nMCP setup not available in the current directory for the '
                'following agents.\n'
            )
        else:
            header = (
                '\nMCP setup not available for the following agents. '
                'See https://docs.aws.amazon.com/agent-toolkit/latest/userguide/getting-started-aws-mcp-server.html '
                'for manual setup instructions.\n'
            )
        uni_print(header, self._stream)
        for agent, detail in skipped:
            uni_print(
                f'  \u2717 {agent.display_name} '
                f'({_mcp_skip_reason(agent, detail)})\n',
                self._stream,
            )


def _mcp_skip_reason(agent, detail):
    if agent.scope is Scope.GLOBAL:
        return (
            f'requires {detail!r} on PATH' if detail else 'no automated setup'
        )
    if agent.config.mcp_config_path or agent.config.mcp_shell_command:
        return (
            "no project-level MCP config; run 'aws configure agent-toolkit "
            "--global' to configure it globally"
        )
    return 'MCP not supported'


def _path_key(path):
    return os.path.normcase(os.path.realpath(path))


def _path_keys(paths):
    return [_path_key(p) for p in paths]


def _is_home_dir(path):
    return _path_key(path) == _path_key(os.path.expanduser('~'))
