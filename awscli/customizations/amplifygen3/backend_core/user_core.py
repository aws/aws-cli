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
"""Shared ``user`` command flows for ``backend user`` and ``local backend user``.

The target-agnostic half of every ``user`` leaf -- its arguments, checks,
calls to :class:`amplifygen3.backend_core.auth_admin_core.AuthAdminClient` and output.
A leaf here is completed by subclassing it with a ``TARGET``, a
:class:`UserTarget`: the cloud one (:mod:`amplifygen3.backend.user`)
addresses a branch and signs with the caller's AWS credentials, the local one
(:mod:`amplifygen3.local.user`) the local stack.

Unlike :mod:`amplifygen3.backend_core.db_commands_core`, whose local leaves keep the local
``Output``, both targets here are ``AmplifyBaseCommand`` leaves on purpose:
the local twin gives the same arguments apart from its target's, the same
``--output json`` documents and the same exit codes as the cloud one.

There is no command to grant an app role. An app keeps its roles in its own
tables, and the user's auth ``role`` never reaches SQL (only ``sub``,
``email`` and ``email_verified`` do), so a row level security policy cannot
read it. ``get --email ... --query Id --output text`` gives the id to insert
with ``db query`` (``local db query`` locally).
"""

import sys
from collections import OrderedDict

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.backend_core.auth_admin_core import (
    MAX_SEARCH_VALUE_LENGTH,
)
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
    SelectionCancelled,
    ValidationError,
)
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    build_yes_flag_argument,
)
from awscli.customizations.amplifygen3.output import (
    UPDATED_HEADER,
    data_lines,
    updated_time,
    wants_structured_output,
    write_table,
)
from awscli.customizations.amplifygen3.prompts import (
    confirm_deletion,
    is_headless,
    pick_required_option,
    prompt_for_required_option,
    select,
)
from awscli.customizations.amplifygen3.var.prompts import secret_prompt

__all__ = [
    'UserCreate',
    'UserDelete',
    'UserEdit',
    'UserGet',
    'UserList',
    'UserTarget',
    'user_subcommands',
]

# Users per list-users request, from 1 to MAX_PAGE_SIZE.
DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 100

# The user fields the commands show, wire name -> output name. The auth
# server sends no password or session data in a user.
_USER_FIELDS = (
    ('id', 'Id'),
    ('email', 'Email'),
    ('name', 'Name'),
    ('emailVerified', 'EmailVerified'),
    ('role', 'Role'),
    ('banned', 'Banned'),
    ('banReason', 'BanReason'),
    ('banExpires', 'BanExpires'),
    ('createdAt', 'CreatedAt'),
    ('updatedAt', 'UpdatedAt'),
)


class UserTarget:
    """Where a ``user`` leaf's backend is: the part each target defines.

    ``command`` is the group's command line, for help and next steps, and
    ``where`` names the backend in a description (``"the local stack"``).
    """

    command = None
    where = None

    def arg_table(self):
        """The arguments that pick the backend (a fresh dict per call)."""
        raise NotImplementedError('arg_table')

    def describe(self, parsed_args):
        """The backend, named for the delete prompt, with no call made."""
        return self.where

    def connect(self, command, parsed_args, parsed_globals):
        """``(AuthAdminClient, label)``: the client and the backend's name."""
        raise NotImplementedError('connect')


def user_view(user):
    """The output form of a wire ``user``: PascalCase, known fields only."""
    return {out: user[wire] for wire, out in _USER_FIELDS if wire in user}


def _email_status(verified):
    """The human word for ``EmailVerified``, in ``list`` and ``get`` alike."""
    return 'verified' if verified else 'unverified'


def _user_selector_args(verb, target):
    """``--id`` and ``--email``: the user ``verb`` acts on, one of them required."""
    return {
        'id': CustomArgument(
            name='id',
            required=False,
            help_text=(
                f'Id of the user to {verb}, from ``{target.command} list``.'
            ),
        ),
        'email': CustomArgument(
            name='email',
            required=False,
            help_text=(
                f'Email of the user to {verb}, matched case-insensitively. '
                'Pass --id or --email, not both. With neither, the command '
                'lists the users to pick from; in CI (CI=true) you must '
                'pass one.'
            ),
        ),
    }


