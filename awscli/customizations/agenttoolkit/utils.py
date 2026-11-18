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
import hashlib
import io
import json
import logging
import os
import shutil
import zipfile
import zlib

from awscli.customizations.agenttoolkit import atomic
from awscli.customizations.agenttoolkit.agents import (
    AGENT_CONFIGS,
    SKILL_FILENAME,
    SKILL_METADATA_FILENAME,
    Scope,
    collapse_home,
    get_detected_agents,
    universal_first,
)
from awscli.customizations.agenttoolkit.filelock import file_lock
from awscli.customizations.exceptions import ParamValidationError
from awscli.customizations.utils import (
    create_client_from_parsed_globals,
    uni_print,
)

LOG = logging.getLogger(__name__)
MAX_UNCOMPRESSED_SIZE = 10 * 1024 * 1024  # 10 MB

# Serializes changes to skill directories across processes. Each skills
# directory has its own lock file, so taking it needs only the write access
# that changing the directory needs anyway.
SKILLS_LOCK_FILENAME = '.aws-cli-skills.lock'

# Errors zipfile can raise while extracting a member.
_ZIP_READ_ERRORS = (
    zipfile.BadZipFile,
    zlib.error,
    EOFError,
    RuntimeError,  # encrypted member
    NotImplementedError,  # unsupported compression method
)

NONPROD_ACCESS_TOKEN_HEADER = 'x-nonprod-access-token'
NONPROD_ACCESS_TOKEN_ENV_VAR = 'NONPROD_ACCESS_TOKEN_HEADER'

SKILL_NAME_ARG = {
    'name': 'skill-name',
    'help_text': 'The name of the skill.',
    'action': 'store',
    'cli_type_name': 'string',
    'required': True,
}

SKILL_VERSION_ARG = {
    'name': 'skill-version',
    'help_text': (
        'Skill version to retrieve (such as ``v1``). Defaults to latest.'
    ),
    'action': 'store',
    'cli_type_name': 'string',
    'required': False,
}

PROJECT_ARG = {
    'name': 'project',
    'help_text': (
        'Act only on project-level skills in the current directory.'
    ),
    'action': 'store_true',
    'required': False,
}

GLOBAL_ARG = {
    'name': 'global',
    'help_text': ('Act only on global skills in your home directory.'),
    'action': 'store_true',
    'required': False,
}

SCOPE_ARGS = [PROJECT_ARG, GLOBAL_ARG]

FOLLOW_SYMLINKS_ARG = {
    'name': 'follow-symlinks',
    'action': 'store_true',
    'default': True,
    'group_name': 'follow_symlinks',
    'help_text': (
        'Symbolic links are followed when changing skills, so a skill is '
        'changed where a linked skills directory or skill points. '
        '``--no-follow-symlinks`` skips any skill whose directory is a '
        'symbolic link or Windows directory junction, or is located under '
        'one, starting at the current directory for ``--project`` or the '
        'home directory otherwise. '
        'Symbolic links in the path leading up to that directory are still '
        'followed. When neither ``--follow-symlinks`` nor '
        '``--no-follow-symlinks`` is specified, the default is to follow '
        'symlinks.'
    ),
}

NO_FOLLOW_SYMLINKS_ARG = {
    'name': 'no-follow-symlinks',
    'action': 'store_false',
    'dest': 'follow_symlinks',
    'default': True,
    'group_name': 'follow_symlinks',
}

SYMLINK_ARGS = [FOLLOW_SYMLINKS_ARG, NO_FOLLOW_SYMLINKS_ARG]

SYMLINK_SKIP_REASON = (
    'the path is a symbolic link or junction, or is under one'
)

AGENT_ARG = {
    'name': 'agent',
    'help_text': (
        'The agentic tool to target. If not set, the operation applies '
        'to all detected tools. Valid values: '
        f'{", ".join(c.id for c in AGENT_CONFIGS)}.'
    ),
    'action': 'store',
    'cli_type_name': 'string',
    'required': False,
}


# The catalog category the setup wizard installs by default, and that
# automatic updates keep installed.
CORE_CATEGORY = 'aws-core'

# The Agent Toolkit API is served from a single region today,
# Default there unless the caller passes an explicit ``--region``,
# otherwise a user whose configured region is elsewhere would hit
# an endpoint that does not exist.
AGENT_TOOLKIT_REGION = 'us-east-1'


