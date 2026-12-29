# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Signing in with ``aws login`` through the credential daemon."""

import logging
import os
import sys
from collections import namedtuple

from botocore.configloader import load_config
from botocore.credential_daemon.config import (
    CREDENTIAL_DAEMON_KEY,
    credential_daemon_value,
    is_sso_profile_without_role,
    is_valid_credential_name,
)
from botocore.credential_daemon.text import (
    end_sentence,
    strip_control_characters,
)
from botocore.exceptions import (
    BotoCoreError,
    CredentialDaemonCredentialNotFoundError,
    CredentialDaemonError,
    CredentialDaemonProtocolError,
    CredentialDaemonProviderRefusedError,
    InvalidRegionError,
    LoginAuthorizationCodeError,
)
from botocore.utils import (
    get_login_token_cache_directory,
    validate_region_name,
)

from awscli.compat import compat_input
from awscli.customizations.configure import profile_to_section
from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.customizations.credential_daemon.command import (
    CredentialDaemonCommandSupport,
    refuses_redirect_port,
)
from awscli.customizations.credential_daemon.messages import (
    CREDENTIAL_DAEMON,
    DAEMON_UNAVAILABLE_ERRORS,
    command_arg,
    confirm_delete_leftover,
    confirm_session_overwrite,
    daemon_down_is_configuration_error,
    daemon_down_message,
    display_path,
    join_names,
    mark_created_by_cli,
    print_notice,
    profile_subject,
    redirect_port_refused_error,
    required_progress_text,
    session_in_use_message,
    uses_phrase,
    warn_ignored_next_to_daemon,
)
from awscli.customizations.credential_daemon.model import (
    Source,
    Status,
    find_credential_row,
)
from awscli.customizations.credential_daemon.names import LOGIN_TAG
from awscli.customizations.credential_daemon.release import (
    Release,
    Releaser,
    Wording,
)
from awscli.customizations.credential_daemon.sessions import (
    is_credential_daemon_workaround,
    leftover_credential_process,
    profiles_using_session_file,
    warn_leftover_credential_process,
)
from awscli.customizations.credential_daemon.storage.presence import (
    credential_daemon_absent,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    expanded_path,
)
from awscli.customizations.credential_daemon.storage.values import (
    CredentialLocation,
)
from awscli.customizations.credential_daemon.storage.view import ProfileView
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.login import utils as login_utils
from awscli.customizations.login.backends import (
    Leaving,
    SignInBackend,
    SignInResult,
    creates_account,
)
from awscli.customizations.login.utils import (
    LoginType,
)
from awscli.customizations.prompts import yes_no_choice
from awscli.customizations.sso.utils import (
    OpenBrowserHandler,
    PrintOnlyHandler,
    open_browser_with_original_ld_path,
)
from awscli.customizations.utils import uni_print
from awscli.utils import is_stdin_a_tty

LOG = logging.getLogger(__name__)

# At the top level of an aws login credential/bootstrap result, next to
# identity.
HOME_REGION_FIELD = 'home_region'

# What a signup says when it created an account but stopped before the
# profile used it.
_ACCOUNT_CREATED = (
    'Your new account was created. To sign in to it with another profile: '
    'aws login --profile NEW_PROFILE'
)
_ACCOUNT_CREATED_AFTER_ERROR = (
    'Your new account was created. Once the error is fixed, sign in to it: '
    'aws login --profile {profile}'
)
_ACCOUNT_CREATED_STOPPED = (
    'Your new account was created. To sign in to it: '
    'aws login --profile {profile}'
)

# The aws login provider field that carries the OIDC prompt.
PROMPT_FIELD = 'prompt'


