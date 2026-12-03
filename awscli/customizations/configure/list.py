# Copyright 2016 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import sys

from botocore.credential_daemon.config import CREDENTIAL_DAEMON_KEY
from botocore.credentials import CredentialDaemonProvider
from botocore.exceptions import BotoCoreError

from awscli.customizations.commands import BasicCommand

from . import NOT_SET, ConfigValue

# The TYPE column's width. A profile that sets credential_daemon gets a
# column as wide as 'credential-daemon' (17 characters), so its rows line
# up. Every other profile prints as before, upstream's own longer types,
# such as shared-credentials-file, included.
TYPE_WIDTH = 16


class ConfigureListCommand(BasicCommand):
    NAME = 'list'
    DESCRIPTION = (
        'Lists the profile, access key, secret key, and region configuration '
        'information used for the specified profile. For each configuration '
        'item, it shows the value, where the configuration value '
        'was retrieved, and the configuration variable name.\n'
        '\n'
        'For example, '
        'if you provide the AWS region in an environment variable, this '
        'command shows you the name of the region you\'ve configured, '
        'that this value came from an environment '
        'variable, and the name of the environment '
        'variable.\n'
        '\n'
        'For temporary credential methods such as roles and IAM Identity '
        'Center, this command displays the temporarily cached access key and '
        'secret access key is displayed.\n'
    )
    SYNOPSIS = 'aws configure list [--profile profile-name]'
    EXAMPLES = (
        'To show your current configuration values::\n'
        '\n'
        '  $ aws configure list\n'
        '  NAME       : VALUE                    : TYPE             : LOCATION\n'
        '  profile    : <not set>                : None             : None\n'
        '  access_key : ****************ABCD     : config_file      : ~/.aws/config\n'
        '  secret_key : ****************ABCD     : config_file      : ~/.aws/config\n'
        '  region     : us-west-2                : env              : AWS_DEFAULT_REGION\n'
        '\n'
    )

    def __init__(self, session, stream=None):
        super().__init__(session)
        if stream is None:
            stream = sys.stdout
        self._stream = stream

    def _run_main(self, args, parsed_globals):
        type_width = self._type_width()
        self._display_config_value(
            ConfigValue('VALUE', 'TYPE', 'LOCATION'), 'NAME', type_width
        )

        if parsed_globals and parsed_globals.profile is not None:
            profile = ConfigValue(self._session.profile, 'manual', '--profile')
        else:
            profile = self._lookup_config('profile')
        self._display_config_value(profile, 'profile', type_width)

        access_key, secret_key = self._lookup_credentials()
        self._display_config_value(access_key, 'access_key', type_width)
        self._display_config_value(secret_key, 'secret_key', type_width)

        region = self._lookup_region()
        self._display_config_value(region, 'region', type_width)
        return 0

    def _type_width(self):
        """The TYPE column's width, from the profile's config."""
        # Read before anything prints, so each row still prints once looked
        # up and a prompt in the credential lookup, such as for an MFA code,
        # comes after the header and the profile row. A profile that sets
        # credential_daemon gets the wider column even when its credentials
        # come from elsewhere, such as AWS_ACCESS_KEY_ID for the default
        # profile: its rows still line up. A config that can't be read gets
        # the usual width here; the lookups below then fail with its error,
        # after the header, as before.
        try:
            profile_name = self._session.profile
            profiles = self._session.full_config.get('profiles', {})
        except BotoCoreError:
            return TYPE_WIDTH
        profile = profiles.get(profile_name or 'default', {})
        if CREDENTIAL_DAEMON_KEY in profile:
            return len(CredentialDaemonProvider.METHOD)
        return TYPE_WIDTH

    def _display_config_value(
        self, config_value, config_name, type_width=TYPE_WIDTH
    ):
        self._stream.write(
            f'{config_name:<10} : '
            f'{config_value.value:<24} : '
            f'{str(config_value.config_type):<{type_width}} : '
            f'{str(config_value.config_variable)}\n'
        )

    def _lookup_credentials(self):
        # First try it with _lookup_config.  It's possible
        # that we don't find credentials this way (for example,
        # if we're using an IAM role).
        access_key = self._lookup_config('access_key')
        if access_key.value is not NOT_SET:
            secret_key = self._lookup_config('secret_key')
            access_key.mask_value()
            secret_key.mask_value()
            return access_key, secret_key
        else:
            # Otherwise we can try to use get_credentials().
            # This includes a few more lookup locations
            # (IAM roles, some of the legacy configs, etc.)
            credentials = self._session.get_credentials()
            if credentials is None:
                no_config = ConfigValue(NOT_SET, None, None)
                return no_config, no_config
            else:
                # For the ConfigValue, we don't track down the
                # config_variable because that info is not
                # visible from botocore.credentials.  I think
                # the credentials.method is sufficient to show
                # where the credentials are coming from.
                access_key = ConfigValue(
                    credentials.access_key, credentials.method, ''
                )
                secret_key = ConfigValue(
                    credentials.secret_key, credentials.method, ''
                )
                access_key.mask_value()
                secret_key.mask_value()
                return access_key, secret_key

    def _lookup_region(self):
        region = self._lookup_in_env_and_config('region')
        if region:
            return region
        region = self._session.get_config_variable('region')
        if region:
            # This makes the assumption that the only other possible place to
            # retrieve region in the CLI is via IMDS. If we add more region
            # providers in the future this will have to be updated.
            #
            # TODO: Currently credentials use the value iam-role, but the
            # region will return imds as region is not included in iam-role.
            # Ideally both imds and credentials should return the same source
            # value back if they both came from IMDS.
            return ConfigValue(region, 'imds', '')
        else:
            return ConfigValue(NOT_SET, None, None)

    def _lookup_in_env_and_config(self, name):
        # First try to look up the variable in the env.
        value = self._session.get_config_variable(name, methods=('env',))
        if value is not None:
            return ConfigValue(
                value, 'env', self._session.session_var_map[name][1]
            )
        # Then try to look up the variable in the config file.
        value = self._session.get_config_variable(name, methods=('config',))
        if value is not None:
            return ConfigValue(
                value,
                'config-file',
                self._session.get_config_variable('config_file'),
            )

    def _lookup_config(self, name):
        val = self._lookup_in_env_and_config(name)
        if val:
            return val
        else:
            return ConfigValue(NOT_SET, None, None)
