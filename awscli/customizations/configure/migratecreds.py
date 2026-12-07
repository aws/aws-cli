# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""aws configure migrate-to-credential-daemon."""

import sys

from awscli.customizations.commands import BasicCommand
from awscli.customizations.configure.credential_daemon_migrate import (
    KeysMigrate,
)
from awscli.customizations.credential_daemon.messages import (
    MIGRATE_NOTHING_MOVED,
    MigrateErrorCode,
    migrate_error,
)
from awscli.customizations.credential_daemon.storage.lines import note_line
from awscli.customizations.exceptions import (
    ConfigurationError,
    ParamValidationError,
)
from awscli.customizations.utils import uni_print


class ConfigureMigrateCredentialsCommand(BasicCommand):
    NAME = 'migrate-to-credential-daemon'
    DESCRIPTION = BasicCommand.FROM_FILE(
        'configure', 'migrate-to-credential-daemon', '_description.rst'
    )
    SYNOPSIS = (
        'aws configure migrate-to-credential-daemon '
        '--profile profile-name [--yes]'
    )
    EXAMPLES = BasicCommand.FROM_FILE(
        'configure', 'migrate-to-credential-daemon', '_examples.rst'
    )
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
            # For example, aws configure migrate-to-credential-daemon
            # alone exits 252 with "Add --profile NAME to name the profile
            # to move." and changes nothing. Moving more than one profile, or
            # choosing them in a list, isn't supported yet, and a run
            # that guessed which profile to move could remove the wrong
            # plaintext keys.
            raise ParamValidationError(
                migrate_error(MigrateErrorCode.NO_PROFILE_NAMED)
            )
        keys = self._keys or KeysMigrate(self._session)
        plan = keys.plan((profile,))
        keys.print_plan(plan)
        (row,) = plan.rows
        if row.done is not None:
            text = keys.done_text(row.done)
            if row.done.fails:
                raise ConfigurationError(text)
            uni_print(f'{text}\n')
            for note in row.done.notes:
                uni_print(f'{note_line(*note)}\n', sys.stderr)
            return 0
        if not keys.confirm(plan, parsed_args.yes):
            uni_print(f'{MIGRATE_NOTHING_MOVED}\n')
            return 0
        return keys.run(plan)