class CredentialDaemonSignInHandler:
    """Answers the credential daemon's progress messages during a sign-in."""

    def __init__(
        self,
        remote,
        command,
        open_browser=None,
        read_input=None,
    ):
        self._remote = remote
        # The command's name, for the --remote error.
        self._command = command
        self._open_browser = open_browser or open_browser_with_original_ld_path
        self._read_input = read_input or compat_input
        # Whether the credential daemon sent a sign-in URL or code.
        self.url_shown = False

    def __call__(self, progress):
        kind = progress.get('type')
        if kind == 'authorize_url':
            if self._remote:
                # An older daemon ignores --remote, so no code would come.
                command = self._command
                raise CredentialDaemonProtocolError(
                    error_msg='This version of the credential daemon '
                    f'doesn\'t support \'aws {command} --remote\'. Update '
                    f'it, or run \'aws {command}\' without --remote.'
                )
            self._show_url(progress)
        elif kind == 'authorize_code':
            if not self._remote:
                raise CredentialDaemonProtocolError(
                    error_msg=(
                        'The credential daemon asked for an '
                        'authorization code, but '
                        'this sign-in isn\'t --remote.'
                    )
                )
            self._show_url(progress)
            return self._read_code()
        return None

    def _show_url(self, progress):
        url = required_progress_text(
            progress,
            'url',
            'The credential daemon sent a URL sign-in without a URL.',
        )
        self.url_shown = True
        if self._remote:
            handler = PrintOnlyHandler()
        else:
            handler = OpenBrowserHandler(open_browser=self._open_browser)
        handler(
            userCode=None,
            verificationUri=url,
            verificationUriComplete=url,
            cross_device_flag='--remote',
        )

    def _read_code(self):
        code = self._read_input(
            '\nEnter the authorization code displayed in your browser: '
        ).strip()
        if not code:
            # Raising closes the connection, which cancels the sign-in.
            raise LoginAuthorizationCodeError(
                error_msg='Failed to retrieve an authorization code.'
            )
        return {'selection': code}


def identity_principal(identity):
    """The ARN to show for an identity the daemon sent, or None."""
    if not isinstance(identity, dict):
        return None
    arn = identity.get('arn')
    if not isinstance(arn, str):
        return None
    return strip_control_characters(arn) or None


def result_principal(result):
    """Who a ``credential/bootstrap`` result says signed in, or None."""
    if not isinstance(result, dict):
        return None
    return identity_principal(result.get('identity'))


def result_home_region(result):
    """The account's home region an aws login ``credential/bootstrap``
    result names, or None."""
    if not isinstance(result, dict):
        return None
    home_region = result.get(HOME_REGION_FIELD)
    return home_region if _is_region_name(home_region) else None


def _is_region_name(value):
    """Whether ``value`` passes botocore's region check, and isn't empty or
    padded: botocore's ``$`` lets a trailing newline through."""
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    try:
        validate_region_name(value)
    except InvalidRegionError:
        return False
    return True


def confirm_shared_sign_in(
    name,
    new,
    others,
    is_tty=None,
    ask=None,
    yes_without_terminal=True,
    notice=print_notice,
):
    """Ask before a sign-in gives an identity to a credential other profiles name."""
    used_by = (
        f"\nCredential '{strip_control_characters(name)}' is also used by "
        f"{join_names(others)}."
    )
    every = _every(others)
    if (is_tty or is_stdin_a_tty)():
        return (ask or yes_no_choice)(
            f'{used_by} Sign in as {new} for {every}? [y/N] ',
            default=False,
        )
    if yes_without_terminal:
        return True
    notice(
        f'{used_by} Run \'aws login\' in a terminal to sign in as {new} for '
        f'{every}.\n'
    )
    return False


def _every(others):
    return 'both' if len(others) == 1 else 'all of them'


