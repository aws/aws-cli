# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What the CLI says when the credential daemon isn't running or doesn't
answer, or holds a request for the customer's approval, and the questions it
asks before a move changes what a profile signs in as."""

import contextlib
import enum
import os
import sys

from botocore.credential_daemon.config import (
    CREDENTIAL_DAEMON_KEY,
    DAEMON_SOCKET_ENV_VAR,
)
from botocore.credential_daemon.discovery import (
    NO_SOCKET_REMEDY,
    SHOWN_HOME_SOCKET,
    START_REMEDY,
    SocketSituation,
)
from botocore.credential_daemon.messages import (
    approval_instructions,
    unavailable_here_message,
)
from botocore.credential_daemon.text import (
    end_sentence,
    strip_control_characters,
)
from botocore.exceptions import (
    CredentialDaemonError,
    CredentialDaemonNotRunningError,
    CredentialDaemonProtocolError,
    CredentialDaemonUnsupportedPlatformError,
    CredentialDaemonUntrustedSocketError,
)

from awscli.compat import compat_shell_quote
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    CREDENTIAL_STORAGE_ENV_VAR,
    DAEMON,
    FILE,
    RefusalCode,
    Source,
)
from awscli.customizations.exceptions import (
    ConfigurationError,
    ParamValidationError,
)
from awscli.customizations.prompts import yes_no_choice
from awscli.customizations.utils import uni_print
from awscli.utils import is_stdin_a_tty

# What messages call it.
CREDENTIAL_DAEMON = 'credential daemon'

INSTALL_COMMAND = 'aws configure credential-daemon install'
LINK_COMMAND = 'aws configure credential-daemon link'
LINK_REMOVE_COMMAND = f'{LINK_COMMAND} --remove'
# The one remedy every not-running message gives, as the SEP's NOT_RUNNING
# remedy does: install the credential daemon, link its socket, or point the
# variable at it. Messages build on it through START_HINT and NO_SOCKET_HINT,
# or on its parts; don't word it anywhere else.
INSTALL_REMEDY = f"install it with '{INSTALL_COMMAND}'"
LINK_REMEDY = f"link its socket with '{LINK_COMMAND}'"
SOCKET_ENV_VAR_REMEDY = f'set {DAEMON_SOCKET_ENV_VAR}'
NOT_RUNNING_REMEDY = (
    f'{INSTALL_REMEDY}, {LINK_REMEDY}, or {SOCKET_ENV_VAR_REMEDY}'
)
# What to do when the credential daemon isn't running or doesn't answer. It
# may be installed but stopped, not installed, or not linked.
START_HINT = f'Start the credential daemon, or {NOT_RUNNING_REMEDY}.'
# What link says when no socket is there to link: the remedy without
# linking.
NO_SOCKET_TO_LINK_HINT = (
    f'Start the credential daemon, or {INSTALL_REMEDY}, or '
    f'{SOCKET_ENV_VAR_REMEDY}.'
)
# What to do when no location applies: nothing is at
# ~/.aws/credential-daemon.sock and the variable isn't set, so there's
# nothing to start.
NO_SOCKET_HINT = f'To use the credential daemon, {NOT_RUNNING_REMEDY}.'
# What to do when the process serving the socket isn't the signed
# credential daemon (macOS).
SIGNED_RELEASE_HINT = f'Install the signed release with "{INSTALL_COMMAND}".'
# credential_storage = daemon would refuse the next sign-in too, so the hint
# names it.
USE_FILES_HERE_HINT = (
    'To use it on this machine, use files for it: remove '
    f'{CREDENTIAL_DAEMON_KEY} from the profile and any credential_storage = '
    'daemon (or set it to file), then sign in again or enter its keys with '
    "'aws configure'."
)
# USE_FILES_HERE_HINT, for when AWS_CREDENTIAL_STORAGE=daemon chose the
# credential daemon: it wins over the profile.
USE_FILES_HERE_ENV_HINT = (
    'To use it on this machine, use files for it: remove '
    f'{CREDENTIAL_DAEMON_KEY} from the profile and run the command again '
    'with AWS_CREDENTIAL_STORAGE=file.'
)


def start_hint(error):
    """What to tell the customer to do about ``error``, a not-running
    error, or the empty string when its message already says it.

    Most not-running errors get ``START_HINT``. Discovery's own errors,
    such as no socket at all or a link to nothing, carry their own
    (``with_cli_advice``).
    """
    hint = getattr(error, 'hint', None)
    return START_HINT if hint is None else hint


def uninstalled_link_hint():
    """What to do about a link whose credential daemon is gone or
    stopped."""
    return (
        f'{START_HINT} If you uninstalled it, remove the link with '
        f"'{LINK_REMOVE_COMMAND}'."
    )


def with_cli_advice(error):
    """``error``, a connection error from botocore's client, with the
    CLI's advice for what was found at the socket (its ``situation``),
    or ``error`` itself when there's none to add. botocore's own start
    remedy is dropped first (``without_start_remedy``).

    No socket and a link to nothing say what to do in the message, with
    ``hint`` empty. A link nothing answers on gets its hint in ``hint``,
    for ``start_hint``. A daemon that isn't the signed one is told to
    install the signed release.
    """
    error = without_start_remedy(error)
    situation = getattr(error, 'situation', None)
    if situation == SocketSituation.NO_SOCKET:
        # The CLI's remedy names its commands in place of botocore's.
        message = str(error)
        if message.endswith(f' {NO_SOCKET_REMEDY}'):
            message = message[: -len(NO_SOCKET_REMEDY) - 1]
        return _rebuilt(error, f'{message} {NO_SOCKET_HINT}', hint='')
    if situation == SocketSituation.DANGLING_LINK:
        return _rebuilt(error, f'{error} {uninstalled_link_hint()}', hint='')
    if situation == SocketSituation.LINK_NOT_ANSWERING:
        return _rebuilt(error, str(error), hint=uninstalled_link_hint())
    if situation == SocketSituation.UNSIGNED_DAEMON:
        return _rebuilt(error, f'{error} {SIGNED_RELEASE_HINT}')
    return error


def without_start_remedy(error):
    """``error`` without the remedy botocore ends a failed connect or a
    timeout with, or ``error`` itself when it has none. The CLI says how to
    start the credential daemon with its own commands (``start_hint``)."""
    # botocore ends a failed connect or a timeout with START_REMEDY, since
    # the SEP's Errors table says these must say how to start the daemon,
    # and botocore can't name the CLI's commands. For example, "The
    # credential daemon isn't running: can't connect to
    # ~/.aws/credential-daemon.sock: Connection refused. Start the
    # credential daemon, or set AWS_CREDENTIAL_DAEMON_SOCKET to its
    # socket." The CLI's START_HINT says the same with its commands, so the
    # remedy is dropped here and the hint is added where it always was.
    # Keeping both would say how to start the daemon twice.
    suffix = f' {START_REMEDY}'
    message = str(error)
    if not isinstance(
        error, CredentialDaemonNotRunningError
    ) or not message.endswith(suffix):
        return error
    return _rebuilt(
        error,
        message[: -len(suffix)],
        situation=error.situation,
        hint=error.hint,
    )


def _rebuilt(error, message, **fields):
    # No situation unless ``fields`` passes it on: once the advice is in, a
    # second pass adds nothing.
    return type(error)(
        error_msg=message,
        code=error.code,
        data=error.data,
        daemon_message=error.daemon_message,
        **fields,
    )


@contextlib.contextmanager
def cli_advice_added():
    """Raise a connection error from botocore's client again, as
    ``with_cli_advice`` words it, with the same cause and traceback."""
    try:
        yield
    except CredentialDaemonError as e:
        advised = with_cli_advice(e)
        if advised is e:
            raise
        raise advised.with_traceback(e.__traceback__) from e.__cause__


# The errors a command reports as the credential daemon being unavailable:
# nothing answers on the socket (NOT_RUNNING, a timeout included), the
# CLI didn't trust what's there (UNTRUSTED_SOCKET) and sent nothing, or it
# doesn't run on this platform, such as Windows.
DAEMON_UNAVAILABLE_ERRORS = (
    CredentialDaemonNotRunningError,
    CredentialDaemonUntrustedSocketError,
    CredentialDaemonUnsupportedPlatformError,
)


def daemon_down_message(error, files_command=None):
    """What to say when the credential daemon is unavailable. For
    NOT_RUNNING, a timeout included: the reason, how to start the
    credential daemon, and to try again.

    The client's message names the socket and the OS error or the timeout
    that fired, with control characters removed, as the credential
    provider shows it. For UNTRUSTED_SOCKET it's only the client's
    message, which says which check failed: starting the credential daemon
    wouldn't help.

    ``files_command``, when given, is the command that keeps the next
    sign-in in files, such as ``aws configure set credential_storage file
    --profile dev``, and the message ends with it. aws login gives it,
    both before its prompts and at the sign-in.
    """
    if isinstance(error, CredentialDaemonUntrustedSocketError):
        if files_command is None:
            return str(error)
        # Starting the credential daemon wouldn't help, so only files.
        return (
            f'{end_sentence(str(error))} To use files instead: '
            f'{files_command}'
        )
    if isinstance(error, CredentialDaemonUnsupportedPlatformError):
        # Starting or installing it can't help here.
        return unavailable_here_message()
    try_again = 'Then try again.'
    if files_command is not None:
        # A saved daemon answer refuses rather than falling back to files,
        # so the error says both ways on. For example, with
        # credential_storage = daemon in profile dev and the credential
        # daemon stopped, aws login --profile dev ends with "Then try
        # again, or to use files: aws configure set credential_storage
        # file --profile dev".
        try_again = f'Then try again, or to use files: {files_command}'
    hint = start_hint(error)
    if not hint:
        return f'{error} {try_again}'
    return f'{error} {hint} {try_again}'


def check_credential_daemon_ready(client, files_command=None):
    """Check that the credential daemon is there for ``client``'s next
    call, before a command asks for input or changes anything. Nothing is
    sent. An unavailable credential daemon is a ``ConfigurationError`` with
    ``daemon_down_message`` (with ``files_command``), as the command's own
    call would raise it, so the command fails before its first prompt
    rather than after it."""
    with daemon_down_is_configuration_error(files_command=files_command):
        client.probe()


@contextlib.contextmanager
def daemon_down_is_configuration_error(other_errors=False, files_command=None):
    """Turn an unavailable credential daemon (``DAEMON_UNAVAILABLE_ERRORS``)
    into a ``ConfigurationError`` with ``daemon_down_message`` (with
    ``files_command``), caused by the client's error. With
    ``other_errors``, any other credential daemon error is one too, with
    the error's own message. Anything else passes through."""
    try:
        yield
    except DAEMON_UNAVAILABLE_ERRORS as e:
        raise ConfigurationError(daemon_down_message(e, files_command)) from e
    except CredentialDaemonError as e:
        if not other_errors:
            raise
        raise ConfigurationError(str(e)) from e


