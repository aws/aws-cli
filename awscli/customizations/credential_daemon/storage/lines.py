# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Every informational line about where credentials are stored: the
storage question, the notes before it, the lines after a sign-in or a
store, and the install hints. Errors are in ``messages``.

Each function takes the facts it needs and returns text; nothing here
reads files, the environment or a terminal, or prints. A fact that costs
a lookup is passed as a function, called only when the text depends on
it.
"""

import enum
from dataclasses import dataclass

from botocore.credential_daemon.config import DAEMON_SOCKET_ENV_VAR
from botocore.credential_daemon.text import (
    end_sentence,
    strip_control_characters,
)

from awscli.customizations.credential_daemon.messages import (
    CREDENTIAL_DAEMON,
    INSTALL_COMMAND,
    LINK_COMMAND,
    command_arg,
    join_names,
    quoted_names,
    sso_without_role_reason,
    uses_phrase,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    DAEMON,
    FILE,
    Kind,
    SectionKind,
    Source,
    Storage,
    normalize,
)

# How many names a list of profiles shows before "and N more".
_LISTED_NAMES = 3

_QUESTIONS = {
    Kind.SESSION: (
        f'The {CREDENTIAL_DAEMON} is installed on this machine. Store this '
        f'profile\'s session there instead of in ~/.aws?\n'
        f'Tools built on older AWS SDKs won\'t be able to use this profile '
        f'(see docs for a workaround). [Y/n] '
    ),
    Kind.STATIC_KEYS: (
        f'Store these keys in the {CREDENTIAL_DAEMON} instead of '
        '{credentials_file}?\n'
        f'Programs will get temporary credentials, so some things stop '
        f'working (IAM calls without MFA, long presigned URLs).\n'
        '{removal_line}'
        '{mfa_line}'
        f'Older AWS SDKs can\'t use this profile (see docs for a '
        f'workaround). [Y/n] '
    ),
}


@dataclass(frozen=True)
class SectionText:
    """How lines and errors name one kind of config section. Each field
    is a template over the section's name (``{name}``).

    ``where`` names the section in error messages, such as
    ``profile "dev"``. ``switch_command`` moves the section's next sign-in
    to the credential daemon, and ``file_command`` moves it to files.
    """

    where: str
    switch_command: str
    file_command: str


def _set_storage_command(value, option):
    return (
        f'aws configure set {CREDENTIAL_STORAGE} {value} --{option} {{name}}'
    )


# Every per-section text, by the kind of section that holds the answer, so
# a new kind of section adds its texts in one place.
SECTION_TEXTS = {
    SectionKind.PROFILE: SectionText(
        where='profile "{name}"',
        switch_command=_set_storage_command(DAEMON, 'profile'),
        file_command=_set_storage_command(FILE, 'profile'),
    ),
    SectionKind.SSO_SESSION: SectionText(
        where='sso-session "{name}"',
        switch_command=_set_storage_command(DAEMON, 'sso-session'),
        file_command=_set_storage_command(FILE, 'sso-session'),
    ),
}


def question(decision, credentials_file):
    """The storage question for ``decision``'s kind of credentials. The
    keys question names ``credentials_file`` (the setting as written, so
    ``~`` shows), says which keys in the files a yes removes
    (``decision.mode.replaces_file_keys``) and which other profiles use
    them through ``source_profile`` (``decision.mode.source_users``), and
    what an MFA device means when the keys would be stored with one
    (``decision.mode.mfa_device``).
    """
    kind = decision.mode.kind
    if kind is Kind.SSO:
        return _sso_question(decision)
    if kind is Kind.STATIC_KEYS:
        removal_line = ''
        if decision.mode.replaces_file_keys:
            # The one question says what a yes removes, so there's no
            # second prompt. For example, for keys in ~/.aws/credentials
            # [dev]:
            #   The keys for this profile in ~/.aws/credentials [dev] will
            #   be removed.
            removal_line = (
                'The keys for this profile in '
                f'{_shown(decision.mode.replaces_file_keys)} will be '
                'removed.\n'
            )
            if decision.mode.source_users:
                # Named after the removal, so the customer knows those
                # profiles keep working. For example:
                #   Profile 'admin' uses these keys through source_profile
                #   and will get them from the credential daemon too.
                removal_line += (
                    _source_users_line(decision.mode.source_users, will=True)
                    + '\n'
                )
        mfa_line = ''
        if decision.mode.mfa_device:
            # The credential daemon keeps the keys' MFA device and serves
            # only MFA sessions, so scripts using the profile stop working
            # until a person signs in.
            mfa_line = mfa_login_line('This profile has an MFA device', 'it')
        return _QUESTIONS[kind].format(
            credentials_file=_shown(credentials_file),
            removal_line=removal_line,
            mfa_line=mfa_line,
        )
    return _QUESTIONS[kind]


def mfa_login_line(subject, them):
    """``subject`` (``mfa_serial``), such as ``'ci' has an MFA device``,
    gets no credentials until ``aws configure mfa-login``, said of
    ``them``: the credential daemon serves only MFA sessions for keys with
    a device."""
    return (
        f'{subject} (mfa_serial), so programs using {them} get no '
        f'credentials until you run \'aws configure mfa-login\', and '
        f'again after each MFA session ends.\n'
    )


def listed_names(names):
    """The first three profile names, quoted, then ``and N more``."""
    names = list(names)
    shown = quoted_names(names[:_LISTED_NAMES])
    more = len(names) - _LISTED_NAMES
    if more > 0:
        return f'{shown} and {more} more'
    return shown


def _sso_question(decision):
    # The question is about the group; every profile on it follows.
    target = decision.target
    eligible = (
        target.session_profiles.eligible
        if target.session_profiles is not None
        else ()
    )
    profiles = f' (profiles: {listed_names(eligible)})' if eligible else ''
    them = {0: 'its profiles', 1: 'this profile'}.get(
        len(eligible), 'these profiles'
    )
    return (
        f'Store {_shown(target.group.label())}{profiles} in the '
        f'{CREDENTIAL_DAEMON} instead of in ~/.aws?\n'
        f"Tools built on older AWS SDKs won't be able to use {them} (see "
        'docs for a workaround). [Y/n] '
    )


def pointed_line(names):
    """The line after an SSO sign-in pointed ``names`` at the credential
    daemon, or None."""
    if not names:
        return None
    if len(names) == 1:
        who, gets = 'Profile', 'gets its'
    else:
        who, gets = 'Profiles', 'get their'
    return (
        f'{who} {listed_names(names)} now {gets} credentials from the '
        f'{CREDENTIAL_DAEMON}.'
    )


def redirect_port_files_note(port):
    """The note that a sign-in uses files because the credential daemon
    can't listen on ``port``."""
    return (
        f"Note: The {CREDENTIAL_DAEMON} can't listen on port {port}, so this "
        f'sign-in uses files. To store it in the {CREDENTIAL_DAEMON}, use a '
        'port from 1024 to 65535.'
    )


