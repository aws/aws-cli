# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What the CLI says and asks about the credential daemon."""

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
from botocore.credential_daemon.transport import (
    UNSIGNED_BUILD_ONLY_AT_SYSTEM_SOCKET,
)
from botocore.credential_daemon.trust import MACOS_OWN_SOCKET_PATH
from botocore.exceptions import (
    CredentialDaemonError,
    CredentialDaemonNotRunningError,
    CredentialDaemonProtocolError,
    CredentialDaemonProviderRefusedError,
    CredentialDaemonUnsupportedPlatformError,
    CredentialDaemonUntrustedSocketError,
)

from awscli.compat import compat_shell_quote
from awscli.customizations.credential_daemon.platform import (
    install_supported,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    CREDENTIAL_STORAGE_ENV_VAR,
    DAEMON,
    FILE,
    StorageDecisionSource,
    StorageRefusalCode,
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
# The one remedy every not-running message gives; messages build on it.
INSTALL_REMEDY = f"install it with '{INSTALL_COMMAND}'"
LINK_REMEDY = f"link its socket with '{LINK_COMMAND}'"
SOCKET_ENV_VAR_REMEDY = f'set {DAEMON_SOCKET_ENV_VAR}'
NOT_RUNNING_REMEDY = (
    f'{INSTALL_REMEDY}, {LINK_REMEDY}, or {SOCKET_ENV_VAR_REMEDY}'
)
# What to do when the daemon isn't running or doesn't answer.
START_HINT = f'Start the credential daemon, or {NOT_RUNNING_REMEDY}.'
# What link says when no socket is there to link.
NO_SOCKET_TO_LINK_HINT = (
    f'Start the credential daemon, or {INSTALL_REMEDY}, or '
    f'{SOCKET_ENV_VAR_REMEDY}.'
)
# What to do when no location applies.
NO_SOCKET_HINT = f'To use the credential daemon, {NOT_RUNNING_REMEDY}.'
# What to do when the process serving the socket isn't the signed daemon
# (macOS).
SIGNED_RELEASE_HINT = f'Install the signed release with "{INSTALL_COMMAND}".'
ACCEPT_UNSIGNED_BUILD_OPTION = '--trust-unsigned-credential-daemon-build'
_UNSIGNED_AT_SYSTEM_SOCKET = (
    f'The credential daemon at {MACOS_OWN_SOCKET_PATH} isn\'t the signed '
    'release.'
)
_INSTALL_SIGNED_RELEASE = (
    f" To install the signed release, run '{INSTALL_COMMAND}'."
)
_USE_UNSIGNED_ANYWAY = (
    ' To use this unsigned build anyway, run the command again with '
    f'{ACCEPT_UNSIGNED_BUILD_OPTION}.'
)
UNSIGNED_BUILD_ELSEWHERE_START = (
    f'{ACCEPT_UNSIGNED_BUILD_OPTION} only applies to the credential daemon '
    f'at {MACOS_OWN_SOCKET_PATH}.'
)
_RUN_WITHOUT_THE_OPTION = (
    f' To use this one, run the command again without '
    f'{ACCEPT_UNSIGNED_BUILD_OPTION}.'
)
_UNSIGNED_BUILD_WARNING_START = (
    f'warning: the credential daemon at {MACOS_OWN_SOCKET_PATH} is an '
    "unsigned build; its code signature isn't checked."
)
_EVERYDAY_INSTALL = (
    f" For everyday use, install the signed release with '{INSTALL_COMMAND}'."
)


def _install_advice(advice):
    # Left out where install has no release (an Intel Mac).
    return advice if install_supported() else ''


def unsigned_system_daemon_message():
    """What to do about an unsigned build at the macOS system socket."""
    return (
        f'{_UNSIGNED_AT_SYSTEM_SOCKET}'
        f'{_install_advice(_INSTALL_SIGNED_RELEASE)}{_USE_UNSIGNED_ANYWAY}'
    )


def unsigned_build_warning_text():
    """The warning for a command that used an unsigned build."""
    return (
        f'{_UNSIGNED_BUILD_WARNING_START}'
        f'{_install_advice(_EVERYDAY_INSTALL)}\n'
    )


# credential_storage = daemon would refuse the next sign-in too, so it's named.
USE_FILES_HERE_HINT = (
    'To use it on this machine, use files for it: remove '
    f'{CREDENTIAL_DAEMON_KEY} from the profile and any credential_storage = '
    'daemon (or set it to file), then sign in again or enter its keys with '
    "'aws configure'."
)
# For when AWS_CREDENTIAL_STORAGE=daemon chose the daemon: it wins over the
# profile.
USE_FILES_HERE_ENV_HINT = (
    'To use it on this machine, use files for it: remove '
    f'{CREDENTIAL_DAEMON_KEY} from the profile and run the command again '
    'with AWS_CREDENTIAL_STORAGE=file.'
)


def start_hint(error):
    """What to tell the customer to do about a not-running ``error``, or '' if it says it."""
    hint = getattr(error, 'hint', None)
    return START_HINT if hint is None else hint


def uninstalled_link_hint():
    """What to do about a link whose daemon is gone or stopped."""
    return (
        f'{START_HINT} If you uninstalled it, remove the link with '
        f"'{LINK_REMOVE_COMMAND}'."
    )


def with_cli_advice(error):
    """``error`` with the CLI's advice for what was found at the socket, or itself if none."""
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
    if situation == SocketSituation.UNSIGNED_SYSTEM_DAEMON:
        return _rebuilt(error, unsigned_system_daemon_message())
    if situation == SocketSituation.UNSIGNED_BUILD_ELSEWHERE:
        message = str(error)
        if not message.startswith(UNSIGNED_BUILD_ONLY_AT_SYSTEM_SOCKET):
            return error
        rest = message.removeprefix(UNSIGNED_BUILD_ONLY_AT_SYSTEM_SOCKET)
        # The situation stays, so the storage question refuses too.
        return _rebuilt(
            error,
            f'{UNSIGNED_BUILD_ELSEWHERE_START}{rest}{_RUN_WITHOUT_THE_OPTION}',
            situation=situation,
        )
    return error


def without_start_remedy(error):
    """``error`` without the start remedy botocore ends a failed connect or timeout with."""
    # The CLI's START_HINT says the same with its commands, so botocore's
    # remedy is dropped to avoid saying it twice.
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
    """Raise a connection error from botocore's client again, as ``with_cli_advice`` words it."""
    try:
        yield
    except CredentialDaemonError as e:
        advised = with_cli_advice(e)
        if advised is e:
            raise
        raise advised.with_traceback(e.__traceback__) from e.__cause__


# The errors a command reports as the credential daemon being unavailable.
DAEMON_UNAVAILABLE_ERRORS = (
    CredentialDaemonNotRunningError,
    CredentialDaemonUntrustedSocketError,
    CredentialDaemonUnsupportedPlatformError,
)


def daemon_down_message(error, files_command=None):
    """What to say when the credential daemon is unavailable."""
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
        # A saved daemon answer refuses rather than falling back to files, so
        # the error offers both ways on.
        try_again = f'Then try again, or to use files: {files_command}'
    hint = start_hint(error)
    if not hint:
        return f'{error} {try_again}'
    return f'{error} {hint} {try_again}'


def check_credential_daemon_ready(client, files_command=None):
    """Fail before the command asks for input if the daemon isn't there for ``client``'s next call."""
    with daemon_down_is_configuration_error(files_command=files_command):
        client.probe()


@contextlib.contextmanager
def daemon_down_is_configuration_error(other_errors=False, files_command=None):
    """Turn an unavailable daemon into a ``ConfigurationError``; with ``other_errors``, any daemon error."""
    try:
        yield
    except DAEMON_UNAVAILABLE_ERRORS as e:
        raise ConfigurationError(daemon_down_message(e, files_command)) from e
    except CredentialDaemonError as e:
        if not other_errors:
            raise
        raise ConfigurationError(str(e)) from e


def required_progress_text(progress, key, error_msg):
    """The text a progress message sent under ``key``, with control characters removed."""
    value = progress.get(key)
    if not isinstance(value, str) or not strip_control_characters(value):
        raise CredentialDaemonProtocolError(error_msg=error_msg)
    return strip_control_characters(value)


def unavailable_here_error(subject=None, way_out=None):
    """The refusal where the credential daemon doesn't run, for ``subject``."""
    return ConfigurationError(unavailable_here_message(subject, way_out))


def removal_approval_message(error, why, until):
    """What to say when the daemon holds a ``credential/remove`` for approval."""
    return approval_message(error, until, why)


def approval_message(error, until, why=None):
    """What to say when the daemon holds a request for the customer's approval."""
    instructions = approval_instructions(error.data)
    # Without ``why``, the daemon's message says it, as it names each change.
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


def copy_left_on_unsupported_platform(subject, where, name):
    return (
        f'warning: {strip_control_characters(subject)} moved to {where}. '
        f'Its copy in the {CREDENTIAL_DAEMON} '
        f'(credential {quoted_names([name])}) can\'t be cleared on this '
        f'platform; clear it on the machine where the {CREDENTIAL_DAEMON} '
        'runs.'
    )


def copy_left_uninstalled(socket_path, name, what="this profile's credential"):
    shown = strip_control_characters(socket_path or SHOWN_HOME_SOCKET)
    return (
        f'Note: no {CREDENTIAL_DAEMON} is running at {shown}, so its old '
        f'copy of {strip_control_characters(what)} wasn\'t cleared. If the '
        f'{CREDENTIAL_DAEMON} runs elsewhere (for example, on the host of '
        f'this container), clear credential {quoted_names([name])} there.'
    )


def warn_if_sso_session_live(name, result):
    """Warn when SSO didn't end the session signed out of ``name``."""
    warning = sso_session_live_warning(name, result)
    if warning is not None:
        uni_print(f'{warning}\n', sys.stderr)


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
    """What to say when ``subject`` moved back to files at ``where`` and its daemon copy was cleared."""
    return f'Moved {subject} out of the {CREDENTIAL_DAEMON} and into {where}.'


def copy_not_cleared_message(subject, where, error, name, hint=''):
    """What to say when ``subject`` moved to ``where`` but clearing its copy failed."""
    return (
        f'Moved {subject} to {where}, but the copy in the '
        f"{CREDENTIAL_DAEMON} wasn't cleared: {end_sentence(str(error))} "
        f"It's still there as credential '{name}'.{hint}"
    )


def use_files_hint(files_command=None):
    """How to use files instead, naming only what works for the command."""
    # No files_command means AWS_CREDENTIAL_STORAGE=daemon chose the daemon: it
    # wins over the config.
    if files_command is None:
        return (
            'To use files for it, run the command again with '
            'AWS_CREDENTIAL_STORAGE=file.'
        )
    return f'To use files for it: {files_command}'


def redirect_port_refused_error():
    """The refusal of a --redirect-port the daemon can't listen on."""
    return ParamValidationError(
        f'--redirect-port must be between 1024 and 65535 when the '
        f'{CREDENTIAL_DAEMON} signs you in.'
    )


def sso_without_role_reason(profile_name, key):
    """Why a profile with ``key`` and no account or role keeps its credentials in files."""
    return (
        f"Profile '{strip_control_characters(profile_name)}' has {key} "
        f'without an account or role, so the credential daemon can\'t '
        f'serve its credentials.'
    )


def sso_without_role_error(profile_name, key, source):
    """The ``ConfigurationError`` for storing an account-less, role-less SSO profile's keys in the daemon."""
    reason = sso_without_role_reason(profile_name, key)
    use_files = (
        f'run the command again with {CREDENTIAL_STORAGE_ENV_VAR}={FILE}'
    )
    # The message names what said daemon and the matching fix:
    # AWS_CREDENTIAL_STORAGE wins over the setting, so changing it alone won't help.
    if source is StorageDecisionSource.SAVED:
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
    """The ``ConfigurationError`` for a storage decision's ``StorageRefusal``."""
    if refusal.code is StorageRefusalCode.SSO_WITHOUT_ROLE_DAEMON:
        return sso_without_role_error(*refusal.args)
    if refusal.code is StorageRefusalCode.NOT_ONE_VALUE:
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
    """``decision``, or its refusal raised."""
    # decide() returns a refusal instead of raising it, so every command raises
    # the same text from here.
    if decision.refusal is not None:
        raise refusal_error(decision.refusal)
    return decision


def run_hint_start(error):
    """How a hint to run a command starts."""
    if isinstance(error, CredentialDaemonNotRunningError):
        hint = start_hint(error)
        if hint:
            return f'{hint} Then run'
    return 'Run'


def quoted_names(names):
    """Names, each in single quotes, joined with commas, with control characters removed."""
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
    """Tag credential ``name`` created-by=aws-cli after a bootstrap; warn if that fails."""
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
    return and_list([quoted_names([name]) for name in names])


def and_list(words):
    """Words with commas between them and "and" before the last."""
    if len(words) == 1:
        return words[0]
    return f'{", ".join(words[:-1])} and {words[-1]}'


def uses_phrase(names, still=True):
    """``'a' still uses it``, or ``'a' and 'b' still use it``."""
    verb = 'uses' if len(names) == 1 else 'use'
    still = 'still ' if still else ''
    return f'{join_names(names)} {still}{verb} it'


def warn_ignored_next_to_daemon(profile_name, what, ignored, used):
    """Warn that profile ``profile_name`` also has ``what``, which the CLI ignores but older tools use."""
    uni_print(
        f"warning: profile '{profile_name}' also has {what}. The AWS CLI "
        f'ignores {ignored} and uses the {CREDENTIAL_DAEMON}, but older '
        f'SDKs and tools use {used} instead.\n',
        sys.stderr,
    )


def warn_unsupported_platform(profiles):
    """Warn that ``profiles`` use the daemon, which doesn't run on this platform."""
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
    """``Signed out of <count> <what>(s) in the credential daemon.``"""
    plural = 's' if count != 1 else ''
    return (
        f'Signed out of {count} {what}{plural} in the {CREDENTIAL_DAEMON}.\n'
    )


def print_notice(text):
    uni_print(text, sys.stderr)


# The developer preview notice, as the credential daemon docs word it.
PREVIEW_NOTICE = (
    'Note: The credential daemon support in this build is a developer '
    'preview under active development. Don\'t use it in production '
    'environments. For more information, see '
    'https://docs.aws.amazon.com/cli/latest/userguide/'
    'cli-authentication-credsd.html'
)


def print_preview_notice():
    """Say on stderr that credential daemon support is a developer preview."""
    print_notice(f'{PREVIEW_NOTICE}\n')


def session_in_use_message(profile_name, old):
    """Say which session a profile is already configured to use."""
    profile_name = strip_control_characters(profile_name)
    return (
        f'Profile {profile_name} is already configured to use session {old}.'
    )


def confirm_session_overwrite(
    profile_name, old, new, is_tty=None, ask=None, notice=print_notice
):
    """Ask before a profile signs in as a different identity; with no terminal the answer is no."""
    in_use = session_in_use_message(profile_name, old)
    if (is_tty or is_stdin_a_tty)():
        return (ask or yes_no_choice)(
            f'\n{in_use} Do you want to overwrite it to use {new} instead? '
            f'(y/n): '
        )
    notice(
        f'\n{in_use} Run \'aws login\' in a terminal to overwrite it to use '
        f'{new}.\n'
    )
    return False


def confirm_delete_leftover(profile_name, path, is_tty=None, ask=None):
    """Offer to delete a session file an older CLI left next to a daemon profile."""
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
    """A name from a config file in a command to paste: control characters removed, shell-quoted."""
    if not isinstance(name, str):
        return name
    # On Windows only a space or tab gets quoted; other cmd.exe metacharacters
    # stay, since carets would break the command in PowerShell.
    return compat_shell_quote(
        strip_control_characters(name), platform=platform
    )


class KeysErrorCode(enum.Enum):
    """Why a store of access keys didn't work, or why a command refused the keys."""

    DAEMON_DOWN = 'daemon_down'
    NAME_TAKEN = 'name_taken'
    APPROVAL_NEEDED = 'approval_needed'
    STORE_FAILED = 'store_failed'
    REPLACE_APPROVAL = 'replace_approval'
    # Refusals before anything is sent or written (``keys.actions.Refuse``).
    BROKEN_DAEMON_SETTING = 'broken_daemon_setting'
    BOTH_KEYS = 'both_keys'
    DEFAULT_SECTION_HIDDEN = 'default_section_hidden'
    DAEMON_SETTING_SECTION_HIDDEN = 'daemon_setting_section_hidden'
    NAME_IN_USE = 'name_in_use'
    MOVE_BOTH_KEYS = 'move_both_keys'
    DAEMON_SETTING_NOT_KEYS = 'daemon_setting_not_keys'
    DAEMON_SETTING_OTHER_KEYS = 'daemon_setting_other_keys'
    TEMP_TO_DAEMON = 'temp_to_daemon'
    SET_REFUSED = 'set_refused'


def keys_error(error, profile_name):
    """The message for ``error``, a ``keys.store.KeysStoreError`` or a ``keys.actions.Refuse``."""
    if error.code in _KEYS_REFUSAL_TEXTS:
        return _KEYS_REFUSAL_TEXTS[error.code](*error.args)
    return _KEYS_ERROR_TEXTS[error.code](error, _keys_not_stored(profile_name))


def keys_import_refused(refusals):
    """aws configure import refused the CSV before storing or writing anything."""
    lines = [f'Not imported: {message}' for message in refusals]
    lines.append('Nothing was imported.')
    return '\n'.join(lines)


def keys_import_same_credential(profiles, name):
    """aws configure import refused rows for ``profiles`` that share credential ``name``."""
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
    """aws configure import stopped at ``profile_name``, the first of ``not_imported``."""
    rest = _import_rest(imported, not_imported)
    if error.code is KeysErrorCode.REPLACE_APPROVAL:
        # The rows already imported aren't sent again: each would be a replace
        # that can wait for another approval.
        return approval_message(
            error.error, f'{rest} After you approve, {_IMPORT_AGAIN}'
        )
    tail = (
        f"The keys for profile '{strip_control_characters(profile_name)}' "
        f'may not have been stored in the {CREDENTIAL_DAEMON}. {rest} Fix '
        f'that, then {_IMPORT_AGAIN}'
    )
    return _KEYS_ERROR_TEXTS[error.code](error, tail)


def keys_daemon_setting_not_set(error, profile_name):
    """aws configure stored ``profile_name``'s keys, but setting the profile to name them failed."""
    return (
        f'{_daemon_setting_not_set(error, profile_name)} Fix that, then run '
        'this command again.'
    )


def keys_import_daemon_setting_not_set(
    error, profile_name, imported, not_imported
):
    """aws configure import stored ``profile_name``'s keys, but setting the profile to name them failed."""
    rest = _import_rest(imported, not_imported)
    return (
        f'{_daemon_setting_not_set(error, profile_name)} {rest} Fix that, '
        f'then {_IMPORT_AGAIN}'
    )


def _daemon_setting_not_set(error, profile_name):
    shown = strip_control_characters(profile_name)
    why = end_sentence(strip_control_characters(str(error)))
    return _keys_not_used(
        f"The keys for profile '{shown}'",
        f"its {CREDENTIAL_DAEMON_KEY} setting couldn't be saved. {why}",
    )


def _keys_not_used(subject, why):
    return (
        f'{subject} are in the {CREDENTIAL_DAEMON}, but the profile '
        f"doesn't use them: {why}"
    )


def keys_import_temporary_move(profile_name):
    """aws configure import refused to move ``profile_name`` to files with a temporary key ID."""
    return (
        f"Profile '{strip_control_characters(profile_name)}' can't move to "
        'files with a temporary access key ID from the CSV, which has no '
        'session token for it. To move it to files, run aws configure '
        f'--profile {command_arg(profile_name)}.'
    )


def keys_import_files_failed(error, imported, not_imported):
    """aws configure import couldn't write ``not_imported``'s rows to the files."""
    why = end_sentence(strip_control_characters(str(error)))
    rest = _import_rest(imported, not_imported)
    return f'{why} {rest} Fix that, then {_IMPORT_AGAIN}'


def _import_rest(imported, not_imported):
    parts = []
    if imported:
        parts.append(f'Imported: {join_names(imported)}.')
    parts.append(f'Not imported: {join_names(not_imported)}.')
    return ' '.join(parts)


def file_error_text(path, error, verb):
    """``path`` couldn't be ``verb`` (read, written), with ``error``'s reason
    and not Python's [Errno N] form, as one sentence."""
    if isinstance(error, OSError) and error.strerror:
        return (
            f"{strip_control_characters(path)} couldn't be {verb} "
            f'({strip_control_characters(error.strerror)}).'
        )
    return end_sentence(strip_control_characters(str(error)))


def keys_not_removed_error(where, why, path=None):
    """The keys are in the daemon, but the ones in ``where`` (in file
    ``path``) couldn't be removed."""
    shown = (
        file_error_text(path, why, 'written')
        if isinstance(why, OSError) and path is not None
        else end_sentence(strip_control_characters(str(why)))
    )
    return (
        f"The old keys in {where} couldn't be removed: {shown} Remove them "
        'from that section yourself.'
    )


# After a write that failed once the writer may have emptied the file.
_PARTLY_WRITTEN = (
    'It may now be empty or partly written: check its other settings.'
)


def secure_removal_partly_written(where, path, error):
    """The old keys in ``where`` couldn't be removed, and the write to
    ``path`` failed after the writer may have emptied it."""
    return (
        f"The old keys in {where} couldn't be removed: "
        f'{file_error_text(path, error, "written")} {_PARTLY_WRITTEN} If '
        'the keys are still in that section, remove them yourself.'
    )


def keys_kept_error(where, why):
    """The keys are in the daemon, but the ones in ``where`` were kept: ``why``."""
    return f'Kept the keys in {where}: {end_sentence(why)}'


def keys_left_error(where, why):
    """The keys are in the daemon, and nothing was removed from ``where``,
    which the pair left meanwhile: ``why``."""
    return f'Left {where} as it is: {end_sentence(why)}'


def daemon_setting_not_read_reason(config_file, name, profile_name):
    """Why the keys were kept when the config file the CLI reads
    doesn't name the stored credential."""
    return (
        f'{strip_control_characters(config_file)} doesn\'t have '
        f'credential_daemon = {strip_control_characters(name)} for profile '
        f"'{strip_control_characters(profile_name)}', so the profile still "
        'uses them'
    )


KEYS_CHANGED_REASON = 'they changed while aws configure ran'
KEYS_GONE_REASON = (
    'the keys there were deleted or moved while aws configure ran'
)
UNEDITABLE_SECTION_REASON = (
    "the AWS CLI can't edit that section as it's written"
)


def reread_failed_reason(error):
    """Why the keys were kept when the files couldn't be read again."""
    return (
        "the AWS CLI couldn't read the files again "
        f'({strip_control_characters(str(error))})'
    )


def two_sections_reason(config_file, profile_name):
    """Why the old keys were kept when the config file has a second section for the profile."""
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
    """Why the old keys weren't removed: ``names`` aren't in lowercase."""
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
    # doesn't say the keys may not have been stored.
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
    # ``not_stored`` is said for a store that failed.
    used_by = ''
    if users:
        # The profiles that use it would switch to the new keys, so it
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
    # The daemon approves only the same request again, region included, so
    # the region typed on this run, which isn't saved, is named.
    region = strip_control_characters(error.region)
    return approval_message(
        error.error,
        'After you approve, run this command again with the same keys and '
        f'region {region}.',
    )


def _keys_daemon_setting_not_keys(profile_name, name):
    return (
        f"Profile '{strip_control_characters(profile_name)}' signs in "
        f'through the {CREDENTIAL_DAEMON} (credential_daemon = '
        f"{strip_control_characters(name)}), and access keys can't replace "
        'a sign-in. To use keys for it, remove credential_daemon from the '
        'profile, then run this command again.'
    )


def _keys_daemon_setting_other_keys(profile_name, name):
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
    # The way to files changes the setting that decides: the variable beats
    # credential_storage, and ~/.aws/credentials beats ~/.aws/config.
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


def keys_daemon_setting_left_error(config_file, name, profile_name):
    """After a move back to files, the config file still names ``name`` for ``profile_name``."""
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
    """A move back to files wrote ``profile_name``'s keys but kept the profile on ``name``."""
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
    """Why a move back was kept: ``credentials_file`` doesn't have ``keys``."""
    reason = (
        f'{strip_control_characters(credentials_file)} '
        f"[{strip_control_characters(profile_name)}] doesn't have {keys}"
    )
    if written_to is not None:
        # $HOME isn't expanded in AWS_SHARED_CREDENTIALS_FILE, so the plaintext
        # copy there is named so it can be removed.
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
    """After a move back to files, the daemon holds the removal of ``name`` for approval."""
    shown = strip_control_characters(name)
    return removal_approval_message(
        error,
        f'To remove {shown} from the {CREDENTIAL_DAEMON}, approve it:',
        f'{shown} stays in the {CREDENTIAL_DAEMON} until you approve. No '
        'profile uses it.',
    )


def keys_not_removed_from_daemon(name, error):
    """After a move back to files, removing ``name`` from the daemon failed."""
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
    section = f'[{strip_control_characters(section)}]'
    return (
        "Profile 'default' has its keys in "
        f'{strip_control_characters(config_file)} {section}, but aws '
        'configure writes the default profile to [default], '
        f'{_only_section_used(section, "[default]")}'
    )


def _keys_daemon_setting_hidden(profile_name, config_file, section, target):
    # For credential_daemon in a section aws configure doesn't write to.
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
    KeysErrorCode.BROKEN_DAEMON_SETTING: str,
    KeysErrorCode.BOTH_KEYS: _keys_both_keys,
    KeysErrorCode.DEFAULT_SECTION_HIDDEN: _keys_default_section_hidden,
    KeysErrorCode.DAEMON_SETTING_SECTION_HIDDEN: _keys_daemon_setting_hidden,
    KeysErrorCode.NAME_IN_USE: _keys_name_in_use,
    KeysErrorCode.MOVE_BOTH_KEYS: _keys_move_both_keys,
    KeysErrorCode.DAEMON_SETTING_NOT_KEYS: _keys_daemon_setting_not_keys,
    KeysErrorCode.DAEMON_SETTING_OTHER_KEYS: _keys_daemon_setting_other_keys,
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


class SecureErrorCode(enum.Enum):
    """Why aws configure secure-credentials didn't move a profile, for
    ``secure_error``."""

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
    # args: (profile, where, missing)
    HALF_PAIR = 'half_pair'
    # args: (profile, where, empty)
    EMPTY_KEY = 'empty_key'
    # args: (profile, where, nested, token, nested_section)
    NOT_ONE_VALUE = 'not_one_value'
    # args: (profile, config_file, section)
    SECTION_UNREADABLE = 'section_unreadable'
    # args: (profile, config_file)
    SETTING_UNREADABLE = 'setting_unreadable'
    # args: (profile,)
    FILE_STORAGE = 'file_storage'
    # args: (profile, setting)
    OTHER_SOURCE = 'other_source'
    # args: (profile,)
    TEMPORARY = 'temporary'
    # args: (profile,)
    MFA_NOT_YET = 'mfa_not_yet'
    # args: (profile, name, users, stored)
    NAME_IN_USE = 'name_in_use'
    # args: (profile, name)
    POINTS_AT_NOTHING = 'points_at_nothing'
    # args: (profile, name)
    REPLACE_MISSING_NOT_YET = 'replace_missing_not_yet'
    # args: (profile,)
    KEYS_CHANGED = 'keys_changed'
    # args: (profile, error)
    READ_BACK_FAILED = 'read_back_failed'
    # args: (profile, config_file, error)
    POINTER_NOT_WRITTEN = 'pointer_not_written'
    # args: (profile, config_file, section, name, error)
    POINTER_PARTLY_WRITTEN = 'pointer_partly_written'
    # args: (error,)
    REPLACE_APPROVAL = 'replace_approval'
    # args: ()
    NO_TERMINAL = 'no_terminal'
    # args: (message,)
    NOT_MOVED = 'not_moved'


SECURE_NOTHING_MOVED = 'Nothing was moved.'
# The advice for keys AWS refused at the read-back; the line around it
# names the profile and says what to check.
SECURE_REFUSED_KEYS_ADVICE = 'AWS refused them.'
SECURE_KEYS_CHANGED_REASON = (
    'the files changed while this command ran, and the profile uses the '
    'keys this command stored'
)


def secure_pair_changed_reason(profile_name):
    """Why the pair in the files stays when it isn't the one just stored."""
    shown = strip_control_characters(profile_name)
    return (
        'they changed while this command ran, so they aren\'t the keys '
        f"profile '{shown}' now uses from the {CREDENTIAL_DAEMON}. To use "
        f"them instead, remove {CREDENTIAL_DAEMON_KEY} from profile "
        f"'{shown}', then run this command again"
    )


def secure_error(code, *args, nothing_moved=True):
    """The message for ``code`` (``SecureErrorCode``) and its ``args``;
    with ``nothing_moved``, a refusal ends with "Nothing was moved."."""
    text = _SECURE_ERROR_TEXTS[code](*args)
    if nothing_moved and code not in _SECURE_NOT_A_REFUSAL:
        return secure_nothing_moved(text)
    return text


def secure_nothing_moved(text):
    """``text``, a refusal of one profile, ending with "Nothing was
    moved." as every such message does."""
    return f'{end_sentence(text)} {SECURE_NOTHING_MOVED}'


def _secure_daemon_down(error):
    # As keys' own text, which says how to start the credential daemon,
    # or that it doesn't run here.
    if isinstance(error, DAEMON_UNAVAILABLE_ERRORS):
        return daemon_down_message(error)
    return end_sentence(strip_control_characters(str(error)))


def _secure_files_unreadable(error):
    path = getattr(error, 'filename', None)
    if path is None:
        return end_sentence(strip_control_characters(str(error)))
    return file_error_text(display_path(str(path)), error, 'read')


def _secure_storage_env_file():
    return (
        f'{CREDENTIAL_STORAGE_ENV_VAR}={FILE} is set. Unset it or set it to '
        f'{DAEMON}, then run this command again.'
    )


def _secure_no_profile_named():
    return 'Name the profiles to move: add --profile NAME or --all.'


def _secure_profile_and_all():
    return 'Use --all or --profile, not both.'


def _secure_two_sections(config_file, profile_name):
    return (
        f"Profile '{strip_control_characters(profile_name)}' has two "
        f'sections in {strip_control_characters(config_file)}. Fix the '
        'file, then run this command again.'
    )


def _secure_split_pair(profile_name, wheres):
    return (
        f"Profile '{strip_control_characters(profile_name)}' has parts of "
        f'an access key pair in {" and ".join(wheres)}, so the AWS CLI '
        "can't use them as a pair. Put both keys in one section, then run "
        'this command again.'
    )


def _secure_half_pair(profile_name, where, missing):
    return (
        f"Profile '{strip_control_characters(profile_name)}' has no "
        f"{missing} in {where}, so the AWS CLI can't use its keys. Add "
        f'{missing} there on a line of its own, not indented, then run this '
        'command again.'
    )


def _secure_empty_key(profile_name, where, empty):
    return (
        f"Profile '{strip_control_characters(profile_name)}' has an empty "
        f'{" and ".join(empty)} in {where}. Enter the keys there, then run '
        'this command again.'
    )


def _secure_not_one_value(profile_name, where, nested, token, nested_section):
    # A token moved onto its name's line would be refused as temporary;
    # without ``nested_section`` each value already starts on that line.
    if not nested_section:
        fix = 'Remove'
    elif token is None:
        fix = 'Put each key on the same line as its name, remove'
    elif len(nested) > 1:
        fix = f'Put each key other than {token} on the same line as its name, remove'
    else:
        fix = 'Remove'
    return (
        f"Profile '{strip_control_characters(profile_name)}' has indented "
        f'lines under {and_list(nested)} in {where}, so the AWS CLI '
        f"can't use its keys. {fix} the indented lines, then run this "
        'command again.'
    )


def _secure_section_unreadable(profile_name, config_file, section):
    return (
        f"Profile '{strip_control_characters(profile_name)}' would get the "
        f'section [{strip_control_characters(section)}] in '
        f"{strip_control_characters(config_file)}, which the AWS CLI can't "
        'read. Rename the profile, then run this command again.'
    )


def _secure_setting_unreadable(profile_name, config_file):
    return (
        f"Profile '{strip_control_characters(profile_name)}' can't have "
        f'credential_daemon added in {strip_control_characters(config_file)}: '
        "the setting wouldn't read back as written, as when an indented line "
        "follows the profile's settings. Fix the file, then run this command "
        'again.'
    )


def _secure_name_in_use(profile_name, name, users=(), stored=True):
    # With ``users`` and ``stored``, they get credentials with the name,
    # so only a rename helps; with no users, another tool's credential has it.
    shown = strip_control_characters(profile_name)
    stores = (
        f"Profile '{shown}' would store its keys as "
        f"'{strip_control_characters(name)}'"
    )
    rename = 'Rename the profile, then run this command again.'
    if not users:
        return (
            f'{stores}, but the {CREDENTIAL_DAEMON} already has a '
            f'credential with that name. {rename}'
        )
    noun = 'profile' if len(users) == 1 else 'profiles'
    verb = 'uses' if len(users) == 1 else 'use'
    if not stored:
        rename = (
            'Rename the profile, or remove credential_daemon from '
            f'{noun} {join_names(users)}, then run this command again.'
        )
    return (
        f'{stores}, which {noun} {join_names(users)} already {verb}. {rename}'
    )


def _secure_file_storage(profile_name):
    return (
        f"Profile '{strip_control_characters(profile_name)}' has "
        f'{CREDENTIAL_STORAGE} = {FILE}, so its keys stay in files. To move '
        f'them, remove {CREDENTIAL_STORAGE} from the profile or set it to '
        f'{DAEMON}, then run this command again.'
    )


def _secure_other_source(profile_name, setting):
    return (
        f"Profile '{strip_control_characters(profile_name)}' has "
        f"{setting}, so this command doesn't move its keys."
    )


def _secure_temporary(profile_name):
    return (
        f"Profile '{strip_control_characters(profile_name)}' has temporary "
        'keys (an ASIA key ID or a session token); the '
        f'{CREDENTIAL_DAEMON} stores only long-term keys.'
    )


def _secure_mfa_not_yet(profile_name):
    return (
        f"Profile '{strip_control_characters(profile_name)}' has "
        "mfa_serial, and this command can't move a profile with an MFA "
        'device yet.'
    )


def _secure_points_at_nothing(profile_name, name):
    return (
        f"Profile '{strip_control_characters(profile_name)}' has "
        f'{CREDENTIAL_DAEMON_KEY} = {strip_control_characters(name)}, which '
        f'names nothing in the {CREDENTIAL_DAEMON}, and there are no keys '
        "in files to move. Enter the keys with 'aws configure --profile "
        f"{command_arg(profile_name)}'."
    )


def _secure_replace_missing_not_yet(profile_name, name):
    return (
        f"Profile '{strip_control_characters(profile_name)}' has "
        f'{CREDENTIAL_DAEMON_KEY} = {strip_control_characters(name)}, which '
        f'names nothing in the {CREDENTIAL_DAEMON}. Remove '
        f'{CREDENTIAL_DAEMON_KEY} from the profile, then run this command '
        'again.'
    )


def _secure_keys_changed(profile_name):
    return (
        f"Profile '{strip_control_characters(profile_name)}' changed in the "
        'files while this command ran.'
    )


def _secure_not_used(
    profile_name, why, fix='Fix that, then run this command again.'
):
    # As aws configure says it when its pointer write fails.
    subject = (
        f"The keys for profile '{strip_control_characters(profile_name)}'"
    )
    text = _keys_not_used(subject, why)
    return f'{text} {fix}' if fix else text


def _secure_read_back_failed(profile_name, error):
    # The daemon-down text already says what to do.
    if isinstance(error, DAEMON_UNAVAILABLE_ERRORS):
        return _secure_not_used(profile_name, daemon_down_message(error), None)
    why = end_sentence(strip_control_characters(str(error)))
    if isinstance(error, CredentialDaemonProviderRefusedError):
        # The keys this run stored are still in the files to check.
        return _secure_not_used(
            profile_name,
            why,
            'Check the access key ID and secret access key in the files, '
            'then run this command again.',
        )
    return _secure_not_used(profile_name, why)


def _secure_pointer_not_written(profile_name, config_file, error):
    shown = file_error_text(config_file, error, 'written')
    return _secure_not_used(
        profile_name,
        f"its {CREDENTIAL_DAEMON_KEY} setting couldn't be saved. {shown}",
    )


def _secure_pointer_partly_written(
    profile_name, config_file, section, name, error
):
    # The writer rewrites the whole file, so other profiles' settings may
    # be gone too.
    shown = strip_control_characters(config_file)
    return (
        f'{file_error_text(config_file, error, "written")} '
        f'{_PARTLY_WRITTEN} {strip_control_characters(name)} keeps the keys of profile '
        f"'{strip_control_characters(profile_name)}'. To use them, make sure "
        f'{shown} has {CREDENTIAL_DAEMON_KEY} = '
        f'{strip_control_characters(name)} under '
        f'[{strip_control_characters(section)}].'
    )


def _secure_replace_approval(error):
    # The credential daemon approves only the same request again; the
    # next run sends the same keys and region from the same files.
    return approval_message(
        error, 'After you approve, run this command again.'
    )


def _secure_no_terminal():
    return (
        "The command asks before it moves keys, and it can't ask unless "
        'both input and output are a terminal. To move without a question, '
        'add --yes.'
    )


def secure_keys_error(error, profile_name):
    """A failed store of ``profile_name``'s keys, worded for this command
    as a run's line: the name can't change, so it says to rename the
    profile."""
    if error.code in (KeysErrorCode.NAME_TAKEN, KeysErrorCode.APPROVAL_NEEDED):
        return _secure_name_in_use(profile_name, error.name)
    return _KEYS_ERROR_TEXTS[error.code](error, '').rstrip()


def _secure_not_moved(message):
    return end_sentence(strip_control_characters(message))


# Codes that aren't a profile refused before anything was stored: a usage
# error, or a move whose keys are stored.
_SECURE_NOT_A_REFUSAL = frozenset(
    {
        SecureErrorCode.STORAGE_ENV_FILE,
        SecureErrorCode.NO_PROFILE_NAMED,
        SecureErrorCode.PROFILE_AND_ALL,
        SecureErrorCode.READ_BACK_FAILED,
        SecureErrorCode.POINTER_NOT_WRITTEN,
        SecureErrorCode.POINTER_PARTLY_WRITTEN,
    }
)


_SECURE_ERROR_TEXTS = {
    SecureErrorCode.DAEMON_DOWN: _secure_daemon_down,
    SecureErrorCode.FILES_UNREADABLE: _secure_files_unreadable,
    SecureErrorCode.STORAGE_ENV_FILE: _secure_storage_env_file,
    SecureErrorCode.NO_PROFILE_NAMED: _secure_no_profile_named,
    SecureErrorCode.PROFILE_AND_ALL: _secure_profile_and_all,
    SecureErrorCode.TWO_SECTIONS: _secure_two_sections,
    SecureErrorCode.SPLIT_PAIR: _secure_split_pair,
    SecureErrorCode.HALF_PAIR: _secure_half_pair,
    SecureErrorCode.EMPTY_KEY: _secure_empty_key,
    SecureErrorCode.NOT_ONE_VALUE: _secure_not_one_value,
    SecureErrorCode.SECTION_UNREADABLE: _secure_section_unreadable,
    SecureErrorCode.SETTING_UNREADABLE: _secure_setting_unreadable,
    SecureErrorCode.FILE_STORAGE: _secure_file_storage,
    SecureErrorCode.OTHER_SOURCE: _secure_other_source,
    SecureErrorCode.TEMPORARY: _secure_temporary,
    SecureErrorCode.MFA_NOT_YET: _secure_mfa_not_yet,
    SecureErrorCode.NAME_IN_USE: _secure_name_in_use,
    SecureErrorCode.POINTS_AT_NOTHING: _secure_points_at_nothing,
    SecureErrorCode.REPLACE_MISSING_NOT_YET: _secure_replace_missing_not_yet,
    SecureErrorCode.KEYS_CHANGED: _secure_keys_changed,
    SecureErrorCode.READ_BACK_FAILED: _secure_read_back_failed,
    SecureErrorCode.POINTER_NOT_WRITTEN: _secure_pointer_not_written,
    SecureErrorCode.POINTER_PARTLY_WRITTEN: _secure_pointer_partly_written,
    SecureErrorCode.REPLACE_APPROVAL: _secure_replace_approval,
    SecureErrorCode.NO_TERMINAL: _secure_no_terminal,
    SecureErrorCode.NOT_MOVED: _secure_not_moved,
}
