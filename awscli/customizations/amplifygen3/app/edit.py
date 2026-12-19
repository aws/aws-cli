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
"""``aws amplifygen3 app edit`` — display, prompt-driven, or flag-driven
update of app-level settings.

Three paths share this single command, decided in ``_edit``:

- **Update path** — invoked with one or more settable flags. Builds and
  sends a single atomic ``UpdateApp`` request and prints a
  confirmation.

  ``--git`` rides along in that same request via the ``SourceConfig``
  union, so connecting a repository and changing build settings in one
  invocation stays atomic. The app stores only the repository: its
  production branch is the single branch the production environment
  tracks. ``_resolve_git_settings`` resolves the branch (``--git-branch``,
  else the production environment's current branch for the same
  repository, else the repository's default branch) before any wire
  call, so its failures leave the app untouched.

  UpdateApp changes only the app, so after a git source or a
  ``--git-branch`` is set, ``_sync_environment_branches`` updates the
  environments the way the console's "Connect Git repository" flow does:
  production tracks the production branch, and preview tracks every
  other branch. A ``--git-branch``-only edit sends no UpdateApp at all.

  ``--git-owner`` names the GitLab account for ``--git`` and must be a
  connected account. It is accepted only with ``--git``, as the console
  only changes the account together with the repository.

  ``--git ""`` takes the union's other member, ``NoSource``, removing the
  git integration from the app. Because the union admits exactly one
  member, that cannot carry ``--git-branch`` or ``--git-owner``. The
  service removes the repository's webhook, so pushes stop
  deploying, and the confirmation output says so. The environments
  still hold their branch patterns after UpdateApp, so
  ``_clear_environment_branches`` then stops every environment tracking
  branches, matching what the console shows for an app without a
  repository.

  ``--backend add`` adds a backend with its defaults in the same
  UpdateApp request (see ``_resolve_backend_add``). UpdateApp cannot
  remove a backend, so ``--backend remove`` calls DeleteBackendFromApp
  instead. That deletes every environment's database and sign-in users,
  so it requires ``--allow-destroy`` and can't be combined with any other
  setting (see ``_check_backend_flags`` and ``_remove_backend``). Neither
  case changes amplify.jsonc or any other local file.
- **CI usage error** — invoked with no settable flags AND
  ``os.environ.get('CI', '').lower() == 'true'``. Raises
  ``ValidationError`` (RC 252) naming the settable flags, and makes no
  service call. No prompt is ever issued on this branch. There is
  nothing to update and no way to ask what to update, so reporting
  success would leave a caller unable to distinguish an applied edit
  from a forgotten flag — see ``_no_settable_flags_error``. Use ``aws
  amplifygen3 app get`` to read current settings.
- **Interactive edit flow** — invoked with no settable flags AND CI is
  not active. Calls ``GetApp``, prints current settings, runs a
  multi-select prompt over ``--install-command``, ``--build-command``,
  ``--output-dir``, ``--root-dir``, ``--git`` and ``--git-branch``,
  prompts per selected field for keep/set/clear, then sends a single
  atomic ``UpdateApp`` carrying the collected values. The git answers
  are resolved and applied the same way as the flags.

App name resolution mirrors ``aws amplifygen3 app create`` exactly —
the four-source chain is delegated to
``awscli.customizations.amplifygen3.app.utils.resolve_app_name`` so
behavioral parity holds by construction. The CLI never modifies
``amplify.jsonc``. Build-setting flags apply to the whole app (no
``--env``). ``--root-dir ""`` clears the root directory, so the framework
default applies. The install command, build command and output directory
cannot be cleared: UpdateApp refuses an empty or blank value for each, so
``_check_build_values`` refuses one before any call, on the flag and the
interactive path alike.
"""

import sys
from collections import OrderedDict