def create_client(session, parsed_globals, config=None):
    overrides = {}
    if not getattr(parsed_globals, 'region', None):
        overrides['region_name'] = AGENT_TOOLKIT_REGION
    if config is not None:
        overrides['config'] = config
    return create_client_from_parsed_globals(
        session,
        'agenttoolkit',
        parsed_globals,
        overrides=overrides,
    )


def resolve_latest_version(client, skill_name):
    response = client.get_latest_skill_version(name=skill_name)
    return response['body'].strip()


def list_core_skills(client):
    """Return the catalog's skill summaries in the core category."""
    paginator = client.get_paginator('list_skills')
    skills = []
    for page in paginator.paginate(categoryFilter=CORE_CATEGORY):
        skills.extend(page.get('skills', []))
    return skills


def get_skill_download(client, skill_name, version=None):
    """
    Download a skill zip and its checksum via the modeled API.

    Returns (zip_bytes, checksum_hex, resolved_version).
    """

    # Actually look up the latest version instead of just passing 'latest',
    # this lets us write out the new version to the metadata file without
    # inspecting the zip contents
    if version is None:
        version = resolve_latest_version(client, skill_name)

    response = client.get_skill_file(
        name=skill_name, skillVersion=version, filePath='download'
    )
    zip_bytes = response['body'].read()

    response = client.get_skill_file_checksum(
        name=skill_name, skillVersion=version, filePath='download'
    )
    checksum = response['body'].strip().lower().split()[0]
    return zip_bytes, checksum, version


def collect_installed_skills(agents):
    seen_paths = set()
    skills = []
    for agent in universal_first(agents):
        for skill in agent.get_installed_skills():
            real_path = os.path.realpath(skill.path)
            if real_path in seen_paths:
                continue
            seen_paths.add(real_path)
            skills.append(skill)
    return skills


def agents_with_skill(agents, skill_name):
    return [
        agent
        for agent in agents
        if any(
            skill.name == skill_name for skill in agent.get_installed_skills()
        )
    ]


def read_installed_version(skill_dir):
    metadata = read_skill_metadata(skill_dir)
    if metadata is None:
        return None
    return metadata.get('version')


def read_skill_metadata(skill_dir):
    path = os.path.join(skill_dir, SKILL_METADATA_FILENAME)
    try:
        with open(path, encoding='utf-8') as f:
            metadata = json.load(f)
    except FileNotFoundError:
        return None
    except json.JSONDecodeError as e:
        LOG.debug(
            'Could not parse skill metadata at %s: %s. '
            'The file may be corrupted; remove or re-install the skill '
            'to recover.',
            path,
            e,
        )
        return None
    if not isinstance(metadata, dict):
        # Valid JSON, but not an object, so there are no fields to read.
        LOG.debug(
            'Ignoring skill metadata at %s: expected a JSON object, got %s.',
            path,
            type(metadata).__name__,
        )
        return None
    return metadata


def write_skill_metadata(skill_dir, version):
    path = os.path.join(skill_dir, SKILL_METADATA_FILENAME)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump({'version': version}, f)
        f.write('\n')


