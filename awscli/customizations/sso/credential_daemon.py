# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""IAM Identity Center sign-in through the credential daemon."""

import re

from botocore.credential_daemon.text import (
    end_sentence,
    strip_control_characters,
)
from botocore.exceptions import (
    CredentialDaemonApprovalRequiredError,
    CredentialDaemonError,
    CredentialDaemonProtocolError,
)

from awscli.customizations.credential_daemon.command import (
    CredentialDaemonCommandSupport,
)
from awscli.customizations.credential_daemon.messages import (
    CREDENTIAL_DAEMON,
    another_kind_message,
    approval_message,
    daemon_down_is_configuration_error,
    mark_created_by_cli,
    quoted_names,
    required_progress_text,
    uses_phrase,
)
from awscli.customizations.credential_daemon.model import (
    Source,
    find_credential_row,
    is_logout_unsupported,
)
from awscli.customizations.credential_daemon.names import (
    CLI_TAGS,
    is_cli_sso_row,
)
from awscli.customizations.credential_daemon.results import ClearOutcome
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.profiles import (
    credential_daemon_name,
    profile_config,
)
from awscli.customizations.credential_daemon.storage.values import (
    Section,
    SectionKind,
)
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.sso.utils import (
    OpenBrowserHandler,
    open_browser_with_original_ld_path,
)

# The request fields and error reasons of the credential daemon's IAM
# Identity Center sign-in. Each is named once here.
#
# ``remote: true`` asks for the device code flow; without it the
# credential daemon runs the authorization code flow with PKCE.
REMOTE = 'remote'
# The loopback port the credential daemon listens on for the browser's
# redirect, 1024 to 65535; without it, any free port.
CALLBACK_PORT = 'callback_port'
# ``data.reason`` when IAM Identity Center refuses the authorization code
# flow's client registration. The credential daemon never switches flows
# on its own.
AUTH_CODE_REFUSED = 'auth_code_refused'
# ``data.reason`` when the browser's redirect didn't come back in time.
REDIRECT_TIMEOUT = 'redirect_timeout'
# The progress notifications that show the sign-in: the authorization
# URL to open, or the device code's verification URL and user code.
AUTHORIZE_URL = 'authorize_url'
DEVICE_CODE = 'device_code'

DEVICE_CODE_FLAG = '--use-device-code'
# Asks the credential daemon to offer the AWS accounts and roles it can list
# (``select_account``, then ``select_role``) for a new credential, as aws
# configure sso's pickers show them, instead of taking a pair the request
# names.
SELECT_ACCOUNT_AND_ROLE = 'select_account_and_role'

# The forms the credential daemon takes for an account ID and role name. A
# profile's pair of another form could never be served, and the credential
# daemon refuses a whole bootstrap that lists one.
ACCOUNT_ID_FORM = re.compile(r'[0-9]{12}')
ROLE_NAME_FORM = re.compile(r'[A-Za-z0-9+=,.@_-]{1,64}')

_NO_PAIR = (
    'Set sso_account_id and sso_role_name in the profile and sign in '
    "again, or run 'aws configure sso'."
)
# The credential daemon's questions aws sso login can't answer.
_SELECTION_STEPS = {
    'select_account': (
        'The credential daemon asked which AWS account to sign in to, and '
        f"this command can't choose one. {_NO_PAIR}"
    ),
    'select_role': (
        'The credential daemon asked which role to sign in with, and this '
        f"command can't choose one. {_NO_PAIR}"
    ),
}


def flow_fields(group, use_device_code, redirect_port):
    """The ``credential/bootstrap`` provider fields that pick how the
    sign-in runs, for ``group`` with the command's ``--use-device-code``
    and ``--redirect-port``."""
    # The device code flow listens on no port, so the port isn't sent:
    # the credential daemon refuses remote with callback_port, and the file
    # sign-in ignores --redirect-port there too. For example, aws sso login
    # --use-device-code --redirect-port 8400 sends only remote: true.
    if use_device_code or group.device_code_only:
        return {REMOTE: True}
    if redirect_port is not None:
        return {CALLBACK_PORT: redirect_port}
    return {}


