# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""aws configure secure-credentials."""

import sys

from awscli.customizations.commands import BasicCommand
from awscli.customizations.configure.credential_daemon_secure_credentials import (
    KeysSecureCredentials,
)
from awscli.customizations.credential_daemon.messages import (
    SECURE_NOTHING_MOVED,
    SecureErrorCode,
    secure_error,
)
from awscli.customizations.credential_daemon.storage.lines import keys_note
from awscli.customizations.exceptions import (
    ConfigurationError,
    ParamValidationError,
)
from awscli.customizations.utils import uni_print


class ConfigureSecureCredentialsCommand(BasicCommand):
    NAME = 'secure-credentials'
    DESCRIPTION = BasicCommand.FROM_FILE('configure', NAME, '_description.rst')
    SYNOPSIS = f'aws configure {NAME} --profile profile-name [--yes]'
    EXAMPLES = BasicCommand.FROM_FILE('configure', NAME, '_examples.rst')
    ARG_TABLE = [
        {
            'name': 'yes',
            'action': 'store_true',
            'help_text': (
                'Move the keys and remove the plaintext copy without asking '
                'first. Required when the command runs without a terminal.'
            ),
        },
    ]

    def __init__(self, session, keys=None):
        super().__init__(session)
        self._keys = keys

    def _run_main(self, parsed_args, parsed_globals):
        profile = parsed_globals.profile
        if profile is None:
            # The profile is named with the CLI's own --profile, as for
            # every aws configure command; AWS_PROFILE doesn't choose it.
            # For example, aws configure secure-credentials
            # alone exits 252 with "Add --profile NAME to name the profile
            # to move." and changes nothing. Moving more than one profile, or
            # choosing them in a list, isn't supported yet, and a run
            # that guessed which profile to move could remove the wrong
            # plaintext keys.
            raise ParamValidationError(
                secure_error(SecureErrorCode.NO_PROFILE_NAMED)
            )
        keys = self._keys or KeysSecureCredentials(self._session)
        plan = keys.plan((profile,))
        keys.print_plan(plan)
        (row,) = plan.rows
        if row.done is not None:
            text = keys.done_text(row.done)
            if row.done.fails:
                raise ConfigurationError(text)
            uni_print(f'{text}\n')
            for note in row.done.notes:
                uni_print(f'{keys_note(*note)}\n', sys.stderr)
            return 0
        if not keys.confirm(plan, parsed_args.yes):
            uni_print(f'{SECURE_NOTHING_MOVED}\n')
            return 0
        return keys.run(plan)