def _selected_user(parsed_args):
    """``('id', value)``, ``('email', value)``, or ``None`` to pick the user.

    ``None`` only when neither flag was passed and the session can prompt
    (:func:`_pick_user` then asks). Both flags, or neither in a headless
    session, are refused before any call.
    """
    user_id, email = parsed_args.id, parsed_args.email
    if user_id and email:
        raise ValidationError('Pass exactly one of --id or --email.')
    if user_id:
        return ('id', user_id)
    if email:
        return ('email', email)
    if is_headless():
        raise ValidationError('Pass exactly one of --id or --email.')
    return None


def _pick_user(client, label, verb):
    """The user to ``verb``, picked from ``label``'s users.

    One ``list-users`` call, of the most users a page holds. A backend with
    more users than that is not listed: the user types the email instead.
    """
    users, total = client.list_users(limit=MAX_PAGE_SIZE, offset=0)
    if not users:
        raise AmplifyResourceNotFoundError(
            f'No sign-in users in {label} to {verb}.'
        )
    if total > len(users):
        email = prompt_for_required_option(
            '--email',
            f'the email of the user to {verb} ({label} has {total} users)',
            example='rosie@example.com',
        )
        return client.find_user_by_email(email)
    rows = OrderedDict(
        (f"{user.get('email') or '(no email)'} ({user.get('id', '')})", user)
        for user in users
    )
    return pick_required_option(f'Select the sign-in user to {verb}:', rows)


def _picked_selector(user):
    """The selector naming a picked ``user``: its email, else its id."""
    if user.get('email'):
        return ('email', user['email'])
    return ('id', user['id'])


def _email_verified_arg():
    return CustomArgument(
        name='email-verified',
        action='store_true',
        required=False,
        help_text='Mark the email verified.',
    )


def _lookup(client, selector):
    kind, value = selector
    if kind == 'id':
        return client.get_user(value)
    return client.find_user_by_email(value)


class _UserLeaf(AmplifyBaseCommand):
    """A ``user`` leaf; a subclass names its ``TARGET``.

    The subclass's help and its group summary are its
    ``DESCRIPTION_TEMPLATE`` and ``SUMMARY_TEMPLATE`` with ``{where}`` the
    target's backend.
    """

    TARGET = None
    DESCRIPTION_TEMPLATE = None
    SUMMARY_TEMPLATE = None

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if cls.TARGET is not None:
            where = cls.TARGET.where
            cls.DESCRIPTION = cls.DESCRIPTION_TEMPLATE.format(where=where)
            cls.SUMMARY = cls.SUMMARY_TEMPLATE.format(where=where)

    def _read_password(self, flag=''):
        """The password: a hidden prompt, or standard input when piped.

        Never an argument, so it stays out of shell history and process
        lists, as ``var set --secret`` reads a secret. ``flag`` is the option
        that makes this leaf read it, for the CI hint.
        """
        try:
            password = secret_prompt(
                'password',
                pipe_command=(f'{self.TARGET.command} {self.NAME} ...{flag}'),
            )
        except EOFError:
            raise ValidationError('Aborted; no password provided.')
        if not password:
            raise ValidationError(
                'A password is required: type it at the prompt, or pipe it '
                'on stdin.'
            )
        return password

    def _report(self, verb, user, where, parsed_globals):
        """The user as JSON, or one line: ``verb`` it ``where``."""
        if wants_structured_output(parsed_globals):
            self._display_structured(user_view(user), parsed_globals)
            return
        sys.stdout.write(
            f"{CHECK_MARK} {verb} sign-in user {user.get('email') or ''} "
            f"({user.get('id', '')}) {where}\n"
        )