def required_progress_text(progress, key, error_msg):
    """The text a credential daemon progress message sent under ``key``,
    with control characters removed. It fails the sign-in with
    ``error_msg`` if that's missing, not text, or empty once stripped."""
    value = progress.get(key)
    if not isinstance(value, str) or not strip_control_characters(value):
        raise CredentialDaemonProtocolError(error_msg=error_msg)
    return strip_control_characters(value)


def unavailable_here_error(subject=None, way_out=None):
    """The refusal where the credential daemon doesn't run, such as
    Windows, for ``subject`` (such as ``profile_subject``), which uses it.

    ``way_out`` says how to use files instead: ``USE_FILES_HERE_HINT`` for
    a profile with credential_daemon, or ``use_files_hint`` for
    credential_storage = daemon. The command stops before anything
    changes: nothing goes to files instead.
    """
    return ConfigurationError(unavailable_here_message(subject, way_out))


def removal_approval_message(error, why, until):
    """What to say when the credential daemon holds a ``credential/remove``
    for the customer's approval (``APPROVAL_REQUIRED``).

    ``why`` is one line saying why to approve it, and ``until`` says what
    stays in the credential daemon until then. Between them are the
    credential daemon's own instructions for approving
    (``data.remediation``). Without them, the credential daemon's error
    message takes their place and ``why``'s. It isn't a failure of the
    command's own work: the customer approves the removal later, or never.
    """
    return approval_message(error, until, why)


def approval_message(error, until, why=None):
    """What to say when the credential daemon holds a request for the
    customer's approval (``APPROVAL_REQUIRED``): ``why``, then the
    credential daemon's own instructions for approving, then ``until``.

    Without ``why``, the credential daemon's message says it, as it names
    each change. Without the instructions, or that message, the credential
    daemon's error message takes their place and ``why``'s.
    """
    instructions = approval_instructions(error.data)
    if why is None:
        if not error.daemon_message:
            instructions = None
        else:
            why = end_sentence(error.daemon_message)
    if instructions is None:
        return f'{error}\n{until}'
    return f'{why}\n  {instructions}\n{until}'


def another_kind_message(name, profiles, files_hint):
    """Why an SSO sign-in won't sign in under ``name``, which holds
    something other than an SSO session."""
    shown = strip_control_characters(name)
    if profiles:
        if len(profiles) == 1:
            who, has = 'Profile', 'has'
        else:
            who, has = 'Profiles', 'have'
        return (
            f'{who} {quoted_names(profiles)} {has} {CREDENTIAL_DAEMON_KEY} '
            f"= {shown}, which isn't an SSO session, so nothing was signed "
            f'in. {files_hint}'
        )
    return (
        f"The credential '{shown}' in the {CREDENTIAL_DAEMON} isn't an SSO "
        'session, so nothing was signed in. Remove it from the '
        f'{CREDENTIAL_DAEMON}, or use another sso-session name.'
    )


def profile_subject(profile_name):
    """``profile '<name>'``, for a message about a profile."""
    return f"profile '{strip_control_characters(profile_name)}'"


def warn_copy_left_on_unsupported_platform(subject, where, name):
    """Warn that ``subject``, such as ``profile 'ci'``, moved to ``where``,
    but its copy in the credential daemon, credential ``name``, can't be
    cleared because the credential daemon doesn't run on this platform. A
    warning, not an error, as in ``warn_unsupported_platform``: running the
    command again can never help."""
    uni_print(
        f'{copy_left_on_unsupported_platform(subject, where, name)}\n',
        sys.stderr,
    )