def install_skill(
    skill_name,
    version,
    zip_bytes,
    checksum,
    agents,
    stream=None,
    action='Installed',
    overwrite_existing=False,
):
    """Install a skill into each agent's skills directory.

    Returns ``[(skill_dir, reason)]`` for each directory that was skipped.
    """
    expected = checksum.strip().lower().split()[0]
    actual = hashlib.sha256(zip_bytes).hexdigest()
    if len(expected) != 64 or actual != expected:
        raise AgentToolkitServiceError(
            f'Checksum verification failed for {skill_name} '
            f'(expected {expected!r}, got {actual!r}).'
        )

    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as e:
        raise AgentToolkitServiceError(
            f'Could not read the archive for {skill_name}: {e}'
        ) from e
    with zf:
        _verify_skill_archive(skill_name, zf)
        skipped = []
        extracted_paths = set()
        targets = [
            (agent, skill_dir, agent.can_write(skill_dir))
            for agent in universal_first(agents)
            for skill_dir in agent.skill_dirs(skill_name)
        ]
        # Writable paths first, so a directory that is also reached through
        # a path the CLI may not change is still installed.
        targets.sort(key=lambda t: not t[2])
        for agent, skill_dir, is_writable in targets:
            real_dir = os.path.realpath(skill_dir)
            if real_dir in extracted_paths:
                continue
            extracted_paths.add(real_dir)
            if not is_writable:
                # Report the unresolved path, unlike the other skips: the
                # resolved one would hide the symbolic link that caused it.
                if stream:
                    shown_dir = collapse_home(skill_dir)
                    uni_print(
                        f'  Skipped {skill_name} at {shown_dir}: '
                        f'{SYMLINK_SKIP_REASON}.\n',
                        stream,
                    )
                skipped.append((skill_dir, SYMLINK_SKIP_REASON))
                continue
            try:
                # Check before locking, so a skill that won't change is
                # skipped even if its directory isn't writable.
                skip_reason = _skip_reason(
                    skill_name, real_dir, overwrite_existing, stream
                )
                if skip_reason is None:
                    with skills_lock(os.path.dirname(real_dir)):
                        skip_reason = _install_skill_dir(
                            skill_name,
                            version,
                            zf,
                            real_dir,
                            stream,
                            overwrite_existing,
                        )
            except OSError as e:
                raise AgentToolkitServiceError(
                    f'Could not install {skill_name} at {real_dir}: {e}'
                ) from e
            if skip_reason is not None:
                skipped.append((real_dir, skip_reason))
            elif stream:
                uni_print(
                    f'  {action} {skill_name} ({version})'
                    f' to {agent.label_for(os.path.dirname(skill_dir))}.\n',
                    stream,
                )
    return skipped


def _verify_skill_archive(skill_name, zf):
    total_size = sum(i.file_size for i in zf.infolist())
    if total_size > MAX_UNCOMPRESSED_SIZE:
        raise AgentToolkitServiceError(
            f'Refusing to extract: uncompressed size '
            f'({total_size} bytes) exceeds limit.'
        )
    for member in zf.namelist():
        normalized = os.path.normpath(member)
        if normalized.startswith('..') or os.path.isabs(normalized):
            raise AgentToolkitServiceError(
                f'Refusing to extract {member!r}'
                ' (path escapes skill directory).'
            )
    if not any(
        os.path.normpath(info.filename) == SKILL_FILENAME and not info.is_dir()
        for info in zf.infolist()
    ):
        raise AgentToolkitServiceError(
            f'Refusing to install {skill_name}: the archive has no '
            f'{SKILL_FILENAME}.'
        )


def _skip_reason(skill_name, real_dir, overwrite_existing, stream):
    """Return why installing into ``real_dir`` is skipped, or ``None``.

    The reason is also written to ``stream``.
    """
    if os.path.lexists(real_dir) and not os.path.isdir(real_dir):
        reason = 'a file that is not a skill directory is in the way'
        if stream:
            uni_print(
                f'  Skipped {skill_name} at {collapse_home(real_dir)}: '
                f'{reason}.\n',
                stream,
            )
        return reason
    if os.path.isdir(real_dir):
        marker = os.path.join(real_dir, SKILL_METADATA_FILENAME)
        if not os.path.exists(marker):
            reason = 'directory was not installed by the AWS CLI'
            if stream:
                uni_print(
                    f'  Skipped {skill_name} at {collapse_home(real_dir)}: '
                    f'{reason}.\n',
                    stream,
                )
            return reason
        # Marker is present, but if SKILL.md is missing the previous install
        # is corrupted (e.g. user deleted files by hand).
        skill_file = os.path.join(real_dir, SKILL_FILENAME)
        is_corrupted = not os.path.exists(skill_file)
        if not overwrite_existing and not is_corrupted:
            installed = read_installed_version(real_dir)
            version_note = f' ({installed})' if installed else ''
            if stream:
                uni_print(
                    f'  {skill_name} is already installed'
                    f'{version_note} at {collapse_home(real_dir)}. Run '
                    f'"aws agent-toolkit update-skill '
                    f'--skill-name {skill_name}" to update, '
                    f'or remove it first to reinstall.\n',
                    stream,
                )
            return f'already installed{version_note}'
    return None


