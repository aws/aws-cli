# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import os
import webbrowser

import botocore
from awscrt.crypto import EC, ECType
from botocore.configprovider import ConfiguredEndpointProvider
from botocore.exceptions import ProfileNotFound
from botocore.utils import (
    JSONFileCache,
    LoginCredentialsLoader,
    get_login_token_cache_directory,
)

from awscli.compat import compat_input
from awscli.customizations.agenttoolkit.hint import (
    maybe_prompt_agent_toolkit,
)
from awscli.customizations.commands import BasicCommand
from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.login.utils import (
    CrossDeviceLoginTokenFetcher,
    LoginType,
    SameDeviceLoginTokenFetcher,
    decode_id_token_payload,
)
from awscli.customizations.prompts import yes_no_choice
from awscli.customizations.sso.utils import (
    REDIRECT_PORT_ARG,
    AuthCodeFetcher,
    OpenBrowserHandler,
    PrintOnlyHandler,
    open_browser_with_original_ld_path,
    validate_redirect_port,
)
from awscli.customizations.utils import load_all_regions, uni_print
from awscli.utils import is_stdin_a_tty

DEFAULT_REGION_FOR_PROMPT = 'us-east-1'


class LoginCommand(BasicCommand):
    NAME = 'login'
    DESCRIPTION = (
        'Login for local development using AWS Management Console '
        'credentials. Each time the ``login`` command is called, the '
        'CLI will acquire temporary credentials and a refresh token '
        'that correspond to your selected console session. '
        'The CLI refreshes temporary credentials on demand rather '
        'than in a background service: whenever an AWS CLI or SDK '
        'command uses the profile and fewer than 5 minutes remain before '
        'the cached credentials expire (or after they expire while the '
        'refresh token is still valid, up to the session duration), it '
        'exchanges the refresh token for new credentials and updates the '
        'cache.\n\n'
        'To trigger a credential refresh directly, run any command using '
        'the profile (such as '
        '``aws configure export-credentials --profile <name>`` or '
        '``aws sts get-caller-identity``). Once the refresh token '
        'expires or the session reaches its maximum duration, run '
        '``aws login`` again.\n\n'
        'You can override the directory where the CLI will store the '
        'temporary credentials with the ``AWS_LOGIN_CACHE_DIRECTORY`` '
        'environment variable.'
    )
    EXAMPLES = BasicCommand.FROM_FILE()
    ARG_TABLE = [
        {
            'name': 'remote',
            'action': 'store_true',
            'default': False,
            'help_text': (
                'Disables the local callback server and redirect-based auth '
                'flow. Instead displays the URL and prompts you to paste the '
                'authorization code that is displayed after logging in. This is '
                'intended when running the CLI on remote hosts via SSH '
                'where a local browser is not available.'
            ),
        },
        REDIRECT_PORT_ARG,
    ]
    # Sent as the OIDC prompt parameter on the authorize request.
    AUTHORIZE_PROMPT = None

    def __init__(
        self,
        session,
        token_loader=None,
        config_file_writer=None,
    ):
        super().__init__(session)

        # Records if we had to prompt the user for a region,
        # which we'll save to the profile when we do
        self._prompted_for_region = False

        if token_loader is None:
            token_cache = JSONFileCache(get_login_token_cache_directory())
            token_loader = LoginCredentialsLoader(token_cache)
        self._token_loader = token_loader

        if config_file_writer is None:
            config_file_writer = ConfigFileWriter()
        self._config_file_writer = config_file_writer

    def _run_main(self, parsed_args, parsed_globals):
        validate_redirect_port(parsed_args.redirect_port)
        region = self._resolve_region(parsed_globals)
        profile_name = self.resolve_profile_name()
        sign_in_type = self.resolve_sign_in_type(parsed_args)

        # If the profile specified via --profile doesn't already exist
        # add it to the session so the client creation still succeeds.
        # If the login is successful we'll save the profile at the end.
        is_new_profile = profile_name not in self._session.available_profiles
        if is_new_profile:
            self._session._profile_map[profile_name] = {}

        # Abort if the profile is already configured with a different style
        # of credentials, since they'd still have precedence over login
        self.ensure_profile_does_not_have_existing_credentials(profile_name)

        config = botocore.config.Config(
            region_name=region,
            signature_version=botocore.UNSIGNED,
        )
        client = self._session.create_client(
            'signin',
            config=config,
            endpoint_url=parsed_globals.endpoint_url,
            verify=parsed_globals.verify_ssl,
        )

        private_key = EC.new_generate(ECType.P_256)

        if sign_in_type is LoginType.SAME_DEVICE:
            token_fetcher = SameDeviceLoginTokenFetcher(
                client=client,
                auth_code_fetcher=AuthCodeFetcher(
                    redirect_port=parsed_args.redirect_port,
                ),
                on_pending_authorization=OpenBrowserHandler(
                    open_browser=open_browser_with_original_ld_path
                ),
                private_key=private_key,
                prompt=self.AUTHORIZE_PROMPT,
            )
        else:  # Cross-Device
            token_fetcher = CrossDeviceLoginTokenFetcher(
                client=client,
                on_pending_authorization=PrintOnlyHandler(),
                private_key=private_key,
                prompt=self.AUTHORIZE_PROMPT,
            )

        # Execute the browser flow, and the initial call to the token endpoint
        access_token, session_id = token_fetcher.fetch_token()

        if not self.accept_change_to_existing_profile_if_needed(
            profile_name, session_id
        ):
            return

        # Record where we signed in. Refresh tokens are regional, so the
        # refresh has to go back to the same region rather than whatever
        # region is configured when it runs. An endpoint override supplies
        # the host instead, so the region no longer says where the request
        # went and we leave it out for the refresh to resolve itself.
        if not self._resolve_endpoint_override(parsed_globals):
            access_token['signInRegion'] = region

        # Cache the access token to disk
        self._token_loader.save_token(session_id, access_token)

        # Update the specified profile with the session (and region if not set)
        profile_region = self._resolve_profile_region(
            profile_name, region, access_token
        )
        self._update_profile_with_login_session(
            profile_name, session_id, profile_region
        )

        uni_print(
            f'\nUpdated profile {profile_name} to use {session_id} credentials.\n'
        )
        if profile_name != 'default':
            uni_print(
                f'Use "--profile {profile_name}" to use the new credentials, '
                f'such as "aws sts get-caller-identity --profile {profile_name}"\n'
            )

        # Only nudge on first-time setup (a newly created profile), not on
        # routine re-auth of an existing profile.
        if is_new_profile:
            maybe_prompt_agent_toolkit(
                self._session, parsed_globals, region=region
            )

    def accept_change_to_existing_profile_if_needed(
        self, profile_name, new_session_id
    ):
        config = self._session.full_config['profiles'].get(profile_name, {})

        if 'login_session' not in config:
            return True

        existing_session_id = config['login_session']

        if existing_session_id == new_session_id:
            return True

        return yes_no_choice(
            f'\nProfile {profile_name} is already configured to use session '
            f'{existing_session_id}. Do you want to overwrite it to use '
            f'{new_session_id} instead? (y/n): '
        )

    def ensure_profile_does_not_have_existing_credentials(self, profile_name):
        """
        Raises an error if the specified profile is already
        configured with a different style of credentials.
        """
        config = self._session.full_config['profiles'].get(profile_name, {})
        existing_credentials_style = None

        if 'web_identity_token_file' in config:
            existing_credentials_style = 'Web Identity'
        elif 'sso_role_name' in config or 'sso_account_id' in config:
            existing_credentials_style = 'SSO'
        elif 'aws_access_key_id' in config:
            existing_credentials_style = 'Access Key'
        elif 'role_arn' in config:
            existing_credentials_style = 'Assume Role'
        elif 'credential_process' in config:
            existing_credentials_style = 'Credential Process'

        if existing_credentials_style:
            raise ConfigurationError(
                f'Profile \'{profile_name}\' is already configured '
                f'with {existing_credentials_style} credentials.\n\n'
                f'You may run \'aws {self.NAME} --profile new-profile-name\' '
                f'to create a new profile with the specified name. Otherwise '
                f'you must first manually remove the existing credentials '
                f'from \'{profile_name}\'.\n'
            )

        return False

    @staticmethod
    def resolve_sign_in_type(parsed_args):
        if parsed_args.remote:
            return LoginType.CROSS_DEVICE

        return LoginType.SAME_DEVICE

    def resolve_profile_name(self):
        profile = self._session.profile
        return profile if profile is not None else 'default'

    def _resolve_endpoint_override(self, parsed_globals):
        if parsed_globals.endpoint_url:
            return parsed_globals.endpoint_url
        if self._session.get_config_variable(
            'ignore_configured_endpoint_urls'
        ):
            return None
        return ConfiguredEndpointProvider(
            full_config=self._session.full_config,
            scoped_config=self._session.get_scoped_config(),
            client_name='signin',
        ).provide()

    def _resolve_region(self, parsed_globals):
        if parsed_globals.region:
            return parsed_globals.region
        try:
            if self._session.get_config_variable('region'):
                return self._session.get_config_variable('region')
        except ProfileNotFound:
            pass

        return self._prompt_for_region()

    def _prompt_for_region(self):
        from awscli.customizations.configure.sso import (
            PTKPrompt,
            RequiredInputValidator,
        )

        prompter = PTKPrompt()
        self._prompted_for_region = True
        uni_print(
            'No AWS region has been configured. '
            'The AWS region is the geographic location of your AWS resources.\n\n'
            'If you have used AWS before and already have resources in your '
            'account, specify which region they were created in. '
            'If you have not created resources in your account before, you '
            'can pick the region closest to you: '
            'https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-regions.html.\n\n'
            'You are able to change the region in the CLI at any time with '
            'the command "aws configure set region NEW_REGION".\n'
        )
        new_region = prompter.get_value(
            DEFAULT_REGION_FOR_PROMPT,
            'AWS Region',
            completions=list(load_all_regions()),
            validator=RequiredInputValidator(DEFAULT_REGION_FOR_PROMPT),
        )

        return new_region if new_region else DEFAULT_REGION_FOR_PROMPT

    def _resolve_profile_region(self, profile_name, region, access_token):
        home_region = self._get_home_region(access_token)
        if self._prompted_for_region:
            # The customer picked this before we knew the home region.
            if self._should_use_home_region(profile_name, region, home_region):
                return home_region
            return region

        existing_region = self._get_profile_region(profile_name)
        if existing_region:
            if self._should_use_home_region(
                profile_name, existing_region, home_region
            ):
                return home_region
            return None

        # The region came from --region or the environment. Ask instead of
        # saving it, since the region used to sign in isn't necessarily the
        # one the customer wants as the profile's default. The home region
        # is the better default, as regional services only work there.
        if not is_stdin_a_tty():
            # Passing --region is how a login runs without a terminal, so
            # leave the region unset rather than prompting where no one can
            # answer. The sign-in has already succeeded either way.
            return None
        try:
            return self._prompt_for_profile_region(
                profile_name, home_region or region
            )
        except (KeyboardInterrupt, EOFError):
            return None

    def _get_profile_region(self, profile_name):
        profile = self._session.full_config['profiles'].get(profile_name, {})
        return profile.get('region')

    @staticmethod
    def _get_home_region(access_token):
        # Sign-In only includes this for accounts that have a home region.
        return decode_id_token_payload(access_token['idToken']).get(
            'aws_home_region'
        )

    def _should_use_home_region(self, profile_name, region, home_region):
        if not home_region or home_region == region:
            return False
        if not is_stdin_a_tty():
            return False
        try:
            if not yes_no_choice(
                f'\nProfile {profile_name} is configured for region '
                f'{region}, but the home region for this account is '
                f'{home_region}. Regional services outside the home region '
                f'are denied. Do you want to set the region to '
                f'{home_region}? (y/n): '
            ):
                return False
        except (KeyboardInterrupt, EOFError):
            return False
        self._print_home_region_set(home_region)
        return True

    @staticmethod
    def _print_home_region_set(home_region):
        uni_print(
            f'\nSet region to {home_region}, '
            'the home region for this account.\n'
        )

    def _prompt_for_profile_region(self, profile_name, default_region):
        from awscli.customizations.configure.sso import (
            PTKPrompt,
            RequiredInputValidator,
        )

        uni_print(f'\nNo region is set for profile {profile_name}.\n')
        new_region = PTKPrompt().get_value(
            default_region,
            'AWS Region',
            completions=list(load_all_regions()),
            validator=RequiredInputValidator(default_region),
        )
        return new_region if new_region else default_region

    def _update_profile_with_login_session(
        self, profile_name, session_id, region
    ):
        config_filename = os.path.expanduser(
            self._session.get_config_variable('config_file')
        )

        section_name = (
            'default'
            if profile_name == 'default'
            else f'profile {profile_name}'
        )

        new_values = {
            '__section__': section_name,
            'login_session': session_id,
        }

        if region:
            new_values['region'] = region

        self._config_file_writer.update_config(new_values, config_filename)