class UserList(_UserLeaf):
    NAME = 'list'
    SUMMARY_TEMPLATE = 'List the sign-in users of {where}.'
    DESCRIPTION_TEMPLATE = (
        'List the sign-in users of {where}: id, email, whether the email is '
        'verified, last update time and name, sorted by email. --email or '
        '--name lists only the users whose email or name contains the text, '
        'case-insensitively.'
    )

    def _build_arg_table(self):
        arg_table = self.TARGET.arg_table()
        arg_table['email'] = CustomArgument(
            name='email',
            required=False,
            help_text='List only users whose email contains this text.',
        )
        arg_table['name'] = CustomArgument(
            name='name',
            required=False,
            help_text='List only users whose name contains this text.',
        )
        arg_table['max-results'] = CustomArgument(
            name='max-results',
            cli_type_name='integer',
            required=False,
            help_text=(
                f'Number of users to fetch per request, from 1 to '
                f'{MAX_PAGE_SIZE}. All matching users are listed either way.'
            ),
        )
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        search = _list_search(parsed_args)
        page_size = _page_size(parsed_args.max_results)
        client, label = self.TARGET.connect(self, parsed_args, parsed_globals)
        field, value = search or (None, None)
        users, total = client.list_all_users(
            page_size=page_size,
            search_field=field,
            search_value=value,
            search_operator='contains' if search else None,
        )
        items = [user_view(user) for user in users]
        if wants_structured_output(parsed_globals):
            self._display_structured(
                {'Items': items, 'Total': total},
                parsed_globals,
            )
            return 0
        _print_users(self.TARGET, label, items, search)
        return 0


def _list_search(parsed_args):
    """``(field, value)`` of ``--email`` or ``--name``, else ``None``."""
    email, name = parsed_args.email, parsed_args.name
    if email and name:
        raise ValidationError('Pass --email or --name, not both.')
    field, value = ('email', email) if email else ('name', name)
    if not value:
        return None
    if len(value) > MAX_SEARCH_VALUE_LENGTH:
        raise ValidationError(
            f'--{field} is longer than {MAX_SEARCH_VALUE_LENGTH} characters.'
        )
    return field, value


def _page_size(max_results):
    if max_results is None:
        return DEFAULT_PAGE_SIZE
    try:
        size = int(max_results)
    except (TypeError, ValueError):
        raise ValidationError('--max-results must be an integer.')
    if not 1 <= size <= MAX_PAGE_SIZE:
        raise ValidationError(
            f'--max-results must be between 1 and {MAX_PAGE_SIZE}.'
        )
    return size


def _print_users(target, label, items, search):
    """The human ``list``: one line per user."""
    out = sys.stdout
    matching = f" with {search[0]} containing '{search[1]}'" if search else ''
    if not items:
        out.write(f'No sign-in users{matching} in {label}.\n')
        return
    out.write(f'Sign-in users{matching} in {label} ({len(items)}):\n')
    write_table(
        out,
        ('ID', 'EMAIL', 'EMAIL STATUS', UPDATED_HEADER, 'NAME', 'NOTE'),
        [
            (
                item.get('Id', ''),
                item.get('Email') or '',
                _email_status(item.get('EmailVerified')),
                format_timestamp(updated_time(item)),
                item.get('Name') or '',
                '[banned]' if item.get('Banned') else '',
            )
            for item in items
        ],
        indent='  ',
    )
    # No Next section, as no other list command has one, and an
    # `--email <email>` step does not run as pasted.