def ignored_storage_warning(target):
    """The warning that an SSO sign-in ignores the profile's own
    credential_storage, or None."""
    raw = target.ignored_profile_raw
    if raw is None or _same_value(raw, target.saved_raw):
        return None
    return (
        f"warning: {CREDENTIAL_STORAGE} in profile '{_shown(target.profile)}' "
        'is ignored by aws sso login, because the '
        f'profile uses {_shown(target.group.label())}.'
    )


def _same_value(raw, other):
    return (
        isinstance(raw, str)
        and isinstance(other, str)
        and normalize(raw) == normalize(other)
    )


def broken_signer_note(broken_signer):
    """The note that the signing profile's credential_daemon was not
    used, or None."""
    if broken_signer is None:
        return None
    profile, broken = broken_signer
    return (
        f"Note: profile '{_shown(profile)}' doesn't use this sign-in: "
        f'{end_sentence(_shown(broken.message))}'
    )


def discovery_note(note):
    """A socket discovery note (``sockets.socket_discovery_notes``), as
    printed."""
    return f'Note: {note}'


def unusable_note(error, named_socket):
    """Why an installed credential daemon can't be used, so this command
    keeps credentials in files. ``named_socket`` is
    AWS_CREDENTIAL_DAEMON_SOCKET when the failure is at the socket it
    names."""
    if named_socket is not None:
        # Nothing answers at the socket the customer set, such as
        # AWS_CREDENTIAL_DAEMON_SOCKET=/x/missing.sock: name it rather
        # than say the credential daemon isn't running.
        where = (
            f'{DAEMON_SOCKET_ENV_VAR} is '
            f'{strip_control_characters(named_socket)}, and the '
            f'{CREDENTIAL_DAEMON} can\'t be used there'
        )
    else:
        where = f'The {CREDENTIAL_DAEMON} can\'t be used'
    # The error may quote the daemon's own text.
    return (
        f'Note: {where}, so this command keeps credentials in files, in '
        f'plaintext: {strip_control_characters(str(error))}'
    )