def refuses_redirect_port(redirect_port, use_device_code):
    """Whether the credential daemon can't listen on ``redirect_port``,
    which upstream takes from 1 to 65535, for a sign-in that would use it.
    """
    # The credential daemon takes 1024 to 65535 and refuses the rest with
    # an error that names its own field, so the CLI says it in the
    # customer's terms first, as aws login does. The device code flow
    # doesn't listen on a port.
    return (
        redirect_port is not None
        and not use_device_code
        and not 1024 <= redirect_port <= 65535
    )


def sign_in_failed_message(error):
    """What to say when the credential daemon's sign-in failed in a way the
    customer can change with a flag, or None for any other error."""
    reason = error.data.get('reason') if isinstance(error.data, dict) else None
    said = end_sentence(
        strip_control_characters(error.daemon_message or str(error))
    )
    # Keyed on data.reason, never on the message's text. The credential
    # daemon doesn't switch flows on its own, so the customer picks.
    if reason == AUTH_CODE_REFUSED:
        # For example, an IAM Identity Center instance that refuses the
        # authorization code flow's client registration.
        return (
            f'{said}\nTo sign in with a device code instead, run this '
            f'command again with {DEVICE_CODE_FLAG}.'
        )
    if reason == REDIRECT_TIMEOUT:
        # For example, a sign-in over SSH, where the browser on another
        # device can't reach this machine's loopback.
        return (
            f'{said}\nIf the browser is on another device, run this command '
            f'again with {DEVICE_CODE_FLAG} (and --no-browser if this '
            'machine has none).'
        )
    return None


class CredentialDaemonSSOSignInHandler:
    """Shows the credential daemon's sign-in URL or device code with the
    handlers the file sign-in uses. Its account and role questions go to
    ``on_select(progress)``, whose answer is sent back; without it they're
    refused: nothing here can choose."""

    def __init__(self, on_pending_authorization, on_select=None):
        self._on_pending_authorization = on_pending_authorization
        self._on_select = on_select

    def __call__(self, progress):
        kind = progress.get('type')
        if kind == AUTHORIZE_URL:
            self._show_authorize_url(progress)
        elif kind == DEVICE_CODE:
            self._show_device_code(progress)
        elif kind in _SELECTION_STEPS:
            if self._on_select is not None:
                return self._on_select(progress)
            self._refuse_selection(kind)
        return None

    def _show_authorize_url(self, progress):
        # As for a device code with no code: the customer would be told to
        # open no page, and the sign-in would time out.
        url = _https_url(
            required_progress_text(
                progress,
                'url',
                'The credential daemon sent a URL sign-in without a URL.',
            )
        )
        # As the file sign-in shows its own authorization URL: the browser
        # opens it, and the text says how to sign in from another device.
        self._on_pending_authorization(
            userCode=None,
            verificationUri=url,
            verificationUriComplete=url,
            cross_device_flag=DEVICE_CODE_FLAG,
        )

    def _show_device_code(self, progress):
        # Without the code, the customer would be told to open a page with
        # no code to enter, and without the URL, to open no page. Either
        # way the sign-in would time out.
        user_code = required_progress_text(
            progress,
            'user_code',
            'The credential daemon sent a device code sign-in without a code.',
        )
        uri = _https_url(
            required_progress_text(
                progress,
                'verification_uri',
                'The credential daemon sent a device code sign-in without a '
                'URL.',
            )
        )
        complete = progress.get('verification_uri_complete')
        if isinstance(complete, str) and strip_control_characters(complete):
            complete = _https_url(strip_control_characters(complete))
        else:
            complete = None
        # The credential daemon may send only the bare URL, without the
        # code in it. Then that URL is the one to open, and the code is
        # typed there.
        self._on_pending_authorization(
            userCode=user_code,
            verificationUri=uri,
            verificationUriComplete=complete or uri,
            cross_device_flag=None,
        )

    def _refuse_selection(self, kind):
        # Raising closes the connection, which cancels the sign-in, so it
        # fails now instead of when the credential daemon gives up.
        raise ConfigurationError(_SELECTION_STEPS[kind])