class UserGet(_UserLeaf):
    NAME = 'get'
    SUMMARY_TEMPLATE = 'Show one sign-in user, by id or email.'
    DESCRIPTION_TEMPLATE = (
        'Show one sign-in user of {where}, by --id or --email: id, email and '
        'its verification, name, role, whether the user is banned, and '
        'creation and update times. ``--query Id --output text`` prints only '
        'the id, for a script. With neither --id nor --email, the command '
        'lists the users to pick from; in CI (CI=true) you must pass one.'
    )

    def _build_arg_table(self):
        arg_table = self.TARGET.arg_table()
        arg_table.update(_user_selector_args('show', self.TARGET))
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        selector = _selected_user(parsed_args)
        client, label = self.TARGET.connect(self, parsed_args, parsed_globals)
        if selector is None:
            user = _pick_user(client, label, 'show')
        else:
            user = _lookup(client, selector)
        view = user_view(user)
        if wants_structured_output(parsed_globals):
            self._display_structured(view, parsed_globals)
            return 0
        # The human view words the email state as the list does, says
        # Banned as yes or no instead of a Python bool, and leaves out
        # BanReason; the JSON above keeps every field as it is.
        shown = {}
        for key, value in view.items():
            if key == 'BanReason':
                continue
            if key == 'EmailVerified':
                shown['EmailStatus'] = _email_status(value)
            elif key == 'Banned':
                shown[key] = 'yes' if value else 'no'
            elif key in ('CreatedAt', 'UpdatedAt', 'BanExpires'):
                shown[key] = format_timestamp(value)
            else:
                shown[key] = value
        sys.stdout.write('\n'.join(data_lines(shown)) + '\n')
        return 0


class UserDelete(_UserLeaf):
    NAME = 'delete'
    SUMMARY_TEMPLATE = 'Delete a sign-in user, by id or email.'
    DESCRIPTION_TEMPLATE = (
        'Delete a sign-in user of {where}, by --id or --email, after asking '
        "for confirmation. The user's sessions and sign-in accounts are "
        'deleted with it, and the deletion cannot be undone. Rows in your own '
        'tables that refer to the user are not touched.\n'
        '\n'
        'The command asks y/N before deleting. Pass --yes to skip the prompt; '
        'it is required in a headless session such as CI (CI=true), where '
        'there is no prompt to answer. With neither --id nor --email, the '
        'command lists the users to pick from; in CI you must pass one.'
    )

    def _build_arg_table(self):
        arg_table = self.TARGET.arg_table()
        arg_table.update(_user_selector_args('delete', self.TARGET))
        arg_table['yes'] = build_yes_flag_argument('user')
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        selector = _selected_user(parsed_args)
        client = label = user = None
        if selector is None:
            # Picking the user needs the user list, so only this path calls
            # the backend before the confirmation.
            client, label = self.TARGET.connect(
                self,
                parsed_args,
                parsed_globals,
            )
            user = _pick_user(client, label, 'delete')
            selector = _picked_selector(user)
        # Confirm before any wire call, like ``branch delete`` and
        # ``publishable-key revoke``: a declined or headless run sends
        # nothing and needs no credentials.
        if not confirm_deletion(
            f"Delete the sign-in user with {selector[0]} '{selector[1]}' "
            f'from {self.TARGET.describe(parsed_args)}? Their sessions and '
            'sign-in accounts are deleted too. This action cannot be undone.',
            skip=parsed_args.yes,
        ):
            self._render_declined(selector, parsed_globals)
            return 0
        if client is None:
            client, label = self.TARGET.connect(
                self,
                parsed_args,
                parsed_globals,
            )
        if user is None:
            user = _lookup(client, selector)
        client.remove_user(user['id'])
        if wants_structured_output(parsed_globals):
            self._display_structured(
                {
                    'Id': user['id'],
                    'Email': user.get('email'),
                    'deleted': True,
                },
                parsed_globals,
            )
            return 0
        self._report('Deleted', user, f'from {label}', parsed_globals)
        return 0

    def _render_declined(self, selector, parsed_globals):
        """The declined output; a structured caller still gets one JSON document."""
        message = (
            f"The user with {selector[0]} '{selector[1]}' was not deleted."
        )
        if wants_structured_output(parsed_globals):
            key = 'Id' if selector[0] == 'id' else 'Email'
            self._display_structured(
                {key: selector[1], 'deleted': False, 'message': message},
                parsed_globals,
            )
            return
        sys.stdout.write(message + '\n')


