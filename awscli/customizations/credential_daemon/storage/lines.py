# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Informational lines about where credentials are stored."""

import enum
from dataclasses import dataclass

from botocore.credential_daemon.config import (
    CREDENTIAL_DAEMON_KEY,
    DAEMON_SOCKET_ENV_VAR,
)
from botocore.credential_daemon.text import (
    end_sentence,
    strip_control_characters,
)

from awscli.customizations.credential_daemon.messages import (
    CREDENTIAL_DAEMON,
    INSTALL_COMMAND,
    LINK_COMMAND,
    UNEDITABLE_SECTION_REASON,
    and_list,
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
    ConfigSectionKind,
    CredentialLocation,
    StorageDecisionSource,
    StorageQuestionKind,
    normalize,
)

_LISTED_NAMES = 3

_NEW_PROFILE = 'the new profile'

OLDER_SDKS_URL = (
    'https://docs.aws.amazon.com/cli/latest/userguide/'
    'cli-authentication-credsd.html#cli-authentication-credsd-older-sdks'
)

# What changes for programs once a profile's keys are in the daemon.
_STATIC_KEYS_CHANGE = (
    'Programs will get temporary credentials instead of these keys, so IAM '
    'calls without MFA fail and presigned URLs expire with the temporary '
    'credentials.'
)
_WORKAROUND = f'For a workaround, see {OLDER_SDKS_URL}'


def _older_sdks_line(subject):
    return (
        f"Older AWS SDKs can't use {subject}: they don't read the "
        f'{CREDENTIAL_DAEMON}. {_WORKAROUND}'
    )


_QUESTIONS = {
    StorageQuestionKind.SESSION: (
        f'The {CREDENTIAL_DAEMON} is installed on this machine. Store this '
        f'profile\'s session there instead of in ~/.aws?\n'
        f'{_older_sdks_line("this profile")} [Y/n] '
    ),
    StorageQuestionKind.STATIC_KEYS: (
        f'Store these keys in the {CREDENTIAL_DAEMON} instead of '
        '{credentials_file}?\n'
        f'{_STATIC_KEYS_CHANGE}\n'
        '{removal_line}'
        '{mfa_line}'
        f'{_older_sdks_line("this profile")} [Y/n] '
    ),
}


@dataclass(frozen=True)
class SectionText:
    """How lines and errors name one kind of config section, as ``{name}`` templates."""

    where: str
    switch_command: str
    file_command: str


def _set_storage_command(value, option):
    return (
        f'aws configure set {CREDENTIAL_STORAGE} {value} --{option} {{name}}'
    )


SECTION_TEXTS = {
    ConfigSectionKind.PROFILE: SectionText(
        where='profile "{name}"',
        switch_command=_set_storage_command(DAEMON, 'profile'),
        file_command=_set_storage_command(FILE, 'profile'),
    ),
    ConfigSectionKind.SSO_SESSION: SectionText(
        where='sso-session "{name}"',
        switch_command=_set_storage_command(DAEMON, 'sso-session'),
        file_command=_set_storage_command(FILE, 'sso-session'),
    ),
}


def question(decision, credentials_file):
    """The storage question for ``decision``'s kind of credentials."""
    kind = decision.context.kind
    if kind is StorageQuestionKind.SSO:
        return _sso_question(decision)
    if kind is StorageQuestionKind.STATIC_KEYS:
        removal_line = ''
        if decision.context.replaces_file_keys:
            # The one question says what a yes removes, so there's no second prompt.
            removal_line = (
                'The keys for this profile in '
                f'{_shown(decision.context.replaces_file_keys)} will be '
                'removed.\n'
            )
            if decision.context.source_users:
                # Named after the removal, so those profiles are known to keep working.
                removal_line += (
                    _source_users_line(
                        decision.context.source_users, will=True
                    )
                    + '\n'
                )
        mfa_line = ''
        if decision.context.mfa_device:
            # The daemon serves only MFA sessions for keys with a device.
            mfa_line = mfa_login_line('This profile has an MFA device', 'it')
        return _QUESTIONS[kind].format(
            credentials_file=_shown(credentials_file),
            removal_line=removal_line,
            mfa_line=mfa_line,
        )
    return _QUESTIONS[kind]


