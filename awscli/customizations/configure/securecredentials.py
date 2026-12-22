# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""aws configure secure-credentials."""

import dataclasses
import sys

from awscli.customizations.commands import BasicCommand
from awscli.customizations.configure.credential_daemon_secure_credentials import (
    KeysSecureCredentials,
)
from awscli.customizations.credential_daemon.keys.profile_keys import (
    CONFIG_FILE,
    CREDENTIALS_FILE,
)
from awscli.customizations.credential_daemon.messages import (
    SECURE_NOTHING_MOVED,
    SecureErrorCode,
    print_preview_notice,
    secure_error,
)
from awscli.customizations.credential_daemon.secure_credentials import (
    eligibility,
)
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.ask import ask_or_stop
from awscli.customizations.exceptions import (
    ConfigurationError,
    ParamValidationError,
)
from awscli.customizations.prompts import multiselect_choice
from awscli.customizations.utils import uni_print


class ConfigureSecureCredentialsCommand(BasicCommand):
    NAME = 'secure-credentials'
    DESCRIPTION = BasicCommand.FROM_FILE('configure', NAME, '_description.rst')
    SYNOPSIS = f'aws configure {NAME} [--profile profile-name | --all] [--yes]'
    EXAMPLES = BasicCommand.FROM_FILE('configure', NAME, '_examples.rst')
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

    def __init__(self, session, keys=None, picker=None):
        super().__init__(session)
        self._keys = keys
        self._picker = picker or multiselect_choice

    def _run_main(self, parsed_args, parsed_globals):
        keys = self._keys or KeysSecureCredentials(self._session)
        profile = parsed_globals.profile
        if profile is not None and parsed_args.all:
            raise ParamValidationError(
                secure_error(SecureErrorCode.PROFILE_AND_ALL)
            )
        if profile is not None:
            return self._move_one(keys, profile, parsed_args.yes)
        if parsed_args.all:
            return self._move_all(keys, parsed_args.yes, pick=False)
        if parsed_args.yes or not keys.in_terminal():
            # A script removes plaintext keys only for profiles it names
            # (AWS_PROFILE doesn't): --yes skips the question, never the list.
            raise ParamValidationError(
                secure_error(SecureErrorCode.NO_PROFILE_NAMED)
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
                uni_print(f'{lines.keys_note(*note)}\n', sys.stderr)
            return 0
        if not keys.confirm(plan, yes):
            uni_print(f'{SECURE_NOTHING_MOVED}\n')
            return 0
        return keys.run(plan)

    def _move_all(self, keys, yes, pick):
        # In the order aws configure list-profiles lists them.
        plan = keys.plan(self._session.available_profiles, named=False)
        if plan.daemon_down is not None:
            # The profiles the files alone decided still get their line.
            keys.print_not_moved(plan)
            raise plan.daemon_down
        if not plan.moves and all(done.quiet for done in plan.done):
            uni_print(
                lines.secure_nothing_to_move_line(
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
            # Every profile in the list was unchecked, or the run printed
            # only Not moved lines.
            if picked or any(done.fails for done in plan.done):
                uni_print(f'{SECURE_NOTHING_MOVED}\n')
            return eligibility.exit_for(plan.done, [])
        # With the list, the warnings came before it.
        keys.print_plan(plan, notice=False, warning=not picked)
        if not keys.confirm(plan, yes):
            uni_print(f'{SECURE_NOTHING_MOVED}\n')
            # A profile that needs fixing still fails the run, as it does
            # when the customer goes on: a later answer can't fix it.
            return eligibility.exit_for(plan.done, [])
        return keys.run_all(plan)

    def _pick(self, plan):
        # Only the profiles that would move are listed; an unchecked one
        # isn't part of the run and gets no line.
        moves = plan.moves
        names = [row.profile for row in moves]
        # Read before choosing, on the list's stream. A list left with
        # Ctrl-C has shown them too.
        uni_print(lines.secure_warning(len(moves)) + '\n')
        sys.stdout.flush()
        # Input that ends while the list is open stops the command, before
        # anything is stored.
        checked = ask_or_stop(
            self._picker,
            lines.secure_picker_message(len(moves)),
            moves,
            display_format=lambda row: lines.secure_picker_row(
                row.profile,
                eligibility.where(row.facts, row.facts.used_pair),
                names,
            ),
        )
        chosen = {id(row) for row in checked}
        rows = [
            row for row in plan.rows if row.move is None or id(row) in chosen
        ]
        return dataclasses.replace(plan, rows=rows)