def copy_left_on_unsupported_platform(subject, where, name):
    """The text of ``warn_copy_left_on_unsupported_platform``."""
    return (
        f'warning: {strip_control_characters(subject)} moved to {where}. '
        f'Its copy in the {CREDENTIAL_DAEMON} '
        f'(credential {quoted_names([name])}) can\'t be cleared on this '
        f'platform; clear it on the machine where the {CREDENTIAL_DAEMON} '
        'runs.'
    )


def note_copy_left_uninstalled(
    socket_path, name, what="this profile's credential"
):
    """Say that the copy of ``what``, credential ``name``, wasn't cleared
    on a move back to files, because nothing is at ``socket_path``. A
    note, not an error: there's nothing here to clear it with.

    The credential daemon may run elsewhere, such as on the host of a
    container that mounts ``~/.aws``. The move back already took
    credential_daemon out of that shared config, so a command run there
    for this profile wouldn't reach the copy. The note names the
    credential instead.
    """
    uni_print(
        f'{copy_left_uninstalled(socket_path, name, what)}\n', sys.stderr
    )


def copy_left_uninstalled(socket_path, name, what="this profile's credential"):
    """The text of ``note_copy_left_uninstalled``."""
    shown = strip_control_characters(socket_path or SHOWN_HOME_SOCKET)
    return (
        f'Note: no {CREDENTIAL_DAEMON} is running at {shown}, so its old '
        f'copy of {strip_control_characters(what)} wasn\'t cleared. If the '
        f'{CREDENTIAL_DAEMON} runs elsewhere (for example, on the host of '
        f'this container), clear credential {quoted_names([name])} there.'
    )


def sso_session_live_warning(name, result):
    """The warning when SSO didn't end the signed-out session, or None."""
    if not result.provider_failed:
        return None
    message = (
        f"warning: signed out of '{strip_control_characters(name)}' in the "
        f"{CREDENTIAL_DAEMON}, but SSO didn't end its session, which may "
        'still be live.'
    )
    start_url = _capped(strip_control_characters(result.start_url or ''))
    if start_url:
        message += f' To end it, sign out at {start_url}.'
    expires_at = _capped(
        strip_control_characters(result.access_token_expires_at or '')
    )
    if expires_at:
        message += (
            f' The access token stays valid until {expires_at}; the SSO '
            'session may last longer.'
        )
    return message


# The most of a daemon-sent value that a line shows.
_SHOWN_MAX = 200


def _capped(text):
    # The credential daemon's value can be any length.
    if len(text) <= _SHOWN_MAX:
        return text
    return f'{text[:_SHOWN_MAX]}...'


def moved_out_message(subject, where):
    """What to say when ``subject``, such as ``the keys for 'ci'``, moved
    back to files at ``where`` and its copy in the credential daemon was
    cleared. aws login says it this way when it moves a session back to
    files."""
    return f'Moved {subject} out of the {CREDENTIAL_DAEMON} and into {where}.'


def copy_not_cleared_message(subject, where, error, name, hint=''):
    """What to say when ``subject`` moved back to files at ``where``, but
    clearing its copy, credential ``name``, failed with ``error``. aws
    login says it this way when it moves a session back to files.
    ``hint``, starting with a space, says what to run to clear it."""
    return (
        f'Moved {subject} to {where}, but the copy in the '
        f"{CREDENTIAL_DAEMON} wasn't cleared: {end_sentence(str(error))} "
        f"It's still there as credential '{name}'.{hint}"
    )


def use_files_hint(files_command=None):
    """How to use files instead, naming only what works for the command.

    ``files_command``, such as ``aws configure set credential_storage file
    --profile dev``, when the section's saved answer chose the credential
    daemon. None when ``AWS_CREDENTIAL_STORAGE=daemon`` did: it wins over
    the config, so the hint names the variable.
    """
    if files_command is None:
        return (
            'To use files for it, run the command again with '
            'AWS_CREDENTIAL_STORAGE=file.'
        )
    return f'To use files for it: {files_command}'


def redirect_port_refused_error():
    """The refusal of a --redirect-port the credential daemon can't listen
    on."""
    return ParamValidationError(
        f'--redirect-port must be between 1024 and 65535 when the '
        f'{CREDENTIAL_DAEMON} signs you in.'
    )


def sso_without_role_reason(profile_name, key):
    """Why a profile with ``key`` (``sso_session`` or ``sso_start_url``)
    and neither ``sso_account_id`` nor ``sso_role_name`` keeps its own
    credentials in files, as a sentence: tools skip ``credential_daemon``
    for it."""
    return (
        f"Profile '{strip_control_characters(profile_name)}' has {key} "
        f'without an account or role, so the credential daemon can\'t '
        f'serve its credentials.'
    )


def sso_without_role_error(profile_name, key, source):
    """The ``ConfigurationError`` for a request to store the own
    credentials of an SSO profile with no account and no role (named by
    ``key``) in the credential daemon: ``AWS_CREDENTIAL_STORAGE=daemon``
    (``source`` is ``Source.ENV``), or ``credential_storage = daemon`` in
    the profile (``Source.SAVED``)."""
    reason = sso_without_role_reason(profile_name, key)
    use_files = (
        f'run the command again with {CREDENTIAL_STORAGE_ENV_VAR}={FILE}'
    )
    # The message names what said daemon and the fix that matches it. For
    # example, with credential_storage = daemon in [profile ci], the
    # variable would have to be set on every run, so the command that
    # changes the setting comes first. With AWS_CREDENTIAL_STORAGE=daemon,
    # only the variable is named: it wins over the setting, so changing
    # the setting alone wouldn't help.
    if source is Source.SAVED:
        return ConfigurationError(
            f"{reason} The profile's {CREDENTIAL_STORAGE} = {DAEMON} can't "
            f'be used, so nothing was changed. To store them in files, run '
            f'aws configure set {CREDENTIAL_STORAGE} {FILE} --profile '
            f'{command_arg(profile_name)} '
            f'to change the setting, or {use_files}.'
        )
    return ConfigurationError(
        f"{reason} {CREDENTIAL_STORAGE_ENV_VAR}={DAEMON} can't be used for "
        f'it, so nothing was changed. To store them in files, {use_files}.'
    )


def refusal_error(refusal):
    """The ``ConfigurationError`` for a storage decision's ``Refusal``."""
    if refusal.code is RefusalCode.SSO_WITHOUT_ROLE_DAEMON:
        return sso_without_role_error(*refusal.args)
    if refusal.code is RefusalCode.NOT_ONE_VALUE:
        (where,) = refusal.args
        return ConfigurationError(
            f'Invalid value for {strip_control_characters(where)}: it '
            f'isn\'t a single value. Use '
            f'"{DAEMON}" or "{FILE}", on the same line as the key.'
        )
    value, where = refusal.args
    return ConfigurationError(
        f'Invalid value "{strip_control_characters(value)}" for '
        f'{strip_control_characters(where)}. '
        f'Use "{DAEMON}" or "{FILE}".'
    )