def _install_skill_dir(
    skill_name, version, zf, real_dir, stream, overwrite_existing
):
    """Install into ``real_dir`` while holding its skills lock.

    Returns why it was skipped, or ``None``.
    """
    atomic.recover(real_dir)
    # Recovery can restore a skill hidden by an interrupted change, and
    # another process may have changed it before the lock was taken.
    skip_reason = _skip_reason(
        skill_name, real_dir, overwrite_existing, stream
    )
    if skip_reason is not None:
        return skip_reason
    if os.path.isdir(real_dir) and not overwrite_existing and stream:
        # Not skipped, so the previous install is missing its SKILL.md.
        uni_print(
            f'  Reinstalling {skill_name} at {collapse_home(real_dir)}: '
            f'previous install appears incomplete.\n',
            stream,
        )

    os.makedirs(os.path.dirname(real_dir), exist_ok=True)
    staging_dir = atomic.make_staging_dir(real_dir)
    try:
        # Extraction reads and checks every member, so a corrupt archive
        # fails here, before anything is swapped.
        try:
            zf.extractall(staging_dir)
        except _ZIP_READ_ERRORS as e:
            raise AgentToolkitServiceError(
                f'Refusing to install {skill_name}: the archive is corrupt '
                f'or unsupported ({e}).'
            ) from e
        write_skill_metadata(staging_dir, version)
        atomic.swap_into_place(staging_dir, real_dir)
    except BaseException:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    return None


def skills_lock(parent, timeout=None):
    """Lock held while changing skill directories in ``parent``.

    :raises TimeoutError: if the lock isn't acquired within ``timeout``.
    """
    return file_lock(
        os.path.join(parent, SKILLS_LOCK_FILENAME), timeout=timeout
    )


def _recover_interrupted_changes(agents):
    """Restore or clean up skill directories left by an interrupted change."""
    roots = {
        os.path.realpath(path)
        for agent in agents
        for path in agent.skills_paths
        if agent.can_write(path)
    }
    # (parent, skill name), where a name of None means every skill.
    work = [(root, None) for root in sorted(roots)]
    # Changes to a symlinked skill happen at the link's target (see
    # install_skill), so its leftovers sit next to the target. Those are
    # left alone when symbolic links are not followed.
    linked_roots = {
        os.path.realpath(path)
        for agent in agents
        if agent.follow_symlinks
        for path in agent.skills_paths
    }
    work += [
        os.path.split(t)
        for t in sorted(_symlinked_skill_targets(linked_roots))
    ]
    for parent, name in work:
        try:
            if not atomic.has_leftovers(parent, name):
                continue
            with skills_lock(parent, timeout=0):
                if name is None:
                    atomic.recover_all(parent)
                else:
                    atomic.recover(os.path.join(parent, name))
        except OSError as e:
            # Best effort: installing a skill recovers its directory again.
            LOG.debug(
                'Could not recover interrupted changes in %s: %s', parent, e
            )


def _symlinked_skill_targets(roots):
    """Return resolved targets of skill symlinks outside ``roots``."""
    targets = set()
    for root in roots:
        try:
            entries = os.listdir(root)
        except OSError as e:
            if not isinstance(e, (FileNotFoundError, NotADirectoryError)):
                LOG.debug('Could not list %s: %s', root, e)
            continue
        for entry in entries:
            path = os.path.join(root, entry)
            if not atomic.is_link(path):
                continue
            target = os.path.realpath(path)
            if os.path.dirname(target) not in roots:
                targets.add(target)
    return targets


class AgentToolkitServiceError(Exception):
    pass


def find_agent_config(agent_id, agent_configs=None):
    """Return the config of the agent with ``agent_id``, ignoring case."""
    if agent_configs is None:
        agent_configs = AGENT_CONFIGS
    by_id = {c.id.lower(): c for c in agent_configs}
    config = by_id.get(agent_id.lower())
    if config is None:
        raise ParamValidationError(
            f'Invalid agent "{agent_id}". Valid values: '
            f'{", ".join(sorted(c.id for c in agent_configs))}.'
        )
    return config


def resolve_scopes(parsed_args, cwd=None, both_by_default=False):
    """Return the ``(scope, project_dir)`` pairs chosen by the scope flags.

    Without a flag this is the global scope, or the global scope and then
    the project scope of ``cwd`` when ``both_by_default`` is set.
    """
    project = getattr(parsed_args, 'project', False)
    is_global = getattr(parsed_args, 'global', False)
    if project and is_global:
        raise ParamValidationError(
            'Cannot use --project together with --global.'
        )
    global_scope = (Scope.GLOBAL, None)
    if is_global or not (project or both_by_default):
        # Only the global scope, so the current directory isn't needed,
        # and may not even exist.
        return [global_scope]
    if cwd is None:
        try:
            cwd = os.getcwd()
        except OSError as e:
            if project:
                raise ParamValidationError(
                    f'Cannot use --project: the current directory is not '
                    f'available ({e}).'
                ) from e
            return [global_scope]
    project_scope = (Scope.PROJECT, cwd)
    if project:
        return [project_scope]
    return [global_scope, project_scope]


