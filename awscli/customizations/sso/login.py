# Copyright 2019 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
import os
import sys

from botocore.useragent import register_feature_id

from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.customizations.credential_daemon.storage.values import (
    Section,
    SectionKind,
    Storage,
)
from awscli.customizations.sso.resolve import resolve_start_url
from awscli.customizations.sso.storage_flow import SSOStorageFlow
from awscli.customizations.sso.utils import (
    LOGIN_ARGS,
    BaseSSOCommand,
    PrintOnlyHandler,
    do_sso_login,
    validate_redirect_port,
)
from awscli.customizations.utils import uni_print


class LoginCommand(BaseSSOCommand):
    NAME = 'login'
    DESCRIPTION = (
        'Retrieves and caches an AWS IAM Identity Center access token to '
        'exchange for AWS credentials. To login, the requested profile must '
        'have first been setup using ``aws configure sso``. Each time the '
        '``login`` command is called, a new SSO access token will be '
        'retrieved. Please note that only one login session can be active for '
        'a given SSO Session and creating multiple profiles does not allow for'
        ' multiple users to be authenticated against the same SSO Session.'
    )
    ARG_TABLE = LOGIN_ARGS + [
        {
            'name': 'sso-session',
            'help_text': (
                'An explicit SSO session to use to login. By default, this '
                'command will login using the SSO session configured as part '
                'of the requested profile and generally does not require this '
                'argument to be set.'
            ),
        },
    ]

    def __init__(self, session, storage_flow=None):
        super().__init__(session)
        self._storage_flow = storage_flow

    def _run_main(self, parsed_args, parsed_globals):
        validate_redirect_port(parsed_args.redirect_port)
        sso_config = self._get_sso_config(sso_session=parsed_args.sso_session)
        start_url = sso_config['sso_start_url']
        configured_region = sso_config.get('sso_region')
        resolved_url, region = self._resolve(
            parsed_globals, start_url, configured_region
        )

        on_pending_authorization = None
        if parsed_args.no_browser:
            on_pending_authorization = PrintOnlyHandler()
        # Where the sign-in goes is decided after upstream's own checks
        # and the start URL's resolution, and before anything is asked or
        # opened. A profile in no group the credential daemon signs in
        # signs in with files as before (choice None).
        flow = self._flow()
        choice = flow.choose(
            self._session.get_config_variable('profile'),
            sso_session=parsed_args.sso_session,
            redirect_port=parsed_args.redirect_port,
            use_device_code=parsed_args.use_device_code,
        )
        writes = None if choice is None else flow.plan(choice)
        if choice is not None and choice.storage is Storage.DAEMON:
            # The credential daemon gets the resolved URL and region: it
            # doesn't follow a vanity URL's redirect. The credential's name
            # stays the group's.
            flow.sign_in(
                choice,
                resolved_url,
                region,
                on_pending_authorization=on_pending_authorization,
                use_device_code=parsed_args.use_device_code,
                redirect_port=parsed_args.redirect_port,
            )
        else:
            self._sign_in(
                sso_config,
                parsed_args,
                parsed_globals,
                resolved_url,
                region,
                on_pending_authorization,
            )
        exit_code = 0
        region_changed = configured_region != region
        if choice is None:
            if region_changed:
                self._write_sso_region(sso_config, region)
        else:
            if region_changed:
                # In the same write as the sign-in's own, so a write that
                # fails changes nothing, and under the header botocore
                # reads, as theirs are: for a legacy profile in [default],
                # [default], not a new [profile default] that hides it.
                writes.also.append(
                    (
                        self._sso_region_section(sso_config),
                        {'sso_region': region},
                    )
                )
            exit_code = flow.finish(choice, writes)
            region_changed = region_changed and not writes.failed
        self._after_sign_in(region_changed, region, start_url)
        if choice is not None:
            self._print_summary(flow, choice, writes)
        return exit_code

    def _flow(self):
        if self._storage_flow is None:
            self._storage_flow = SSOStorageFlow(self._session)
        return self._storage_flow

    def _print_summary(self, flow, choice, writes):
        out, err = flow.summary_lines(choice, writes)
        for line in out:
            uni_print(f'{line}\n')
        for line in err:
            uni_print(f'{line}\n', sys.stderr)

    def _resolve(self, parsed_globals, start_url, configured_region):
        """The start URL to sign in at and its SSO region, as
        ``(resolved_url, region)``."""
        verify = parsed_globals.verify_ssl
        if verify is None:
            verify = self._session.get_config_variable('ca_bundle')
        resolved_url, region = resolve_start_url(
            start_url,
            session=self._session,
            configured_region=configured_region,
            timeout=parsed_globals.connect_timeout,
            verify=verify,
        )

        if resolved_url != start_url:
            register_feature_id('SSO_LOGIN_VANITY_URL')
        return resolved_url, region

    def _sign_in(
        self,
        sso_config,
        parsed_args,
        parsed_globals,
        resolved_url,
        region,
        on_pending_authorization,
    ):
        """Sign in and cache the SSO access token."""
        start_url = sso_config['sso_start_url']
        do_sso_login(
            session=self._session,
            parsed_globals=parsed_globals,
            sso_region=region,
            start_url=start_url,
            resolved_start_url=resolved_url,
            on_pending_authorization=on_pending_authorization,
            force_refresh=True,
            session_name=sso_config.get('session_name'),
            registration_scopes=sso_config.get('registration_scopes'),
            use_device_code=parsed_args.use_device_code,
            redirect_port=parsed_args.redirect_port,
        )

    def _after_sign_in(self, region_changed, region, start_url):
        """Say the SSO region changed, if it did, and that the sign-in
        worked."""
        # Only rewrite sso_region after successful login.
        if region_changed:
            uni_print(f'SSO region updated to {region}\n')

        success_msg = 'Successfully logged into Start URL: %s\n'
        uni_print(success_msg % start_url)

    def _write_sso_region(self, sso_config, new_region):
        session_name = sso_config.get('session_name')
        config_path = os.path.expanduser(
            self._session.get_config_variable('config_file')
        )
        writer = ConfigFileWriter()
        if session_name:
            section = f'sso-session {session_name}'
        else:
            profile = self._session.get_config_variable('profile') or 'default'
            section = f'profile {profile}'
        writer.update_config(
            {'__section__': section, 'sso_region': new_region},
            config_path,
        )

    def _sso_region_section(self, sso_config):
        session_name = sso_config.get('session_name')
        if session_name:
            return Section(SectionKind.SSO_SESSION, session_name)
        profile = self._session.get_config_variable('profile') or 'default'
        return Section(SectionKind.PROFILE, profile)