def raise_if_refused(decision):
    """``decision``, or its refusal raised (``refusal_error``). The one
    place a storage decision's refusal is raised."""
    # decide() returns a refusal instead of raising it, so every command
    # raises the same text from here, before it asks or changes anything.
    # For example, with AWS_CREDENTIAL_STORAGE=deamon, aws login --profile
    # dev fails before the region prompt with 'Invalid value "deamon" for
    # AWS_CREDENTIAL_STORAGE. Use "daemon" or "file".', and nothing is
    # signed in or written.
    if decision.refusal is not None:
        raise refusal_error(decision.refusal)
    return decision


def run_hint_start(error):
    """How a hint to run a command starts: with how to start the credential
    daemon first when ``error`` says it isn't running."""
    if isinstance(error, CredentialDaemonNotRunningError):
        hint = start_hint(error)
        if hint:
            return f'{hint} Then run'
    return 'Run'


def quoted_names(names):
    """Names, each in single quotes, joined with commas, with control
    characters removed: they come from config files and the credential
    daemon's credential/list."""
    return ', '.join(f"'{strip_control_characters(name)}'" for name in names)


def display_path(path):
    """``path`` as messages show it, with ``~`` for the home folder."""
    home = os.path.expanduser('~')
    if path.startswith(home + os.sep):
        return '~' + path[len(home) :]
    return path


def mark_created_by_cli(
    client, name, done='Signed in', clears='aws logout --all'
):
    """Tag credential ``name`` created-by=aws-cli after a bootstrap.

    The bootstrap sends no tags, so the credential keeps any it had, and
    this adds the CLI's. If the credential daemon doesn't tag it, the
    sign-in or store still worked, so this only warns: ``done`` says what
    worked, and ``clears`` names the command that signs out only tagged
    credentials, or is None when none does. Returns whether it was tagged.
    """
    if client.mark_created_by_cli(name):
        return True
    shown = strip_control_characters(name)
    message = (
        f"{done}, but the {CREDENTIAL_DAEMON} didn't tag '{shown}' "
        'created-by=aws-cli'
    )
    if clears is not None:
        message += f", so {clears} won't sign it out"
    message += (
        f'. To tag it: creds tag set --credential {shown} created-by=aws-cli'
    )
    uni_print(f'{message}\n', sys.stderr)
    return False


def join_names(names):
    """Names, each in single quotes, with "and" before the last."""
    if len(names) == 1:
        return quoted_names(names)
    return f'{quoted_names(names[:-1])} and {quoted_names(names[-1:])}'


def uses_phrase(names, still=True):
    """``'a' still uses it``, or ``'a' and 'b' still use it``, for the
    profiles that keep something the command left."""
    verb = 'uses' if len(names) == 1 else 'use'
    still = 'still ' if still else ''
    return f'{join_names(names)} {still}{verb} it'


def warn_ignored_next_to_daemon(profile_name, what, ignored, used):
    """Warn that profile ``profile_name`` also has ``what``, which the
    AWS CLI ignores (``ignored``, such as ``it``) because credential_daemon
    wins, but older tools use (``used``, such as ``that line``)."""
    uni_print(
        f"warning: profile '{profile_name}' also has {what}. The AWS CLI "
        f'ignores {ignored} and uses the {CREDENTIAL_DAEMON}, but older '
        f'SDKs and tools use {used} instead.\n',
        sys.stderr,
    )


def warn_unsupported_platform(profiles):
    """Warn that ``profiles`` use the credential daemon, which doesn't run on
    this platform (such as a config copied from a Mac to Windows), so their
    credentials can't be cleared here. A warning, not an error: running the
    command again can never help."""
    one = len(profiles) == 1
    uni_print(
        f"warning: {'profile' if one else 'profiles'} "
        f"{join_names(profiles)} {'uses' if one else 'use'} the "
        f"{CREDENTIAL_DAEMON}, which isn't available on this platform; "
        f"{'its' if one else 'their'} credentials can't be cleared "
        "here.\n",
        sys.stderr,
    )


def signed_out_count_message(count, what):
    """``Signed out of <count> <what>(s) in the credential daemon.``, for
    a sign-out of every session the CLI made, such as ``what`` session or
    SSO session."""
    plural = 's' if count != 1 else ''
    return (
        f'Signed out of {count} {what}{plural} in the {CREDENTIAL_DAEMON}.\n'
    )


def print_notice(text):
    uni_print(text, sys.stderr)


# The developer preview notice, as the credential daemon docs word it.
# The URL stays although the page isn't live yet: for example, before the
# docs launch it redirects to the AWS CLI user guide's start page. Kept so
# the text matches the docs word for word and needs no change at launch;
# the notice says what matters without the link.
PREVIEW_NOTICE = (
    'Note: The credential daemon support in this build is a developer '
    'preview under active development. Don\'t use it in production '
    'environments. For more information, see '
    'https://docs.aws.amazon.com/cli/latest/userguide/'
    'cli-authentication-credsd.html'
)


def print_preview_notice():
    """Say on stderr, on its own line, that credential daemon support is a
    developer preview.

    The support may still change, so the customer hears it each time they
    choose to use the credential daemon:

    - when ``aws configure credential-daemon install`` starts, after its
      refusals and release checks;
    - before each question about where to store credentials (``aws
      login``, and ``aws configure`` entering a profile's keys).

    Nothing else prints it. For example, ``aws login`` with no terminal
    asks nothing and stores in files as before, so it says nothing new.
    """
    print_notice(f'{PREVIEW_NOTICE}\n')


def confirm_session_overwrite(
    profile_name, old, new, is_tty=None, ask=None, notice=print_notice
):
    """Ask before a profile signs in as a different identity, in the words
    aws login uses for session files.

    With no terminal the answer is no, so a script never changes who a
    profile signs in as. ``notice`` gets the text that says so.
    """
    profile_name = strip_control_characters(profile_name)
    if (is_tty or is_stdin_a_tty)():
        return (ask or yes_no_choice)(
            f'\nProfile {profile_name} is already configured to use session '
            f'{old}. Do you want to overwrite it to use {new} instead? '
            f'(y/n): '
        )
    notice(
        f'\nProfile {profile_name} is already configured to use session '
        f'{old}. Run \'aws login\' in a terminal to overwrite it to use '
        f'{new}.\n'
    )
    return False


def confirm_delete_leftover(profile_name, path, is_tty=None, ask=None):
    """Offer to delete a session file an older CLI left next to a
    profile in the credential daemon.

    With no terminal the answer is no, so a script never deletes it.
    """
    if (is_tty or is_stdin_a_tty)():
        return (ask or yes_no_choice)(
            'Delete it? Older AWS CLIs then can\'t use this profile. [y/N] ',
            default=False,
        )
    uni_print(
        f'Run aws login in a terminal to delete it, or run aws logout '
        f'--profile {command_arg(profile_name)} to sign out and delete '
        f'it.\n',
        sys.stderr,
    )
    return False