class DaemonSignIn(CredentialDaemonCommandSupport, SignInBackend):
    """``aws login`` with the credential daemon."""

    def __init__(self, session, storage, client=None):
        super().__init__(session, client=client)
        self._storage = storage
        self._command = 'login'
        self._left_in_credential_daemon = False
        self._signed_in = None
        self._listed = None

    @property
    def exit_code(self):
        """1 if the sign-in left the new session in the daemon, else None."""
        if self._left_in_credential_daemon:
            return 1
        return None

    def check(self, profile_name, command):
        """Record the command's name."""
        self._command = command

    def holds(self, profile_name, before):
        """Whether the profile's credentials are in the daemon (not for SSO without a role)."""
        if is_sso_profile_without_role(before):
            return False
        return credential_daemon_value(profile_name, before) is not None

    def leave(self, profile_name, before=None, *, new_account):
        """Return the ``DaemonLeave`` for a profile signing in with files."""
        name = ProfileView.of(self._session).daemon_value(profile_name)
        # Only the credential_process line for the daemon goes; any other
        # is the customer's.
        remove_workaround = name is not None and (
            is_credential_daemon_workaround(
                _config_file_profile(self._session, profile_name).get(
                    'credential_process'
                ),
                profile_name,
            )
        )
        return DaemonLeave(
            self._session,
            profile_name,
            name,
            remove_workaround,
            client=self.client(),
            new_account=new_account,
        )

    def refuse_access_keys(
        self, profile_name, command, decision, daemon_path=True
    ):
        """Refuse, before any prompt, a profile holding access keys; skipped without a daemon or ``daemon_path``."""
        self._command = command
        self._listed = None
        if not self.runs_here():
            return
        view = ProfileView.of(self._session)
        if is_sso_profile_without_role(view.profile(profile_name)):
            return
        name = view.daemon_value(profile_name)
        if name is None:
            return
        to_credential_daemon = decision.storage is CredentialLocation.DAEMON
        if to_credential_daemon and not daemon_path:
            return
        client = self.client()
        try:
            rows = client.list_credentials()
        except DAEMON_UNAVAILABLE_ERRORS as e:
            if not to_credential_daemon and credential_daemon_absent(
                e, getattr(client, 'socket_path', None)
            ):
                LOG.debug('Not checking credential %s: %s', name, e)
                return
            raise ConfigurationError(daemon_down_message(e)) from e
        if to_credential_daemon:
            self._listed = rows
            self._refuse_access_keys(rows, profile_name, name)
        elif _holds_access_keys(rows, name):
            # Moving back to files would leave the keys in the daemon with no
            # profile naming them.
            raise login_utils.move_back_keys_error(command, profile_name)

    def sign_in(self, request):
        """Sign in to the credential daemon."""
        profile_name = request.profile_name
        sign_in_type = request.sign_in_type
        redirect_port = request.parsed_args.redirect_port
        if refuses_redirect_port(
            redirect_port, sign_in_type is not LoginType.CROSS_DEVICE
        ):
            raise redirect_port_refused_error()
        view = ProfileView.of(self._session)
        profile = view.profile(profile_name)
        stored = view.daemon_value(profile_name)
        provider = self._provider(request)
        client = self.client()
        old_session = profile.get('login_session')
        by_identity = self._by_identity(stored, request)
        files_command = self.files_command(request.choice.decision)
        with daemon_down_is_configuration_error(files_command=files_command):
            rows = self._listed
            self._listed = None
            if rows is None:
                rows = client.list_credentials()
            self._refuse_access_keys(rows, profile_name, stored)
            if by_identity:
                signed_in = self._sign_in_by_identity(
                    client,
                    provider,
                    rows,
                    profile_name,
                    stored,
                    old_session,
                    request,
                )
            else:
                signed_in = self._sign_in_to_stored_name(
                    client, provider, rows, profile_name, stored
                )
        name = signed_in.name
        pending = signed_in.pending
        principal = result_principal(signed_in.result) or (
            strip_control_characters(name)
        )
        # The identity question keeps the profile as it was, so its note
        # says to use another profile.
        asked = True
        try:
            if not pending.accept():
                self._note_account_created(request, _ACCOUNT_CREATED, stored)
                return SignInResult(ok=False, exit_code=self.exit_code)
            asked = False
            self._check_new_credential(
                client, profile_name, signed_in, old_session
            )
            leftover = leftover_credential_process(profile, profile_name)
            leftover_keys = stored is not None and (
                'aws_access_key_id' in profile
            )
            values = self._profile_values(request.choice, name)
        except ConfigurationError as e:
            self._clear_if_pending(
                pending, profile_name, name, signed_in.others
            )
            if not creates_account(request):
                raise
            # The error is printed after the command stops, so the note
            # goes at its end.
            note = (
                _ACCOUNT_CREATED if asked else _account_created_note_after(e)
            )
            raise ConfigurationError(
                f'{e}{_account_created_line(request, note, stored)}'
            ) from e
        except BaseException as e:
            self._clear_if_pending(
                pending, profile_name, name, signed_in.others
            )
            # For example, Ctrl-C at the identity question.
            note = (
                _ACCOUNT_CREATED if asked else _account_created_note_after(e)
            )
            self._note_account_created(request, note, stored, sys.stderr)
            raise

        self._signed_in = _SignedIn(
            pending,
            name,
            signed_in.others,
            principal,
            leftover,
            leftover_keys,
            stored,
        )
        return SignInResult(
            ok=True,
            exit_code=None,
            profile_values=values,
            home_region=result_home_region(signed_in.result),
        )

    def _provider(self, request):
        """The aws login provider for ``request``'s ``credential/bootstrap``."""
        provider = {'type': 'aws_login', 'region': request.region}
        if request.sign_in_type is LoginType.CROSS_DEVICE:
            provider['remote'] = True
        elif request.parsed_args.redirect_port is not None:
            # The credential daemon listens for the browser's redirect.
            provider['callback_port'] = request.parsed_args.redirect_port
        if request.authorize_prompt is not None:
            # As the files sign-in sends it: "create" opens account creation.
            provider[PROMPT_FIELD] = request.authorize_prompt
        return provider

    @staticmethod
    def _by_identity(stored, request):
        """Whether the sign-in names its credential after who signs in,
        rather than signing in to the name the profile stores."""
        if creates_account(request):
            # A new account never matches a stored credential, so it gets
            # its own name rather than a held replace of the stored one.
            return True
        return _login_names_by_identity(stored)

    def _check_new_credential(
        self, client, profile_name, signed_in, old_session
    ):
        """Check the daemon can hand out the new credential before the profile names it."""
        name = signed_in.name
        try:
            client.get_credentials(name)
        except CredentialDaemonError as e:
            kept = f'Profile \'{profile_name}\' wasn\'t changed'
            if old_session is not None:
                kept += ' and its session file was kept'
            message = (
                f'Signed in, but the {CREDENTIAL_DAEMON} couldn\'t return '
                f"credentials for '{name}': {end_sentence(str(e))} "
                f'{kept}.'
            )
            pending = signed_in.pending
            if pending.clear_on_failure:
                pending.clear_on_failure = False
                message += self._clear_unused(client, name, signed_in.others)
            raise ConfigurationError(message) from e

    def _refuse_access_keys(self, rows, profile_name, stored):
        """Refuse a profile whose credential holds access keys."""
        if stored is not None and _holds_access_keys(rows, stored):
            raise login_utils.existing_credentials_error(
                self._command, profile_name, 'Access Key'
            )

    def write_failed(self, request, error):
        """Sign out a credential that wasn't in use before."""
        signed_in = self._signed_in
        self._clear_if_pending(
            signed_in.pending,
            request.profile_name,
            signed_in.name,
            signed_in.others,
        )
        # The command re-raises the write's own error after this, so the
        # note comes before it.
        self._note_account_created(
            request,
            _account_created_note_after(error),
            signed_in.stored,
            sys.stderr,
        )

    @staticmethod
    def _note_account_created(request, note, stored, stream=None):
        """Say that signup created an account, when it stopped after the
        sign-in without pointing the profile at it."""
        line = _account_created_line(request, note, stored)
        if line:
            uni_print(f'{line.lstrip()}\n', stream)

    def after_write(self, request, result):
        signed_in = self._signed_in
        signed_in.pending.clear_on_failure = False
        profile_name = request.profile_name
        leaving = request.leaving
        leftover = signed_in.leftover
        storage_line = self._storage.storage_line(request.choice)
        if leftover is not None:
            warn_leftover_credential_process(profile_name, leftover)
        if signed_in.leftover_keys:
            warn_ignored_next_to_daemon(
                profile_name,
                'access keys (aws_access_key_id)',
                'them',
                'the keys',
            )
        lines = [f'\nSigned in as {signed_in.principal}', f'{storage_line}']
        if leaving is not None:
            leaving.note()
            lines.extend(leaving.release())
        uni_print('\n'.join(lines) + '\n')
        if leaving is not None:
            leaving.after_summary()

    def _clear_if_pending(self, pending, profile_name, name, others):
        if pending.clear_on_failure:
            try:
                self._clear_declined(profile_name, name, others)
            except BaseException as e:
                # Don't hide the error that stopped the sign-in.
                LOG.debug(
                    'Failed to sign out %s after a failed sign-in: %r',
                    name,
                    e,
                )

    def _profile_values(self, choice, name):
        """credential_daemon plus the storage answer, in one write."""
        return {
            **self._storage.values_for_write(choice).profile_values,
            CREDENTIAL_DAEMON_KEY: name,
        }

    def _sign_in_by_identity(
        self,
        client,
        provider,
        rows,
        profile_name,
        stored,
        old_session,
        request,
    ):
        """Sign in to the credential the daemon names after who signs in."""
        result = self._bootstrap(profile_name, provider, name_prefix=LOGIN_TAG)
        name = result.get('credential')
        principal = result_principal(result)
        if (
            not is_valid_credential_name(name)
            or not name.startswith(LOGIN_TAG)
            or principal is None
        ):
            # The bootstrap returned, so a signup created the account even
            # though its reply can't be used.
            created = _account_created_line(
                request, _ACCOUNT_CREATED_AFTER_ERROR, stored
            )
            raise CredentialDaemonProtocolError(
                error_msg=(
                    f'The {CREDENTIAL_DAEMON} didn\'t '
                    'return a valid aws login '
                    f'credential name and identity. Update it. Profile '
                    f'\'{profile_name}\' wasn\'t changed.'
                    f'{self._clear_unexpected_name(client, rows, name)}'
                    f'{created}'
                )
            )
        mark_created_by_cli(client, name)
        # Who the profile was signed in as, or None to skip the question.
        if stored is None:
            own = old_session
        elif stored == name:
            # Same account and role, so the daemon treats it as one identity.
            own = None
        else:
            # The rows don't say who is signed in, so the name stands for it.
            own = stored
        others = ProfileView.of(self._session).naming(
            name, exclude={profile_name}
        )
        before = find_credential_row(rows, name)
        in_use = before is not None and before.signed_in
        pending = _ByIdentity(
            self,
            profile_name,
            name,
            others,
            own,
            principal,
            in_use,
            advise_login=not creates_account(request),
        )
        return _Bootstrapped(name, result, others, pending)

    def _clear_unexpected_name(self, client, rows, name):
        """Sign out the session stored under an unexpected name; say what's left."""
        if not is_valid_credential_name(name):
            return (
                ' Remove the new session in the '
                f'{CREDENTIAL_DAEMON} if it\'s still there.'
            )
        before = find_credential_row(rows, name)
        if before is not None and before.signed_in:
            return (
                f" '{name}' was signed in to the "
                f'{CREDENTIAL_DAEMON} before, so it '
                f'wasn\'t signed out.'
            )
        try:
            client.logout(name)
        except CredentialDaemonCredentialNotFoundError:
            return (
                f" The {CREDENTIAL_DAEMON} has no credential named '{name}'."
            )
        except CredentialDaemonError as e:
            return (
                ' The new session is still signed in to the '
                f'{CREDENTIAL_DAEMON} as '
                f"'{name}', because it couldn't be signed out: "
                f'{end_sentence(str(e))} Remove '
                f'it in the {CREDENTIAL_DAEMON}.'
            )
        return (
            f" The new session ('{name}') was signed out of "
            f'the {CREDENTIAL_DAEMON}.'
        )

    def _sign_in_to_stored_name(
        self, client, provider, rows, profile_name, name
    ):
        """Sign in to a credential the profile names that aws login didn't."""
        row = find_credential_row(rows, name)
        was_signed_in = row is not None and row.signed_in
        # Expired or sign-in-required credentials still have an identity.
        had_identity = row is not None and (
            row.signed_in
            or row.status in (Status.EXPIRED, Status.SIGN_IN_REQUIRED)
        )
        others = ProfileView.of(self._session).naming(
            name, exclude={profile_name}
        )
        result = self._bootstrap(profile_name, provider, name=name)
        mark_created_by_cli(client, name)
        shown = result_principal(result) or strip_control_characters(name)
        pending = _ToStoredName(
            self,
            profile_name,
            name,
            others,
            shown,
            had_identity,
            was_signed_in,
        )
        return _Bootstrapped(name, result, others, pending)

    def _bootstrap(self, profile_name, provider, **naming):
        """Sign in, naming the credential with ``name`` or ``name_prefix``."""
        handler = CredentialDaemonSignInHandler(
            remote=provider.get('remote', False),
            command=self._command,
        )
        unchanged = (
            f"Profile '{strip_control_characters(profile_name)}' wasn't "
            'changed.'
        )
        try:
            return self.bootstrap(provider, handler, unchanged, **naming)
        except CredentialDaemonProviderRefusedError as e:
            # Before a URL the credential daemon refused the Region; after one,
            # AWS refused the session (such as STS) and its text says why.
            advice = 'AWS refused the sign-in.'
            if not handler.url_shown:
                region = strip_control_characters(provider['region'])
                advice += (
                    f" Check the AWS Region '{region}' and run this command "
                    'again.'
                )
            raise type(e)(
                advice=f'{advice} {unchanged}',
                code=e.code,
                data=e.data,
                daemon_message=e.daemon_message,
            ) from e

    def _clear_declined(self, profile_name, name, others=()):
        """Sign out the credential a declined or interrupted sign-in left."""
        try:
            self.client().logout(name)
        except CredentialDaemonError as e:
            self._left_in_credential_daemon = True
            uni_print(
                f'The new session for \'{profile_name}\' is still in the '
                f"{CREDENTIAL_DAEMON} as '{name}'{_used_by(others)}: "
                f'{end_sentence(str(e))}'
                f'{self.logout_all_hint(e)}\n',
                sys.stderr,
            )

    def _clear_unused(self, client, name, others=()):
        """Sign out a new credential; return a sentence for the error message."""
        try:
            client.logout(name)
        except CredentialDaemonCredentialNotFoundError:
            return ''
        except CredentialDaemonError as e:
            return (
                ' The new session is still in the '
                f'{CREDENTIAL_DAEMON}{_used_by(others)}'
                ', because it couldn\'t be signed out: '
                f'{end_sentence(str(e))}'
                f'{self.logout_all_hint(e)}'
            )
        return f' The new session was signed out of the {CREDENTIAL_DAEMON}.'


