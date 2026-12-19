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
import os
import sys
from os.path import exists

from awscli.customizations.amplifygen3.api import (
    ROLE_PERMISSIONS_MODE_HELP,
    AmplifyApiClient,
    normalize_role_permissions_mode,
)
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.config import (
    AMPLIFY_BUILD_OUTPUT_GITIGNORE_ENTRY,
    AmplifyConfigWriter,
    backend_request,
    builds_to_amplify_directory,
    builds_with_adapter,
    default_env_config,
    ensure_gitignored,
    lacks_frontend_build,
    refuse_missing_frontend,
    validate_deploy_block,
)
from awscli.customizations.amplifygen3.exceptions import (
    GitConnectionError,
    AmplifyError,
    AmplifyResourceConflictError,
    UnknownOutcomeError,
    ValidationError,
)
from awscli.customizations.amplifygen3.framework import (
    CONFIGURED_ADAPTERS,
    adapter_config_step,
    adapter_install_commands,
    adapter_install_offer,
    adapter_is_declared,
    adapter_is_wired,
    adapter_setup_steps,
    complete_build_config,
    install_adapter_package,
    is_static_site,
    pnpm_allow_builds_step,
    prebuilt_deploy_command,
    remove_vercel_deploy_button,
    resolve_build_config,
    server_rendering_notice,
    static_site_notice,
)
from awscli.customizations.amplifygen3.git import (
    check_github_access,
    check_gitlab_access,
    check_production_branch,
    default_production_branch,
    git_access_error,
    is_github_url,
    is_gitlab_url,
    normalize_git_branch,
    normalize_git_owner,
    resolve_asset_source,
    resolve_gitlab_owner,
)
from awscli.customizations.amplifygen3.iam import (
    create_iam_roles,
    delete_iam_role_for_env,
    warn_role_left_behind,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.output import (
    NextStep,
    agent_skill_tip,
    next_steps_text,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.output import (
    progress_to_stderr,
    strip_response_metadata,
    wants_structured_output,
)
from awscli.customizations.amplifygen3.prompts import confirm_offer
from awscli.customizations.amplifygen3.resource_tags import (
    build_tags_argument,
    validate_tags,
)
from awscli.customizations.amplifygen3.app.utils import (
    _is_ci_mode,
    app_name_error,
    get_root_directory,
    resolve_filter,
    resolve_app_name,
    validate_aws_credentials,
    validate_new_app_name,
)


def _gitignore_build_output(config_path):
    """Add ``/.amplify/`` to the .gitignore next to *config_path*.

    Returns the summary line naming the change, or '' when the file already
    ignores the folder. A file that cannot be written is a warning, not a
    failure: the app already exists by now, and the user can add the line.
    """
    directory = os.path.dirname(config_path)
    gitignore_path = os.path.join(directory, '.gitignore')
    entry = AMPLIFY_BUILD_OUTPUT_GITIGNORE_ENTRY
    try:
        added = ensure_gitignored(directory, entry)
    except OSError as e:
        sys.stderr.write(
            f'Warning: could not add {entry} to {gitignore_path} '
            f'({e.strerror or e}). Add it yourself so the build output '
            f'is not committed.\n'
        )
        return ''
    if not added:
        return ''
    return f"\nAdded {entry} to {gitignore_path} (build output).\n"


def _file_bytes(path):
    """*path*'s contents, or ``None`` when it cannot be read."""
    try:
        with open(path, 'rb') as f:
            return f.read()
    except OSError:
        return None


def _leading_newline(text):
    """*text* after a blank line, or '' when there is none."""
    return f'\n{text}' if text else ''


class _CreateState:
    """What a ``create`` run has made so far, so a failure can say what exists.

    The command fails in several places, and each leaves something different
    in the account: nothing, IAM roles it could not delete, an app whose
    answer never arrived, or an app with no ``amplify.jsonc`` beside it.
    :meth:`notes` turns what was recorded into the lines the error carries.
    """

    def __init__(self):
        self.name = None
        #: The IAM roles made for the app, once ``create_iam_roles`` returns.
        self.role_names = []
        #: Roles the cleanup after a failure could not delete.
        self.left_roles = []
        #: ``CreateApp`` was sent / answered.
        self.app_requested = False
        self.app_created = False
        self.config_written = False

    def notes(self, error):
        name = self.name
        if self.app_created:
            return self._app_created_notes(name)
        left = self.left_roles or list(
            getattr(error, 'left_behind_roles', None) or ()
        )
        lines = []
        if self.app_requested and isinstance(
            error, (UnknownOutcomeError, KeyboardInterrupt)
        ):
            # The request left; whether the service acted on it is unknown.
            # Its roles were deleted (the cleanup runs on any failure), so an
            # app that does exist has none to use.
            roles = (
                ''
                if left
                else ' Its IAM roles were deleted, so an app that exists cannot '
                'be used.'
            )
            lines += [
                f"The app '{name}' may exist: the request to create it was "
                f'sent, and no answer was received.{roles}',
                f"Check with: 'aws amplifygen3 app get --app {name}'",
                "If it exists, delete it ('aws amplifygen3 app delete --app "
                f"{name}') and run create again.",
            ]
        elif self.role_names and not left:
            lines.append(
                'The app was not created. The IAM roles made for it '
                f"({', '.join(self.role_names)}) were deleted. No "
                'amplify.jsonc was written.'
            )
        elif not left:
            lines.append(
                'Nothing was created: no app, no IAM roles and no '
                'amplify.jsonc.'
            )
        else:
            lines.append(
                'The app was not created and no amplify.jsonc was written.'
            )
        if left:
            lines.append(
                'These IAM roles could not be deleted and are still in your '
                f"account: {', '.join(left)}. The warning above has the "
                'commands to delete them.'
            )
        return lines

    def _app_created_notes(self, name):
        created = (
            f"The app '{name}' and its IAM roles "
            f"({', '.join(self.role_names)}) were created."
            if self.role_names
            else f"The app '{name}' was created."
        )
        if self.config_written:
            written = 'amplify.jsonc was written.'
        else:
            written = (
                "amplify.jsonc was not written. Write it with: 'aws "
                f"amplifygen3 local init --app {name}'"
            )
        return [
            created,
            written,
            f"To delete the app instead: 'aws amplifygen3 app delete --app "
            f"{name}'",
        ]


class CreateCommand(AmplifyBaseCommand):
    NAME = 'create'
    DESCRIPTION = (
        'Initialize a new Amplify app by resolving an app name, '
        'validating AWS credentials, provisioning cloud resources (IAM '
        'roles, app creation), and writing an amplify.jsonc configuration '
        'file.'
    )
    ARG_TABLE = [
        {
            'name': 'name',
            'help_text': (
                'Custom app name. Takes precedence over the name in '
                'amplify.jsonc, package.json, and the current directory name.'
            ),
            'required': False,
        },
        {
            'name': 'git',
            'help_text': (
                'Use a git repository as the asset source. Pass "." to '
                'infer the URL from the local git remotes, or pass an '
                'explicit URL. SSH URLs are normalized to HTTPS '
                'automatically.'
            ),
            'default': None,
            'required': False,
        },
        {
            'name': 'git-owner',
            'help_text': (
                'GitLab account that owns the repository passed to '
                '--git. Needed only when multiple GitLab accounts are '
                'connected and the command can\'t prompt (e.g., CI=true); '
                'otherwise Amplify asks interactively. Ignored for GitHub '
                'repositories.'
            ),
            'default': None,
            'required': False,
        },
        {
            'name': 'git-branch',
            'help_text': (
                'Production branch of the repository passed to --git. '
                'Pushes to this branch deploy to the production '
                'environment, and pushes to other branches deploy to the '
                'preview environment. A single branch name, not a '
                'pattern. Defaults to the repository\'s default branch, '
                'or main if it can\'t be read.'
            ),
            'default': None,
            'required': False,
        },
        {
            'name': 'config',
            'help_text': (
                'Path to the configuration file. Defaults to amplify.jsonc in '
                'the current directory.'
            ),
            'default': 'amplify.jsonc',
            'required': False,
        },
        {
            'name': 'filter',
            'help_text': (
                'Create the app from a subdirectory of a monorepo. Later '
                'builds and deploys run from that subdirectory, while '
                'npm/yarn still resolve dependencies from the workspace '
                'root.'
            ),
            'default': None,
            'required': False,
        },
        {
            'name': 'role-permissions-mode',
            'help_text': ROLE_PERMISSIONS_MODE_HELP,
            'default': None,
            'required': False,
        },
    ]
    # ``--yes`` is not declared here: it carries a ``-y`` short alias,
    # which needs two option strings bound to one argparse dest, so it is
    # spliced in by _build_arg_table() below.

    def _build_arg_table(self):
        arg_table = super()._build_arg_table()
        arg_table['yes'] = _ShortAliasArgument(
            name='yes',
            short_name='-y',
            help_text=(
                'Install the framework adapter without asking. Next.js, Nuxt, '
                'Astro and SvelteKit need an adapter package before the build '
                'can write its output directory, and create offers to install '
                'it. Pass this to accept up front, which is the only way to '
                'accept in a headless (CI=true) session, where there is no '
                'prompt to answer; without it a headless run prints the '
                'steps instead. Setting the adapter in the framework config '
                'is printed either way, to do by hand. Shorthand: -y.'
            ),
            action='store_true',
            default=False,
            required=False,
        )
        arg_table['tags'] = build_tags_argument(
            'app',
            note=(
                'Amplify also adds the tags to the preview and production '
                'environments it creates with the app, and the command adds '
                'them to the IAM role it creates for each environment, which '
                'needs the iam:TagRole permission.'
            ),
        )
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        self._state = _CreateState()
        self._structured = wants_structured_output(parsed_globals)
        self._document = None
        try:
            # Under --output the one document on stdout is the result, so
            # the prompts, progress and summary a person reads go to
            # stderr, as deploy does it. The summary stays: it carries
            # the adapter steps left to do by hand.
            with progress_to_stderr(parsed_globals):
                rc = self._create(parsed_args, parsed_globals)
        except BaseException as e:
            self._report_state(e)
            raise
        if self._document is not None:
            self._display_structured(self._document, parsed_globals)
        return rc

    def _setup_adapter(self, framework, app_dir, skip_prompt, version=None):
        """Offer to install *framework*'s adapter; return the summary to print.

        Returns the config step alone once the package is installed, both
        steps when it is not, and '' for a framework that needs no adapter
        package.

        Every path that does not end in a successful install prints both
        steps, so the user is never left with a half-done setup and no
        instructions: a declined offer, a headless run without ``--yes``,
        and a failed install all land there.

        An app that already has the adapter wired says nothing, and one that
        has it installed but not wired gets the config step only -- re-running
        ``create`` on a set-up app should not offer to install again.

        *version* is the framework's detected version tuple. It decides
        which config file and lines the steps name, so a SvelteKit 3 app is
        pointed at its Vite config rather than at the svelte.config.js that
        kit 3 refuses to run with.
        """
        commands = adapter_install_commands(framework, app_dir=app_dir)
        if not commands:
            return ''
        if adapter_is_declared(framework, app_dir=app_dir):
            if adapter_is_wired(framework, app_dir=app_dir):
                return ''
            return _leading_newline(
                adapter_config_step(framework, app_dir, version)
            )
        label = CONFIGURED_ADAPTERS[framework]['label']
        if confirm_offer(
            f'This app needs the {label} framework adapter. '
            f'{adapter_install_offer(framework, commands)}?',
            skip=skip_prompt,
        ):
            sys.stdout.write(f'Installing the {label} adapter...\n')
            if install_adapter_package(framework, app_dir=app_dir):
                # A SolidStart template already has its Nitro plugin.
                if adapter_is_wired(framework, app_dir=app_dir):
                    return ''
                return _leading_newline(
                    adapter_config_step(framework, app_dir, version)
                )
        return f'\n{adapter_setup_steps(framework, app_dir, version=version)}'

    def _report_state(self, error):
        """Attach what this run made, and left, to the failure being raised.

        The error's own rendering prints it after the message. A Ctrl-C has no
        error to carry it, so it rides on the interrupt message; anything else
        is written directly.
        """
        notes = self._state.notes(error)
        if isinstance(error, AmplifyError):
            error.notes = notes
        elif isinstance(error, KeyboardInterrupt):
            self.INTERRUPT_MESSAGE = '\n'.join(
                [type(self).INTERRUPT_MESSAGE, *notes]
            )
        else:
            sys.stderr.write('\n'.join(notes) + '\n')

    def _create(self, parsed_args, parsed_globals):
        # Single source of the CI-mode contract, so CI=TRUE / CI=True behave
        # the same as CI=true. An inline == 'true' comparison here silently
        # dropped back to interactive prompting for those spellings.
        ci_mode = _is_ci_mode()

        # Validate the permission mode before anything with a side effect
        # (IAM role creation, service calls) runs. The single flag value
        # applies to every environment the app is created with.
        permission_mode = normalize_role_permissions_mode(
            parsed_args.role_permissions_mode
        )
        tags = validate_tags(parsed_args.tags)

        # Validate --git-owner and --git-branch here too, alongside the
        # other pure flag checks, so an empty value fails before any IAM
        # role is created rather than after roles are already
        # provisioned. getattr keeps older callers that build parsed_args
        # without the attribute working, matching how --git is read in
        # app/edit.py.
        git_owner_flag = normalize_git_owner(
            getattr(parsed_args, 'git_owner', None)
        )
        git_branch_flag = normalize_git_branch(
            getattr(parsed_args, 'git_branch', None)
        )

        # Resolve the --filter target (a monorepo app subdirectory). When
        # set, the app's name, config file, framework detection and stored
        # RootDirectory all resolve against this subdirectory instead of
        # the current directory. root_directory is None when --filter is
        # unused, so the plain-create path below is unchanged.
        filter_dir = resolve_filter(parsed_args.filter)
        root_directory = get_root_directory(filter_dir)
        config_path = parsed_args.config
        if root_directory is not None:
            config_path = os.path.join(filter_dir, parsed_args.config)

        # Resolve the app name. With --filter, project_dir points the
        # package.json / directory-name fallbacks at the app subdirectory so
        # a monorepo app resolves its own name, not the workspace root's.
        name = resolve_app_name(
            parsed_args.name, config_path, project_dir=filter_dir
        )
        # Before credentials, IAM roles or any call: CreateApp accepts names
        # that every later deploy rejects.
        validate_new_app_name(name)
        # Also before anything is written (a name prompt can rewrite the
        # file) or asked: a backend with no web frontend is not supported at
        # launch.
        if lacks_frontend_build(AmplifyConfigWriter(config_path).read()):
            refuse_missing_frontend(config_path, prebuilt_ok=False)

        account_id = validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        existing = api.get_app(name)
        if existing:
            # An explicit --name is a precise instruction, so a collision is
            # a hard error -- prompting for a different name would create
            # something other than what was asked for. CI mode cannot prompt
            # at all. Both raise the same error with the same exit code, so
            # a pipeline and a terminal behave identically.
            #
            # The interactive rename loop below is reserved for the case
            # where the name was *inferred* (amplify.jsonc -> package.json ->
            # cwd basename): the user never named the app, so offering
            # an alternative is helpful rather than surprising.
            if parsed_args.name or ci_mode:
                raise AmplifyResourceConflictError(
                    f"App '{name}' already exists. "
                    f"Choose a different name with --name."
                )
            # Interactive rename loop
            config_writer = AmplifyConfigWriter(config_path)
            while existing:
                sys.stderr.write(f"App '{name}' already exists.\n")
                try:
                    sys.stderr.write(
                        'Enter a different app name (or Ctrl-C to cancel): '
                    )
                    sys.stderr.flush()
                    new_name = input().strip()
                except EOFError:
                    raise AmplifyError(
                        'No interactive input available. '
                        'Use --name to provide an app name.'
                    ) from None
                if not new_name:
                    continue
                name_error = app_name_error(new_name)
                if name_error is not None:
                    sys.stderr.write(f'{name_error}\n')
                    continue
                name = new_name
                existing = api.get_app(name)
            if exists(config_path):
                config_writer.update_name(name)

        asset_source = resolve_asset_source(parsed_args.git, ci_mode=ci_mode)
        git_source = (
            asset_source.get('git_url')
            if asset_source['type'] == 'git'
            else None
        )

        # For GitLab URLs, resolve the account owner. GitLab tokens are
        # stored per-account (the user who did the OAuth).
        # Personal repos (username/repo) work without an explicit owner, but
        # group/sub-group repos (group/subgroup/repo) need the owner's
        # username to look up the stored access token.
        #
        # --git-owner short-circuits that resolution entirely, so the
        # command never prompts. Reject it when there is no git source to
        # own: the flag would have no effect at all, which almost always
        # means --git was left off by mistake.
        if git_owner_flag is not None and git_source is None:
            raise ValidationError(
                '--git-owner requires a git asset source. '
                'Pass --git <url> (or --git .) as well.'
            )
        if git_branch_flag is not None and git_source is None:
            raise ValidationError(
                '--git-branch requires a git asset source. '
                'Pass --git <url> (or --git .) as well.'
            )
        # CreateApp doesn't check the branch's characters, so a branch the
        # production environment can't track is rejected here, before any
        # account prompt, repository lookup or IAM role (as in app edit).
        if git_branch_flag is not None:
            check_production_branch(git_branch_flag)

        # Check repository access now, before IAM roles are created.
        # CreateApp would otherwise reject a repository Amplify can't
        # reach only after both roles exist.
        git_owner = None
        # The repository's ListRepositories entry, when the GitHub check
        # read it. It carries the default branch.
        github_entry = None
        if git_source is not None and is_gitlab_url(git_source):
            git_owner = resolve_gitlab_owner(
                api,
                git_source,
                ci_mode=ci_mode,
                owner=git_owner_flag,
            )
            check_gitlab_access(
                api,
                git_source,
                git_owner,
                ci_mode=ci_mode,
                owner_from_flag=git_owner_flag is not None,
            )
        elif git_source is not None:
            if is_github_url(git_source):
                github_entry = check_github_access(
                    api,
                    git_source,
                    ci_mode=ci_mode,
                )
            if git_owner_flag is not None:
                # The flag is inert rather than wrong for a non-GitLab
                # source -- GitHub authorizes through the Amplify GitHub
                # App and sends no Owner -- so warn instead of failing,
                # which keeps a CI script that passes the flag for both
                # providers working.
                sys.stderr.write(
                    '--git-owner applies to GitLab repositories only. '
                    'Ignoring it for this repository.\n'
                )

        # Without --git-branch, the production branch is the repository's
        # default branch, as in app edit (main when it can't be read).
        # CreateApp builds both environments' branch tracking from it.
        production_branch = git_branch_flag
        branch_found = None
        if git_source is not None and production_branch is None:
            production_branch, branch_found = default_production_branch(
                api,
                git_source,
                owner=git_owner,
                github_entry=github_entry,
            )
            # A default branch can hold characters the production
            # environment refuses; the error then says to pass --git-branch.
            check_production_branch(
                production_branch,
                from_default=branch_found,
            )

        # Detect the framework and capture the build config. The build
        # config is determined by the detected framework — it
        # does NOT depend on the npm install succeeding.
        #
        # With --filter, the framework / package.json is detected in the app
        # subdirectory (detect_dir), but the npm ci vs npm install choice is
        # resolved against the lock file at the workspace root (lockfile_root
        # = cwd), because a monorepo's lock file lives at the root, not in
        # the app dir. Without --filter, detect_dir is '.' so both resolve to
        # the current directory and behaviour is unchanged.
        detect_dir = filter_dir or '.'
        # A git-connected app builds from its repository, not from this
        # directory, so only a local one can be judged a static site.
        build_config, framework_result = resolve_build_config(
            detect_dir,
            static_site=git_source is None,
        )
        framework_name = framework_result[0] if framework_result else None
        framework_version = framework_result[1] if framework_result else None

        # When --filter targets an app subdirectory, store it as the
        # app's RootDirectory so later deploys build inside it. This is
        # the only piece that persists the subdirectory onto the app
        # (create_app maps build_config['root_directory'] to
        # BuildConfig.RootDirectory). None without --filter, so the plain
        # create path leaves build_config untouched.
        if root_directory is not None and build_config is not None:
            build_config = {**build_config, 'root_directory': root_directory}

        # node_modules is dropped from every source upload unconditionally
        # by SourceUploader, so it never needs to be named in config.

        # Parse amplify.jsonc once; both the Web config and the file update
        # below derive from it, so the cloud app and the file never disagree.
        config_writer = AmplifyConfigWriter(config_path)
        existing_config = config_writer.read()
        backend_config = existing_config.get('backend')
        configured_deploy = existing_config.get('deploy')
        # The block is sent to CreateApp below, with any missing build
        # settings filled in (framework.complete_build_config). Reject a
        # block with the wrong shape now, before any IAM role exists.
        validate_deploy_block(configured_deploy, config_path)

        # Send the existing deploy block, with any missing build settings
        # filled in from detection. Otherwise (no file, or no
        # deploy block) send the detected config -- it is what gets written as
        # the file's deploy block. A backend with no deploy block was refused
        # above.
        if configured_deploy is not None:
            web_config = complete_build_config(
                configured_deploy,
                filter_dir,
                static_site=git_source is None,
            )
        else:
            web_config = build_config
        if web_config is not None and root_directory is not None:
            web_config = {**web_config, 'root_directory': root_directory}

        # Create IAM roles then create the app. create_iam_roles deletes the
        # roles it made if it fails part-way itself (Ctrl-C during its
        # propagation wait included); this block deletes them when a later
        # step fails, such as CreateApp, after they were returned.
        state = self._state
        state.name = name
        role_arns = None
        try:
            role_arns = create_iam_roles(
                self._session,
                name,
                region_name=parsed_globals.region,
                account_id=account_id,
                parsed_globals=parsed_globals,
                tags=tags,
            )
            state.role_names = [r['role_name'] for r in role_arns]
            try:
                state.app_requested = True
                created = api.create_app(
                    name,
                    role_arns,
                    git_source=git_source,
                    build_config=web_config,
                    owner=git_owner,
                    role_permissions_mode=permission_mode,
                    backend_config=backend_request(backend_config),
                    production_branch=production_branch,
                    tags=tags,
                )
                state.app_created = True
            except GitConnectionError as e:
                # Reached when a pre-check above could not run. Word the
                # guidance for the failure CreateApp reported, the same
                # way the pre-checks and app edit do.
                raise git_access_error(
                    api,
                    git_source,
                    e,
                    owner=git_owner,
                    ci_mode=ci_mode,
                    owner_from_flag=git_owner_flag is not None,
                ) from e
        except BaseException:
            if role_arns is not None:
                for role_info in role_arns:
                    try:
                        delete_iam_role_for_env(
                            self._session,
                            role_info['role_name'],
                            region_name=parsed_globals.region,
                            parsed_globals=parsed_globals,
                        )
                    except Exception as delete_error:
                        # Best-effort: the failure being raised is the one
                        # to show, so this one is said here and carried in
                        # the report instead of raised.
                        state.left_roles.append(role_info['role_name'])
                        warn_role_left_behind(
                            role_info['role_name'],
                            delete_error,
                        )
            raise

        # Write the config file before attempting npm install, so the
        # config is persisted regardless of install outcome. Reuses the writer
        # built above for the initial read, so the file is opened through one
        # instance.
        env_config = default_env_config()
        # Track which of the two paths ran so the success summary can name
        # what actually happened to the file. Re-running `init` in a
        # directory that already has one updates it in place, and reporting
        # that as "created" would imply the previous contents were replaced.
        config_created = not exists(config_path)
        config_before = None if config_created else _file_bytes(config_path)
        try:
            if config_created:
                data = {'name': name, 'env': env_config}
                if build_config is not None:
                    data['deploy'] = build_config
                config_writer.write(data)
            else:
                # Refresh only the name, in place, to preserve the user's
                # comments and layout. `env` is deliberately not rewritten on
                # an existing file: it is seeded only for a brand-new config
                # above, and re-adding it here would strip comments and could
                # clobber the user's environment edits.
                config_writer.update_name(name)
                if build_config is not None:
                    config_writer.update_build(build_config)
        except OSError as e:
            # The app exists by now: say so (see _CreateState) instead of
            # surfacing a bare OSError.
            raise AmplifyError(
                f'Could not write {config_path}: {e.strerror or e}.'
            ) from e
        state.config_written = True

        # Best effort, silent, never raises.
        remove_vercel_deploy_button(detect_dir)

        # The framework adapters build into .amplify/ next to amplify.jsonc,
        # and a framework's own .gitignore (create-next-app's, say) does not
        # list it, so a `git add -A` after a local build would commit the
        # whole bundle. Ignore it when the app builds there. web_config is
        # exactly what CreateApp got: the file's deploy block with its gaps
        # filled in, or the detected block just written to the file.
        # A Nitro server's .amplify is inside the folder its framework's
        # build writes, which that framework's own .gitignore lists.
        gitignore_summary = ''
        if builds_to_amplify_directory(web_config):
            gitignore_summary = _gitignore_build_output(config_path)

        # Next.js, Nuxt, Astro and SvelteKit need an adapter package before
        # the build writes .amplify (their output_directory), and Remix,
        # TanStack Start, SolidStart and Analog the Node.js adapter. Offer to
        # install it, and fall back to printing all the steps whenever we
        # don't: declined, or headless without --yes, or the install itself
        # failed. Setting the adapter in the framework config, or creating
        # Remix's server.mjs, is always left to the user -- that edits their
        # project's code, which this command does not do.
        # A build that writes anywhere else needs no adapter: a static app
        # (framework.static_output_directory) deploys the folder its
        # framework writes.
        # getattr for the same reason --git-owner uses it above: a caller
        # that builds parsed_args itself, without this flag, keeps working.
        adapter_summary = ''
        if builds_with_adapter(web_config):
            adapter_summary = self._setup_adapter(
                framework_name,
                detect_dir,
                getattr(parsed_args, 'yes', False),
                framework_version,
            )
        # pnpm refuses to run a dependency's install script unless the
        # project allows it, and fails the install rather than warning, so a
        # pnpm app cannot deploy until it does. Not an adapter concern --
        # a framework with no adapter needs it just the same --
        # so it is added outside the adapter branch above. It comes before
        # the adapter steps: pnpm 11+ writes the adapter to package.json and
        # the lock file and then fails its install on a blocked build script,
        # so the install step only works once this one is done.
        # No app_dir: pnpm reads allowBuilds from the pnpm-workspace.yaml
        # that defines the workspace root, which sits beside the lock file
        # at the upload root, not inside the --filter subdirectory.
        pnpm_step = pnpm_allow_builds_step(framework_name)
        if pnpm_step:
            adapter_summary = f'\n{pnpm_step}{adapter_summary}'
        # React Router's server rendering cannot be deployed yet: say so
        # before the first deploy publishes pages that return 404. A build
        # that writes an adapter's output was set up some other way.
        if not builds_with_adapter(web_config):
            server_notice = server_rendering_notice(framework_name, detect_dir)
            if server_notice:
                sys.stderr.write(server_notice)

        # Print success summary.
        # An existing file says "updated" only when this run changed it.
        if config_created:
            config_action = 'created'
        elif _file_bytes(config_path) != config_before:
            config_action = 'updated'
        else:
            config_action = 'unchanged'
        git_summary = ''
        if git_source is not None:
            # Says where an automatically chosen branch came from, since
            # --git-branch was not passed.
            branch_note = {
                True: " (the repository's default branch)",
                False: (
                    " (the repository's default branch couldn't be read; "
                    "change it with 'aws amplifygen3 app edit --git-branch')"
                ),
            }.get(branch_found, '')
            git_summary = (
                f"\nGit repository:\n"
                f"    {git_source}\n"
                f"    Production branch: {production_branch}{branch_note}\n"
            )
        # A static site has no build, so it deploys a folder of its files;
        # every other app deploys source.
        static_site = (
            build_config is None
            and web_config is None
            and is_static_site(detect_dir)
        )
        if static_site:
            sys.stderr.write(static_site_notice(detect_dir))
            preview_deploy = prebuilt_deploy_command(detect_dir)
            production_deploy = prebuilt_deploy_command(
                detect_dir, 'production'
            )
        else:
            preview_deploy = 'aws amplifygen3 deploy'
            production_deploy = 'aws amplifygen3 deploy -e production'
        if self._structured:
            # The --output document: what was created and where its
            # config file is. CreateApp returns only AppArn.
            self._document = {
                'AppName': name,
                **strip_response_metadata(created or {}),
                'Environments': ['preview', 'production'],
                'ConfigFile': config_path,
                'ConfigFileStatus': config_action,
            }
            if git_source is not None:
                self._document['GitRepository'] = git_source
                self._document['ProductionBranch'] = production_branch
        sys.stdout.write(
            f"\n{CHECK_MARK} App '{name}' created successfully.\n"
            f"\nConfiguration file {config_action}:\n"
            f"    {config_path}\n"
            f"{gitignore_summary}"
            f"\nWebsite URL will be created after the first deployment.\n"
            f"\nEnvironments created:\n"
            f"  - preview  (default)\n"
            f"  - production\n"
            f"{git_summary}"
            f"{adapter_summary}"
            '\n'
            + next_steps_text(
                [
                    NextStep('Deploy to preview', preview_deploy),
                    NextStep('Deploy to production', production_deploy),
                    NextStep(
                        'Change app settings (build commands, WAF)',
                        'aws amplifygen3 app edit',
                    ),
                ]
            )
            + f"\n{agent_skill_tip('    ')}"
        )
        return 0