def command_arg(name, platform=None):
    """A name from a config file in a command to paste: control
    characters removed, then quoted for the shell of ``platform`` (by
    default the one the CLI runs on)."""
    if not isinstance(name, str):
        return name
    # On Windows, compat_shell_quote adds double quotes only for a space or
    # a tab, so other cmd.exe metacharacters stay as they are: profile
    # 'a&b' prints as --profile a&b, which cmd.exe runs as aws ... --profile
    # a, then b. shell=True would escape them with carets, but carets break
    # the command in PowerShell. Only the SSO-without-role refusal can print
    # on Windows; the other commands come after a call to the credential
    # daemon, which doesn't run there. So names aren't escaped further.
    return compat_shell_quote(
        strip_control_characters(name), platform=platform
    )


class KeysErrorCode(enum.Enum):
    """Why a store of access keys didn't work, or why a command refused
    the keys typed for it, for ``keys_error``."""

    DAEMON_DOWN = 'daemon_down'
    NAME_TAKEN = 'name_taken'
    APPROVAL_NEEDED = 'approval_needed'
    STORE_FAILED = 'store_failed'
    REPLACE_APPROVAL = 'replace_approval'
    # Refusals before anything is sent or written (``keys.actions.Refuse``).
    BROKEN_POINTER = 'broken_pointer'
    BOTH_KEYS = 'both_keys'
    DEFAULT_SECTION_HIDDEN = 'default_section_hidden'
    POINTER_SECTION_HIDDEN = 'pointer_section_hidden'
    NAME_IN_USE = 'name_in_use'
    MOVE_BOTH_KEYS = 'move_both_keys'
    POINTER_NOT_KEYS = 'pointer_not_keys'
    POINTER_OTHER_KEYS = 'pointer_other_keys'
    TEMP_TO_DAEMON = 'temp_to_daemon'
    SET_REFUSED = 'set_refused'


def keys_error(error, profile_name):
    """The message for ``error``: a ``keys.store.KeysStoreError`` from a
    store of ``profile_name``'s keys, which ends saying nothing was saved
    to ~/.aws, or a ``keys.actions.Refuse``."""
    if error.code in _KEYS_REFUSAL_TEXTS:
        return _KEYS_REFUSAL_TEXTS[error.code](*error.args)
    return _KEYS_ERROR_TEXTS[error.code](error, _keys_not_stored(profile_name))


def keys_import_refused(refusals):
    """aws configure import refused the CSV before storing or writing
    anything: ``refusals`` has the message for each refused row, which
    names its profile."""
    lines = [f'Not imported: {message}' for message in refusals]
    lines.append('Nothing was imported.')
    return '\n'.join(lines)


def keys_import_same_credential(profiles, name):
    """aws configure import refused rows for ``profiles``: one profile
    twice, or two or more profiles whose keys would go to the one
    credential ``name`` in the credential daemon."""
    if len(set(profiles)) == 1:
        return (
            f"Profile '{strip_control_characters(profiles[0])}' is in the "
            'CSV more than once. Keep one row for it, then run this command '
            'again.'
        )
    return (
        f'Profiles {join_names(profiles)} in the CSV use the same '
        f"credential, '{strip_control_characters(name)}', and the "
        f'{CREDENTIAL_DAEMON} holds one pair of keys for it. Keep one row '
        'for them, then run this command again.'
    )


_IMPORT_AGAIN = (
    'run this command again with a CSV of only the rows not imported.'
)


def keys_import_stopped(error, profile_name, imported, not_imported):
    """aws configure import stopped at ``profile_name``, the first of
    ``not_imported``: ``error`` is the ``keys.store.KeysStoreError`` from
    its store. ``imported`` are the profiles done before it, which stay
    done."""
    rest = _import_rest(imported, not_imported)
    if error.code is KeysErrorCode.REPLACE_APPROVAL:
        # The rows already imported aren't sent again: each would be a
        # replace that can wait for another approval.
        return approval_message(
            error.error, f'{rest} After you approve, {_IMPORT_AGAIN}'
        )
    tail = (
        f"The keys for profile '{strip_control_characters(profile_name)}' "
        f'may not have been stored in the {CREDENTIAL_DAEMON}. {rest} Fix '
        f'that, then {_IMPORT_AGAIN}'
    )
    return _KEYS_ERROR_TEXTS[error.code](error, tail)


def keys_not_pointed(error, profile_name):
    """aws configure stored ``profile_name``'s keys, but the config write
    that points the profile at them failed with ``error``."""
    return (
        f'{_not_pointed(error, profile_name)} Fix that, then run this '
        'command again.'
    )


def keys_import_not_pointed(error, profile_name, imported, not_imported):
    """aws configure import stored ``profile_name``'s keys, the first of
    ``not_imported``, but the config write that points the profile at them
    failed with ``error``. ``imported`` are the profiles done before it,
    which stay done."""
    rest = _import_rest(imported, not_imported)
    return (
        f'{_not_pointed(error, profile_name)} {rest} Fix that, then '
        f'{_IMPORT_AGAIN}'
    )


def _not_pointed(error, profile_name):
    shown = strip_control_characters(profile_name)
    why = end_sentence(strip_control_characters(str(error)))
    return (
        f"The keys for profile '{shown}' are in the {CREDENTIAL_DAEMON}, "
        f"but the profile doesn't use them: it couldn't be pointed at "
        f'them. {why}'
    )


def keys_import_temporary_move(profile_name):
    """aws configure import refused to move ``profile_name`` to files with
    a temporary access key ID from the CSV."""
    return (
        f"Profile '{strip_control_characters(profile_name)}' can't move to "
        'files with a temporary access key ID from the CSV, which has no '
        'session token for it. To move it to files, run aws configure '
        f'--profile {command_arg(profile_name)}.'
    )


def keys_import_files_failed(error, imported, not_imported):
    """aws configure import couldn't write ``not_imported``'s rows to the
    files (``error``), after ``imported`` were done."""
    why = end_sentence(strip_control_characters(str(error)))
    rest = _import_rest(imported, not_imported)
    return f'{why} {rest} Fix that, then {_IMPORT_AGAIN}'


def _import_rest(imported, not_imported):
    parts = []
    if imported:
        parts.append(f'Imported: {join_names(imported)}.')
    parts.append(f'Not imported: {join_names(not_imported)}.')
    return ' '.join(parts)


def keys_not_removed_error(where, why):
    """The keys are in the credential daemon, but the old ones in
    ``where`` (such as ``~/.aws/credentials [dev]``) couldn't be removed:
    ``why``, an error or a sentence."""
    return (
        f'The old keys in {where} couldn\'t be removed: '
        f'{end_sentence(strip_control_characters(str(why)))} Remove them '
        'from that section yourself.'
    )


def keys_kept_error(where, why):
    """The keys are in the credential daemon, but the old ones in
    ``where`` were kept, because removing them now could leave the
    profile with no credentials: ``why``."""
    return f'Kept the old keys in {where}: {end_sentence(why)}'


def pointer_not_read_reason(config_file, name, profile_name):
    """Why the old keys were kept when the config file the CLI reads
    doesn't name the stored credential."""
    return (
        f'{strip_control_characters(config_file)} doesn\'t have '
        f'credential_daemon = {strip_control_characters(name)} for profile '
        f"'{strip_control_characters(profile_name)}', so the profile still "
        'uses them'
    )