_Bootstrapped = namedtuple(
    '_Bootstrapped', ['name', 'result', 'others', 'pending']
)
_Bootstrapped.__doc__ = """A sign-in the profile doesn't name yet."""


class _ByIdentity:
    """Asks before a profile changes identity."""

    def __init__(
        self,
        sign_in,
        profile_name,
        name,
        others,
        own,
        principal,
        in_use,
        advise_login,
    ):
        self._sign_in = sign_in
        self._advise_login = advise_login
        self._profile_name = profile_name
        self._name = name
        self._others = others
        self._own = own
        self._principal = principal
        self._in_use = in_use
        self.clear_on_failure = not in_use

    def accept(self):
        own = self._own
        principal = self._principal
        profile_name = self._profile_name
        if own is None or own == principal:
            return True
        shown = strip_control_characters(own)
        refused = []
        if confirm_session_overwrite(
            profile_name, shown, principal, notice=refused.append
        ):
            return True
        if refused:
            # No terminal: never change who a profile signs in as.
            if self._advise_login:
                said = refused[0].strip()
            else:
                said = session_in_use_message(profile_name, shown)
            raise ConfigurationError(
                f'{said} Profile '
                f'\'{strip_control_characters(profile_name)}\' '
                'wasn\'t changed.'
            )
        if not self._in_use:
            self.clear_on_failure = False
            self._sign_in._clear_declined(
                profile_name, self._name, self._others
            )
        uni_print(
            f'\nKept \'{strip_control_characters(profile_name)}\' '
            f'signed in as {shown}.\n'
        )
        return False


