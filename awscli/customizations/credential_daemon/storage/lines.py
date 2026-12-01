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
    builder = _QUESTION_BUILDERS.get(kind)
    if builder is not None:
        return builder(decision, credentials_file)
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


# The profile aws configure sso adds, as the storage question lists it
# before it has a name.
_NEW_PROFILE = 'the new profile'

# How many names a list of profiles shows before "and N more".
_LISTED_NAMES = 3


def listed_names(names):
    """Profile names for a line, each in single quotes, the first three
    and then how many more: ``'dev', 'prod', 'qa' and 7 more``."""
    names = list(names)
    shown = quoted_names(names[:_LISTED_NAMES])
    more = len(names) - _LISTED_NAMES
    if more > 0:
        return f'{shown} and {more} more'
    return shown


def _sso_question(decision, credentials_file):
    # The question is about the group, not the profile signing in: the
    # answer is saved on the session and every profile on it follows. For
    # example: Store sso-session 'acme' (profiles: 'dev', 'prod') in the
    # credential daemon instead of in ~/.aws? [Y/n]
    target = decision.target
    eligible = target.peers.eligible if target.peers is not None else ()
    listed = listed_names(eligible) if eligible else ''
    if target.peers is not None and target.peers.adds_profile:
        # aws configure sso asks before the profile it adds has a name:
        # (profiles: 'dev' and the new profile), or (profiles: the new
        # profile) for a new session.
        listed = f'{listed} and {_NEW_PROFILE}' if listed else _NEW_PROFILE
    profiles = f' (profiles: {listed})' if listed else ''
    return (
        f'Store {_shown(target.group.label())}{profiles} in the '
        f'{CREDENTIAL_DAEMON} instead of in ~/.aws? [Y/n] '
    )


# The question for each kind of credentials that has a builder of its own;
# the others are in _QUESTIONS.
_QUESTION_BUILDERS = {
    Kind.SSO: _sso_question,
}


def pointed_line(names):
    """The line after an SSO sign-in that pointed ``names``, the group's
    profiles other than the one that signed in, at the credential daemon,
    or None when there are none."""
    if not names:
        return None
    return (
        f'Pointed profiles {listed_names(names)} at the {CREDENTIAL_DAEMON}.'
    )


def member_changed_line(profile, value):
    """The line after a sign-in of a legacy SSO group changed another
    profile's credential_storage to ``value``, to match the profile that
    signed in."""
    return (
        f"Changed {CREDENTIAL_STORAGE} for profile '{_shown(profile)}' to "
        f'{value}.'
    )


def answer_label(target):
    """The section that holds ``target``'s answer, as lines name it:
    ``sso-session 'acme'``, or for a legacy SSO group, whose profiles hold
    it, ``profile 'old'``."""
    section = target.answer_section
    if section.kind is SectionKind.PROFILE:
        return f"profile '{_shown(section.name)}'"
    return _shown(target.group.label())


# One text for every sign-in command that a --redirect-port keeps on files.
REDIRECT_PORT_FILES_NOTE = (
    "note: The {daemon} can't listen on port {port}, so this sign-in uses "
    'files. To store it in the {daemon}, use a port from 1024 to 65535.'
)


def redirect_port_files_note(port):
    """The note before a sign-in that would have been asked about the
    credential daemon, but uses files because the credential daemon can't
    listen on ``port`` (its --redirect-port)."""
    return REDIRECT_PORT_FILES_NOTE.format(daemon=CREDENTIAL_DAEMON, port=port)


def signed_out_before_line(profile):
    """The line after an SSO sign-in signed out the credential that
    ``profile`` named before the sign-in pointed it at the group's."""
    return (
        f"Signed out of the session that profile '{_shown(profile)}' used "
        'before.'
    )


def removed_pointer_line(profile):
    """The line after an SSO sign-in with files removed ``profile``'s
    credential_daemon, which named another credential, so the profile
    reads the sign-in's files."""
    return (
        f"Removed {CREDENTIAL_DAEMON_KEY} from profile '{_shown(profile)}'; "
        'it now uses the SSO sign-in.'
    )