def _detect_agents(
    agent_filter, agent_configs, scope, project_dir, follow_symlinks
):
    if agent_configs is None:
        agent_configs = AGENT_CONFIGS
    if agent_filter:
        config = find_agent_config(agent_filter, agent_configs)
        agent = config.detect(scope, project_dir, follow_symlinks)
        return [agent] if agent is not None else []
    return get_detected_agents(
        agent_configs=agent_configs,
        scope=scope,
        project_dir=project_dir,
        follow_symlinks=follow_symlinks,
    )


def resolve_agents(
    agent_filter,
    agent_configs=None,
    scope=Scope.GLOBAL,
    project_dir=None,
    follow_symlinks=True,
):
    """Resolve agents in ``scope``, optionally filtered by agent id."""
    return resolve_agents_in_scopes(
        agent_filter,
        agent_configs,
        [(scope, project_dir)],
        follow_symlinks,
    )


def resolve_agents_in_scopes(
    agent_filter, agent_configs, scopes, follow_symlinks=True
):
    """Resolve agents in each of ``scopes``, optionally filtered by agent id.

    An agent whose skills directories in a later scope are the same as in
    an earlier one, as in the home directory when no environment override
    moves the global directories, is listed once, in the earlier scope.
    """
    agents = []
    seen = set()
    for scope, project_dir in scopes:
        for agent in _detect_agents(
            agent_filter, agent_configs, scope, project_dir, follow_symlinks
        ):
            key = (
                agent.config.id,
                tuple(
                    os.path.normcase(os.path.realpath(p))
                    for p in agent.skills_paths
                ),
            )
            if key in seen:
                continue
            seen.add(key)
            agents.append(agent)
    _recover_interrupted_changes(agents)
    return agents


def project_skill_names(parsed_args, agent_configs, global_agents):
    """Return the names of the AWS skills in the current directory that a
    command acting on ``global_agents`` only leaves unchanged.

    Skills in a skills directory of ``global_agents``, as when the current
    directory is the home directory, are not counted. Empty with
    ``--project``, or when the current directory is not available.
    """
    if getattr(parsed_args, 'project', False):
        return set()
    try:
        cwd = os.getcwd()
    except OSError:
        return set()
    global_roots = {
        os.path.realpath(path)
        for agent in global_agents
        for path in agent.skills_paths
    }
    names = set()
    for agent in _detect_agents(
        getattr(parsed_args, 'agent', None),
        agent_configs,
        Scope.PROJECT,
        cwd,
        True,
    ):
        for skill in agent.get_installed_skills():
            skills_root = os.path.dirname(os.path.dirname(skill.path))
            if os.path.realpath(skills_root) not in global_roots:
                names.add(skill.name)
    return names


def skill_not_installed_error(skill_name, command, change, is_in_project):
    """Return the error for ``skill_name`` not being installed, pointing to
    the current directory when ``is_in_project``."""
    if not is_in_project:
        return ParamValidationError(f'Skill "{skill_name}" is not installed.')
    return ParamValidationError(
        f'Skill "{skill_name}" is not installed globally. It is installed in '
        f'the current directory, run "aws agent-toolkit {command} '
        f'--skill-name {skill_name} --project" to {change} it.'
    )


def format_project_note(command, skill_name, changed, change):
    """Return a note that ``skill_name`` in the current directory was not
    ``changed``, and the ``command`` that does ``change`` it."""
    return (
        f'Note: {skill_name} is also installed in the current directory '
        f'and was not {changed}.\n'
        f'      Run "aws agent-toolkit {command} --skill-name {skill_name} '
        f'--project" to {change} it.\n'
    )


def resolve_agents_for_args(parsed_args, agent_configs, both_by_default=False):
    """Resolve the agents chosen by ``--agent``, the scope flags, and the
    symbolic link flags, in each chosen scope."""
    return resolve_agents_in_scopes(
        getattr(parsed_args, 'agent', None),
        agent_configs,
        resolve_scopes(parsed_args, both_by_default=both_by_default),
        getattr(parsed_args, 'follow_symlinks', True),
    )