class _ToStoredName:
    """Asks before other profiles on an identity-less credential get this one."""

    def __init__(
        self, sign_in, profile_name, name, others, shown, had_identity, in_use
    ):
        self._sign_in = sign_in
        self._profile_name = profile_name
        self._name = name
        self._others = others
        self._shown = shown
        self._had_identity = had_identity
        self.clear_on_failure = not in_use

    def accept(self):
        if self._others and not self._had_identity:
            # No row, or a signed-out one, such as after aws logout.
            accepted = confirm_shared_sign_in(
                self._name, self._shown, self._others
            )
        else:
            accepted = True
        if accepted:
            return True
        self.clear_on_failure = False
        self._sign_in._clear_declined(
            self._profile_name, self._name, self._others
        )
        uni_print(f'\nProfile \'{self._profile_name}\' wasn\'t changed.\n')
        return False


def _login_names_by_identity(stored):
    """Whether aws login names its credential after who signs in; any other
    stored name (an SSO one, or one made with creds) is signed in to."""
    return stored is None or stored.startswith(LOGIN_TAG)


def _account_created_note_after(error):
    """The account-created note after ``error`` stopped a signup."""
    if isinstance(error, (KeyboardInterrupt, EOFError)):
        return _ACCOUNT_CREATED_STOPPED
    return _ACCOUNT_CREATED_AFTER_ERROR