KEYS_CHANGED_REASON = 'they changed while aws configure ran'
UNEDITABLE_SECTION_REASON = (
    "the AWS CLI can't edit that section as it's written"
)


def reread_failed_reason(error):
    """Why the old keys were kept when the files couldn't be read again
    after the config write: ``error``, such as a ``ConfigParseError``."""
    return (
        "the AWS CLI couldn't read the files again "
        f'({strip_control_characters(str(error))})'
    )


def two_sections_reason(config_file, profile_name):
    """Why the old keys were kept when the config file has a second
    section for the profile after the write, such as [default] next to
    [profile default]."""
    return (
        f'{strip_control_characters(config_file)} now has two sections for '
        f"profile '{strip_control_characters(profile_name)}'"
    )


def still_there_reason(names):
    """Why a removal didn't work: the edit would leave ``names`` in the
    section."""
    verb = 'is' if len(names) == 1 else 'are'
    return f'{" and ".join(names)} {verb} still there'


def other_case_reason(names):
    """Why the old keys weren't removed: ``names``, as written, aren't in
    lowercase, so the writer can't remove them."""
    verb = "isn't" if len(names) == 1 else "aren't"
    return (
        f"{' and '.join(names)} {verb} in lowercase, so the AWS CLI can't "
        'remove the keys there'
    )


def _keys_not_stored(profile_name):
    return (
        f"The keys for profile '{strip_control_characters(profile_name)}' "
        f'may not have been stored in the {CREDENTIAL_DAEMON}, and nothing '
        'was saved to ~/.aws.'
    )


def _keys_daemon_down(error, not_stored):
    return f'{daemon_down_message(error.error)} {not_stored}'


def _keys_store_failed(error, not_stored):
    # The message may quote the daemon.
    shown = strip_control_characters(str(error.error))
    return f'{end_sentence(shown)} {not_stored}'


def _keys_name_taken(error, not_stored):
    return _name_taken_text(error.name, (), error.device, not_stored)


def _keys_name_in_use(name, users, device, stored):
    # Refused before anything is sent, so unlike a store that fails, it
    # doesn't say the keys may not have been stored: for example, keys.dev
    # named by [profile ci] ends at "Use another profile name."
    if stored:
        return _name_taken_text(name, users, device)
    # Only another profile's credential_daemon has the name so far.
    verb = 'uses' if len(users) == 1 else 'use'
    noun = 'Profile' if len(users) == 1 else 'Profiles'
    return (
        f'{noun} {join_names(users)} already {verb} the name '
        f"'{strip_control_characters(name)}' in the {CREDENTIAL_DAEMON}. "
        f'Use another profile name.{_device_hint(device)}'
    )


def _device_hint(device):
    if device is None:
        return ''
    # The other profile needs the device too, or its keys are stored
    # without one.
    return ' Set mfa_serial on it first.'


def _name_taken_text(name, users, device, not_stored=None):
    # ``not_stored`` is said for a store that failed, between the name and
    # "Use another profile name."
    used_by = ''
    if users:
        # The profiles that name it would switch to the new keys, so it
        # isn't replaced, and the message says which they are.
        noun = 'profile' if len(users) == 1 else 'profiles'
        used_by = f' (used by {noun} {join_names(users)})'
    said = f'{not_stored} ' if not_stored else ''
    return (
        f"The {CREDENTIAL_DAEMON} already has a credential named "
        f"'{strip_control_characters(name)}'{used_by}. {said}Use another "
        f'profile name.{_device_hint(device)}'
    )


def _keys_replace_approval(error, not_stored):
    # Nothing was replaced or written; the credential daemon approves only
    # the same request again, region included. The region typed on this
    # run isn't saved, so it's named: for example, eu-west-1 typed over a
    # configured us-west-2 needs eu-west-1 typed again, as Enter would
    # send us-west-2 and ask for a new approval.
    region = strip_control_characters(error.region)
    return approval_message(
        error.error,
        'After you approve, run this command again with the same keys and '
        f'region {region}.',
    )


def _keys_pointer_not_keys(profile_name, name):
    return (
        f"Profile '{strip_control_characters(profile_name)}' signs in "
        f'through the {CREDENTIAL_DAEMON} (credential_daemon = '
        f"{strip_control_characters(name)}), and access keys can't replace "
        'a sign-in. To use keys for it, remove credential_daemon from the '
        'profile, then run this command again.'
    )


def _keys_pointer_other_keys(profile_name, name):
    return (
        f"Profile '{strip_control_characters(profile_name)}' uses access "
        f'keys that another tool stored in the {CREDENTIAL_DAEMON} '
        f'(credential_daemon = {strip_control_characters(name)}), so the '
        "AWS CLI doesn't replace them. Replace them with that tool, or run "
        'aws configure --profile NEW-NAME to store the keys in a new '
        'profile.'
    )


# For ``keys.actions``: AWS_CREDENTIAL_STORAGE decides the profile's storage.
STORAGE_ENV = 'env'


def _keys_temp_to_daemon(profile_name, name, storage_set_in):
    # The way to files changes the setting that decides: the variable wins
    # over credential_storage, and ~/.aws/credentials over ~/.aws/config,
    # where aws configure set writes it, so that command wouldn't help.
    if storage_set_in == STORAGE_ENV:
        way = 'run this command again with AWS_CREDENTIAL_STORAGE=file'
    elif storage_set_in is not None:
        way = (
            'set credential_storage = file in '
            f'{strip_control_characters(storage_set_in)}, then run this '
            'command again'
        )
    else:
        way = (
            'run aws configure set credential_storage file --profile '
            f'{command_arg(profile_name)} and then run this command again'
        )
    return (
        f"Profile '{strip_control_characters(profile_name)}' uses keys in "
        f'the {CREDENTIAL_DAEMON} (credential_daemon = '
        f"{strip_control_characters(name)}), which doesn't take temporary "
        f'keys. To keep them in files, {way}.'
    )


def _keys_move_both_keys(profile_name):
    return (
        f"To move profile '{strip_control_characters(profile_name)}' to "
        'files, enter both the access key ID and the secret access key.'
    )


def keys_pointer_left_error(config_file, name, profile_name):
    """After a move back to files, the config file still names ``name``
    for ``profile_name``, so the profile still uses the credential
    daemon."""
    shown = strip_control_characters(name)
    return (
        f"Profile '{strip_control_characters(profile_name)}' still uses "
        f'the {CREDENTIAL_DAEMON}: the AWS CLI couldn\'t remove '
        f'credential_daemon = {shown} from '
        f'{strip_control_characters(config_file)}. Remove that line '
        f'yourself; {shown} stays in the {CREDENTIAL_DAEMON}, and the new '
        'keys are in the files.'
    )