class UserCreate(_UserLeaf):
    NAME = 'create'
    SUMMARY_TEMPLATE = 'Create a sign-in user with a password.'
    DESCRIPTION_TEMPLATE = (
        'Create a sign-in user of {where} with an email and a password, as '
        'signing up does, without sending a verification email. The password '
        'is read from a hidden prompt, or from standard input when piped; it '
        "must meet the backend's password policy. --email-verified marks "
        'the email verified, so the user can sign in where verification is '
        'required.'
    )

    def _build_arg_table(self):
        arg_table = self.TARGET.arg_table()
        arg_table['email'] = CustomArgument(
            name='email',
            required=False,
            help_text=(
                'Email of the new user. It must not be taken. If omitted, '
                'the command prompts for it; in CI (CI=true) you must pass '
                'it.'
            ),
        )
        # Not required at the argparse layer so _execute can prompt;
        # flagged for the docs so the help shows [required].
        arg_table['email']._DOCUMENT_AS_REQUIRED = True
        arg_table['name'] = CustomArgument(
            name='name',
            required=False,
            help_text=(
                'Display name of the new user (default: the part of the '
                'email before the @).'
            ),
        )
        arg_table['email-verified'] = _email_verified_arg()
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        email = parsed_args.email
        if email is None:
            email = prompt_for_required_option(
                '--email',
                'the email of the new user',
                example='rosie@example.com',
            )
        email = email.strip()
        if not email:
            raise ValidationError('--email must not be blank.')
        name = parsed_args.name or email.split('@', 1)[0] or email
        password = self._read_password()
        client, label = self.TARGET.connect(self, parsed_args, parsed_globals)
        user = client.create_user(
            email=email,
            password=password,
            name=name,
            email_verified=parsed_args.email_verified,
        )
        self._report('Created', user, f'in {label}', parsed_globals)
        return 0