def sso_without_role_note(target):
    """Why an SSO profile with no account and no role keeps its
    credentials in files."""
    reason = sso_without_role_reason(
        target.profile, target.sso_without_role_key
    )
    return f'Note: {reason} They\'re stored in ~/.aws.'


def storage_line(choice, in_terminal, socket_present):
    """The lines for a sign-in's or store's summary that say where the
    credentials are stored, or None.

    aws configure's keys get a line only when they went to the credential
    daemon. For a session in files there's a line ``in_terminal`` with a
    credential daemon socket here, running or not (``socket_present()``,
    called only when the line depends on it), or when the variable or the
    saved answer said daemon, so scripts and machines without the
    credential daemon see the output of an AWS CLI without credential
    daemon support. After a saved no it reminds the customer how to
    switch; under ``AWS_CREDENTIAL_STORAGE`` it doesn't, because an admin
    chose.
    """
    if choice.kind is Kind.STATIC_KEYS:
        if choice.storage is not Storage.DAEMON:
            return None
        return _keys_stored_line(
            f'Stored in the {CREDENTIAL_DAEMON}',
            choice.profile,
            choice.decision.mode.mfa_device,
        )
    if choice.storage is Storage.DAEMON:
        return f'Credentials are stored in the {CREDENTIAL_DAEMON}.'
    if choice.source in _FILES_NOTES:
        # Always when daemon was asked for and files were used.
        if _says_daemon(choice.target) or (in_terminal and socket_present()):
            return _FILES_NOTES[choice.source](choice.target)
        return None
    if not in_terminal or choice.source in (
        Source.DEFAULT,
        # The note before the sign-in already said where and why.
        Source.SSO_WITHOUT_ROLE,
        Source.NO_SESSION_PROFILES,
    ):
        return None
    plaintext = 'Credentials are stored in ~/.aws, in plaintext.'
    if choice.source is Source.NEW_ANSWER:
        return plaintext
    if not socket_present():
        return None
    if choice.source is Source.SAVED:
        return (
            'Credentials are stored in ~/.aws, in plaintext '
            f'({CREDENTIAL_STORAGE} = {FILE}).\n'
            f'To use the {CREDENTIAL_DAEMON} from the next sign-in: '
            f'{switch_command(choice.target)}'
        )
    return plaintext


def keys_stored_line(profile, device):
    """The lines after aws configure import stored ``profile``'s keys in
    the credential daemon, with MFA ``device`` (None for none). They name
    the profile, since one import stores many."""
    return _keys_stored_line(
        f"Stored the keys for profile '{_shown(profile)}' in the "
        f'{CREDENTIAL_DAEMON}',
        profile,
        device,
    )


def keys_replaced_line(profile, device):
    """The lines after aws configure replaced ``profile``'s keys in the
    credential daemon, stored with MFA ``device`` (None for none)."""
    return _keys_stored_line(
        f"Replaced the keys for profile '{_shown(profile)}' in the "
        f'{CREDENTIAL_DAEMON}',
        profile,
        device,
    )


def _keys_stored_line(start, profile, device):
    if not device:
        return f'{start}.'
    # Keys stored with a device serve nothing until an MFA session
    # starts, so the line names the command that starts one, ready to
    # paste, as switch_command does. For example, aws configure
    # --profile dev with
    #   mfa_serial = arn:aws:iam::111122223333:mfa/dev
    # ends with
    #   Stored in the credential daemon with MFA device
    #   arn:aws:iam::111122223333:mfa/dev.
    #   To start an MFA session: aws configure mfa-login --profile dev
    return (
        f'{start} with MFA device {_shown(device)}.\n'
        'To start an MFA session: aws configure mfa-login --profile '
        f'{command_arg(profile)}'
    )


def scopes_note(target):
    """Why a session with extra scopes signed in with files."""
    return (
        f'Signed in with files: {_shown(target.group.label())} sets '
        f"sso_registration_scopes, which the {CREDENTIAL_DAEMON} doesn't "
        'support.'
    )