def mfa_login_line(subject, them):
    """Says ``subject`` gets no credentials until ``aws configure mfa-login``."""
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
    target = decision.target
    eligible = (
        target.session_profiles.eligible
        if target.session_profiles is not None
        else ()
    )
    count = len(eligible)
    listed = listed_names(eligible) if eligible else ''
    if (
        target.session_profiles is not None
        and target.session_profiles.adds_profile
    ):
        # aws configure sso asks before the profile it adds has a name.
        listed = f'{listed} and {_NEW_PROFILE}' if listed else _NEW_PROFILE
        count += 1
    profiles = f' (profiles: {listed})' if listed else ''
    them = {0: 'its profiles', 1: 'this profile'}.get(count, 'these profiles')
    return (
        f'Store {_shown(target.group.label())}{profiles} in the '
        f'{CREDENTIAL_DAEMON} instead of in ~/.aws?\n'
        f'{_older_sdks_line(them)} [Y/n] '
    )


def daemon_setting_line(names):
    """The line after an SSO sign-in set ``names`` to name its credential, or None."""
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


def member_changed_line(profile, value):
    """The line after another profile's credential_storage was changed."""
    return (
        f"Changed {CREDENTIAL_STORAGE} for profile '{_shown(profile)}' to "
        f'{value}.'
    )


def answer_label(target):
    """The section that holds ``target``'s answer, as lines name it."""
    section = target.answer_section
    if section.kind is ConfigSectionKind.PROFILE:
        return f"profile '{_shown(section.name)}'"
    return _shown(target.group.label())


def redirect_port_files_note(port):
    """The note that a sign-in uses files because the daemon can't listen on ``port``."""
    return (
        f"Note: The {CREDENTIAL_DAEMON} can't listen on port {port}, so this "
        f'sign-in uses files. To store it in the {CREDENTIAL_DAEMON}, use a '
        'port from 1024 to 65535.'
    )


def signed_out_before_line(profile, name):
    """The line after a sign-in signed out ``profile``'s old ``name``."""
    return (
        f"Signed out of credential '{_shown(name)}', which profile "
        f"'{_shown(profile)}' used before."
    )


def removed_daemon_setting_line(profile):
    """The line after a files sign-in removed ``profile``'s credential_daemon."""
    return (
        f"Removed {CREDENTIAL_DAEMON_KEY} from profile '{_shown(profile)}'; "
        'it now uses the SSO sign-in.'
    )


def remove_daemon_setting_question(profile, credential):
    """The question whether to remove ``profile``'s credential_daemon."""
    shown = _shown(profile)
    return (
        f"\nProfile '{shown}' gets its credentials from the "
        f'{CREDENTIAL_DAEMON} ({_shown(credential)}). Remove '
        f"{CREDENTIAL_DAEMON_KEY} so '{shown}' uses this SSO sign-in? (y/n): "
    )


def chose_files(target):
    """Whether the saved answer or AWS_CREDENTIAL_STORAGE says file."""
    raws = [target.saved_raw, target.env_raw]
    group, session_profiles = target.group, target.session_profiles
    if (
        group is not None
        and session_profiles is not None
        and group.members_hold_answer
    ):
        # A legacy profile holds its own answer.
        raws.extend(
            raw
            for name, raw in session_profiles.member_storage
            if name == target.profile
        )
    return any(isinstance(raw, str) and normalize(raw) == FILE for raw in raws)


def daemon_setting_refusal(
    profile, credential, asked, origin, unpaired, fails, configure_sso
):
    """Why aws configure sso (``configure_sso``) or aws sso login stops: after
    a no (``asked``), with no pair yet (``unpaired``) or a non-SSO one."""
    shown = _shown(profile)
    named = _shown(credential) + (f', {origin}' if origin else '')
    used = f'{CREDENTIAL_DAEMON} ({named})'
    if fails:
        head = (
            f"Profile '{shown}' would fail with this SSO sign-in, because its "
            f"credential in the {used} isn't an SSO session"
        )
    elif unpaired:
        head = (
            f"Profile '{shown}' would get its credentials from the {used} "
            "once this sign-in's account and role are added"
        )
    else:
        start = 'still gets' if asked else 'gets'
        head = f"Profile '{shown}' {start} its credentials from the {used}"
    if asked:
        fix = (
            'run this command again and choose to remove '
            f'{CREDENTIAL_DAEMON_KEY}'
        )
    else:
        fix = (
            f"remove {CREDENTIAL_DAEMON_KEY} from profile '{shown}' and run "
            'this command again'
        )
    if not configure_sso:
        return (
            f"{head}, so aws sso login didn't sign in. Nothing was changed. "
            f'To use the SSO sign-in, {fix}, or sign in with another profile.'
        )
    return (
        f"{head}, so aws configure sso didn't add this SSO sign-in to it. No "
        f'profile was changed. To use the SSO sign-in, {fix}, or use another '
        'profile name.'
    )