def _account_created_line(request, note, stored):
    """``note`` for the profile on a new line ('' for no new account), or
    _ACCOUNT_CREATED when aws login would keep the stored name."""
    if not creates_account(request):
        return ''
    if not _login_names_by_identity(stored):
        # aws login on this profile would replace the stored credential,
        # for every profile on it, with the new account.
        note = _ACCOUNT_CREATED
    return '\n' + note.format(profile=command_arg(request.profile_name))


def _holds_access_keys(rows, name):
    """Whether credential ``name`` holds access keys, by its source."""
    row = find_credential_row(rows, name)
    return row is not None and row.source == Source.IAM_USER


def _used_by(others):
    """Say which other profiles use a credential left in the daemon."""
    if not others:
        return ''
    return f', and {uses_phrase(others, still=False)}'


_SignedIn = namedtuple(
    '_SignedIn',
    [
        'pending',
        'name',
        'others',
        'principal',
        'leftover',
        'leftover_keys',
        'stored',
    ],
)
_SignedIn.__doc__ = """What a sign-in left for ``after_write``."""


class DaemonLeave(Leaving, CredentialDaemonCommandSupport):
    """What a profile leaves in the credential daemon when it signs in with files."""

    def __init__(
        self,
        session,
        profile_name,
        name,
        remove_workaround,
        client=None,
        *,
        new_account,
    ):
        super().__init__(session, client=client)
        self._wording = (
            Wording.SIGNUP_REPLACED if new_account else Wording.LOGIN_MOVE_BACK
        )
        self._profile_name = profile_name
        self._leaving = name
        self._remove_workaround = remove_workaround
        self._left_in_credential_daemon = False

    @property
    def exit_code(self):
        """1 if the clear left the old session in the daemon, else None."""
        if self._left_in_credential_daemon:
            return 1
        return None

    def values_to_clear(self):
        """The values the profile write removes."""
        new_values = {}
        if self._leaving is not None:
            new_values[CREDENTIAL_DAEMON_KEY] = None
        if self._remove_workaround:
            new_values['credential_process'] = None
        return new_values

    def note(self):
        """Say what the write removed."""
        if self._remove_workaround:
            uni_print(
                f'Removed the credential_process line that older tools used '
                f'to reach the {CREDENTIAL_DAEMON} from '
                f'profile \'{self._profile_name}\'.\n'
            )

    def release(self):
        """Clear the credential the profile left; prints its own output."""
        if self._leaving is not None:
            self._clear_from_credential_daemon(
                self._profile_name, self._leaving
            )
        return []

    def _clear_from_credential_daemon(self, profile_name, name):
        # Signing out leaves it in credential/list, signed out.
        report = Releaser(self._session, client=self.client()).run(
            Release(
                name,
                self._wording,
                moved=frozenset({profile_name}),
                subject=profile_subject(profile_name),
                where=display_path(get_login_token_cache_directory()),
                profile=profile_name,
            )
        )
        report.print_now()
        if report.exit_code:
            self._left_in_credential_daemon = True