def scopes_changed_line(target):
    """The line after a scopes session's saved daemon became file."""
    condition = 'after removing sso_registration_scopes'
    if (
        target.session_profiles is not None
        and target.session_profiles.token_readers
    ):
        # Removing the scopes isn't enough while a profile reads the token.
        condition = f'{condition} and {_token_reader_condition(target)}'
    return (
        f'Changed {CREDENTIAL_STORAGE} for {_shown(target.group.label())} to '
        f'{FILE}. To use the {CREDENTIAL_DAEMON} {condition}: '
        f'{switch_command(target)}'
    )


def token_reader_note(target):
    """Why a session whose token a profile reads signed in with files."""
    reader = target.session_profiles.token_readers[0]
    return (
        f"Signed in with files: profile '{_shown(reader)}' on "
        f'{_shown(target.group.label())} reads the SSO token from '
        f"~/.aws/sso/cache, which the {CREDENTIAL_DAEMON} doesn't serve."
    )


def token_reader_changed_line(target):
    """The line after a token-reader session's saved daemon became file."""
    return (
        f'Changed {CREDENTIAL_STORAGE} for {_shown(target.group.label())} to '
        f'{FILE}.'
    )


def _token_reader_condition(target):
    return 'once no profile on it reads the SSO token'


# The note for each reason a session signs in with files.
_FILES_NOTES = {
    Source.SCOPES: scopes_note,
    Source.TOKEN_READER: token_reader_note,
}

# The line after such a session's saved daemon became file.
FILES_CHANGED_LINES = {
    Source.SCOPES: scopes_changed_line,
    Source.TOKEN_READER: token_reader_changed_line,
}


def saves_daemon(target):
    """Whether the saved answer says daemon."""
    return (
        isinstance(target.saved_raw, str)
        and normalize(target.saved_raw) == DAEMON
    )


def _says_daemon(target):
    env = target.env_raw
    return saves_daemon(target) or (
        isinstance(env, str) and normalize(env) == DAEMON
    )


def saved_line(choice, credentials_file):
    """The line for a new no, once it's saved, or None. The keys' line
    names ``credentials_file`` (the setting as written)."""
    if not choice.new_answer or choice.storage is not Storage.FILE:
        return None
    return (
        f'Saved {CREDENTIAL_STORAGE} = {FILE} for {_saved_for(choice)}. '
        f'{_later_hint(choice, credentials_file)}'
    )


def _saved_for(choice):
    group = choice.target.group
    if group is not None:
        return _shown(group.label())
    return f"'{_shown(choice.profile)}'"


def _later_hint(choice, credentials_file):
    # Setting credential_storage moves nothing: a session moves at its
    # next sign-in, and keys already in ~/.aws/credentials stay there.
    if choice.kind is Kind.STATIC_KEYS:
        return f'The keys stay in {_shown(credentials_file)}.'
    return (
        f'To use the {CREDENTIAL_DAEMON} from the next sign-in: '
        f'{switch_command(choice.target)}'
    )


def switch_command(target):
    """The command that stores ``target``'s next sign-in in the credential
    daemon, for the section that holds its answer."""
    section = target.answer_section
    return SECTION_TEXTS[section.kind].switch_command.format(
        name=command_arg(section.name)
    )


def file_command(section):
    """The command that keeps ``section``'s next sign-in in files, such as
    ``aws configure set credential_storage file --profile dev``."""
    return SECTION_TEXTS[section.kind].file_command.format(
        name=command_arg(section.name)
    )


def section_where(section):
    """``section`` as error messages name it, such as ``profile "dev"``.
    The name is as read; messages remove its control characters."""
    return SECTION_TEXTS[section.kind].where.format(name=section.name)


def session_install_hint(cache_dir, only_link_missing=False):
    """The install hint after a sign-in kept its session in ``cache_dir``
    (as messages show it). ``only_link_missing``: the credential daemon is
    installed but this user's socket isn't linked to it."""
    return _install_hint(
        f'this session is stored unencrypted in {cache_dir}',
        only_link_missing=only_link_missing,
    )


def keys_install_hint(profile_name, path, only_link_missing=False):
    """The install hint after aws configure wrote ``profile_name``'s
    long-term IAM access keys to ``path`` (as messages show it).
    ``only_link_missing`` as for ``session_install_hint``."""
    # aws configure stores an existing profile's keys in the credential
    # daemon once it's installed, so the hint no longer says "for new
    # profiles": after the install, aws configure --profile ci with its
    # keys asks to move them.
    return _install_hint(
        f'the IAM access keys for {quoted_names([profile_name])} are '
        f'stored unencrypted in {path}',
        only_link_missing=only_link_missing,
    )


