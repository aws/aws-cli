# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""aws configure migrate-to-credential-daemon."""

import dataclasses
import sys

from awscli.customizations.commands import BasicCommand
from awscli.customizations.configure.credential_daemon_migrate import (
    KeysMigrate,
)
from awscli.customizations.credential_daemon.keys.profile_keys import (
    CONFIG_FILE,
    CREDENTIALS_FILE,
)
from awscli.customizations.credential_daemon.messages import (
    MIGRATE_NOTHING_MOVED,
    MigrateErrorCode,
    migrate_error,
    print_preview_notice,
)
from awscli.customizations.credential_daemon.migrate import eligibility
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.exceptions import (
    ConfigurationError,
    ParamValidationError,
)
from awscli.customizations.prompts import multiselect_choice
from awscli.customizations.utils import uni_print


class ConfigureMigrateCredentialsCommand(BasicCommand):
    NAME = 'migrate-to-credential-daemon'
    DESCRIPTION = BasicCommand.FROM_FILE(
        'configure', 'migrate-to-credential-daemon', '_description.rst'
    )
    SYNOPSIS = (
        'aws configure migrate-to-credential-daemon '
        '[--profile profile-name | --all] [--yes]'
    )
    EXAMPLES = BasicCommand.FROM_FILE(
        'configure', 'migrate-to-credential-daemon', '_examples.rst'
    )
    ARG_TABLE = [
        {
            'name': 'all',
            'action': 'store_true',
            'help_text': (
                'Move every profile that has access keys in the files, '
                'without the list to pick from.'
            ),
        },
        {
            'name': 'yes',
            'action': 'store_true',
            'help_text': (
                'Move the keys and remove the plaintext copy without asking '
                'first. Required when the command runs without a terminal. '
                'Name the profiles with --profile or --all: --yes never '
                'opens the list to pick from.'
            ),
        },
    ]

    def __init__(self, session, keys=None):
        super().__init__(session)
        self._keys = keys

    def _run_main(self, parsed_args, parsed_globals):
        keys = self._keys or KeysMigrate(self._session)
        profile = parsed_globals.profile
        if profile is not None and parsed_args.all:
            raise ParamValidationError(
                migrate_error(MigrateErrorCode.PROFILE_AND_ALL)
            )
        if profile is not None:
            return self._move_one(keys, profile, parsed_args.yes)
        if parsed_args.all:
            return self._move_all(keys, parsed_args.yes, pick=False)
        if parsed_args.yes or not keys.in_terminal():
            # With no profile named, a terminal opens the list to pick
            # from; anything else exits 252 and changes nothing. For
            # example, aws configure migrate-to-credential-daemon --yes in cron
            # says "Name the profiles to move: add --profile NAME or
            # --all." A script removes plaintext keys only for profiles
            # it names, and --yes skips only the question, never the
            # list. AWS_PROFILE doesn't name a profile here.
            raise ParamValidationError(
                migrate_error(MigrateErrorCode.NO_PROFILE_NAMED)
            )
        return self._move_all(keys, yes=False, pick=True)

    def _move_one(self, keys, profile, yes):
        plan = keys.plan((profile,))
        keys.print_plan(plan)
        (row,) = plan.rows
        if row.done is not None:
            text = keys.done_text(row.done)
            if row.done.fails:
                raise ConfigurationError(text)
            uni_print(f'{text}\n')
            for note in row.done.notes:
                uni_print(f'{lines.note_line(*note)}\n', sys.stderr)
            return 0
        if not keys.confirm(plan, yes):
            uni_print(f'{MIGRATE_NOTHING_MOVED}\n')
            return 0
        return keys.run(plan)

    def _move_all(self, keys, yes, pick):
        # Every profile in the files: the config file's in its order, then
        # those only in the credentials file, as aws configure
        # list-profiles lists them.
        plan = keys.plan(self._session.available_profiles, named=False)
        if not plan.moves and all(done.quiet for done in plan.done):
            uni_print(
                lines.migrate_nothing_to_move_line(
                    self._session.get_config_variable(CONFIG_FILE),
                    self._session.get_config_variable(CREDENTIALS_FILE),
                )
                + '\n'
            )
            return 0
        picked = pick and bool(plan.moves)
        if plan.moves:
            # Once for the run, before the list and every other line.
            print_preview_notice()
            if picked:
                plan = self._pick(plan)
        keys.one_per_name(plan)
        keys.print_not_moved(plan)
        if not plan.moves:
            if picked:
                # Every profile in the list was unchecked.
                uni_print(f'{MIGRATE_NOTHING_MOVED}\n')
            return eligibility.exit_for(plan.done, [])
        keys.print_plan(plan, preview=False)
        if not keys.confirm(plan, yes):
            uni_print(f'{MIGRATE_NOTHING_MOVED}\n')
            # A profile that needs fixing still fails the run, as it does
            # when the customer goes on: a later answer can't fix it.
            return eligibility.exit_for(plan.done, [])
        return keys.run_all(plan)

    def _pick(self, plan):
        # The list shows only the profiles that would move, all checked;
        # the rest print their reason after it. A profile left unchecked
        # isn't part of the run and gets no line. For example, with ci,
        # ci2 and legacy listed, unchecking legacy moves ci and ci2 and
        # says nothing about legacy. The list opens even for one profile,
        # so a run with no flags always works the same way.
        moves = plan.moves
        names = [row.profile for row in moves]
        try:
            checked = multiselect_choice(
                lines.MIGRATE_PICKER_MESSAGE,
                moves,
                display_format=lambda row: lines.migrate_picker_row(
                    row.profile, _where(row), names
                ),
            )
        except EOFError:
            # Input that ends while the list is open, such as a terminal
            # that closes, stops the command as Ctrl-C does (exit 130),
            # before anything is stored.
            raise KeyboardInterrupt from None
        chosen = {id(row) for row in checked}
        rows = [
            row for row in plan.rows if row.move is None or id(row) in chosen
        ]
        return dataclasses.replace(plan, rows=rows)


def _where(row):
    # Where the pair the CLI uses for the profile is, such as
    # ~/.aws/credentials [ci].
    used = row.facts.used_pair
    return lines.keys_where(row.facts.files[used.file], used.section)