def _https_url(url):
    """``url``, if it's an https URL the browser can be given; else the
    sign-in fails. The URL comes from the credential daemon and goes to
    the browser launcher, so nothing else is opened: not a file, a
    script, or another program's URL scheme, and nothing that starts with
    "-", which a launcher could read as an option."""
    if not url.lower().startswith('https://'):
        raise CredentialDaemonProtocolError(
            error_msg=(
                "The credential daemon sent a sign-in URL that isn't https, "
                'so it wasn\'t opened.'
            )
        )
    return url


def default_authorization_handler():
    """Opens the browser and prints the URL, as the file sign-in does."""
    return OpenBrowserHandler(open_browser=open_browser_with_original_ld_path)


class SSOSignIn(CredentialDaemonCommandSupport):
    """Signs an SSO group in through the credential daemon."""

    def check_credential(self, target):
        """Whether the credential daemon has ``target``'s group credential
        already. One whose row doesn't hold an SSO session is refused
        before anything is sent: signing in again under it would share an
        aws login session or access keys with every profile in the group.
        """
        name = target.peers.credential_name
        with daemon_down_is_configuration_error():
            row = find_credential_row(self.client().list_credentials(), name)
        if row is None:
            return False
        if not is_cli_sso_row(row):
            raise ConfigurationError(
                another_kind_message(name, target.peers.in_daemon)
            )
        return True

    def allowed_roles(self, peers, extra_pairs=()):
        """The account and role pairs the credential allows: every distinct
        ``sso_account_id`` and ``sso_role_name`` of ``peers.eligible``, and
        ``extra_pairs`` (a profile's about to be written), sorted, as
        ``allowed_roles`` entries. ``[]`` when there's none."""
        # The list says what ~/.aws/config holds, so a pair a profile no
        # longer uses is dropped at the next sign-in. Left out, the
        # credential daemon would keep the stored list.
        pairs = {pair for pair in self._pairs(peers.eligible)}
        pairs.update(pair for pair in extra_pairs if _is_role_pair(pair))
        return [
            {'account_id': account_id, 'role_name': role_name}
            for account_id, role_name in sorted(pairs)
        ]

    def sign_in(
        self,
        choice,
        start_url,
        sso_region,
        on_pending_authorization=None,
        use_device_code=False,
        redirect_port=None,
        existing=False,
        on_select=None,
        extra_pairs=(),
    ):
        """Sign ``choice``'s group in through the credential daemon at
        ``start_url`` (the resolved one) in ``sso_region``, and return the
        result with the credential's ``name``. ``existing`` is what
        ``check_credential`` said.

        ``on_pending_authorization`` shows the sign-in URL or device code,
        opening the browser by default, as the file sign-in does.

        For aws configure sso: with ``on_select``, a new credential's
        account and role are chosen in the credential daemon's
        ``select_account`` and ``select_role``, which ``on_select(progress)``
        answers. ``extra_pairs`` join ``allowed_roles``.
        """
        if on_pending_authorization is None:
            on_pending_authorization = default_authorization_handler()
        target = choice.target
        name = target.peers.credential_name
        provider = {
            'type': Source.SSO.value,
            'start_url': start_url,
            'sso_region': sso_region,
            'allowed_roles': self.allowed_roles(target.peers, extra_pairs),
        }
        provider.update(
            flow_fields(target.group, use_device_code, redirect_port)
        )
        if not existing and on_select is not None:
            # aws configure sso adds a profile with the account and role the
            # customer picks, so none is named: the credential daemon offers
            # what it can list, and stores the pair picked.
            provider[SELECT_ACCOUNT_AND_ROLE] = True
        elif not existing:
            # Nothing here answers the credential daemon's account and role
            # questions, so a new credential gets a pair the profiles use:
            # the signing profile's, else the first one's. One sign-in
            # serves every pair it allows, so any of them will do. Over a
            # stored credential the pair is left out and kept: for example,
            # with dev and prod on sso_session = acme, a sign-in through
            # prod keeps dev's pair, and allowed_roles lets it serve both.
            pair = self._first_pair(target)
            if pair is not None:
                provider['account_id'], provider['role_name'] = pair
        handler = CredentialDaemonSSOSignInHandler(
            on_pending_authorization, on_select
        )
        client = self.client()
        try:
            with daemon_down_is_configuration_error():
                result = client.bootstrap(
                    provider, name=name, on_progress=handler
                )
        except CredentialDaemonApprovalRequiredError as e:
            raise ConfigurationError(
                approval_message(
                    e,
                    "Once it's approved, run this command again. No profile "
                    'was changed.',
                )
            ) from e
        except CredentialDaemonError as e:
            message = sign_in_failed_message(e)
            if message is None:
                raise
            # Re-raised as the same error with the hint, not a
            # ConfigurationError, so it prints and exits (255) as upstream's
            # SSO sign-in failures and aws login do: "aws: [ERROR]:" and the
            # message, with no "(Configuration)" label.
            raise type(e)(**dict(e.kwargs, error_msg=message)) from e
        # The bootstrap kept the credential's tags; add the CLI's.
        mark_created_by_cli(client, name, clears='aws sso logout')
        if not isinstance(result, dict):
            result = {}
        return dict(result, name=name)

    def _first_pair(self, target):
        names = list(target.peers.eligible)
        if target.profile in names:
            names.remove(target.profile)
            names.insert(0, target.profile)
        return next(iter(self._pairs(names)), None)

    def _pairs(self, profile_names):
        # In the order given, with only pairs the credential daemon takes.
        for name in profile_names:
            config = profile_config(self._session, name)
            pair = (config.get('sso_account_id'), config.get('sso_role_name'))
            if _is_role_pair(pair):
                yield pair