def _install_hint(stored_unencrypted, only_link_missing=False):
    # Says it's a developer preview and not for production use, like the
    # notice install prints, but leaves out the docs link to stay one line.
    if only_link_missing:
        # For example, credsd runs system-wide at /run/credsd/credsd.sock
        # but this user has no ~/.aws/credential-daemon.sock: installing
        # again wouldn't help, and link would.
        offer = (
            '(not for production use) is installed but isn\'t linked for '
            f'this user. To use it, run: {LINK_COMMAND}'
        )
    else:
        offer = f'is available (not for production use): {INSTALL_COMMAND}'
    return (
        f'Note: {stored_unencrypted}. A developer preview of the AWS '
        f'credential daemon {offer}'
    )


class KeysNote(enum.Enum):
    """A line aws configure prints about access keys it kept in files or
    removed from them (``keys_note``)."""

    # args: (credentials_file,)
    TEMPORARY_IN_FILES = 'temporary-in-files'
    # args: (profile, where)
    REMOVED = 'removed'
    # args: (source_users,)
    SOURCE_USERS_SERVED = 'source-users-served'
    # args: (where, piece names)
    UNUSED_LEFT = 'unused-left'
    # args: (profile, credentials_file)
    MOVED_TO_FILES = 'moved-to-files'
    # args: (name,)
    REMOVED_FROM_DAEMON = 'removed-from-daemon'
    # args: (name, profiles that still name it)
    STAYS_FOR_USERS = 'stays-for-users'
    # args: (name,)
    STAYS_NOT_CLI_KEYS = 'stays-not-cli-keys'
    # args: (name, other profiles that name it)
    SHARED_WITH = 'shared-with'


def keys_where(file, section):
    """A section of a file as the keys lines name it: ``file`` as the
    setting is written, then ``section``'s header, such as
    ``~/.aws/credentials [dev]``."""
    return f'{_shown(file)} [{_shown(section)}]'


def keys_note(code, args):
    """The line for ``code`` (``KeysNote``) and its ``args``."""
    return _KEYS_NOTES[code](*args)


def _temporary_in_files(credentials_file):
    return (
        f'Note: The {CREDENTIAL_DAEMON} doesn\'t store temporary keys, so '
        f"they're in {_shown(credentials_file)}."
    )


def _removed(profile, where):
    # Every delete prints a line, such as
    #   Removed the old keys for profile 'dev' from ~/.aws/credentials [dev].
    return (
        f"Removed the old keys for profile '{_shown(profile)}' from {where}."
    )


def _source_users_served(users):
    # After the removal line, as the question said it would be.
    return _source_users_line(users, will=False)


def _source_users_line(users, will):
    # Other profiles that assume a role with the removed keys, such as
    #   [profile admin]
    #   role_arn = arn:aws:iam::111122223333:role/Admin
    #   source_profile = dev
    # The CLI gets admin's source credentials through dev's
    # credential_daemon, so admin keeps working once the keys are gone.
    one = len(users) == 1
    noun, uses = ('Profile', 'uses') if one else ('Profiles', 'use')
    if will:
        gets = 'will get'
    else:
        gets = 'now gets' if one else 'now get'
    return (
        f'{noun} {join_names(users)} {uses} these keys through '
        f'source_profile and {gets} them from the {CREDENTIAL_DAEMON} too.'
    )


def _unused_left(where, names):
    # Pieces botocore doesn't read for the profile, such as a second pair
    # in ~/.aws/config: they weren't in use, so they aren't removed.
    pronoun = 'it' if len(names) == 1 else 'them'
    return (
        f'Note: {where} still has {_and_list(names)}, which the CLI '
        f"doesn't use. Remove {pronoun} if nothing else uses {pronoun}."
    )


def _moved_to_files(profile, credentials_file):
    return (
        f"Moved profile '{_shown(profile)}' to files: its keys are in "
        f'{_shown(credentials_file)}.'
    )


def _removed_from_daemon(name):
    return f'Removed {_shown(name)} from the {CREDENTIAL_DAEMON}.'