def kept_daemon_setting_warning(profile, credential, fails):
    """The warning that ``profile`` keeps ``credential`` after a no;
    ``fails``: ``credential`` isn't an SSO session, so the profile fails."""
    shown = _shown(profile)
    if fails:
        return (
            f"warning: Profile '{shown}' will fail until you remove "
            f'{CREDENTIAL_DAEMON_KEY} or every setting that starts with sso_ '
            f'from it, because its credential in the {CREDENTIAL_DAEMON} '
            f"({_shown(credential)}) isn't an SSO session. To use the SSO "
            f"sign-in, remove {CREDENTIAL_DAEMON_KEY} from profile '{shown}', "
            'or run this command again and choose to remove it.'
        )
    return (
        f"warning: Profile '{shown}' still gets its credentials from the "
        f'{CREDENTIAL_DAEMON} ({_shown(credential)}), not from this SSO '
        f'sign-in. To use the SSO sign-in, remove {CREDENTIAL_DAEMON_KEY} '
        f"from profile '{shown}', or run this command again and choose to "
        'remove it.'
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
    """The note that the signing profile's credential_daemon wasn't used, or None."""
    if broken_signer is None:
        return None
    profile, broken = broken_signer
    return (
        f"Note: profile '{_shown(profile)}' doesn't use this sign-in: "
        f'{end_sentence(_shown(broken.message))}'
    )


def discovery_note(note):
    """A socket discovery note, as printed."""
    return f'Note: {note}'


def unusable_note(error, named_socket):
    """Why an installed credential daemon can't be used."""
    if named_socket is not None:
        # Name the socket the customer set rather than say the daemon isn't running.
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
    """Why an SSO profile with no account and no role uses files."""
    reason = sso_without_role_reason(
        target.profile, target.sso_without_role_key
    )
    return f'Note: {reason} They\'re stored in ~/.aws.'


def storage_line(choice, in_terminal, socket_present, before_sign_in=False):
    """The lines saying where a sign-in's or store's credentials are stored, or None."""
    if choice.kind is StorageQuestionKind.STATIC_KEYS:
        if choice.storage is not CredentialLocation.DAEMON:
            return None
        return _keys_stored_line(
            f'Stored in the {CREDENTIAL_DAEMON}',
            choice.profile,
            choice.decision.context.mfa_device,
        )
    if choice.storage is CredentialLocation.DAEMON:
        return f'Credentials are stored in the {CREDENTIAL_DAEMON}.'
    if choice.source in _FILES_NOTES:
        # Always when daemon was asked for and files were used.
        if _says_daemon(choice.target) or (in_terminal and socket_present()):
            return _FILES_NOTES[choice.source](choice.target, before_sign_in)
        return None
    if not in_terminal or choice.source in (
        StorageDecisionSource.DEFAULT,
        # The note before the sign-in already said where and why.
        StorageDecisionSource.SSO_WITHOUT_ROLE,
        StorageDecisionSource.NO_SESSION_PROFILES,
    ):
        return None
    plaintext = 'Credentials are stored in ~/.aws, in plaintext.'
    if choice.source is StorageDecisionSource.NEW_ANSWER:
        return plaintext
    if not socket_present():
        return None
    if choice.source is StorageDecisionSource.SAVED:
        return (
            'Credentials are stored in ~/.aws, in plaintext '
            f'({CREDENTIAL_STORAGE} = {FILE}).\n'
            f'To use the {CREDENTIAL_DAEMON} from the next sign-in: '
            f'{switch_command(choice.target)}'
        )
    return plaintext


def keys_stored_line(profile, device):
    """The lines after an import stored ``profile``'s keys in the daemon."""
    return _keys_stored_line(
        f"Stored the keys for profile '{_shown(profile)}' in the "
        f'{CREDENTIAL_DAEMON}',
        profile,
        device,
    )


def keys_replaced_line(profile, device):
    """The lines after aws configure replaced ``profile``'s keys in the daemon."""
    return _keys_stored_line(
        f"Replaced the keys for profile '{_shown(profile)}' in the "
        f'{CREDENTIAL_DAEMON}',
        profile,
        device,
    )


def _keys_stored_line(start, profile, device):
    if not device:
        return f'{start}.'
    # Keys stored with a device serve nothing until an MFA session starts.
    return (
        f'{start} with MFA device {_shown(device)}.\n'
        'To start an MFA session: aws configure mfa-login --profile '
        f'{command_arg(profile)}'
    )


def _files_note_lead(before_sign_in):
    if before_sign_in:
        return 'Signs in with files'
    return 'Signed in with files'


def scopes_note(target, before_sign_in=False):
    """Why an SSO session with extra registration scopes uses files."""
    return (
        f'{_files_note_lead(before_sign_in)}: '
        f'{_shown(target.group.label())} sets '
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
        f'Changed {CREDENTIAL_STORAGE} for {answer_label(target)} to '
        f'{FILE}. To use the {CREDENTIAL_DAEMON} {condition}: '
        f'{switch_command(target)}'
    )


def token_reader_note(target, before_sign_in=False):
    """Why a session whose token a profile reads uses files, or None."""
    if not target.session_profiles.token_readers:
        # The profile aws configure sso was adding no longer reads it.
        return None
    readers = target.session_profiles.token_readers
    reader = target.profile if target.profile in readers else readers[0]
    return (
        f"{_files_note_lead(before_sign_in)}: profile '{_shown(reader)}' on "
        f'{_shown(target.group.label())} reads the SSO token from '
        f"~/.aws/sso/cache, which the {CREDENTIAL_DAEMON} doesn't serve."
    )


def token_reader_changed_line(target):
    """The line after a token-reader session's saved daemon became file."""
    return (
        f'Changed {CREDENTIAL_STORAGE} for {answer_label(target)} to '
        f'{FILE}.'
    )


def _token_reader_condition(target):
    return 'once no profile on it reads the SSO token'


_FILES_NOTES = {
    StorageDecisionSource.SCOPES: scopes_note,
    StorageDecisionSource.TOKEN_READER: token_reader_note,
}

FILES_CHANGED_LINES = {
    StorageDecisionSource.SCOPES: scopes_changed_line,
    StorageDecisionSource.TOKEN_READER: token_reader_changed_line,
}


def saves_daemon(target):
    """Whether the saved answer says daemon."""
    return (
        isinstance(target.saved_raw, str)
        and normalize(target.saved_raw) == DAEMON
    )


def _says_daemon(target):
    env = target.env_raw
    return (
        saves_daemon(target)
        or _member_saves_daemon(target)
        or (isinstance(env, str) and normalize(env) == DAEMON)
    )


def _member_saves_daemon(target):
    group, session_profiles = target.group, target.session_profiles
    if (
        group is None
        or session_profiles is None
        or not group.members_hold_answer
    ):
        return False
    return any(
        isinstance(raw, str) and normalize(raw) == DAEMON
        for _, raw in session_profiles.member_storage
    )


def saved_line(choice, credentials_file):
    """The line for a new no, once it's saved, or None."""
    if not choice.new_answer or choice.storage is not CredentialLocation.FILE:
        return None
    return (
        f'Saved {CREDENTIAL_STORAGE} = {FILE} for {_saved_for(choice)}. '
        f'{_later_hint(choice, credentials_file)}'
    )


def _saved_for(choice):
    if choice.target.group is not None:
        return answer_label(choice.target)
    return f"'{_shown(choice.profile)}'"


def _later_hint(choice, credentials_file):
    # Setting credential_storage moves nothing already stored.
    if choice.kind is StorageQuestionKind.STATIC_KEYS:
        return f'The keys stay in {_shown(credentials_file)}.'
    return (
        f'To use the {CREDENTIAL_DAEMON} from the next sign-in: '
        f'{switch_command(choice.target)}'
    )


def switch_command(target):
    """The command that stores ``target``'s next sign-in in the daemon."""
    section = target.answer_section
    return SECTION_TEXTS[section.kind].switch_command.format(
        name=command_arg(section.name)
    )


def file_command(section):
    """The command that keeps ``section``'s next sign-in in files."""
    return SECTION_TEXTS[section.kind].file_command.format(
        name=command_arg(section.name)
    )


def section_where(section):
    """``section`` as error messages name it."""
    return SECTION_TEXTS[section.kind].where.format(name=section.name)


def session_install_hint(cache_dir, only_link_missing=False):
    """The install hint after a sign-in kept its session in ``cache_dir``."""
    return _install_hint(
        f'this session is stored unencrypted in {cache_dir}',
        only_link_missing=only_link_missing,
    )


def keys_install_hint(profile_name, path, only_link_missing=False):
    """The install hint after aws configure wrote ``profile_name``'s keys to ``path``."""
    return _install_hint(
        f'the IAM access keys for {quoted_names([profile_name])} are '
        f'stored unencrypted in {path}',
        only_link_missing=only_link_missing,
    )


def _install_hint(stored_unencrypted, only_link_missing=False):
    if only_link_missing:
        # Installed (maybe system-wide) but not linked for this user.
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
    """A line aws configure prints about access keys it kept in files or removed."""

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
    # args: (where,)
    KEPT_UNEDITABLE = 'kept-uneditable'


def keys_where(file, section):
    """A section of a file as the keys lines name it."""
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
    return (
        f"Removed the old keys for profile '{_shown(profile)}' from {where}."
    )


def _source_users_served(users):
    return _source_users_line(users, will=False)


def _source_users_line(users, will):
    # Other profiles that assume a role with the removed keys.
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
    # Pieces botocore doesn't read for the profile aren't removed.
    pronoun = 'it' if len(names) == 1 else 'them'
    return (
        f'Note: {where} still has {and_list(names)}, which the CLI '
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
    # The CLI removes only the keys it stored.
    return f'Note: {_shown(name)} stays in the {CREDENTIAL_DAEMON}.'


def _shared_with(name, users):
    if len(users) == 1:
        who, verb, gets = 'profile', 'uses', 'it gets'
    else:
        who, verb, gets = 'profiles', 'use', 'they get'
    return (
        f'Note: {who} {join_names(users)} {verb} {_shown(name)} too, so '
        f'{gets} these keys.'
    )


def _kept_uneditable(where):
    return (
        f'Note: The old keys stay in {where}: {UNEDITABLE_SECTION_REASON}. '
        "Remove them yourself once you've checked the profile works."
    )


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
    KeysNote.KEPT_UNEDITABLE: _kept_uneditable,
}


def _shown(name):
    """A config file name without control characters."""
    return strip_control_characters(name)


def secure_question(profiles):
    """The first line of the aws configure secure-credentials plan for
    ``profiles``, the names of the profiles it moves."""
    if len(profiles) == 1:
        (profile,) = profiles
        return (
            f"Move profile '{_shown(profile)}' into the {CREDENTIAL_DAEMON}?"
        )
    return f'Move {len(profiles)} profiles into the {CREDENTIAL_DAEMON}?'


def secure_picker_message(count):
    """The list's header for ``count`` profiles."""
    if count == 1:
        return 'This profile has access keys in plaintext files'
    return 'These profiles have access keys in plaintext files'


def secure_picker_row(profile, where, profiles):
    """A row of the list the customer picks profiles from: ``profile``,
    padded to the longest of ``profiles`` as shown, and ``where`` its keys
    are (such as ``~/.aws/credentials [ci]``)."""
    width = max(len(_shown(name)) for name in profiles)
    return f'{_shown(profile).ljust(width)}   {where}'


def secure_not_moved_line(profiles, text):
    """The line for ``profiles`` a run over every profile didn't move,
    with the ``text`` that says why. The text doesn't name them again."""
    noun = 'Profile' if len(profiles) == 1 else 'Profiles'
    if len(profiles) == 1:
        shown = _shown(profiles[0])
        for named, short in (
            (f"Profile '{shown}' ", 'It '),
            (f"The keys for profile '{shown}' ", 'Its keys '),
        ):
            if text.startswith(named):
                text = short + text[len(named) :]
    return f'Not moved: {noun} {join_names(profiles)}: {text}'


SECURE_DAEMON_GONE = f'The {CREDENTIAL_DAEMON} stopped answering.'
SECURE_WAITS_FOR_APPROVAL = (
    'Not tried while the replace above waits for approval. After you '
    'approve, run this command again.'
)


def secure_unwritable(path):
    """Why a run stops after a write to ``path``, a pointer write or a
    removal, failed."""
    return f"{_shown(path)} couldn't be written."


def secure_shared_name_reason(profile, name, first):
    """Why ``profile`` isn't moved: its keys would go to ``name``, which
    profile ``first`` of the same run moves to."""
    return (
        f"Profile '{_shown(profile)}' would store its keys as "
        f"'{_shown(name)}', which profile '{_shown(first)}' uses in this run"
    )


# The last line of a run over every profile that moved none, when some
# profile's keys stay stored.
SECURE_NO_PROFILE_MOVED = 'No profile was moved.'


def secure_summary(moved):
    """The last line of a run over every profile, ``moved`` of which
    moved."""
    if moved == 1:
        return 'Moved 1 profile.'
    return f'Moved {moved} profiles.'


def secure_nothing_to_move_line(config_file, credentials_file):
    """No profile has access keys in the files."""
    return (
        f'No profile has access keys in {_shown(config_file)} or '
        f'{_shown(credentials_file)} to move.'
    )


def secure_keys_line(profile, where, removed, kept_because=None):
    """The plan's line for ``profile``'s keys in ``where`` (such as
    ``~/.aws/credentials [ci]``): ``removed`` after the move, or they stay
    ``kept_because`` (a phrase)."""
    start = f'  {_shown(profile)}: keys move into the {CREDENTIAL_DAEMON}'
    if removed:
        return f'{start} and are removed from {where}.'
    return f'{start}; they stay in {where}: {kept_because}.'


def secure_source_users_line(users):
    """The plan's line after the removal line, naming the other profiles
    that use the keys through source_profile, as the storage question
    names them."""
    return f'  {_source_users_line(users, will=True)}'


def secure_section_line(profile, config_file, section):
    """The plan's line when the pointer goes in a new section."""
    return (
        f'  {_shown(profile)}: a [{_shown(section)}] section is added to '
        f'{_shown(config_file)} to point it at the {CREDENTIAL_DAEMON}.'
    )


def secure_replace_line(name):
    """The plan's line when the store replaces keys the CLI stored before
    that no profile names."""
    return (
        f'  {_shown(name)} is already in the {CREDENTIAL_DAEMON}, and no '
        'profile names it; it will be replaced, and the keys in it now are '
        f'discarded (the {CREDENTIAL_DAEMON} may ask you to approve).'
    )


def secure_warning(count):
    """The two warnings, as the storage question for static keys says
    them, for ``count`` profiles: the plan's last lines, or the lines
    before the list."""
    subject = 'this profile' if count == 1 else 'these profiles'
    return f'{_STATIC_KEYS_CHANGE}\n{_older_sdks_line(subject)}'


def secure_moved_line(profile, config_file, added_section=None):
    """The line after ``profile`` moved; ``added_section`` is the section
    added to ``config_file`` for the pointer, if any."""
    line = f"Moved profile '{_shown(profile)}' to the {CREDENTIAL_DAEMON}"
    if added_section is None:
        return f'{line}.'
    return (
        f'{line} (added [{_shown(added_section)}] to '
        f'{_shown(config_file)}).'
    )


def secure_no_keys_line(profile, config_file, credentials_file):
    """``profile`` has no access keys in the files."""
    return (
        f"Profile '{_shown(profile)}' has no access keys in "
        f'{_shown(config_file)} or {_shown(credentials_file)}.'
    )


def secure_already_line(profile, name):
    """``profile`` already uses the CLI's keys ``name``."""
    return (
        f"Profile '{_shown(profile)}' already uses the {CREDENTIAL_DAEMON} "
        f'({_shown(name)}).'
    )


def secure_signs_in_line(profile, name):
    """``profile`` names a sign-in, ``name``, and has no keys in the
    files."""
    return (
        f"Profile '{_shown(profile)}' signs in through the "
        f'{CREDENTIAL_DAEMON} ({_shown(name)}); it has no keys to move.'
    )


def secure_other_keys_line(profile, name):
    """``profile`` names keys another tool stored, ``name``, and has no
    keys in the files."""
    return (
        f"Profile '{_shown(profile)}' uses keys another tool stored in the "
        f'{CREDENTIAL_DAEMON} ({_shown(name)}); it has no keys to move.'
    )
