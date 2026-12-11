# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Moving an SSO group between files and the credential daemon, after a
sign-in's config write has worked."""

import os

from botocore.credential_daemon.text import (
    end_sentence,
    strip_control_characters,
)
from botocore.credentials import sso_role_credentials_cache_key
from botocore.utils import sso_registration_cache_key

from awscli.customizations.credential_daemon.command import (
    CredentialDaemonCommandSupport,
)
from awscli.customizations.credential_daemon.messages import (
    CREDENTIAL_DAEMON,
    copy_not_cleared_message,
    display_path,
    join_names,
    moved_out_message,
    quoted_names,
    sso_session_live_warning,
    uses_phrase,
)
from awscli.customizations.credential_daemon.model import find_credential_row
from awscli.customizations.credential_daemon.names import is_cli_sso_row
from awscli.customizations.credential_daemon.notices import (
    note_copy_left_uninstalled,
    warn_copy_left_on_unsupported_platform,
)
from awscli.customizations.credential_daemon.results import ClearOutcome
from awscli.customizations.credential_daemon.storage import sso_cache
from awscli.customizations.credential_daemon.storage.profiles import (
    credential_daemon_name,
)


class MoveIn:
    """After a sign-in of ``target``'s group through the credential
    daemon: delete what a sign-in with files left on disk for it.

    ``release()`` returns 1 when a file is still there, else 0. ``lines``
    then holds the moved line and ``notes`` what was kept or left, for the
    summary.
    """

    def __init__(self, session, target, token_dir, credentials_dir):
        self._session = session
        self._target = target
        self._token_dir = token_dir
        self._credentials_dir = credentials_dir
        self.lines = []
        self.notes = []

    def release(self):
        target = self._target
        label = _shown(target.sso.group.label())
        kept = target.sso.peers.kept_on_files
        role_files, kept_role_files = self._role_credential_files()
        if kept:
            # The CLI deletes only what no other profile uses. For example,
            # [profile dev]q] on sso_session = acme gets no pointer (the
            # config writer can't address it), so it still reads acme's
            # token file and client registration: both stay, each sign-in
            # says so, and the session moves in once dev]q is renamed.
            self.notes.append(
                f'Kept the SSO token file and client registration for '
                f'{label} in {_dir_shown(self._token_dir)}, because '
                f'{join_names(kept)} still {_verb(kept)} them.'
            )
            sso_cache_files = []
        else:
            sso_cache_files = self._sso_cache_files()
        if kept_role_files:
            self.notes.append(
                f'Kept the cached role credentials in '
                f'{_dir_shown(self._credentials_dir)} that '
                f'{join_names(kept)} {_verb(kept)} too.'
            )
        sso_cache_deleted = False
        role_deleted = False
        left = False
        # The token file last, and only when everything before it was
        # deleted: while it's there, the next sign-in through the credential
        # daemon moves in again, so a file that couldn't be deleted is tried
        # again then.
        for what, path in role_files + sso_cache_files:
            if left and what == _TOKEN_FILE:
                self.notes.append(
                    f'Kept the SSO token file for {label}, so the next '
                    'sign-in deletes what was left.'
                )
                continue
            deleted, note = _delete(what, label, path)
            if note is not None:
                self.notes.append(note)
                left = True
            if deleted and what == _ROLE_CREDENTIALS:
                role_deleted = True
            elif deleted:
                sso_cache_deleted = True
        deleted = []
        if sso_cache_deleted:
            deleted.append(f'files in {_dir_shown(self._token_dir)}')
        if role_deleted:
            deleted.append(
                f'{_ROLE_CREDENTIALS} in {_dir_shown(self._credentials_dir)}'
            )
        if deleted or not kept:
            self.lines.append(moved_in_line(label, deleted))
        return 1 if left else 0

    def _sso_cache_files(self):
        # Named by botocore's own functions, as a sign-in with files names
        # them. The token's name comes from the session's name (a legacy
        # group's start URL); the client registration's from the raw start
        # URL, the region and scopes, and the session's name, which a
        # vanity URL's target doesn't change. The token is last (release).
        target = self._target
        files = []
        if target.sso.start_url and target.sso.region:
            scopes = target.sso.registration_scopes
            key = sso_registration_cache_key(
                target.sso.start_url,
                target.sso.region,
                None if scopes is None else list(scopes),
                target.sso.group.session_name,
            )
            files.append(
                (
                    'SSO client registration',
                    os.path.join(self._token_dir, f'{key}.json'),
                )
            )
        files.append(
            (
                _TOKEN_FILE,
                sso_cache.token_file(target.sso.group, self._token_dir),
            )
        )
        return files

    def _role_credential_files(self):
        # The role credentials a sign-in with files cached for each profile
        # the sign-in pointed, named as botocore's SSOCredentialFetcher
        # names them, as (what, path) pairs; and whether one that a profile
        # left on files shares was kept: it still reads that file.
        target = self._target
        profiles = self._session.full_config.get('profiles', {})
        kept = {
            self._role_key(profiles.get(name, {}))
            for name in target.sso.peers.kept_on_files
        }
        files = []
        kept_any = False
        for name in target.sso.peers.eligible:
            key = self._role_key(profiles.get(name, {}))
            if key is None:
                continue
            if key in kept:
                kept_any = True
                continue
            path = os.path.join(self._credentials_dir, f'{key}.json')
            if (_ROLE_CREDENTIALS, path) not in files:
                files.append((_ROLE_CREDENTIALS, path))
        return files, kept_any

    def _role_key(self, config):
        account_id = config.get('sso_account_id')
        role_name = config.get('sso_role_name')
        if not isinstance(account_id, str) or not isinstance(role_name, str):
            return None
        # By the session's name, or a legacy group's start URL.
        return sso_role_credentials_cache_key(
            account_id,
            role_name,
            session_name=self._target.sso.group.session_name,
            start_url=self._target.sso.start_url,
        )