class UserEdit(_UserLeaf):
    NAME = 'edit'
    SUMMARY_TEMPLATE = "Change a sign-in user's name, email or password."
    DESCRIPTION_TEMPLATE = (
        'Change a sign-in user of {where}, by --id or --email: its name, '
        'its email (--new-email), whether the email is verified, or its '
        'password. A new email is unverified unless --email-verified is also '
        'passed. --password reads the new password from a hidden prompt, or '
        'from standard input when piped, and is set first; the user stays '
        'signed in where it already is.\n'
        '\n'
        'With none of --name, --new-email, --email-verified or --password, '
        'the command shows the user\'s current settings and asks which to '
        'change, and with neither --id nor --email it lists the users to '
        'pick from; in CI (CI=true) it fails instead.'
    )

    def _build_arg_table(self):
        arg_table = self.TARGET.arg_table()
        arg_table.update(_user_selector_args('change', self.TARGET))
        arg_table['name'] = CustomArgument(
            name='name',
            required=False,
            help_text='New display name.',
        )
        arg_table['new-email'] = CustomArgument(
            name='new-email',
            required=False,
            help_text=(
                'New email. No other user may have it. It is unverified '
                'unless --email-verified is also passed.'
            ),
        )
        arg_table['email-verified'] = _email_verified_arg()
        arg_table['password'] = CustomArgument(
            name='password',
            action='store_true',
            required=False,
            help_text=(
                'Set a new password, read from a hidden prompt or from '
                'standard input.'
            ),
        )
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        selector = _selected_user(parsed_args)
        data = _edit_data(parsed_args)
        requested = bool(data) or parsed_args.password
        if not requested and is_headless():
            raise ValidationError(
                'No changes requested. Pass --name, --new-email, '
                '--email-verified or --password.'
            )
        client = label = user = None
        if selector is None or not requested:
            # The pickers show what the backend holds, so this path calls it
            # before it asks anything.
            client, label = self.TARGET.connect(
                self,
                parsed_args,
                parsed_globals,
            )
            if selector is None:
                user = _pick_user(client, label, 'change')
                selector = ('id', user['id'])
            if not requested:
                if user is None:
                    user = _lookup(client, selector)
                if not self._pick_changes(user, parsed_args):
                    sys.stdout.write('No changes.\n')
                    return 0
                data = _edit_data(parsed_args)
        password = (
            self._read_password(' --password')
            if parsed_args.password
            else None
        )
        if client is None:
            client, label = self.TARGET.connect(
                self,
                parsed_args,
                parsed_globals,
            )
        kind, value = selector
        # By id, update-user and set-user-password answer 404 for an unknown
        # id themselves; the lookup is for an email, or for the report.
        if user is None and not (kind == 'id' and data):
            user = _lookup(client, selector)
        user_id = value if user is None else user['id']
        # The password first: the backend's policy refuses it most often, and
        # then nothing else has changed.
        if password is not None:
            client.set_user_password(user_id, password)
        if data:
            user = client.update_user(user_id, data)
        self._report('Updated', user, f'in {label}', parsed_globals)
        return 0

    def _pick_changes(self, user, parsed_args):
        """Ask which of ``user``'s settings to change; ``True`` if any.

        The interactive flow when no change flag was passed: a multi-select
        of the settings with their current values (the same menu the
        ``edit`` commands of the other groups use), then the new value of
        each one picked. The answers are set on ``parsed_args`` as the flags
        would set them, so the rest of :meth:`_execute` cannot tell the two
        apart. A blank answer leaves that setting unchanged, and picking
        nothing (or cancelling) is no change at all.
        """
        verified = 'verified' if user.get('emailVerified') else 'unverified'
        rows = OrderedDict(
            (
                (f"--name: {user.get('name') or '(not set)'}", 'name'),
                (
                    f"--new-email: {user.get('email') or '(not set)'}",
                    'new-email',
                ),
                (f'--email-verified: {verified}', 'email-verified'),
                ('--password: (hidden)', 'password'),
            )
        )
        try:
            chosen = select(
                f"Select what to change for {user.get('email') or user['id']}:",
                list(rows),
                multi=True,
            )
        except SelectionCancelled:
            return False
        fields = [field for row, field in rows.items() if row in chosen]
        changed = False
        if 'name' in fields:
            name = _prompt_text('New value for --name')
            if name:
                parsed_args.name = name
                changed = True
        if 'new-email' in fields:
            new_email = _prompt_text('New value for --new-email')
            if new_email:
                parsed_args.new_email = new_email
                changed = True
        if 'email-verified' in fields:
            parsed_args.email_verified = True
            changed = True
        if 'password' in fields:
            parsed_args.password = True
            changed = True
        return changed


def _prompt_text(label):
    """One typed line, stripped; blank on EOF. The prompt goes to stderr so
    stdout keeps only the command's result."""
    sys.stderr.write(f'{label}: ')
    sys.stderr.flush()
    try:
        return input().strip()
    except EOFError:
        return ''


def _edit_data(parsed_args):
    """``update-user`` data from ``edit``'s flags; a blank value is refused.

    A new email is unverified unless ``--email-verified`` says otherwise:
    whoever owned the old address has not shown they own the new one.
    """
    data = {}
    if parsed_args.name is not None:
        if not parsed_args.name.strip():
            raise ValidationError('--name must not be blank.')
        data['name'] = parsed_args.name
    if parsed_args.new_email is not None:
        if not parsed_args.new_email.strip():
            raise ValidationError('--new-email must not be blank.')
        data['email'] = parsed_args.new_email.strip()
        data['emailVerified'] = bool(parsed_args.email_verified)
    elif parsed_args.email_verified:
        data['emailVerified'] = True
    return data


def user_subcommands(*leaves):
    """A ``user`` group's ``SUBCOMMANDS``, sorted by verb as ``env`` lists its
    own."""
    return [
        {'name': leaf.NAME, 'command_class': leaf, 'summary': leaf.SUMMARY}
        for leaf in sorted(leaves, key=lambda leaf: leaf.NAME)
    ]