from botocore.exceptions import BotoCoreError

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.config import (
    AMPLIFY_BUILD_OUTPUT_DIRECTORY,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
    GitConnectionError,
    SelectionCancelled,
    ValidationError,
)
from awscli.customizations.amplifygen3.git import (
    check_github_access,
    check_production_branch,
    default_production_branch,
    git_access_error,
    is_github_url,
    is_gitlab_url,
    normalize_git_owner,
    normalize_git_url,
    resolve_asset_source,
    resolve_gitlab_owner,
)
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    IN_PROGRESS_MARK,
)
from awscli.customizations.amplifygen3.app.get import _first_waf_config
from awscli.customizations.amplifygen3.app.utils import (
    _is_ci_mode,
    app_arg_table_entry,
    resolve_app_name,
    stored_backend_status,
    stored_build_config,
    stored_git_source,
    stored_production_branch,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.output import (
    progress_to_stderr,
    wants_structured_output,
)
from awscli.customizations.amplifygen3.prompts import select

# Mapping from the CLI flag name (as it appears on the command line and
# as the label rendered in the display/confirmation blocks) to the
# matching ``AmplifyApiClient.update_app`` keyword argument name. The
# order is the rendering order for both the display and update output
# blocks.
_FLAG_TO_KWARG = (
    ('install-command', 'install_command'),
    ('build-command', 'build_command'),
    ('output-dir', 'output_dir'),
    ('root-dir', 'root_dir'),
)

# The settable flags whose presence selects the update path, in the
# order they are listed to the user. The four build settings above are
# reused rather than restated; the remaining three do not participate
# in the display/confirmation blocks (``--git`` and ``--git-branch`` resolve
# through the SourceConfig union, ``--firewall-web-acl`` rides a
# separate service operation) so they are named here.
#
# Kept as one declaration because ``_no_settable_flags_error`` renders
# it verbatim: a flag added to the command but missed here would be
# absent from the message telling the user what they could have passed.
# ``--git-owner`` and ``--allow-destroy`` are deliberately absent: they
# only qualify ``--git`` and ``--backend remove`` and are rejected on their
# own, so they are not settings a user can pass alone.
_SETTABLE_FLAGS = tuple(flag for flag, _ in _FLAG_TO_KWARG) + (
    'git',
    'git-branch',
    'backend',
    'firewall-web-acl',
)

# The selectable list for the interactive edit flow's multi-select prompt.
# Each entry is a (display label, key) pair so the orchestrator can both
# render the prompt and build the result from the same source of truth.
# The build settings' keys are ``update_app`` kwarg names. The git
# entries' keys ('git', 'git_branch') are the flag values instead: _edit
# resolves them through _resolve_git_settings, the same path as --git and
# --git-branch. There is no --git-owner entry, because choosing a GitLab
# repository shows the account menu, as in the console.
_INTERACTIVE_FIELDS = (
    ('--install-command', 'install_command'),
    ('--build-command', 'build_command'),
    ('--output-dir', 'output_dir'),
    ('--root-dir', 'root_dir'),
    ('--git', 'git'),
    ('--git-branch', 'git_branch'),
)

# The interactive keys that hold git flag values, not update_app kwargs.
_INTERACTIVE_GIT_KEYS = ('git', 'git_branch')

# Width for the aligned key/value display block. Chosen so the longest
# label (``install-command``, ``build-command``, ``output-dir``,
# ``root-dir``) plus the trailing colon fits with two spaces of padding
# before the value column.
_DISPLAY_LABEL_WIDTH = max(len(label) for label, _ in _FLAG_TO_KWARG) + 2

# Sentinel rendered for any field that the service returns as
# ``null``, missing, or empty (including a missing parent ``SourceConfig``
# or ``BuildConfig`` sub-object).
_NOT_SET = '(not set)'

# Annotation rendered in the update-path confirmation block when a
# field was supplied with the empty string ``""`` to clear the service's
# override (only --root-dir can be cleared; see _check_build_values).
_CLEARED_ANNOTATION = '(cleared — falls back to framework default)'

# The build settings UpdateApp stores as required, as (flag, kwarg). It
# refuses an empty or blank value for each, and has no way to clear one on
# its own, so the CLI refuses one before any call instead of passing on the
# service's validation error.
_REQUIRED_BUILD_FLAGS = (
    ('install-command', 'install_command'),
    ('build-command', 'build_command'),
    ('output-dir', 'output_dir'),
)


def _check_build_values(fields):
    """Refuse a build value UpdateApp would reject, before any call.

    ``fields`` holds ``update_app`` kwargs, from the flags or the
    interactive prompts. ``--install-command``, ``--build-command`` and
    ``--output-dir`` must have a value that is not empty or blank.
    ``--root-dir ""`` clears the root directory, but a value of only
    spaces is refused, as the service refuses it.
    """
    for flag_name, kwarg_name in _REQUIRED_BUILD_FLAGS:
        value = fields.get(kwarg_name)
        if value is not None and not value.strip():
            raise ValidationError(
                f'--{flag_name} cannot be empty. The install command, '
                'build command and output directory cannot be cleared. '
                'No settings were changed.',
                hint=f'Pass the value to use, for example --{flag_name} '
                f"'{_BUILD_VALUE_EXAMPLES[kwarg_name]}'.",
            )
    root_dir = fields.get('root_dir')
    if root_dir and not root_dir.strip():
        raise ValidationError(
            '--root-dir cannot be only spaces. No settings were changed.',
            hint='Pass "" to clear it, or the directory to use.',
        )


# The value each refusal above suggests.
_BUILD_VALUE_EXAMPLES = {
    'install_command': 'npm ci',
    'build_command': 'npm run build',
    'output_dir': 'dist',
}

# Annotation rendered when --git "" removed the git integration.
_DISCONNECTED_ANNOTATION = '(removed — reverted to local-asset deploys)'

# The two environments every app is created with. CreateApp derives their
# tracked branches from the app's production branch, but UpdateApp
# changes only the app. So after a git source is set, the environments
# are updated the way the console's "Connect Git repository" flow does
# it: production tracks the production branch, and preview tracks every
# other branch.
_PRODUCTION_ENV = 'production'
_PREVIEW_ENV = 'preview'

# The deploy triggers CreateApp gives each environment of an app without
# a backend (see _default_deploy_triggers for an app with one). They are
# sent only to an environment that tracks no branches yet (an app
# created without git, or one disconnected with --git ""). UpdateEnvironment
# keeps the stored triggers when a request omits them, so an environment
# that already tracks branches keeps the triggers it has.
_DEFAULT_DEPLOY_TRIGGERS = {
    _PRODUCTION_ENV: {
        'deploy_on_push': True,
        'deploy_on_pull_request': False,
        'deploy_on_fork_pull_request': False,
    },
    _PREVIEW_ENV: {
        'deploy_on_push': True,
        'deploy_on_pull_request': True,
        'deploy_on_fork_pull_request': True,
    },
}

# The order and spelling of the env edit flags for each trigger, for the
# follow-up command _env_edit_command prints.
_DEPLOY_TRIGGER_OPTIONS = (
    ('deploy_on_push', '--deploy-on-push'),
    ('deploy_on_pull_request', '--deploy-on-pull-request'),
    ('deploy_on_fork_pull_request', '--deploy-on-fork-pull-request'),
)

# Key in the dict _resolve_git_settings returns that says where an
# automatically chosen production branch came from. _edit removes it
# before UpdateApp and passes it to _print_git_confirmation.
_BRANCH_SOURCE = 'production_branch_source'
_BRANCH_FROM_DEFAULT = 'default'
_BRANCH_FROM_FALLBACK = 'fallback'

# --backend values. 'add' rides in UpdateApp; 'remove' is its own
# service operation, DeleteBackendFromApp.
_BACKEND_ADD = 'add'
_BACKEND_REMOVE = 'remove'

# Creating and deleting a backend are asynchronous: GetApp reports
# Backend.Status CREATING or DELETING until the change finishes.
_BACKEND_STATUS_HINT = "Run 'aws amplifygen3 app get' to check its status."


def _check_backend_flags(parsed_args, backend):
    """Reject the flag combinations ``--backend`` cannot honor.

    ``--backend remove`` deletes the backend: every environment's
    database and sign-in users, production included, with no way to undo
    it. So it runs only with ``--allow-destroy``, and only on its own: the
    deletion is a separate API call from UpdateApp, and keeping
    it alone means a failure never leaves half of an edit applied next to
    an irreversible one. ``--allow-destroy`` is rejected without
    ``--backend remove`` rather than ignored, so it never reads as having
    done something.

    Runs before any API call.
    """
    allow_destroy = bool(getattr(parsed_args, 'allow_destroy', False))
    if backend != _BACKEND_REMOVE:
        if allow_destroy:
            raise ValidationError(
                '--allow-destroy applies only to --backend remove.'
            )
        return
    others = [
        f'--{flag}'
        for flag in _SETTABLE_FLAGS + ('git-owner',)
        if flag != 'backend'
        and getattr(parsed_args, flag.replace('-', '_'), None) is not None
    ]
    if others:
        raise ValidationError(
            '--backend remove cannot be combined with '
            f'{", ".join(others)}. Run the other changes in a separate '
            'app edit.'
        )
    if not allow_destroy:
        raise ValidationError(
            '--backend remove requires --allow-destroy. Removing the '
            'backend deletes the database and sign-in users of every '
            'environment of the app, production included, and cannot be '
            'undone.',
            hint='Pass --allow-destroy with --backend remove.',
            code='ALLOW_DESTROY_REQUIRED',
        )


#: The ARN a ``--firewall-web-acl`` value must have, as the hint shows it.
_WEB_ACL_ARN_SHAPE = (
    'arn:aws:wafv2:us-east-1:<account-id>:global/webacl/<name>/<id>'
)
_GLOBAL_WEB_ACL_PREFIX = 'global/webacl/'


def _check_firewall_web_acl(firewall_web_acl):
    """Reject a ``--firewall-web-acl`` that is not a global web ACL ARN.

    The same check the service makes (its web ACL ARN parser and
    global-scope rule): six colon-separated parts, ``arn``, an 
    ``aws`` partition, ``wafv2``, a region, an account
    and ``global/webacl/<name>/<id>``. Without it a malformed ARN failed
    with botocore's or AWS WAF's text, which names the wire field
    ``WebACLArn`` rather than the flag. ``None`` (not passed) and ``""``
    (remove the web ACL) are not ARNs and pass.

    Runs before any API call.
    """
    if not firewall_web_acl:
        return
    parts = firewall_web_acl.split(':', 5)
    valid = (
        len(parts) == 6
        and parts[0] == 'arn'
        and parts[1].startswith('aws')
        and parts[2] == 'wafv2'
        and bool(parts[3].strip())
        and bool(parts[4].strip())
        and parts[5].startswith(_GLOBAL_WEB_ACL_PREFIX)
    )
    if valid:
        name_and_id = parts[5][len(_GLOBAL_WEB_ACL_PREFIX) :].split('/')
        valid = len(name_and_id) == 2 and all(p.strip() for p in name_and_id)
    if not valid:
        raise ValidationError(
            f"--firewall-web-acl: '{firewall_web_acl}' is not the ARN of a "
            'global (CloudFront-scope) web ACL.',
            hint=(
                f'Pass an ARN like {_WEB_ACL_ARN_SHAPE}, or "" to remove '
                "the app's web ACL."
            ),
        )


def _environment_names(api, app_name):
    """The app's environment names, sorted, or None when unreadable."""
    try:
        return sorted(
            env['EnvironmentName']
            for env in api.list_environments(app_name)
            if env.get('EnvironmentName')
        )
    except (AmplifyError, BotoCoreError):
        return None


def _get_existing_app(api, app_name):
    app_dict = api.get_app(app_name)
    if app_dict is None:
        raise AmplifyResourceNotFoundError(f"App '{app_name}' does not exist.")
    return app_dict


def _check_no_fork_pull_request_deploys(api, app_name):
    """Refuse a backend for an app that deploys fork pull requests.

    The service doesn't support fork pull request deploys for an app with
    a backend: a fork's code would run against the backend's databases.
    UpdateApp refuses to add a backend while any environment has them on,
    with a message that names API fields. CreateApp turns them on for the
    preview environment of an app connected to git, so this is the usual
    case for such an app. Checked here, before anything is written, so
    the error can give the ``env edit`` commands that turn them off.
    """
    names = [
        environment.get('EnvironmentName')
        for environment in api.list_environments(app_name)
        if isinstance(environment, dict)
        and 'FORK_PULL_REQUEST'
        in (
            (
                (environment.get('SourceConfig') or {}).get('GitSource') or {}
            ).get('DeploymentTriggerEvents')
            or []
        )
    ]
    if not names:
        return
    noun = 'environment deploys' if len(names) == 1 else 'environments deploy'
    commands = '\n'.join(
        f'  aws amplifygen3 env edit --app {app_name} --env {name} '
        '--deploy-on-fork-pull-request disable'
        for name in names
    )
    raise AmplifyResourceConflictError(
        f"A backend can't be added to app '{app_name}' while the "
        f'{" and ".join(names)} {noun} pull requests from forked '
        "repositories. An app with a backend can't deploy them, because "
        "a fork's code would run against the backend's databases. No "
        'settings were changed.\n'
        f'Turn them off, then run this command again:\n{commands}'
    )


def _resolve_backend_add(api, app_name):
    """Decide what ``--backend add`` sends. Returns the ``update_app``
    kwargs: ``{'backend_config': {}}``, or ``{}`` when there is nothing
    to add.

    ``{}`` asks for a backend with its defaults. An app that already has
    a backend keeps it untouched (sending ``{}`` again could reset its
    migrations directory), and the output says so. A backend that is
    still being deleted can't be added back until the deletion finishes,
    so that is refused before anything is written. So is a backend for
    an app with an environment that deploys fork pull requests (see
    _check_no_fork_pull_request_deploys).
    """
    status = stored_backend_status(_get_existing_app(api, app_name))
    if status is None:
        _check_no_fork_pull_request_deploys(api, app_name)
        return {'backend_config': {}}
    if status == 'DELETING':
        raise AmplifyResourceConflictError(
            f"The backend of app '{app_name}' is still being removed, so "
            'a new one cannot be added yet. Wait for the removal to '
            'finish, then run the command again. '
            f'{_BACKEND_STATUS_HINT}'
        )
    sys.stdout.write(
        f"App '{app_name}' already has a backend, so there is nothing to "
        'add.\n'
    )
    return {}


#: ``update_app`` kwargs that are not build settings, and the option each
#: one came from, for the ``--output`` document's ``Changes``.
_OTHER_KWARG_FLAGS = (
    ('git_source', 'git'),
    ('production_branch', 'git-branch'),
    ('git_owner', 'git-owner'),
)


def _changes_document(app_name, fields, firewall_web_acl=None):
    """The ``--output`` / ``--query`` form of the edit's confirmation.

    ``Changes`` maps each option to the value sent, in the order the
    confirmation lists them: the build settings, the git connection
    (``git-branch`` too when it was chosen for you), ``backend: add``,
    then ``firewall-web-acl``. ``""`` is a cleared value, as on the
    command line. An edit that sent nothing has an empty ``Changes``.
    """
    changes = {}
    for flag_name, kwarg_name in _FLAG_TO_KWARG + _OTHER_KWARG_FLAGS:
        if kwarg_name in fields:
            changes[flag_name] = fields[kwarg_name]
    if 'backend_config' in fields:
        changes['backend'] = _BACKEND_ADD
    if firewall_web_acl is not None:
        changes['firewall-web-acl'] = firewall_web_acl
    return {'AppName': app_name, 'Changes': changes}


def _remove_backend(api, app_name):
    """Delete the app's backend with DeleteBackendFromApp.

    An app with no backend, or one already being deleted, is reported
    and left alone (exit 0), since the requested end state already holds
    or is on its way. Otherwise the output names the environments that
    lose their data, read before the call because they are not echoed
    back.

    amplify.jsonc is not changed. A deploy adds a backend whenever the
    app has none and the file declares one, so the output says to remove
    the file's ``backend`` block.
    """
    status = stored_backend_status(_get_existing_app(api, app_name))
    if status is None:
        sys.stdout.write(
            f"App '{app_name}' has no backend, so there is nothing to "
            'remove.\n'
        )
        return False
    if status == 'DELETING':
        sys.stdout.write(
            f"The backend of app '{app_name}' is already being removed. "
            f'{_BACKEND_STATUS_HINT}\n'
        )
        return False

    env_names = _environment_names(api, app_name)
    api.delete_backend_from_app(app_name)
    sys.stdout.write(
        f"{IN_PROGRESS_MARK} Backend removal requested for app "
        f"'{app_name}'. {_BACKEND_STATUS_HINT}\n"
    )
    environments = ', '.join(env_names) if env_names else 'every environment'
    sys.stdout.write(
        f'This deletes the database and sign-in users of: {environments}.\n'
    )
    sys.stderr.write(
        '\nNote: amplify.jsonc was not changed. If it still declares a '
        "backend block, the next 'aws amplifygen3 deploy' adds a new, "
        'empty backend to the app. Remove the block to keep the app '
        'without one.\n'
    )
    return True


def _print_backend_confirmation(fields):
    """Write the backend portion of the update confirmation.

    Says the backend is being created, and how to declare it in
    amplify.jsonc, which this command does not touch.
    """
    if 'backend_config' not in fields:
        return
    sys.stdout.write('  - backend: added\n')
    sys.stdout.write(
        f'    The backend is being created. {_BACKEND_STATUS_HINT}\n'
    )
    sys.stderr.write(
        '\nNote: no local files were changed. To add the backend block to '
        'amplify.jsonc and create the placeholder files, run '
        "'aws amplifygen3 local init --type fullstack'.\n"
    )


def _collect_update_fields(parsed_args):
    """Map supplied CLI flags to ``update_app`` keyword arguments.

    Walks the five settable argparse attributes once. A flag the user
    did not supply is absent from the returned dict (its
    ``parsed_args`` attribute is ``None``). A flag supplied with the
    empty string ``""`` is present in the dict with the value ``""`` —
    this is the single chokepoint for the clear-signal propagation on
    the flag-driven update path. ``--app`` and
    ``--config`` are NOT consulted here — those are resolution-only
    inputs.
    """
    fields = {}
    for flag_name, kwarg_name in _FLAG_TO_KWARG:
        # argparse stores flag-name dashes as underscores on the
        # ``parsed_args`` namespace.
        attr_name = flag_name.replace('-', '_')
        value = getattr(parsed_args, attr_name, None)
        if value is not None:
            fields[kwarg_name] = value
    return fields


def _app_display_values(app_dict, production_branch=None):
    """Walk the nested ``GetApp`` response into label → display value.

    Tolerates missing parent sub-objects (``SourceConfig``,
    ``BuildConfig``), missing leaves, ``null`` leaves, and empty
    leaves — each renders as ``(not set)``. Tolerates unknown extra
    keys in the input dict. *production_branch* is read from the
    production environment (see ``_read_production_branch``), because
    the app does not store one.
    """
    if not isinstance(app_dict, dict):
        app_dict = {}

    build_config = stored_build_config(app_dict)

    def _render(value):
        if value is None or value == '':
            return _NOT_SET
        return value

    git_source = stored_git_source(app_dict)
    rows = [
        ('install-command', _render(build_config.get('InstallCommand'))),
        ('build-command', _render(build_config.get('BuildCommand'))),
        ('output-dir', _render(build_config.get('OutputDirectory'))),
        # RootDirectory lives on BuildConfig (see api.update_app);
        # reading it from GitSource always rendered "(not set)".
        ('root-dir', _render(build_config.get('RootDirectory'))),
        ('git', _render(git_source.get('RepositoryUrl'))),
        ('git-branch', _render(production_branch)),
    ]
    if git_source.get('Owner'):
        rows.append(('git-owner', git_source['Owner']))
    return rows


def _no_settable_flags_error():
    """Build the error for a no-flag invocation that cannot prompt.

    Reached when no settable flag was supplied AND CI is active, i.e.
    there is nothing to update and no way to ask what to update. Two
    outcomes were available and the choice matters:

    * Print the current settings and exit 0. That reports success for an
      invocation that changed nothing, so a caller that branches on the
      return code cannot tell an applied edit from a forgotten flag. A
      pipeline that dropped ``--root-dir`` through a templating bug reads
      0 and moves on.
    * Reject the invocation — what it does. ``CI`` is set precisely
      when no human is watching stdout, so the return code is the only
      signal that survives, and it should say "nothing happened".

    Erroring also makes ``edit`` consistent with every other amplifygen3
    command that loses its prompt under CI (``deploy`` on a missing
    app, ``create`` on a name collision, ``var`` secret selection,
    ``network``'s missing-flag check) rather than the one command that
    quietly substitutes a different successful action. Nothing is lost
    by dropping the display: ``aws amplifygen3 app get`` already renders
    the same settings and is the honest way to ask for them.

    ``ValidationError`` carries RC 252 — the CLI rejected the input and
    never called the service — which is exactly what happened. No
    ``GetApp`` call is made.
    """
    flags = ', '.join(f'--{flag}' for flag in _SETTABLE_FLAGS)
    return ValidationError(
        'No settings to update. At least one setting flag is required '
        'when CI is set, because the interactive prompt cannot run.',
        hint=(
            'Pass the setting you want to change, e.g., '
            "'aws amplifygen3 app edit --root-dir apps/web'. "
            f'Settable flags: {flags}. '
            'To view current settings without changing them, run '
            "'aws amplifygen3 app get'."
        ),
        code='NO_SETTABLE_FLAGS',
    )


def _print_app(app_dict, production_branch=None):
    """Write the aligned key/value display block to ``sys.stdout``.

    The block has a trailing newline. Uses the documented label set
    (``install-command``, ``build-command``, ``output-dir``,
    ``root-dir``).
    """
    if not isinstance(app_dict, dict):
        app_dict = {}
    app_name = app_dict.get('AppName', '')
    rows = _app_display_values(app_dict, production_branch)

    sys.stdout.write(f'App: {app_name}\n')
    sys.stdout.write('\n')
    for label, value in rows:
        sys.stdout.write(f'  {label + ":":<{_DISPLAY_LABEL_WIDTH}}{value}\n')


def _print_update_confirmation(fields):
    """Write the update-path confirmation block to ``sys.stdout``.

    For each entry whose value is ``""``, render the cleared annotation
    so the user can distinguish "set to a new value" from "cleared".
    Otherwise, render the value verbatim. The bullet order matches the
    documented flag order.

    ``fields`` is keyed by ``update_app`` kwarg names; the bullet
    labels are the matching CLI flag names from ``_FLAG_TO_KWARG``.
    """
    sys.stdout.write(f'{CHECK_MARK} App updated:\n')
    for flag_name, kwarg_name in _FLAG_TO_KWARG:
        if kwarg_name not in fields:
            continue
        value = fields[kwarg_name]
        if value == '':
            rendered = _CLEARED_ANNOTATION
        else:
            rendered = value
        sys.stdout.write(f'  - {flag_name}: {rendered}\n')


# Associating and disassociating are asynchronous: the app stays
# ASSOCIATING or DISASSOCIATING until the change finishes.
_FIREWALL_STATUS_HINT = (
    'This may take several minutes depending on the size of your app. '
    "Run 'aws amplifygen3 app get' to check its status."
)


def _detached_web_acl_note(web_acl_arn):
    """Return the stderr note that the detached web ACL was not deleted.

    Disassociating leaves the web ACL in the account, where standard AWS
    WAF pricing applies. Shaped like ``app delete``'s note about
    integrations it leaves behind.
    """
    name = f'web ACL {web_acl_arn}' if web_acl_arn else 'your web ACL'
    return (
        f'\nNote: {name} was not deleted. It stays in your account and is '
        "subject to standard AWS WAF pricing. Run 'aws wafv2 "
        "delete-web-acl' to delete it if no other resource uses it.\n"
    )


def _apply_firewall_web_acl(
    api,
    app_name,
    firewall_web_acl,
    settings_already_applied,
):
    """Associate or disassociate a firewall web ACL for the app.

    ``firewall_web_acl`` is the raw flag value: a non-empty ARN
    associates it; the empty string ``""`` disassociates. The app ARN
    required by the firewall operations is resolved via ``GetApp``
    because the associate/disassociate operations key on ResourceArn,
    not name.

    When ``settings_already_applied`` is True (the same invocation
    already updated other settings via UpdateApp), a firewall failure
    is annotated so the user knows the earlier update succeeded.
    """
    app_dict = api.get_app(app_name)
    if app_dict is None:
        raise AmplifyResourceNotFoundError(f"App '{app_name}' does not exist.")
    app_arn = app_dict.get('AppArn')
    try:
        # Both WAF calls only start the change and return no status: the
        # app stays ASSOCIATING or DISASSOCIATING for about a minute. So
        # say the change was requested, not done, and where to see it.
        if firewall_web_acl == '':
            # Read before disassociating: the WAF response does not echo
            # the web ACL it removed.
            detached_arn = _first_waf_config(app_dict).get('WebAclArn')
            api.disassociate_web_acl(app_arn)
            sys.stdout.write(
                f'{IN_PROGRESS_MARK} Firewall removal requested. '
                f'{_FIREWALL_STATUS_HINT}\n'
            )
            sys.stderr.write(_detached_web_acl_note(detached_arn))
        else:
            api.associate_web_acl(app_arn, firewall_web_acl)
            sys.stdout.write(
                f'{IN_PROGRESS_MARK} Firewall association requested: '
                f'{firewall_web_acl}. {_FIREWALL_STATUS_HINT}\n'
            )
    except AmplifyError as e:
        if settings_already_applied:
            raise e.with_message(
                f'{e} (The other app settings were updated '
                f'successfully; only the firewall change failed.)'
            )
        raise


def _resolve_git_settings(api, app_name, git, branch, ci_mode, owner=None):
    """Resolve ``--git`` / ``--git-branch`` / ``--git-owner`` into kwargs.

    Returns a dict suitable for merging into the ``update_app``
    kwargs — ``{}`` when neither flag was supplied. Raises
    :class:`AmplifyError` for the cases that cannot be expressed on the
    wire.

    ``--git ""`` returns ``{'git_source': ''}``, which the API client
    turns into the union's ``NoSource`` member: the repository is
    disconnected, the service removes its webhook, and the app
    reverts to local-asset deploys. After UpdateApp, the environments
    stop tracking branches (see _clear_environment_branches). Nothing
    needs reading first, so that case short-circuits.

    The app stores only the repository: UpdateApp's git members carry
    ``RepositoryUrl`` (and ``Owner`` for GitLab) but no
    ``ProductionBranch``. The production branch is the branch the
    production environment tracks, which _apply_update sets with
    _sync_environment_branches. So the returned ``production_branch`` is
    never sent to UpdateApp; it drives that environment sync:

      * ``--git`` alone with the stored repository keeps its production
        branch (read from the production environment). With a different
        repository, or on an app that had none, or when the production
        environment does not track a single branch, the branch is the new
        repository's default branch from ListRepositories (the old branch
        may not exist there), and ``main`` when that can't be read. The
        result notes which.
      * ``--git-branch`` alone requires the app to already be
        connected, and returns only ``production_branch``: the repository
        is unchanged, so no ``SourceConfig`` is sent at all. Supporting it
        standalone avoids making the user restate ``--git <url>`` just to
        retarget the branch, which would also re-trigger the GitLab
        account picker below for no reason.

    ``--git .`` is resolved from the local git remotes, and SSH URLs are
    normalized to HTTPS, both via the same ``resolve_asset_source`` path
    ``amplifygen3 app create`` uses.

    ``Owner`` (the credential holder whose stored token the service
    uses) is replaced wholesale with the git member, so it is re-derived
    from the repository whenever ``--git`` sends one.

    ``--git-owner`` names that account for a GitLab ``--git`` and skips the
    account prompt. It is checked against the connected accounts before
    anything is written (see ``resolve_gitlab_owner``). Like the console,
    which has the user pick an account and then one of its repositories,
    it is accepted only together with ``--git``: there is no way to change
    the account and keep the repository implicit. It is ignored, with a
    warning, for a repository that is not on GitLab.

    The returned dict is keyed by ``update_app`` kwarg names, plus
    ``production_branch`` for the environment sync (removed by
    _apply_update before UpdateApp).
    """
    # Strips --git-owner and rejects a blank value.
    owner = normalize_git_owner(owner)
    if owner is not None and git is None:
        raise ValidationError(
            '--git-owner requires --git. To use a different GitLab '
            'account, pass the repository URL with --git as well.'
        )
    if git is None and branch is None:
        return {}

    # Strip both inputs ONCE, here, so the value that is validated and the
    # value that reaches the wire can never diverge. Validating
    # ``branch.strip()`` while forwarding the raw ``branch`` would let
    # ``--git-branch ' main '`` past the non-empty check and then store the
    # padded string verbatim, which matches no real branch. ``--git`` has
    # the same hazard: unstripped, ``' . '`` would miss the local-remote
    # shortcut and ``' <url> '`` would be stored with its whitespace.
    # ``None`` (flag absent) stays distinct from ``''`` (flag supplied
    # empty) throughout.
    if git is not None:
        git = git.strip()
    if branch is not None:
        branch = branch.strip()

    # --git "" removes the git integration: the union's NoSourceConfig
    # member. It cannot carry a production branch, and there is nothing to
    # read forward, so this short-circuits before the GetApp call.
    if git == '':
        combined = [
            flag
            for flag, value in (
                ('--git-branch', branch),
                ('--git-owner', owner),
            )
            if value is not None
        ]
        if combined:
            raise ValidationError(
                '--git "" removes the git integration from the app, '
                f'so it cannot be combined with {" or ".join(combined)}.'
            )
        return {'git_source': ''}

    if branch == '':
        raise ValidationError('--git-branch must be a non-empty branch name.')

    # Only read the app when something has to be carried forward.
    stored = {}
    if git is None or branch is None:
        app_dict = api.get_app(app_name)
        if app_dict is None:
            raise AmplifyResourceNotFoundError(
                f"App '{app_name}' does not exist."
            )
        stored = stored_git_source(app_dict)

    if git is None:
        if not stored.get('RepositoryUrl'):
            raise AmplifyResourceConflictError(
                f"App '{app_name}' is not connected to a git "
                f'repository, so --git-branch has nothing to apply to. '
                f'Pass --git <repo-url> to connect one.'
            )
        # --git-branch alone keeps the repository, and the production
        # branch is not part of the app (UpdateApp's git members carry
        # only the repository), so nothing goes to UpdateApp: the branch
        # is applied to the environments by _sync_environment_branches.
        check_production_branch(branch)
        return {'production_branch': branch}

    asset_source = resolve_asset_source(git, ci_mode=ci_mode)
    repository_url = asset_source.get('git_url')

    # An explicit branch is checked now, before any account prompt or
    # repository lookup below.
    if branch is not None:
        check_production_branch(branch)

    fields = {'git_source': repository_url}
    # The repository's ListRepositories entry, when the GitHub check below
    # read it. It carries the default branch.
    repository_entry = None
    # Owner names the credential holder whose stored token the service
    # uses when the repository namespace differs from the
    # authenticated user -- GitLab keeps tokens per connected account, so
    # group and sub-group repositories depend on it.
    #
    # Because the whole GitSource member is replaced on each write, Owner
    # has to be present on every write that sends GitSource or the
    # connection loses its token binding.
    #
    # The repository is being (re)set, so the owner is re-derived for it.
    # A previous owner may not apply to the new repository at all.
    # GitLab: resolve_gitlab_owner picks a connected account (from the
    # menu, automatically, or from --git-owner, which it checks is
    # connected). Repository access is left to UpdateApp, which checks
    # it before writing anything; _edit words a rejection the same way
    # app create's pre-check does (see git_access_error).
    if is_gitlab_url(repository_url):
        fields['git_owner'] = resolve_gitlab_owner(
            api,
            repository_url,
            ci_mode=ci_mode,
            owner=owner,
        )
    else:
        # GitHub: UpdateApp only checks that the repository can be
        # read, so it accepts a public repository that the AWS Amplify
        # GitHub App installation leaves out, and its pushes never
        # deploy. check_github_access accepts only a repository the
        # installation covers, the list the console offers, as app
        # create does.
        if is_github_url(repository_url):
            repository_entry = check_github_access(
                api,
                repository_url,
                ci_mode=ci_mode,
            )
        if owner is not None:
            # Inert rather than wrong, as on app create: GitHub
            # authorizes through the Amplify GitHub App and sends no
            # Owner, so a script that passes the flag for both
            # providers keeps working.
            sys.stderr.write(
                '--git-owner applies to GitLab repositories only. '
                'Ignoring it for this repository.\n'
            )

    # The production branch. An explicit --git-branch wins. Otherwise the
    # same repository keeps its stored branch (the one the production
    # environment tracks, since the app doesn't store one), and a
    # different repository (or a first connection) gets its own default
    # branch: the old repository's branch may not exist in the new one.
    stored_branch = None
    if branch is None and _same_repository(
        repository_url,
        stored.get('RepositoryUrl'),
    ):
        stored_branch = _read_production_branch(api, app_name)
    if branch is not None:
        resolved_branch = branch
    elif stored_branch:
        resolved_branch = stored_branch
    else:
        # The same choice app create makes (main when the default branch
        # can't be read).
        resolved_branch, found = default_production_branch(
            api,
            repository_url,
            owner=fields.get('git_owner'),
            github_entry=repository_entry,
        )
        fields[_BRANCH_SOURCE] = (
            _BRANCH_FROM_DEFAULT if found else _BRANCH_FROM_FALLBACK
        )
        # A default branch can hold characters the production
        # environment refuses; the error then says to pass --git-branch.
        # Checked before UpdateApp, so such a branch never leaves the app
        # and its environments out of step.
        check_production_branch(resolved_branch, from_default=found)
    fields['production_branch'] = resolved_branch
    return fields


def _read_production_branch(api, app_name):
    """Return the branch the app's production environment tracks, or None.

    GetApp carries only the repository, so this is where the app's
    production branch lives (see ``stored_production_branch``).
    """
    return stored_production_branch(api.list_environments(app_name))


def _repository_key(url):
    """A comparable form of a repository URL, or None.

    The service stores ``https://<host>/<path>`` in lowercase without
    ``.git``, so case, a ``.git`` suffix and a trailing slash are ignored.
    """
    if not url:
        return None
    key = normalize_git_url(url.strip()).lower().rstrip('/')
    if key.endswith('.git'):
        key = key[: -len('.git')]
    return key


def _same_repository(url, other):
    key = _repository_key(url)
    return key is not None and key == _repository_key(other)


def _print_git_confirmation(fields, branch_source=None):
    """Write the git portion of the update confirmation to stdout.

    *branch_source* (``_BRANCH_FROM_DEFAULT`` / ``_BRANCH_FROM_FALLBACK``)
    notes that the production branch was chosen automatically rather
    than passed with ``--git-branch``.

    The removal case says what the user loses: the service removes
    the repository's webhook, so pushes stop deploying, and a bare
    "git: (removed)" bullet would understate that.
    """
    if 'git_source' not in fields:
        return
    if fields['git_source'] == '':
        sys.stdout.write(f'  - git: {_DISCONNECTED_ANNOTATION}\n')
        sys.stdout.write(
            '    Git integration removed. Deploys now use local assets, '
            'and pushes to the repository no longer deploy.\n'
        )
        return
    sys.stdout.write(f"  - git: {fields['git_source']}\n")
    note = {
        _BRANCH_FROM_DEFAULT: " (the repository's default branch)",
        _BRANCH_FROM_FALLBACK: (
            " (the repository's default branch couldn't be read; pass "
            '--git-branch to choose another)'
        ),
    }.get(branch_source, '')
    sys.stdout.write(f"  - branch: {fields['production_branch']}{note}\n")
    if fields.get('git_owner'):
        sys.stdout.write(f"  - git-owner: {fields['git_owner']}\n")


def _environment_branch_tracking(production_branch):
    """Return ``(environment, patterns, description)`` for each environment.

    The same patterns CreateApp gives a git-connected app, and the ones
    the console's "Connect Git repository" flow sets after UpdateApp.
    """
    return (
        (_PRODUCTION_ENV, [production_branch], production_branch),
        (
            _PREVIEW_ENV,
            ['*', f'!{production_branch}'],
            f'every branch except {production_branch}',
        ),
    )


def _env_edit_command(app_name, environment, patterns, triggers=None):
    """Return the ``env edit`` command that sets *patterns* on *environment*.

    Each pattern is single-quoted so that ``*`` and ``!`` reach the CLI
    unchanged in bash and zsh.

    *triggers* are the deploy triggers the failed update sent, as
    ``update_environment`` kwargs. Each one that is on becomes an
    ``enable`` flag. ``env edit`` sends only the triggers it is given to an
    environment that tracks no branch, and any trigger left out of the
    set is off, so a trigger that is off needs no flag.
    """
    flags = [f"--git-branch '{pattern}'" for pattern in patterns]
    flags.extend(
        f'{option} enable'
        for kwarg, option in _DEPLOY_TRIGGER_OPTIONS
        if (triggers or {}).get(kwarg)
    )
    return (
        f'aws amplifygen3 env edit --app {app_name} --env {environment} '
        f'{" ".join(flags)}'
    )


def _default_deploy_triggers(environment, app_has_backend):
    """CreateApp's deploy triggers for *environment*, as
    ``update_environment`` kwargs.

    For an app with a backend, fork pull request deploys stay off, as
    CreateApp leaves them: UpdateEnvironment refuses ``FORK_PULL_REQUEST``
    for such an app.
    """
    triggers = dict(_DEFAULT_DEPLOY_TRIGGERS[environment])
    if app_has_backend:
        triggers['deploy_on_fork_pull_request'] = False
    return triggers


def _sync_environment_branches(
    api,
    app_name,
    production_branch,
    firewall_pending,
    app_updated=True,
):
    """Point the production and preview environments at the new branch.

    The app stores no production branch, so ``--git-branch`` is applied
    here, and after ``--git`` the environments still track the branches
    they had before (or none, for an app created without git). This sets
    them the way CreateApp does: production tracks *production_branch*,
    and preview tracks every other branch. *app_updated* says whether an
    UpdateApp preceded this, which only changes the failure wording.

    Only the patterns are sent to an environment that already tracks
    branches, so its deploy triggers stay as they are. An environment
    that tracks no branches also gets CreateApp's default triggers
    (see _default_deploy_triggers). Without them UpdateEnvironment would
    apply its own defaults, push on and pull requests off, which leaves
    preview without pull request previews.

    Whether the app has a backend decides preview's fork pull request
    trigger, so the app is read once when an environment gets that
    trigger's default. It is read after UpdateApp, so a backend that
    ``--backend add`` added in the same edit counts.

    Both environments are attempted even when the first one fails. The
    app update has already succeeded at this point, so a failure is
    raised after the successes are printed, with the ``env edit``
    commands that finish the change. *firewall_pending* adds a note that
    ``--firewall-web-acl`` was not applied, because it runs after this.
    """
    backend_cache = {}

    def app_has_backend():
        if 'has_backend' not in backend_cache:
            backend_cache['has_backend'] = (
                stored_backend_status(api.get_app(app_name)) is not None
            )
        return backend_cache['has_backend']

    updated = []
    failed = []
    for environment, patterns, description in _environment_branch_tracking(
        production_branch
    ):
        triggers = {}
        try:
            stored = api.get_environment(app_name, environment) or {}
            if not (stored.get('SourceConfig') or {}).get('GitSource'):
                # Without fork pull requests until the app is read, so the
                # env edit command printed if that read fails still turns
                # on push and pull requests.
                triggers = _default_deploy_triggers(environment, True)
                default = _DEFAULT_DEPLOY_TRIGGERS[environment]
                if default['deploy_on_fork_pull_request']:
                    triggers = _default_deploy_triggers(
                        environment,
                        app_has_backend(),
                    )
            api.update_environment(
                app_name,
                environment,
                git_branch=patterns,
                **triggers,
            )
        except AmplifyError as e:
            failed.append((environment, patterns, triggers, e))
        except BotoCoreError as e:
            # A transport failure (no connection, timeout) is not
            # translated into an AmplifyError, but it still leaves this
            # environment behind the app, so it is reported the same way.
            failed.append(
                (environment, patterns, triggers, AmplifyError(str(e)))
            )
        else:
            updated.append((environment, description))

    if updated:
        sys.stdout.write(f'{CHECK_MARK} Environment branches updated:\n')
        for environment, description in updated:
            sys.stdout.write(f'  - {environment}: {description}\n')
    if not failed:
        return

    names = ' and '.join(environment for environment, _, _, _ in failed)
    noun = 'environment' if len(failed) == 1 else 'environments'
    commands = '\n'.join(
        f'  {_env_edit_command(app_name, environment, patterns, triggers)}'
        for environment, patterns, triggers, _ in failed
    )
    first_error = failed[0][3]
    lead = (
        f'The app was updated, but the branches of the {names} {noun} were not'
        if app_updated
        else f'The branches of the {names} {noun} were not updated'
    )
    message = f'{lead}: {first_error}\nTo finish the change, run:\n{commands}'
    if firewall_pending:
        message += '\nThe --firewall-web-acl change was not applied.'
    raise first_error.with_message(message)


def _clear_environment_branches(api, app_name, firewall_pending):
    """Stop every environment tracking branches after a disconnect.

    UpdateApp changes only the app, so after ``--git ""`` the
    environments still hold their branch patterns. The console hides them
    once the app has no repository, and ``env edit --git-branch`` refuses
    to change them then. So each environment that still tracks branches
    is sent ``NoSource``, which leaves it like an environment of an app
    created without git. Connecting a repository again sets production
    and preview (see _sync_environment_branches).

    Every environment is attempted even when one fails. The app update
    has already succeeded at this point, so a failure is raised after
    the successes are printed. It says to run the disconnect again, which
    retries the environments: UpdateApp accepts ``NoSource`` for an app
    that has no repository. *firewall_pending* adds a note that
    ``--firewall-web-acl`` was not applied, because it runs after this.
    """
    retry = f'  aws amplifygen3 app edit --app {app_name} --git ""'
    note = (
        '\nThe --firewall-web-acl change was not applied.'
        if firewall_pending
        else ''
    )
    try:
        environments = api.list_environments(app_name)
    except (AmplifyError, BotoCoreError) as e:
        error = e if isinstance(e, AmplifyError) else AmplifyError(str(e))
        raise error.with_message(
            f"The repository was removed, but the environments' branches "
            f"couldn't be read to clear them: {error}\n"
            f'To finish the change, run:\n{retry}{note}'
        )

    cleared = []
    failed = []
    for environment in environments:
        name = environment.get('EnvironmentName')
        if not name or not (
            (environment.get('SourceConfig') or {}).get('GitSource')
        ):
            continue
        try:
            api.update_environment(app_name, name, git_branch=[])
        except AmplifyError as e:
            failed.append((name, e))
        except BotoCoreError as e:
            failed.append((name, AmplifyError(str(e))))
        else:
            cleared.append(name)

    if cleared:
        sys.stdout.write(f'{CHECK_MARK} Environment branches cleared:\n')
        for name in cleared:
            sys.stdout.write(f'  - {name}: no longer tracks any branch\n')
    if not failed:
        return

    names = ' and '.join(name for name, _ in failed)
    noun = 'environment' if len(failed) == 1 else 'environments'
    verb = 'tracks' if len(failed) == 1 else 'track'
    first_error = failed[0][1]
    raise first_error.with_message(
        f'The repository was removed, but the {names} {noun} still '
        f'{verb} branches: {first_error}\n'
        f'To finish the change, run:\n{retry}{note}'
    )


def _prompt_field_value(
    field_label, current_value, input_fn=None, clearable=True
):
    """Prompt the user for the new value of a single field.

    Uses the shared cursor-select menu (:func:`select`) to offer three
    actions, so the choice step gets the same arrow-key experience as
    ``amplifygen3 env edit`` / ``amplifygen3 logs-config edit`` instead of a
    locally-typed digit:

      * Keep current value (<current_value>)
      * Enter a new value
      * Clear (reset to framework default), only when ``clearable``:
        the root directory, the one build setting UpdateApp can clear

    The current value is shown next to "Keep current" so the user can
    see what staying with the default means. Returns:

      * ``("keep", None)``   — the field is left untouched.
      * ``("set", new_str)`` — free text read via ``input_fn``;
        ``new_str`` is forwarded verbatim, including the empty string
        (which is distinct from "clear" so the orchestrator cannot
        accidentally collapse the two).
      * ``("clear", "")``    — resets the field to the framework
        default.

    The action choice itself has no ``input_fn`` injection point —
    :func:`select` owns that prompt, same as every other command's
    enum-choice fields. ``input_fn`` is only consulted for the "Enter a
    new value" free-text follow-up, exactly like
    ``env.edit._prompt_text`` / ``logs_config.edit._prompt_text``, and
    defaults to ``builtins.input`` outside tests.
    """
    if input_fn is None:
        input_fn = input
    if current_value is None or current_value == '':
        current_display = _NOT_SET
    else:
        current_display = current_value

    actions = [
        f'Keep current value ({current_display})',
        'Enter a new value',
    ]
    if clearable:
        actions.append('Clear (reset to framework default)')
    action = next(iter(select(f'{field_label}:', actions)))

    if action.startswith('Keep'):
        return ('keep', None)
    if action.startswith('Clear'):
        return ('clear', '')

    # "Enter a new value": the only action left to collect free text
    # for. The empty string is forwarded verbatim — distinct from
    # "clear".
    sys.stdout.write(f'New value for {field_label}: ')
    sys.stdout.flush()
    new_str = input_fn()
    if new_str is None:
        new_str = ''
    return ('set', new_str)


def _prompt_git_value(current_url, input_fn=None):
    """Ask what to do with the app's repository. Returns ``(outcome, value)``.

    ``('keep', None)``, ``('set', url)`` (``.`` uses this directory's git
    remote), or ``('clear', '')`` to disconnect, which is offered only when
    a repository is connected. An empty URL keeps the current one rather
    than disconnecting.
    """
    if input_fn is None:
        input_fn = input
    choices = [
        f'Keep current value ({current_url or _NOT_SET})',
        'Enter a repository URL',
    ]
    if current_url:
        choices.append('Disconnect the repository (pushes no longer deploy)')
    action = next(iter(select('--git:', choices)))
    if action.startswith('Keep'):
        return ('keep', None)
    if action.startswith('Disconnect'):
        return ('clear', '')
    sys.stdout.write(
        'Repository URL (or "." for this directory\'s git remote): '
    )
    sys.stdout.flush()
    value = (input_fn() or '').strip()
    return ('set', value) if value else ('keep', None)


def _prompt_branch_value(current_branch, input_fn=None):
    """Ask for the production branch. Returns ``(outcome, value)``.

    ``('keep', None)`` or ``('set', branch)``. The branch can't be
    cleared while a repository is connected, so there is no clear choice,
    and an empty entry keeps the current branch.
    """
    if input_fn is None:
        input_fn = input
    action = next(
        iter(
            select(
                '--git-branch:',
                [
                    f'Keep current value ({current_branch or _NOT_SET})',
                    'Enter a branch name',
                ],
            )
        )
    )
    if action.startswith('Keep'):
        return ('keep', None)
    sys.stdout.write('Production branch: ')
    sys.stdout.flush()
    value = (input_fn() or '').strip()
    return ('set', value) if value else ('keep', None)


def _current_value_for_kwarg(app_dict, kwarg_name, production_branch=None):
    """Look up the current value of a build/source kwarg in the
    nested ``GetApp`` response.

    Tolerates a missing ``BuildConfig`` (``None`` / absent) by returning
    ``None`` — the prompt helper renders that as ``(not set)``. The app
    stores no production branch, so ``git_branch`` returns
    *production_branch*, read from the production environment.
    """
    if not isinstance(app_dict, dict):
        app_dict = {}
    build_config = stored_build_config(app_dict)

    if kwarg_name == 'install_command':
        return build_config.get('InstallCommand')
    if kwarg_name == 'build_command':
        return build_config.get('BuildCommand')
    if kwarg_name == 'output_dir':
        return build_config.get('OutputDirectory')
    if kwarg_name == 'root_dir':
        # On BuildConfig, not GitSource — see api.update_app.
        return build_config.get('RootDirectory')
    if kwarg_name == 'git':
        return stored_git_source(app_dict).get('RepositoryUrl')
    if kwarg_name == 'git_branch':
        return production_branch
    return None


def _generate_select_rows(current_app, production_branch=None):
    """Build the picker rows and map each back to its kwarg name.

    Returns an ``OrderedDict`` of ``row string -> kwarg name``, mirroring
    ``env.edit.EnvEditCommand._generate_select_rows`` /
    ``logs_config.edit.LogsConfigEditCommand._generate_select_rows``: each
    row shows a field's flag name and current value, padded to a common
    width so the values line up, ready to hand to
    :func:`~awscli.customizations.amplifygen3.prompts.select`.
    """
    width = max(len(label) for label, _ in _INTERACTIVE_FIELDS) + 2
    row_to_kwarg = OrderedDict()
    for label, kwarg_name in _INTERACTIVE_FIELDS:
        current = _current_value_for_kwarg(
            current_app,
            kwarg_name,
            production_branch,
        )
        display = _NOT_SET if current is None or current == '' else current
        row = f'{(label + ":"):<{width}}{display}'
        row_to_kwarg[row] = kwarg_name
    return row_to_kwarg


def _run_interactive_edit_flow(
    app_dict, input_fn=None, production_branch=None
):
    """Orchestrate the field picker and per-field prompts.

    Returns a fields dict in the same shape as
    ``_collect_update_fields`` — keys are ``update_app`` kwarg
    names (``install_command``, ``build_command``, ``output_dir``,
    ``root_dir``) — plus ``git`` / ``git_branch`` holding the values the
    user gave for those flags (``git`` is ``''`` to disconnect). _edit
    resolves those two the same way as the flags.

    The field picker is the shared
    :func:`~awscli.customizations.amplifygen3.prompts.select` cursor menu
    (``multi=True``) — the same one ``amplifygen3 env edit`` /
    ``amplifygen3 logs-config edit`` use — rather than a locally-typed,
    comma-separated index list.

    Per-field outcome → dict entry:

      * ``("keep", None)``   → omit the field from the dict entirely.
      * ``("set", new_str)`` → include the field with ``new_str``
        (the empty string is forwarded verbatim, identical to the
        clear-signal propagation through ``_collect_update_fields``).
      * ``("clear", "")``    → include the field with ``""``.

    ``input_fn`` has no effect on the field picker or the keep/set/clear
    action choice (both go through :func:`select`); it is forwarded only
    to :func:`_prompt_field_value`'s free-text "new value" step.
    """
    row_to_kwarg = _generate_select_rows(app_dict, production_branch)
    try:
        # ``pick_cursor_if_empty`` defaults to False: selecting nothing
        # is a legitimate outcome here, so an empty selection on enter
        # must be accepted rather than forced onto the hovered row.
        # Cancelling (q/esc/ctrl+c) is the other way to back out and
        # raises SelectionCancelled; caught below so both paths land on the
        # same "No changes." result instead of the cancel propagating
        # uncaught.
        chosen_rows = select(
            'Select fields to edit:',
            list(row_to_kwarg),
            multi=True,
        )
    except SelectionCancelled:
        chosen_rows = set()
    chosen_kwargs = [
        kwarg for row, kwarg in row_to_kwarg.items() if row in chosen_rows
    ]

    fields = {}
    for label, kwarg_name in _INTERACTIVE_FIELDS:
        if kwarg_name not in chosen_kwargs:
            continue
        current = _current_value_for_kwarg(
            app_dict,
            kwarg_name,
            production_branch,
        )
        if kwarg_name == 'git':
            outcome, value = _prompt_git_value(current, input_fn=input_fn)
        elif kwarg_name == 'git_branch':
            if fields.get('git') == '':
                # Disconnecting leaves no branch to set.
                continue
            outcome, value = _prompt_branch_value(
                current,
                input_fn=input_fn,
            )
        else:
            outcome, value = _prompt_field_value(
                label,
                current,
                input_fn=input_fn,
                clearable=kwarg_name == 'root_dir',
            )
        if outcome == 'keep':
            continue
        if outcome == 'clear':
            fields[kwarg_name] = ''
            continue
        # outcome == 'set': forward verbatim, including empty string.
        fields[kwarg_name] = value
    return fields


def _apply_update(
    api,
    app_name,
    fields,
    git_fields,
    branch_source,
    *,
    owner_from_flag,
    firewall_pending,
):
    """Send the update, print the confirmation, and move the environments.

    Shared by the flag path and the interactive path, so both report git
    failures, confirm changes and move the environments the same way.
    *fields* holds the build settings plus *git_fields*. Every key is an
    ``update_app`` kwarg except ``production_branch``, which the app does
    not store: it goes to the environments instead. A ``--git-branch``-only
    edit therefore sends no UpdateApp at all.
    """
    app_fields = {
        key: value
        for key, value in fields.items()
        if key != 'production_branch'
    }
    if app_fields:
        try:
            api.update_app(app_name, **app_fields)
        except GitConnectionError as e:
            # UpdateApp checked repository access before writing anything.
            # Word the guidance for the failure it reported (repository
            # access, or no connected account) the same way app create
            # does.
            raise git_access_error(
                api,
                git_fields.get('git_source'),
                e,
                owner=git_fields.get('git_owner'),
                ci_mode=_is_ci_mode(),
                owner_from_flag=owner_from_flag,
            ) from e
        _print_update_confirmation(fields)
        _print_git_confirmation(fields, branch_source)
        _print_backend_confirmation(fields)
    # UpdateApp changes only the app, so bring the environments in line:
    # a new git source or production branch moves production and preview
    # to it, and a disconnect (git_source '') stops every environment
    # tracking branches.
    git_source = git_fields.get('git_source')
    if git_fields.get('production_branch'):
        _sync_environment_branches(
            api,
            app_name,
            git_fields['production_branch'],
            firewall_pending=firewall_pending,
            app_updated=bool(app_fields),
        )
    elif git_source == '':
        _clear_environment_branches(
            api,
            app_name,
            firewall_pending=firewall_pending,
        )


class EditCommand(AmplifyBaseCommand):
    NAME = 'edit'
    DESCRIPTION = (
        'Display or update app-level settings for an Amplify app. '
        'The app name is resolved the same way as '
        '``aws amplifygen3 app create``: --app, then '
        'amplify.jsonc, then package.json, then the current '
        'directory name. The first non-empty source wins.\n'
        '\n'
        'With no settable flags, starts an interactive prompt to '
        'pick and change settings. In CI (CI=true), where that '
        'prompt can\'t run, the command fails instead of silently '
        'doing nothing; pass a setting flag, or run '
        '``aws amplifygen3 app get`` to view current '
        'settings. With one or more settable flags, applies them '
        'all in a single update and prints a confirmation. This '
        'command never modifies amplify.jsonc.\n'
        '\n'
        'Build-setting flags (--install-command, --build-command, '
        '--output-dir, --root-dir) apply to the whole app, not a '
        'single environment, and a value in amplify.jsonc overrides '
        'them at deploy time.\n'
        '\n'
        'Git flags (--git, --git-branch, --git-owner) connect the app '
        'to a git repository, change an existing connection, or remove '
        'it. '
        'Connecting or changing it also sets the branches the '
        'production and preview environments deploy from: production '
        'deploys the production branch, and preview deploys every '
        'other branch. Removing it reverts the app to local-asset '
        'deploys, pushes no longer deploy, and the environments stop '
        'tracking branches.\n'
        '\n'
        '--backend adds a backend to the app or (with --allow-destroy) '
        'removes it. It changes only the cloud app: run ``aws amplifygen3 local init '
        '--type fullstack`` to add the backend block to amplify.jsonc '
        'and create the placeholder files.'
    )
    ARG_TABLE = [
        # Resolution flags — feed resolve_app_name; never on their
        # own select the update path. ``--app`` is not declared
        # here: it carries a ``-a`` short alias, which needs two option
        # strings on one argparse dest, so it is spliced in by
        # _build_arg_table() below.
        {
            'name': 'config',
            'help_text': (
                'Path to the configuration file to read the app name '
                'from when --app is not passed. Defaults to '
                'amplify.jsonc in the current directory.'
            ),
            'default': 'amplify.jsonc',
            'required': False,
        },
        # Settable flags — drive the update path. The presence of one
        # or more of these is what selects the update path versus the
        # display / interactive paths.
        {
            'name': 'install-command',
            'help_text': (
                'App-level install command (e.g., npm ci), used for '
                'every environment unless overridden by amplify.jsonc '
                'at deploy time.'
            ),
            'required': False,
        },
        {
            'name': 'build-command',
            'help_text': (
                'App-level build command (e.g., npm run build), used '
                'for every environment unless overridden by '
                'amplify.jsonc at deploy time.'
            ),
            'required': False,
        },
        {
            'name': 'output-dir',
            'help_text': (
                'App-level build output directory (e.g., '
                f'{AMPLIFY_BUILD_OUTPUT_DIRECTORY}), used '
                'for every environment unless overridden by '
                'amplify.jsonc at deploy time.'
            ),
            'required': False,
        },
        {
            'name': 'root-dir',
            'help_text': (
                'App root directory inside a monorepo (e.g., '
                'apps/web). Pass "" to clear it back to the framework '
                'default.'
            ),
            'required': False,
        },
        {
            'name': 'git',
            'help_text': (
                'Connect the app to a git repository, switch an '
                'already-connected app to a different one, or pass '
                '"" to disconnect it. Pass "." to infer the URL from '
                'the local git remotes, or pass an explicit URL. SSH '
                'URLs are normalized to HTTPS automatically. '
                'Connecting or switching also sets the production '
                'environment to deploy the production branch and the '
                'preview environment to deploy every other branch, '
                'replacing the branches they tracked before. Without '
                '--git-branch, the production branch is the stored one '
                'for the same repository, and the repository\'s default '
                'branch for a different one (main if it can\'t be read). '
                'To track other branches afterwards, use '
                '``amplifygen3 env edit --git-branch``. Disconnecting '
                'stops pushes from deploying, and every environment '
                'stops tracking branches.'
            ),
            'default': None,
            'required': False,
        },
        {
            'name': 'git-branch',
            'help_text': (
                'The app\'s production branch (e.g., main). Requires '
                'the app to already be connected, or connected via '
                '--git in the same command. Also sets the production '
                'environment to deploy this branch and the preview '
                'environment to deploy every other branch. A single '
                'branch name, not a pattern. To track other branches, '
                'use ``amplifygen3 env edit --git-branch``.'
            ),
            'default': None,
            'required': False,
        },
        {
            'name': 'git-owner',
            'help_text': (
                'GitLab account that owns the repository passed to '
                '--git. The account must be connected to Amplify and '
                'able to access the repository; if it is not, the '
                'command says how to connect one that is. '
                'Requires --git, so to switch to another account, '
                'pass the repository again with it. Without this flag, '
                'Amplify asks which account to use, which it can\'t do '
                'when several GitLab accounts are connected and CI=true. '
                'Ignored for GitHub repositories.'
            ),
            'default': None,
            'required': False,
        },
        {
            'name': 'backend',
            'help_text': (
                "'add' or 'remove'. 'add' gives the app a backend: a "
                'database and sign-in for every environment, created in '
                "a few minutes. 'remove' deletes the backend, with the "
                'database and sign-in users of every environment, '
                'production included, and cannot be undone. It needs '
                '--allow-destroy and cannot be combined with other '
                'settings. Local files, amplify.jsonc included, are not '
                'changed: run ``aws amplifygen3 local init --type '
                'fullstack`` to add the backend block, and remove the '
                'block after removing the backend, or the next deploy '
                'adds one again.'
            ),
            'choices': [_BACKEND_ADD, _BACKEND_REMOVE],
            'default': None,
            'required': False,
        },
        {
            'name': 'allow-destroy',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Confirm that --backend remove may delete the app\'s '
                'backend, with the database and sign-in users of every '
                'environment. Required for --backend remove, and '
                'rejected without it. There is no prompt, so this flag '
                'is the confirmation.'
            ),
        },
        {
            'name': 'firewall-web-acl',
            'help_text': (
                'ARN of the AWS WAF web ACL to use as the app\'s '
                'firewall. Must be a global (CloudFront-scope) web '
                'ACL. Pass "" to remove it. Applied separately from '
                'the other settings here, so it can succeed or fail '
                'on its own. Calls AWS WAF, which calls Amplify with '
                'your credentials. To attach a web ACL, the caller '
                'needs ``wafv2:AssociateWebACL``, '
                '``wafv2:GetPermissionPolicy``, and '
                '``wafv2:PutPermissionPolicy`` on the web ACL, and '
                '``amplifygen3:AssociateWebACL`` on the app. To remove '
                'it, the caller needs ``wafv2:DisassociateWebACL``, '
                '``wafv2:GetPermissionPolicy``, and '
                '``wafv2:PutPermissionPolicy`` on the web ACL, and '
                '``amplifygen3:DisassociateWebACL`` on the app. These '
                'are in addition to the Amplify permissions the other '
                'settings use.'
            ),
            'required': False,
        },
    ]

    def _build_arg_table(self):
        arg_table = super()._build_arg_table()
        name, app_arg = app_arg_table_entry(
            help_text=(
                'App name. If omitted, the name is read from the '
                'config file (amplify.jsonc by default, see '
                '--config), then package.json in the current '
                'directory, then the current directory name. '
                'Shorthand: -a.'
            )
        )
        ordered = OrderedDict()
        ordered[name] = app_arg
        ordered.update(arg_table)
        return ordered

    # Set per run by _execute: whether --output / --query asked for a
    # document, and the document to write once the run is over.
    _structured = False
    _document = None

    def _execute(self, parsed_args, parsed_globals):
        # Under --output the menu, prompts and confirmation lines go to
        # stderr, and the one document (_changes_document) is written
        # after them.
        self._structured = wants_structured_output(parsed_globals)
        self._document = None
        with progress_to_stderr(parsed_globals):
            rc = self._edit(parsed_args, parsed_globals)
        if self._document is not None:
            self._display_structured(self._document, parsed_globals)
        return rc

    def _record(self, app_name, fields, firewall_web_acl=None):
        """Under --output, the document of what this edit sent."""
        if self._structured:
            self._document = _changes_document(
                app_name,
                fields,
                firewall_web_acl,
            )

    def _edit(self, parsed_args, parsed_globals):
        # --backend is checked first: its errors are about the flags
        # alone, and --backend remove must not reach any call without
        # --allow-destroy.
        backend = getattr(parsed_args, 'backend', None)
        _check_backend_flags(parsed_args, backend)
        # Before credentials, like the backend check: a build value the
        # service would refuse is a usage error of the flags alone.
        _check_build_values(_collect_update_fields(parsed_args))
        _check_firewall_web_acl(getattr(parsed_args, 'firewall_web_acl', None))

        # Validate AWS credentials up front, short-circuiting before any
        # service call.
        validate_aws_credentials(self._session, parsed_globals)

        # Resolve the app name via the four-source chain (delegated to
        # resolve_app_name so behavior stays in sync with `app create`).
        # The resolver tolerates a missing config file, a missing `name`
        # field, and a missing package.json — none of these are errors;
        # resolution falls through. The only resolution-error path is
        # when the resolved string is empty (which only happens
        # defensively if cwd basename is empty). Do NOT pre-check
        # os.path.exists, do NOT call AmplifyConfigWriter.read()
        # directly here.
        app_name = resolve_app_name(
            parsed_args.app,
            parsed_args.config,
        )
        if not app_name:
            raise ValidationError(
                'Could not resolve an app name. Pass --app, or '
                'run from a directory whose basename is non-empty.'
            )

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        if backend == _BACKEND_REMOVE:
            # Its own API operation, and always alone (see
            # _check_backend_flags).
            removed = _remove_backend(api, app_name)
            if self._structured:
                self._document = {
                    'AppName': app_name,
                    'Changes': {'backend': _BACKEND_REMOVE} if removed else {},
                }
            return 0

        flag_fields = _collect_update_fields(parsed_args)
        firewall_web_acl = getattr(parsed_args, 'firewall_web_acl', None)

        # A backend rides in the same UpdateApp as the other settings.
        # Resolved before the git settings, which can prompt, so a
        # backend that can't be added fails first.
        backend_requested = backend == _BACKEND_ADD
        backend_fields = (
            _resolve_backend_add(api, app_name) if backend_requested else {}
        )

        # Resolve the git connection flags. These ride along in the same
        # UpdateApp call as the build settings, so the whole edit
        # stays atomic. Resolution happens BEFORE that call and can
        # raise (unsupported disconnect, branch on an unconnected app,
        # unresolvable local remote), in which case nothing is written.
        git_fields = _resolve_git_settings(
            api,
            app_name,
            getattr(parsed_args, 'git', None),
            getattr(parsed_args, 'git_branch', None),
            _is_ci_mode(),
            owner=getattr(parsed_args, 'git_owner', None),
        )
        # Display-only, not an update_app kwarg.
        branch_source = git_fields.pop(_BRANCH_SOURCE, None)
        flag_fields.update(git_fields)
        flag_fields.update(backend_fields)

        if flag_fields or firewall_web_acl is not None or backend_requested:
            # Path A: flag-driven update. UpdateApp (build/source
            # settings) runs first, then the firewall association —
            # which lives on a separate service operation. If the
            # firewall call fails after UpdateApp succeeded, the
            # firewall error is surfaced with its own RC and a note
            # that the other settings were applied.
            if flag_fields:
                _apply_update(
                    api,
                    app_name,
                    flag_fields,
                    git_fields,
                    branch_source,
                    owner_from_flag=(
                        getattr(parsed_args, 'git_owner', None) is not None
                    ),
                    firewall_pending=firewall_web_acl is not None,
                )
            if firewall_web_acl is not None:
                _apply_firewall_web_acl(
                    api,
                    app_name,
                    firewall_web_acl,
                    bool(flag_fields),
                )
            self._record(app_name, flag_fields, firewall_web_acl)
            return 0

        if _is_ci_mode():
            # Path B: no-flag usage error. No prompt is ever issued on
            # this branch. An edit command that was asked to change
            # nothing, and cannot ask what to change, is a usage error
            # rather than a no-op success — see _no_settable_flags_error
            # for why.
            raise _no_settable_flags_error()

        # Path C: interactive edit flow.
        app_dict = api.get_app(app_name)
        if app_dict is None:
            # No prompt is issued — the cancellation message is
            # reserved for the KeyboardInterrupt handler.
            raise AmplifyResourceNotFoundError(
                f"App '{app_name}' does not exist."
            )
        # Only a connected app has a production branch to read.
        production_branch = (
            _read_production_branch(api, app_name)
            if stored_git_source(app_dict)
            else None
        )
        _print_app(app_dict, production_branch)

        interactive_fields = _run_interactive_edit_flow(
            app_dict,
            production_branch=production_branch,
        )
        _check_build_values(interactive_fields)
        # The git answers are flag values: resolve them exactly as --git
        # and --git-branch are (repository check, GitLab account menu,
        # default branch), so both paths behave the same.
        git_values = {
            key: interactive_fields.pop(key)
            for key in _INTERACTIVE_GIT_KEYS
            if key in interactive_fields
        }
        git_fields = {}
        branch_source = None
        if git_values:
            git_fields = _resolve_git_settings(
                api,
                app_name,
                git_values.get('git'),
                git_values.get('git_branch'),
                _is_ci_mode(),
            )
            branch_source = git_fields.pop(_BRANCH_SOURCE, None)
        fields = {**interactive_fields, **git_fields}
        if not fields:
            # User selected zero fields, or selected fields and chose
            # "keep" for all of them — no UpdateApp request is sent.
            sys.stdout.write('No changes.\n')
            self._record(app_name, {})
            return 0

        _apply_update(
            api,
            app_name,
            fields,
            git_fields,
            branch_source,
            owner_from_flag=False,
            firewall_pending=False,
        )
        self._record(app_name, fields)
        return 0