_ROLE_CREDENTIALS = 'cached role credentials'
_TOKEN_FILE = 'SSO token file'


def moved_in_line(label, deleted):
    """The line after ``label``, such as ``sso-session 'acme'``, moved into
    the credential daemon, naming what was ``deleted``."""
    files = f' and deleted its {" and ".join(deleted)}' if deleted else ''
    return f'Moved {_shown(label)} into the {CREDENTIAL_DAEMON}{files}.'


def _delete(what, label, path):
    """Delete ``path``. Returns ``(deleted, note)``: the note says which
    file is left when it couldn't be deleted, else None."""
    # os.remove never follows a symlink: a link at the path is removed,
    # not what it points at. A directory there isn't removed.
    try:
        os.remove(path)
    except FileNotFoundError:
        return False, None
    except OSError as e:
        reason = end_sentence(strip_control_characters(e.strerror or str(e)))
        return False, (
            f"Couldn't delete the {what} for {label}: {reason} It's still "
            f'at {_dir_shown(path)}, in plaintext. Delete it by hand.'
        )
    return True, None


def _verb(names):
    return 'uses' if len(names) == 1 else 'use'


def _dir_shown(path):
    return strip_control_characters(display_path(path))


class MoveOut(CredentialDaemonCommandSupport):
    """After a sign-in of ``target``'s group with files whose write
    removed the profiles' pointers to the group's credential: sign that
    credential out of the credential daemon.

    ``release()`` returns 1 when it's still signed in there, else 0.
    ``lines`` then holds the moved line and ``notes`` what was kept or
    left, for the summary.
    """

    def __init__(self, session, target, client=None):
        super().__init__(session, client=client)
        self._target = target
        self.lines = []
        self.notes = []

    def release(self):
        target = self._target
        label = _shown(target.sso.group.label())
        name = target.sso.peers.credential_name
        others = self._others_using(name)
        if others:
            # The CLI signs out only what no other profile uses. For
            # example, [profile ext] on another sso-session with
            # credential_daemon = sso.acme by hand still reads it.
            self.notes.append(
                f"Kept credential {quoted_names([name])} in the "
                f'{CREDENTIAL_DAEMON}, because {uses_phrase(others)}.'
            )
            self.lines.append(moved_out_message(label, _SSO_CACHE_SHOWN))
            return 0
        cleared = self.clear_old_copy(lambda client: _sign_out(client, name))
        if cleared.outcome is ClearOutcome.UNSUPPORTED_PLATFORM:
            # Such as Windows: clearing can never work from here, so it's
            # a warning, not a failure.
            warn_copy_left_on_unsupported_platform(
                label, _SSO_CACHE_SHOWN, name
            )
            return 0
        if cleared.outcome is ClearOutcome.ABSENT:
            # No credential daemon, such as after an uninstall: nothing is
            # sent, and there's nothing to clear it with.
            note_copy_left_uninstalled(cleared.socket_path, name, label)
            return 0
        if cleared.outcome is ClearOutcome.FAILED:
            # No profile names it any more, so only aws sso logout reaches
            # it now.
            e = cleared.error
            self.notes.append(
                copy_not_cleared_message(
                    label,
                    _SSO_CACHE_SHOWN,
                    e,
                    strip_control_characters(name),
                    self.run_again_hint(
                        e, 'aws sso logout', 'to sign it out.'
                    ),
                )
            )
            return 1
        if cleared.result is _NOT_AN_SSO_SESSION:
            # The name holds something else now, such as an aws login
            # session someone stored as sso.acme: it isn't this session's
            # to sign out. The profiles still moved to files.
            self.notes.append(
                f"Kept credential {quoted_names([name])} in the "
                f"{CREDENTIAL_DAEMON}: it isn't an SSO session."
            )
            self.lines.append(moved_out_message(label, _SSO_CACHE_SHOWN))
            return 0
        # Signed out, or already gone (NOT_FOUND): either way it's out.
        self.lines.append(moved_out_message(label, _SSO_CACHE_SHOWN))
        if cleared.result is not None:
            warning = sso_session_live_warning(name, cleared.result)
            if warning is not None:
                self.notes.append(warning)
        return 0

    def _others_using(self, name):
        # The profiles other than the ones moving out whose credential_daemon
        # tools use, and names ``name``. Not one tools ignore or refuse,
        # such as a leftover credential_daemon = sso.acme on [profile ci]
        # with only sso_session = acme.
        moving = set(self._target.sso.peers.in_daemon)
        loaded_config = self._session.full_config
        return sorted(
            other
            for other in loaded_config.get('profiles', {})
            if other not in moving
            and credential_daemon_name(other, loaded_config).name == name
        )


def _sign_out(client, name):
    # Only an SSO session: the CLI signs out only the kind of credential it
    # stored under the name.
    row = find_credential_row(client.list_credentials(), name)
    if row is not None and not is_cli_sso_row(row):
        return _NOT_AN_SSO_SESSION
    return client.logout(name)


# What _sign_out returns for a credential that isn't an SSO session.
_NOT_AN_SSO_SESSION = object()


# Where a sign-in with files keeps the SSO token, as lines show it.
_SSO_CACHE_SHOWN = '~/.aws/sso/cache'


def _shown(text):
    return strip_control_characters(text)