class SessionMove(Leaving):
    """What a sign-in into the credential daemon does with the session file."""

    def __init__(
        self, session, config_writer, profile_name, before, *, new_account
    ):
        self._session = session
        self._config_writer = config_writer
        if new_account:
            self._done = "Replaced this profile's old session with one in the"
        else:
            self._done = "Moved this profile's session into the"
        self._profile_name = profile_name
        self._left_on_disk = False
        self._has_login_session = 'login_session' in before
        self._session_id = before.get('login_session')
        stored = credential_daemon_value(profile_name, before)
        older_cli = stored is not None and self._session_id is not None
        self._leftover_file = older_cli and self.session_file_exists(
            self._session_id
        )
        self._first_move = self._session_id is not None and not older_cli

    @property
    def keeps_login_session(self):
        return self._leftover_file or self._first_move

    @property
    def exit_code(self):
        """1 if a session file couldn't be deleted, else None."""
        if self._left_on_disk:
            return 1
        return None

    def values_to_clear(self):
        """login_session goes unless its session file is still to be dealt with."""
        if self._has_login_session and not self.keeps_login_session:
            return {'login_session': None}
        return {}

    def release(self):
        if not self._first_move:
            return []
        return self.move_session_file(self._profile_name, self._session_id)

    def after_summary(self):
        if self._leftover_file:
            self.offer_to_delete_leftover(self._profile_name, self._session_id)

    def _drop_login_session(self, profile_name):
        writer = self._config_writer or ConfigFileWriter()
        writer.update_config(
            {
                '__section__': profile_to_section(profile_name),
                'login_session': None,
            },
            expanded_path(self._session, 'config_file'),
        )

    def offer_to_delete_leftover(self, profile_name, session_id):
        """Warn about a session file an older CLI left, and offer to delete it."""
        path = display_path(login_utils.session_file_path(session_id))
        uni_print(
            f'warning: an older AWS CLI left a plaintext session file for '
            f'\'{profile_name}\': {path}. Older CLIs use it for this '
            f'profile; this CLI uses the {CREDENTIAL_DAEMON}.\n',
            sys.stderr,
        )
        users = profiles_using_session_file(
            self._session, session_id, profile_name
        )
        if users:
            uni_print(
                f'Kept it, because {uses_phrase(users)}.\n',
                sys.stderr,
            )
            return
        if not confirm_delete_leftover(profile_name, path):
            return
        try:
            login_utils.delete_session_file(
                login_utils.session_file_path(session_id)
            )
        except OSError as e:
            self._left_on_disk = True
            uni_print(
                f'Couldn\'t delete {path}: {end_sentence(str(e))} The '
                'plaintext session file is still there. Delete it by hand.\n',
                sys.stderr,
            )
            return
        self._drop_login_session(profile_name)
        uni_print(f'Deleted {path}.\n')

    def move_session_file(self, profile_name, session_id):
        """Delete an unshared session file, drop login_session; return summary lines."""
        cache_dir = display_path(get_login_token_cache_directory())
        users = profiles_using_session_file(
            self._session, session_id, profile_name
        )
        if users:
            self._drop_login_session(profile_name)
            return [
                f'{self._done} {CREDENTIAL_DAEMON}. Kept its '
                f'file in {cache_dir}, because {uses_phrase(users)}.'
            ]
        try:
            deleted = login_utils.delete_session_file(
                login_utils.session_file_path(session_id)
            )
        except OSError as e:
            self._left_on_disk = True
            path = display_path(login_utils.session_file_path(session_id))
            uni_print(
                f'warning: couldn\'t delete the session file for '
                f'\'{profile_name}\': {end_sentence(str(e))} The plaintext '
                f'session file is still at {path}. Delete it by hand.\n',
                sys.stderr,
            )
            return [
                f'{self._done} {CREDENTIAL_DAEMON}. Its file '
                f'in {cache_dir} wasn\'t deleted.'
            ]
        self._drop_login_session(profile_name)
        if not deleted:
            return []
        return [
            f'{self._done} {CREDENTIAL_DAEMON} and deleted '
            f'its file in {cache_dir}.'
        ]

    def session_file_exists(self, session_id):
        return os.path.isfile(login_utils.session_file_path(session_id))


def _config_file_profile(session, profile_name):
    """The profile's section of the config file alone."""
    config_filename = expanded_path(session, 'config_file')
    try:
        config = load_config(config_filename)
    except BotoCoreError:
        return {}
    return config['profiles'].get(profile_name, {})