def _stays_for_users(name, users):
    # Removing it would leave the other profiles with no credentials.
    noun = 'profile' if len(users) == 1 else 'profiles'
    return (
        f'Note: {_shown(name)} stays in the {CREDENTIAL_DAEMON}: {noun} '
        f'{uses_phrase(users)}.'
    )


def _stays_not_cli_keys(name):
    # Such as login.dev, or keys another tool stored: the CLI removes only
    # the keys it stored.
    return f'Note: {_shown(name)} stays in the {CREDENTIAL_DAEMON}.'


def _shared_with(name, users):
    # The profiles that name the same credential use the new keys too.
    if len(users) == 1:
        who, verb, gets = 'profile', 'uses', 'it gets'
    else:
        who, verb, gets = 'profiles', 'use', 'they get'
    return (
        f'Note: {who} {join_names(users)} {verb} {_shown(name)} too, so '
        f'{gets} these keys.'
    )


def _and_list(words):
    if len(words) == 1:
        return words[0]
    return f'{", ".join(words[:-1])} and {words[-1]}'


_KEYS_NOTES = {
    KeysNote.TEMPORARY_IN_FILES: _temporary_in_files,
    KeysNote.REMOVED: _removed,
    KeysNote.SOURCE_USERS_SERVED: _source_users_served,
    KeysNote.UNUSED_LEFT: _unused_left,
    KeysNote.MOVED_TO_FILES: _moved_to_files,
    KeysNote.REMOVED_FROM_DAEMON: _removed_from_daemon,
    KeysNote.STAYS_FOR_USERS: _stays_for_users,
    KeysNote.STAYS_NOT_CLI_KEYS: _stays_not_cli_keys,
    KeysNote.SHARED_WITH: _shared_with,
}


def _shown(name):
    """A name from a config file as messages show it, with its control
    characters removed."""
    return strip_control_characters(name)


class MigrateNote(enum.Enum):
    """A line aws configure migrate-to-credential-daemon prints about
    plaintext keys it kept (``migrate_note``)."""

    # args: (where,)
    KEPT_UNEDITABLE = 'kept-uneditable'


def migrate_note(code, args):
    """The line for ``code`` (``MigrateNote``) and its ``args``."""
    return _MIGRATE_NOTES[code](*args)


def note_line(code, args):
    """The line for ``code``, a ``KeysNote`` or a ``MigrateNote``, and its
    ``args``: a command that keeps keys for reasons of its own prints
    those next to keys' own."""
    if isinstance(code, MigrateNote):
        return migrate_note(code, args)
    return keys_note(code, args)


def _kept_uneditable(where):
    return (
        f"Note: The old keys stay in {where}: the AWS CLI can't edit that "
        "section as it's written. Remove them yourself once you've checked "
        'the profile works.'
    )


_MIGRATE_NOTES = {
    MigrateNote.KEPT_UNEDITABLE: _kept_uneditable,
}


def migrate_question(profiles):
    """The first line of aws configure migrate-to-credential-daemon's plan
    for ``profiles``, the names of the profiles it moves."""
    if len(profiles) == 1:
        (profile,) = profiles
        return (
            f"Move profile '{_shown(profile)}' into the {CREDENTIAL_DAEMON}?"
        )
    return f'Move {len(profiles)} profiles into the {CREDENTIAL_DAEMON}?'


MIGRATE_PICKER_MESSAGE = 'These profiles have access keys in plaintext files'


def migrate_picker_row(profile, where, profiles):
    """A row of the list the customer picks profiles from: ``profile``,
    padded to the longest of ``profiles`` as shown, and ``where`` its keys
    are (such as ``~/.aws/credentials [ci]``)."""
    width = max(len(_shown(name)) for name in profiles)
    return f'{_shown(profile).ljust(width)}   {where}'


def migrate_not_moved_line(text):
    """The line for a profile a run over every profile didn't move, with
    the ``text`` that says why."""
    return f'Not moved: {text}'


def migrate_move_failed_line(profile, text):
    """The line for ``profile``, whose move failed in a run over every
    profile, with the ``text`` that says why."""
    return f"Not moved: profile '{_shown(profile)}': {text}"


MIGRATE_DAEMON_GONE = f'the {CREDENTIAL_DAEMON} stopped answering'


def migrate_config_unwritable(config_file):
    """Why a run stops after a pointer write failed."""
    return f"{_shown(config_file)} couldn't be written"


