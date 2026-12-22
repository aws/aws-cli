# Copyright 2015 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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

import errno
import os
import sys

from awscli.customizations.codedeploy.utils import (
    keep_given_filename,
    validate_instance,
    validate_region,
    validate_s3_location,
)
from awscli.customizations.commands import BasicCommand
from awscli.localfs import get_localfs


class Install(BasicCommand):
    NAME = 'install'

    DESCRIPTION = (
        'Configures and installs the AWS CodeDeploy Agent on the on-premises '
        'instance.'
    )

    ARG_TABLE = [
        {
            'name': 'config-file',
            'synopsis': '--config-file <path>',
            'required': True,
            'help_text': (
                'Required. The path to the on-premises instance configuration '
                'file.'
            ),
        },
        {
            'name': 'override-config',
            'action': 'store_true',
            'default': False,
            'help_text': (
                'Optional. Overrides the on-premises instance configuration '
                'file.'
            ),
        },
        {
            'name': 'agent-installer',
            'synopsis': '--agent-installer <s3-location>',
            'required': False,
            'help_text': (
                'Optional. The AWS CodeDeploy Agent installer file.'
            ),
        },
    ]

    def _run_main(self, parsed_args, parsed_globals):
        params = parsed_args
        params.session = self._session
        validate_region(params, parsed_globals)
        validate_instance(params)
        params.system.validate_administrator()
        self._validate_override_config(params)
        self._validate_agent_installer(params)

        try:
            self._create_config(params)
            self._install_agent(params)
        except Exception as e:
            sys.stdout.flush()
            sys.stderr.write(
                'ERROR\n'
                f'{e}\n'
                'Install the AWS CodeDeploy Agent on the on-premises instance '
                'by following the instructions in "Configure Existing '
                'On-Premises Instances by Using AWS CodeDeploy" in the AWS '
                'CodeDeploy User Guide.\n'
            )
            return 255
        return 0

    def _validate_override_config(self, params):
        if (
            get_localfs(self._session).is_file(params.system.CONFIG_PATH)
            and not params.override_config
        ):
            raise RuntimeError(
                'The on-premises instance configuration file already exists. '
                'Specify --override-config to update the existing on-premises '
                'instance configuration file.'
            )

    def _validate_agent_installer(self, params):
        validate_s3_location(params, 'agent_installer')
        if 'bucket' not in params:
            params.bucket = f'aws-codedeploy-{params.region}'
        if 'key' not in params:
            params.key = f'latest/{params.system.INSTALLER}'
            params.installer = params.system.INSTALLER
        else:
            start = params.key.rfind('/') + 1
            params.installer = params.key[start:]

    def _create_config(self, params):
        sys.stdout.write(
            'Creating the on-premises instance configuration file... '
        )
        fs = get_localfs(self._session)
        try:
            fs.makedirs(params.system.CONFIG_DIR, exist_ok=False)
        except OSError as e:
            if e.errno != errno.EEXIST:
                raise e
        # On Windows the file is always replaced, even when it is already the
        # installed config, so it never keeps an ACL it had before.
        if (
            params.config_file != params.system.CONFIG_PATH
            or params.system.RECREATE_CONFIG_FILE
        ):
            # Read the contents first, since the source may be the file that
            # is about to be replaced.
            with keep_given_filename(params.config_file):
                contents = fs.read_bytes(params.config_file)
            if params.system.RECREATE_CONFIG_FILE:
                # LOCALFS-GAP: Windows creates the file with an explicit
                # DACL (systems._create_windows_file); open_write(secret=)
                # has no ACL-aware create, so this stays outside the layer.
                with os.fdopen(params.system.create_config_file(), 'wb') as f:
                    f.write(contents)
            else:
                # Truncate in place, created 0600, then chmod 0600 so an
                # existing file with a wider mode is narrowed too.
                with fs.open_write(
                    params.system.CONFIG_PATH,
                    binary=True,
                    atomic=False,
                    mode=0o600,
                ) as f:
                    fs.chmod(params.system.CONFIG_PATH, 0o600)
                    f.write(contents)
        sys.stdout.write('DONE\n')

    def _install_agent(self, params):
        sys.stdout.write('Installing the AWS CodeDeploy Agent... ')
        params.system.install(params)
        sys.stdout.write('DONE\n')