def keys_move_kept(profile_name, name, why, config_file=None):
    """A move back to files wrote ``profile_name``'s keys to the files but
    kept the profile on credential ``name``: ``why``, a sentence or an
    error. ``config_file``, as the setting shows it, when the credentials
    file the session reads has the new keys, so only credential_daemon is
    left to remove; None when it doesn't, so aws configure is run again."""
    shown = strip_control_characters(name)
    kept = (
        f"Profile '{strip_control_characters(profile_name)}' still uses "
        f'{shown} in the {CREDENTIAL_DAEMON}, which keeps it: '
        f'{end_sentence(strip_control_characters(str(why)))}'
    )
    if config_file is None:
        return (
            f'{kept} To move it to files, run aws configure --profile '
            f'{command_arg(profile_name)}.'
        )
    return (
        f"{kept} The new keys are in the files. Once that's fixed, remove "
        f'credential_daemon = {shown} from '
        f'{strip_control_characters(config_file)} yourself; {shown} stays '
        f'in the {CREDENTIAL_DAEMON}.'
    )


def keys_not_written_reason(
    credentials_file, written_to, profile_name, keys='the new keys'
):
    """Why a move back was kept: ``credentials_file``, the one the AWS CLI
    reads, doesn't have ``keys``, the keys just written. ``written_to`` is
    the file they went to when it's another one, else None."""
    reason = (
        f'{strip_control_characters(credentials_file)} '
        f"[{strip_control_characters(profile_name)}] doesn't have {keys}"
    )
    if written_to is not None:
        # Such as AWS_SHARED_CREDENTIALS_FILE='$HOME/.aws/credentials': the
        # write doesn't expand $HOME, so running the command again would
        # write the keys there again. The plaintext copy there is named so
        # it can be removed.
        reason += (
            f', which went to {strip_control_characters(written_to)}. '
            'Remove them from that file, and set '
            'AWS_SHARED_CREDENTIALS_FILE to a path with no environment '
            'variables'
        )
    return reason


def keys_token_left_reason(where):
    """Why a move back was kept: ``where`` has an old session token next
    to the keys just written."""
    # aws configure removes only aws_session_token, so a run again would
    # stop here again until the token is gone.
    return (
        f'{where} also has an old session token, which would be sent with '
        'the new keys. Remove it from there'
    )


def keys_removal_approval(error, name):
    """After a move back to files, the credential daemon holds the removal
    of ``name`` for the customer's approval (``error``)."""
    shown = strip_control_characters(name)
    return removal_approval_message(
        error,
        f'To remove {shown} from the {CREDENTIAL_DAEMON}, approve it:',
        f'{shown} stays in the {CREDENTIAL_DAEMON} until you approve. No '
        'profile uses it.',
    )


def keys_not_removed_from_daemon(name, error):
    """After a move back to files, removing ``name`` from the credential
    daemon failed with ``error``."""
    shown = strip_control_characters(name)
    return (
        f"Couldn't remove {shown} from the {CREDENTIAL_DAEMON}: "
        f'{end_sentence(strip_control_characters(str(error)))} It\'s still '
        'there, and no profile uses it.'
    )


def _keys_both_keys(profile_name):
    return (
        f"To store keys for profile '{strip_control_characters(profile_name)}'"
        f' in the {CREDENTIAL_DAEMON}, enter both the access key ID and the '
        'secret access key.'
    )


def _keys_default_section_hidden(config_file, section):
    # The section as written, why only one section would be used after the
    # write, and the edit that fixes it.
    section = f'[{strip_control_characters(section)}]'
    return (
        "Profile 'default' has its keys in "
        f'{strip_control_characters(config_file)} {section}, but aws '
        'configure writes the default profile to [default], '
        f'{_only_section_used(section, "[default]")}'
    )


def _keys_pointer_section_hidden(profile_name, config_file, section, target):
    # As _keys_default_section_hidden, for credential_daemon in a section
    # aws configure doesn't write to.
    section = f'[{strip_control_characters(section)}]'
    target = f'[{strip_control_characters(target)}]'
    return (
        f"Profile '{strip_control_characters(profile_name)}' is in "
        f'{strip_control_characters(config_file)} {section}, but aws '
        f'configure writes it to {target}, '
        f'{_only_section_used(section, target)}'
    )


def _only_section_used(section, target):
    return (
        'which would then be the only section used. Rename '
        f'{section} to {target}, then run the command again.'
    )


def _keys_set_refused(profile_name):
    return (
        f"The {CREDENTIAL_DAEMON} doesn't support aws configure set for "
        'access keys. To store or replace the keys for profile '
        f"'{strip_control_characters(profile_name)}', run aws configure "
        f'--profile {command_arg(profile_name)} or aws configure import --csv.'
    )


_KEYS_REFUSAL_TEXTS = {
    # The config error every tool gives for it, as is.
    KeysErrorCode.BROKEN_POINTER: str,
    KeysErrorCode.BOTH_KEYS: _keys_both_keys,
    KeysErrorCode.DEFAULT_SECTION_HIDDEN: _keys_default_section_hidden,
    KeysErrorCode.POINTER_SECTION_HIDDEN: _keys_pointer_section_hidden,
    KeysErrorCode.NAME_IN_USE: _keys_name_in_use,
    KeysErrorCode.MOVE_BOTH_KEYS: _keys_move_both_keys,
    KeysErrorCode.POINTER_NOT_KEYS: _keys_pointer_not_keys,
    KeysErrorCode.POINTER_OTHER_KEYS: _keys_pointer_other_keys,
    KeysErrorCode.TEMP_TO_DAEMON: _keys_temp_to_daemon,
    KeysErrorCode.SET_REFUSED: _keys_set_refused,
}

_KEYS_ERROR_TEXTS = {
    KeysErrorCode.DAEMON_DOWN: _keys_daemon_down,
    KeysErrorCode.NAME_TAKEN: _keys_name_taken,
    # A store held for approval means something else stored the name
    # since the list, so it's said as a name taken.
    KeysErrorCode.APPROVAL_NEEDED: _keys_name_taken,
    KeysErrorCode.STORE_FAILED: _keys_store_failed,
    KeysErrorCode.REPLACE_APPROVAL: _keys_replace_approval,
}


class MigrateErrorCode(enum.Enum):
    """Why aws configure migrate-to-credential-daemon didn't move a
    profile, for ``migrate_error``."""

    # args: (error,)
    DAEMON_DOWN = 'daemon_down'
    # args: (error,)
    FILES_UNREADABLE = 'files_unreadable'
    # args: ()
    STORAGE_ENV_FILE = 'storage_env_file'
    # args: ()
    NO_PROFILE_NAMED = 'no_profile_named'
    # args: ()
    PROFILE_AND_ALL = 'profile_and_all'
    # args: (config_file, profile)
    TWO_SECTIONS = 'two_sections'
    # args: (profile, wheres)
    SPLIT_PAIR = 'split_pair'
    # args: (profile,)
    FILE_STORAGE = 'file_storage'
    # args: (profile, setting)
    OTHER_SOURCE = 'other_source'
    # args: (profile,)
    TEMPORARY = 'temporary'
    # args: (profile,)
    MFA_NOT_YET = 'mfa_not_yet'
    # args: (profile, name)
    POINTS_AT_NOTHING = 'points_at_nothing'
    # args: (profile, name)
    REPLACE_MISSING_NOT_YET = 'replace_missing_not_yet'
    # args: (profile, name, error, left)
    READ_BACK_FAILED = 'read_back_failed'
    # args: (name, error, left)
    POINTER_NOT_WRITTEN = 'pointer_not_written'
    # args: (error,)
    REPLACE_APPROVAL = 'replace_approval'
    # args: ()
    NO_TERMINAL = 'no_terminal'
    # args: (message,)
    NOT_MOVED = 'not_moved'