def remove_pointer_question(profile, credential):
    """The yes/no question before an SSO sign-in with files that wasn't
    asked about storage, through ``profile``, whose credential_daemon
    names another ``credential``: whether to remove it."""
    shown = _shown(profile)
    return (
        f"\nProfile '{shown}' gets its credentials from the "
        f'{CREDENTIAL_DAEMON} ({_shown(credential)}). Remove '
        f"{CREDENTIAL_DAEMON_KEY} so '{shown}' uses this SSO sign-in? (y/n): "
    )


def chose_files(target):
    """Whether the customer chose files for ``target``: its saved answer
    or AWS_CREDENTIAL_STORAGE says file. For a session its config keeps on
    files, which is decided before either is read."""
    # Either one: with AWS_CREDENTIAL_STORAGE=daemon over a saved file,
    # the customer still chose files once, so nothing asks again.
    raws = [target.saved_raw, target.env_raw]
    group, peers = target.group, target.peers
    if group is not None and peers is not None and group.members_hold_answer:
        # A legacy profile named only after the browser, such as old typed
        # at aws configure sso's profile name prompt, holds its own answer,
        # which the target read before it was named doesn't have.
        raws.extend(
            raw for name, raw in peers.member_storage if name == target.profile
        )
    return any(isinstance(raw, str) and normalize(raw) == FILE for raw in raws)


def kept_pointer_warning(profile, credential):
    """The warning after an SSO sign-in with files through ``profile``,
    after a no to ``remove_pointer_question``: the profile still uses
    ``credential``, and how to change that."""
    shown = _shown(profile)
    return (
        f"warning: Profile '{shown}' still gets its credentials from the "
        f'{CREDENTIAL_DAEMON} ({_shown(credential)}), not from this SSO '
        f'sign-in. To use the SSO sign-in, remove {CREDENTIAL_DAEMON_KEY} '
        f"from profile '{shown}', or run this command again and choose to "
        'remove it.'
    )


def ignored_storage_warning(target):
    """The warning for an SSO sign-in through a profile whose own
    credential_storage the sign-in ignores, because its group holds the
    answer, or None."""
    if target.ignored_profile_raw is None:
        return None
    return (
        f"warning: {CREDENTIAL_STORAGE} in profile '{_shown(target.profile)}' "
        f'is ignored, because the profile uses '
        f'{_shown(target.group.label())}.'
    )


def broken_signer_note(broken_signer):
    """The note after an SSO sign-in through a profile whose
    credential_daemon tools refuse, so the sign-in didn't point it:
    ``broken_signer`` is ``(profile, profiles.BrokenPointer)``, or None
    for no note."""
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