def _is_role_pair(pair):
    """Whether ``pair`` is an account ID and role name of the forms the
    credential daemon takes."""
    account_id, role_name = pair
    return (
        isinstance(account_id, str)
        and isinstance(role_name, str)
        and ACCOUNT_ID_FORM.fullmatch(account_id) is not None
        and ROLE_NAME_FORM.fullmatch(role_name) is not None
    )


class SignOutReplaced(CredentialDaemonCommandSupport):
    """After a sign-in through the credential daemon whose write pointed
    ``profile`` at the group's credential instead of ``old_name``, the
    credential it named before: sign ``old_name`` out, as aws logout would.

    ``release()`` returns 1 when ``old_name`` is still signed in because
    signing it out failed, else 0. ``lines`` then holds what it signed
    out and ``notes`` what it kept or left, for the summary.
    """

    def __init__(self, session, profile, old_name, client=None):
        super().__init__(session, client=client)
        self._profile = profile
        self._old_name = old_name
        self.lines = []
        self.notes = []

    def release(self):
        name = self._old_name
        others = self._others_using()
        if others:
            # The CLI signs out only what no other profile uses. For
            # example, with credential_daemon = login.dev on dev and on
            # dev2, aws sso login --profile dev points dev at sso.acme and
            # keeps login.dev for dev2.
            self.notes.append(
                f'Kept credential {_quoted(name)} in the '
                f'{CREDENTIAL_DAEMON}, because {uses_phrase(others)}.'
            )
            return 0
        seen = {}
        cleared = self.clear_old_copy(
            lambda client: _sign_out_replaced(client, name, seen)
        )
        if cleared.outcome is ClearOutcome.NOT_FOUND:
            # Already gone, such as after aws logout --all: nothing to sign
            # out, and nothing to say.
            return 0
        if cleared.outcome in (
            ClearOutcome.UNSUPPORTED_PLATFORM,
            ClearOutcome.ABSENT,
        ):
            # The sign-in just went through the credential daemon, so it
            # stopped since. Nothing is sent; the note names the credential
            # so it can be signed out once the credential daemon is back.
            self.notes.append(
                f"Profile '{self._shown()}' no longer uses credential "
                f"{_quoted(name)}, but it wasn't signed out: the "
                f"{CREDENTIAL_DAEMON} isn't running."
            )
            return 0
        if cleared.outcome is ClearOutcome.FAILED:
            e = cleared.error
            if is_logout_unsupported(e):
                # Such as access keys (keys.dev): there's no sign-in to
                # clear, and they may exist nowhere else, so they stay.
                self.notes.append(
                    f'Kept credential {_quoted(name)} in the '
                    f"{CREDENTIAL_DAEMON}: it isn't a sign-in, and the CLI "
                    "doesn't remove it."
                )
                return 0
            # No profile names it any more. aws logout --all reaches it
            # only if the CLI tagged it; one another tool made, such as an
            # untagged login.dev, is that tool's to sign out.
            hint = ''
            if _reached_by_logout_all(seen.get('row')):
                hint = self.logout_all_hint(e)
            self.notes.append(
                f"Profile '{self._shown()}' no longer uses credential "
                f"{_quoted(name)}, but it wasn't signed out: "
                f'{end_sentence(strip_control_characters(str(e)))}{hint}'
            )
            return 1
        result = cleared.result
        if isinstance(result, _KeptSsoSession):
            # Another SSO session, such as credential_daemon = sso.other
            # on dev: aws sso logout signs out the SSO sessions the CLI
            # made, so this one isn't signed out on its own here.
            tail = ''
            if result.tagged:
                tail = ' aws sso logout signs it out.'
            self.notes.append(
                f'Kept credential {_quoted(name)} in the '
                f"{CREDENTIAL_DAEMON}: it's another SSO session.{tail}"
            )
            return 0
        if result.signed_out:
            self.lines.append(lines.signed_out_before_line(self._profile))
        # Else it was signed out already, such as an expired login.dev
        # whose sign-in ended: nothing to say.
        return 0

    def write_failed_note(self, written):
        """What to say when the config write failed after ``written``
        (the sections written, in order), so this step never ran, or
        None. Once ``profile`` is written, its old credential has no
        reader, and no later sign-in signs it out."""
        if Section(SectionKind.PROFILE, self._profile) not in written:
            # profile still names it, so the next sign-in replaces it.
            return None
        if self._others_using():
            return None
        try:
            row = find_credential_row(
                self.client().list_credentials(), self._old_name
            )
        except CredentialDaemonError:
            row = _UNKNOWN_ROW
        if row is None or (
            row is not _UNKNOWN_ROW
            and (is_cli_sso_row(row) or row.source == Source.IAM_USER)
        ):
            # Gone, or kept anyway: another SSO session, or access keys.
            return None
        note = (
            f'Credential {_quoted(self._old_name)} is still in the '
            f'{CREDENTIAL_DAEMON} and no profile uses it.'
        )
        if row is not _UNKNOWN_ROW and _reached_by_logout_all(row):
            note += " To sign it out, run 'aws logout --all'."
        return note

    def _others_using(self):
        # The profiles other than the one replacing it whose
        # credential_daemon tools use, and names it.
        loaded_config = self._session.full_config
        return sorted(
            other
            for other in loaded_config.get('profiles', {})
            if other != self._profile
            and credential_daemon_name(other, loaded_config).name
            == self._old_name
        )

    def _shown(self):
        return strip_control_characters(self._profile)


class _KeptSsoSession:
    """What ``_sign_out_replaced`` returns for an SSO session it keeps."""

    def __init__(self, tagged):
        self.tagged = tagged


# What write_failed_note has when the credential daemon couldn't list.
_UNKNOWN_ROW = object()


def _sign_out_replaced(client, name, seen):
    # The CLI signs out the profile's old sign-in, such as an aws login
    # session (login.dev), as aws logout would. Not an SSO session: that's
    # another group's, which aws sso logout signs out. ``seen['row']`` is
    # the row it found.
    row = find_credential_row(client.list_credentials(), name)
    seen['row'] = row
    if row is not None and is_cli_sso_row(row):
        return _KeptSsoSession(_tagged_by_cli(row))
    return client.logout(name)


def _tagged_by_cli(row):
    tags = row.tags if isinstance(row.tags, dict) else {}
    return all(tags.get(key) == value for key, value in CLI_TAGS.items())


def _reached_by_logout_all(row):
    # aws logout --all signs out the CLI-tagged credentials that aren't SSO
    # sessions.
    return row is not None and _tagged_by_cli(row) and not is_cli_sso_row(row)


def _quoted(name):
    return quoted_names([strip_control_characters(name)])