MIGRATE_NOTHING_MOVED = 'Nothing was moved.'
MIGRATE_KEYS_CHANGED_REASON = 'they changed while this command ran'


def migrate_error(code, *args):
    """The message for ``code`` (``MigrateErrorCode``) and its ``args``.
    Each is for a profile that wasn't moved, and its files are as they
    were."""
    return _MIGRATE_ERROR_TEXTS[code](*args)


def _migrate_daemon_down(error):
    # As keys' own text, which says how to start the credential daemon,
    # or that it doesn't run here; then what this command left as it was.
    if isinstance(error, DAEMON_UNAVAILABLE_ERRORS):
        text = daemon_down_message(error)
    else:
        text = end_sentence(strip_control_characters(str(error)))
    return f'{text} {MIGRATE_NOTHING_MOVED}'


def _migrate_files_unreadable(error):
    shown = end_sentence(strip_control_characters(str(error)))
    return f'{shown} {MIGRATE_NOTHING_MOVED}'


def _migrate_storage_env_file():
    return (
        f'{CREDENTIAL_STORAGE_ENV_VAR}={FILE} is set. Unset it or set it to '
        f'{DAEMON}, then run this command again.'
    )


def _migrate_no_profile_named():
    return 'Name the profiles to move: add --profile NAME or --all.'


def _migrate_profile_and_all():
    return 'Use --all or --profile, not both.'


def _migrate_two_sections(config_file, profile_name):
    return (
        f'{strip_control_characters(config_file)} has two sections for '
        f"profile '{strip_control_characters(profile_name)}'. Fix the file, "
        'then run this command again.'
    )


def _migrate_split_pair(profile_name, wheres):
    return (
        f"Profile '{strip_control_characters(profile_name)}' has parts of "
        f'an access key pair in {" and ".join(wheres)}, so the AWS CLI '
        "can't use them as a pair. Put both keys in one section, then run "
        'this command again.'
    )


def _migrate_file_storage(profile_name):
    return (
        f"Profile '{strip_control_characters(profile_name)}' has "
        f'{CREDENTIAL_STORAGE} = {FILE}, so its keys stay in files. To move '
        f'them, remove {CREDENTIAL_STORAGE} from the profile or set it to '
        f'{DAEMON}, then run this command again.'
    )


def _migrate_other_source(profile_name, setting):
    return (
        f"Profile '{strip_control_characters(profile_name)}' uses "
        f"{setting}, so the AWS CLI doesn't use its keys. "
        f'{MIGRATE_NOTHING_MOVED}'
    )


def _migrate_temporary(profile_name):
    return (
        f"Profile '{strip_control_characters(profile_name)}' has temporary "
        'keys (an ASIA key ID or a session token); the '
        f'{CREDENTIAL_DAEMON} stores only long-term keys. '
        f'{MIGRATE_NOTHING_MOVED}'
    )


def _migrate_mfa_not_yet(profile_name):
    return (
        f"Profile '{strip_control_characters(profile_name)}' has "
        "mfa_serial, and this command can't move a profile with an MFA "
        f'device yet. {MIGRATE_NOTHING_MOVED} To store its keys with the '
        f'device, run aws configure --profile {command_arg(profile_name)} '
        'and enter them.'
    )


def _migrate_points_at_nothing(profile_name, name):
    return (
        f'{CREDENTIAL_DAEMON_KEY} = {strip_control_characters(name)} names '
        f'nothing in the {CREDENTIAL_DAEMON}, and there are no keys in '
        "files to move. Enter the keys with 'aws configure --profile "
        f"{command_arg(profile_name)}'."
    )


def _migrate_replace_missing_not_yet(profile_name, name):
    return (
        f'{CREDENTIAL_DAEMON_KEY} = {strip_control_characters(name)} names '
        f'nothing in the {CREDENTIAL_DAEMON}. {MIGRATE_NOTHING_MOVED} '
        f'Remove {CREDENTIAL_DAEMON_KEY} from profile '
        f"'{strip_control_characters(profile_name)}', then run this command "
        'again.'
    )


def _left_in_daemon(name, left):
    if not left:
        return ''
    return (
        f' {strip_control_characters(name)} may still be in the '
        f'{CREDENTIAL_DAEMON}; no profile names it.'
    )


def _migrate_read_back_failed(profile_name, name, error, left):
    reason = strip_control_characters(str(error))
    return (
        f"The {CREDENTIAL_DAEMON} couldn't get credentials with the keys of "
        f"profile '{strip_control_characters(profile_name)}' ({reason}). "
        f'{MIGRATE_NOTHING_MOVED}{_left_in_daemon(name, left)}'
    )


def _migrate_pointer_not_written(name, error, left):
    shown = end_sentence(strip_control_characters(str(error)))
    return f'{shown} {MIGRATE_NOTHING_MOVED}{_left_in_daemon(name, left)}'


def _migrate_replace_approval(error):
    # The credential daemon approves only the same request again; the
    # next run sends the same keys and region from the same files.
    return approval_message(
        error,
        f'{MIGRATE_NOTHING_MOVED} After you approve, run this command again.',
    )


def _migrate_no_terminal():
    return f'{MIGRATE_NOTHING_MOVED} To move without a question, add --yes.'


def _migrate_not_moved(message):
    shown = end_sentence(strip_control_characters(message))
    return f'{shown} {MIGRATE_NOTHING_MOVED}'


_MIGRATE_ERROR_TEXTS = {
    MigrateErrorCode.DAEMON_DOWN: _migrate_daemon_down,
    MigrateErrorCode.FILES_UNREADABLE: _migrate_files_unreadable,
    MigrateErrorCode.STORAGE_ENV_FILE: _migrate_storage_env_file,
    MigrateErrorCode.NO_PROFILE_NAMED: _migrate_no_profile_named,
    MigrateErrorCode.PROFILE_AND_ALL: _migrate_profile_and_all,
    MigrateErrorCode.TWO_SECTIONS: _migrate_two_sections,
    MigrateErrorCode.SPLIT_PAIR: _migrate_split_pair,
    MigrateErrorCode.FILE_STORAGE: _migrate_file_storage,
    MigrateErrorCode.OTHER_SOURCE: _migrate_other_source,
    MigrateErrorCode.TEMPORARY: _migrate_temporary,
    MigrateErrorCode.MFA_NOT_YET: _migrate_mfa_not_yet,
    MigrateErrorCode.POINTS_AT_NOTHING: _migrate_points_at_nothing,
    MigrateErrorCode.REPLACE_MISSING_NOT_YET: _migrate_replace_missing_not_yet,
    MigrateErrorCode.READ_BACK_FAILED: _migrate_read_back_failed,
    MigrateErrorCode.POINTER_NOT_WRITTEN: _migrate_pointer_not_written,
    MigrateErrorCode.REPLACE_APPROVAL: _migrate_replace_approval,
    MigrateErrorCode.NO_TERMINAL: _migrate_no_terminal,
    MigrateErrorCode.NOT_MOVED: _migrate_not_moved,
}