def storage_line(choice, in_terminal, socket_present, before_sign_in=False):
    """The lines for a sign-in's or store's summary that say where the
    credentials are stored, or None.

    aws configure's keys get a line only when they went to the credential
    daemon. For a session in files there's a line only ``in_terminal``
    with a credential daemon
    socket here, running or not (``socket_present()``, called only when
    the line depends on it), so scripts and machines without the
    credential daemon see the output of an AWS CLI without credential
    daemon support. After a saved no it reminds the customer how to
    switch; under ``AWS_CREDENTIAL_STORAGE`` it doesn't, because an admin
    chose. ``before_sign_in`` is for a line that prints before the
    browser (``_files_note_lead``).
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
        # Always when the variable or the saved answer said daemon: the
        # customer asked for the credential daemon and got files. Else as
        # for any session in files.
        if _says_daemon(choice.target) or (in_terminal and socket_present()):
            return _FILES_NOTES[choice.source](choice.target, before_sign_in)
        return None
    if not in_terminal or choice.source in (
        Source.DEFAULT,
        # The note before the sign-in already said where and why.
        Source.SSO_WITHOUT_ROLE,
        # Nothing to say: no profile on the session could use the
        # credential daemon.
        Source.NO_PEERS,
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


def _files_note_lead(before_sign_in):
    # The note says what the sign-in did: "Signed in with files: ...". When
    # it prints before the browser, ahead of the question about removing a
    # pointer in aws sso login or aws configure sso --profile, it says what
    # the sign-in does: "Signs in with files: sso-session 'acme' sets ...".
    # aws configure sso without --profile asks that question after the
    # browser, so its note says what the sign-in did.
    if before_sign_in:
        return 'Signs in with files'
    return 'Signed in with files'


def scopes_note(target, before_sign_in=False):
    """Why an SSO session with extra registration scopes signed in with
    files, or signs in with them ``before_sign_in``."""
    return (
        f'{_files_note_lead(before_sign_in)}: '
        f'{_shown(target.group.label())} sets '
        f"sso_registration_scopes, which the {CREDENTIAL_DAEMON} doesn't "
        'support.'
    )


def scopes_changed_line(target):
    """The line after a scopes session's saved daemon was changed to
    file."""
    condition = 'after removing sso_registration_scopes'
    if target.peers is not None and target.peers.token_readers:
        # Removing the scopes isn't enough while a profile such as ci
        # reads the session's token: the next sign-in would use files and
        # change the answer back. So the line says both.
        condition = f'{condition} and {_token_reader_condition(target)}'
    return (
        f'Changed {CREDENTIAL_STORAGE} for {answer_label(target)} to '
        f'{FILE}. To use the {CREDENTIAL_DAEMON} {condition}: '
        f'{switch_command(target)}'
    )


def token_reader_note(target, before_sign_in=False):
    """Why an SSO session that a profile reads the access token of
    signed in with files: it names the profile signing in when it's such
    a profile, else the first, or None when there's none left to name."""
    if not target.peers.token_readers:
        # aws configure sso decided on files because the profile it was
        # adding read the token, and that profile now has an account and a
        # role: it no longer does.
        return None
    # The profile signing in when it's one, such as aws sso login --profile
    # ci, else the first in the file.
    readers = target.peers.token_readers
    reader = target.profile if target.profile in readers else readers[0]
    return (
        f"{_files_note_lead(before_sign_in)}: profile '{_shown(reader)}' on "
        f'{_shown(target.group.label())} reads the SSO token from '
        f"~/.aws/sso/cache, which the {CREDENTIAL_DAEMON} doesn't serve."
    )


def token_reader_changed_line(target):
    """The line after the saved daemon of a session that a profile reads
    the access token of was changed to file."""
    # The way back is to stop ci reading acme's token, such as by giving
    # ci an sso-session of its own, then aws configure set
    # credential_storage daemon --sso-session acme. Until then a sign-in
    # uses files whatever the answer says, so the line says only what
    # changed.
    return (
        f'Changed {CREDENTIAL_STORAGE} for {answer_label(target)} to '
        f'{FILE}.'
    )


def _token_reader_condition(target):
    # When a session that a profile reads the token of can use the
    # credential daemon, as the Changed lines say it.
    return 'once no profile on it reads the SSO token'


# The note for each reason an SSO session signs in with files whatever its
# answer says. When the session has extra scopes and a token reader, the
# scopes decide (decide.decide), so only their note prints.
_FILES_NOTES = {
    Source.SCOPES: scopes_note,
    Source.TOKEN_READER: token_reader_note,
}

# The line after such a session's saved daemon was changed to file.
FILES_CHANGED_LINES = {
    Source.SCOPES: scopes_changed_line,
    Source.TOKEN_READER: token_reader_changed_line,
}


def saves_daemon(target):
    """Whether ``target``'s saved answer says daemon."""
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
    # For a legacy SSO group, whose profiles each hold the answer, any
    # member's saved daemon: a sign-in through tok, which says nothing,
    # says why the group stays on files when old says daemon.
    group, peers = target.group, target.peers
    if group is None or peers is None or not group.members_hold_answer:
        return False
    return any(
        isinstance(raw, str) and normalize(raw) == DAEMON
        for _, raw in peers.member_storage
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
    # An SSO sign-in's answer is the group's: "for sso-session 'acme'", or
    # for a legacy group, "for profile 'old'", which holds it.
    if choice.target.group is not None:
        return answer_label(choice.target)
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