def migrate_stopped_line(profiles, why):
    """The line for ``profiles`` a run didn't try, and ``why`` (a phrase,
    such as ``MIGRATE_DAEMON_GONE``)."""
    shown = ', '.join(f"'{_shown(profile)}'" for profile in profiles)
    noun = 'profile' if len(profiles) == 1 else 'profiles'
    return f'Not moved: {noun} {shown} ({why}).'


def migrate_shared_name_reason(profile, name, first):
    """Why ``profile`` isn't moved: its keys would go to ``name``, which
    profile ``first`` of the same run moves to."""
    return (
        f"Profile '{_shown(profile)}' would store its keys as "
        f"{_shown(name)}, which profile '{_shown(first)}' uses in this run"
    )


def migrate_summary(moved):
    """The last line of a run over every profile, ``moved`` of which
    moved."""
    if moved == 1:
        return 'Moved 1 profile.'
    return f'Moved {moved} profiles.'


def migrate_nothing_to_move_line(config_file, credentials_file):
    """No profile has access keys in the files."""
    return (
        f'No profile has access keys in {_shown(config_file)} or '
        f'{_shown(credentials_file)} to move.'
    )


def migrate_keys_line(profile, where, removed, kept_because=None):
    """The plan's line for ``profile``'s keys in ``where`` (such as
    ``~/.aws/credentials [ci]``): ``removed`` after the move, or they stay
    ``kept_because`` (a phrase)."""
    start = f'  {_shown(profile)}: keys move into the {CREDENTIAL_DAEMON}'
    if removed:
        return f'{start} and are removed from {where}.'
    return f'{start}; they stay in {where}: {kept_because}.'


def migrate_source_users_line(users):
    """The plan's line after the removal line, naming the other profiles
    that use the keys through source_profile, as the storage question
    names them."""
    return f'  {_source_users_line(users, will=True)}'


MIGRATE_UNEDITABLE_REASON = "the AWS CLI can't edit that section"


def migrate_section_line(profile, config_file, section):
    """The plan's line when the pointer goes in a new section."""
    return (
        f'  {_shown(profile)}: a [{_shown(section)}] section is added to '
        f'{_shown(config_file)} to point it at the {CREDENTIAL_DAEMON}.'
    )


def migrate_replace_line(name):
    """The plan's line when the store replaces keys the CLI stored before
    that no profile names."""
    return (
        f'  {_shown(name)} is already in the {CREDENTIAL_DAEMON} from an '
        f'earlier run; it will be replaced (the {CREDENTIAL_DAEMON} may ask '
        'you to approve).'
    )


def migrate_warning(credentials_file):
    """The plan's last line: what changes for programs using the
    profiles."""
    return (
        'Programs using these profiles get temporary credentials instead '
        'of the keys. Some SDKs and tools that read '
        f"{_shown(credentials_file)} directly can't use them after this."
    )


def migrate_moved_line(profile, config_file, added_section=None):
    """The line after ``profile`` moved; ``added_section`` is the section
    added to ``config_file`` for the pointer, if any."""
    line = f"Moved profile '{_shown(profile)}' to the {CREDENTIAL_DAEMON}"
    if added_section is None:
        return f'{line}.'
    return (
        f'{line} (added [{_shown(added_section)}] to '
        f'{_shown(config_file)}).'
    )


def migrate_no_keys_line(profile, config_file, credentials_file):
    """``profile`` has no access keys in the files."""
    return (
        f"Profile '{_shown(profile)}' has no access keys in "
        f'{_shown(config_file)} or {_shown(credentials_file)}.'
    )


def migrate_already_line(profile, name):
    """``profile`` already uses the CLI's keys ``name``."""
    return (
        f"Profile '{_shown(profile)}' already uses the {CREDENTIAL_DAEMON} "
        f'({_shown(name)}).'
    )


def migrate_signs_in_line(profile, name):
    """``profile`` names a sign-in, ``name``, and has no keys in the
    files."""
    return (
        f"Profile '{_shown(profile)}' signs in through the "
        f'{CREDENTIAL_DAEMON} ({_shown(name)}); it has no keys to move.'
    )


def migrate_other_keys_line(profile, name):
    """``profile`` names keys another tool stored, ``name``, and has no
    keys in the files."""
    return (
        f"Profile '{_shown(profile)}' uses keys another tool stored in the "
        f'{CREDENTIAL_DAEMON} ({_shown(name)}); it has no keys to move.'
    )
