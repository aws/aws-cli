# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Moving an SSO group between files and the credential daemon."""

import os
from dataclasses import dataclass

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
    copy_left_on_unsupported_platform,
    copy_left_uninstalled,
    copy_not_cleared_message,
    display_path,
    join_names,
    moved_out_message,
    quoted_names,
    sso_session_live_warning,
    uses_phrase,
)
from awscli.customizations.credential_daemon.model import find_credential_row
from awscli.customizations.credential_daemon.names import (
    created_by_cli,
    is_cli_sso_row,
)
from awscli.customizations.credential_daemon.results import ClearOutcome
from awscli.customizations.credential_daemon.storage import sso_cache
from awscli.customizations.credential_daemon.storage.profiles import (
    profiles_naming_in_use,
)

_SSO_CACHE_SHOWN = os.path.join('~', '.aws', 'sso', 'cache')

# What lines call the files a move into the credential daemon deletes.
_ROLE_CREDENTIALS = 'cached role credentials'
_REGISTRATION = 'SSO client registration'
_TOKEN_FILE = 'SSO token file'


class MoveToDaemon:
    """Deletes the files a file sign-in left for the group."""

    def __init__(self, session, target, token_dir, credentials_dir):
        self._session = session
        self._target = target
        self._token_dir = token_dir
        self._credentials_dir = credentials_dir
        self.lines = []
        self.notes = []

    def release(self):
        target = self._target
        label = _shown(target.group.label())
        kept = target.session_profiles.kept_on_files
        role_files, kept_role_files = self._role_credential_files()
        token = self._sso_cache_files()[-1][1]
        if kept and os.path.lexists(token):
            # Files a profile left on files still reads stay.
            self.notes.append(
                f'Kept the SSO token file and client registration for '
                f'{label} in {_dir_shown(self._token_dir)}, because '
                f'{join_names(kept)} still {_verb(kept)} them.'
            )
        if kept:
            sso_cache_files = []
        else:
            sso_cache_files = self._sso_cache_files()
        if kept_role_files:
            self.notes.append(
                f'Kept the cached role credentials in '
                f'{_dir_shown(self._credentials_dir)} that '
                f'{join_names(kept)} {_verb(kept)} too.'
            )
        sso_cache_deleted = []
        role_deleted = False
        left = False
        # The token file goes last, so a failed delete is retried by the
        # next sign-in.
        for what, path in role_files + sso_cache_files:
            if left and what == _TOKEN_FILE:
                if not os.path.lexists(path):
                    continue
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
                sso_cache_deleted.append(what)
        deleted = []
        if _TOKEN_FILE in sso_cache_deleted:
            deleted.append(f'files in {_dir_shown(self._token_dir)}')
        elif sso_cache_deleted:
            # The token was kept or wasn't there.
            deleted.append(f'{_REGISTRATION} in {_dir_shown(self._token_dir)}')
        if role_deleted:
            deleted.append(
                f'{_ROLE_CREDENTIALS} in {_dir_shown(self._credentials_dir)}'
            )
        if deleted or not kept:
            self.lines.append(moved_in_line(label, deleted))
        return 1 if left else 0

    def has_files(self):
        """Whether a file ``release`` would delete, or the token, is there."""
        files = self._role_credential_files()[0]
        if self._target.session_profiles.kept_on_files:
            files = files + self._sso_cache_files()[-1:]
        else:
            files = files + self._sso_cache_files()
        return any(os.path.lexists(path) for _, path in files)

    def _sso_cache_files(self):
        # Named by botocore's own functions, as a sign-in with files names
        # them. The token's name comes from the session's name (a legacy
        # group's start URL); the client registration's from the raw start
        # URL, the region and scopes, and the session's name, which a
        # vanity URL's target doesn't change. The token is last (release).
        target = self._target
        files = []
        if target.sso_start_url and target.sso_region:
            scopes = target.registration_scopes
            key = sso_registration_cache_key(
                target.sso_start_url,
                target.sso_region,
                None if scopes is None else list(scopes),
                target.group.session_name,
            )
            files.append(
                (
                    _REGISTRATION,
                    os.path.join(self._token_dir, f'{key}.json'),
                )
            )
        files.append(
            (
                _TOKEN_FILE,
                sso_cache.token_file(target.group, self._token_dir),
            )
        )
        return files

    def _role_credential_files(self):
        # (what, path) pairs for each pointed profile's role credentials,
        # and whether one shared with a profile left on files was kept.
        target = self._target
        profiles = self._session.full_config.get('profiles', {})
        kept = {
            self._role_key(profiles.get(name, {}))
            for name in target.session_profiles.kept_on_files
        }
        files = []
        kept_any = False
        for name in target.session_profiles.eligible:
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
            session_name=self._target.group.session_name,
            start_url=self._target.sso_start_url,
        )


def moved_in_line(label, deleted):
    """The line saying ``label`` moved in, naming what was ``deleted``."""
    files = f' and deleted its {" and ".join(deleted)}' if deleted else ''
    return f'Moved {_shown(label)} into the {CREDENTIAL_DAEMON}{files}.'


def _delete(what, label, path):
    """Delete ``path``; returns ``(deleted, note)``, the note set on failure."""
    # os.remove removes a symlink itself, not its target.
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


class MoveToFiles(CredentialDaemonCommandSupport):
    """Signs out the group's credential after a sign-in with files."""

    def __init__(self, session, target, client=None):
        super().__init__(session, client=client)
        self._target = target
        self.lines = []
        self.notes = []

    def release(self):
        target = self._target
        label = _shown(target.group.label())
        name = target.group.credential_name()
        others = self._others_using(name)
        if others:
            # Only a credential no other profile uses is signed out.
            self.lines.append(
                _kept_line(label, name, f', because {uses_phrase(others)}.')
            )
            return 0
        cleared = self.clear_old_copy(lambda client: _sign_out(client, name))
        if cleared.outcome is ClearOutcome.UNSUPPORTED_PLATFORM:
            # Clearing can never work here, so it's a warning.
            self.notes.append(
                copy_left_on_unsupported_platform(
                    label, _SSO_CACHE_SHOWN, name
                )
            )
            return 0
        if cleared.outcome is ClearOutcome.ABSENT:
            # No credential daemon, so there's nothing to clear it with.
            self.notes.append(
                copy_left_uninstalled(cleared.socket_path, name, label)
            )
            return 0
        if cleared.outcome is ClearOutcome.FAILED:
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
        if isinstance(cleared.result, _Kept):
            # Not the CLI's to sign out.
            self.lines.append(
                _kept_line(label, name, f': {cleared.result.reason}')
            )
            return 0
        # Signed out, or already gone.
        self.lines.append(moved_out_message(label, _SSO_CACHE_SHOWN))
        if cleared.result is not None:
            warning = sso_session_live_warning(name, cleared.result)
            if warning is not None:
                self.notes.append(warning)
        return 0

    def _others_using(self, name):
        profiles = self._target.session_profiles
        return profiles_naming_in_use(
            self._session.full_config,
            name,
            exclude=set(profiles.in_daemon + profiles.refused_pointed),
        )


def _kept_line(label, name, why):
    return (
        f'Signed in to {label} with files. Kept credential '
        f'{quoted_names([name])} in the {CREDENTIAL_DAEMON}{why}'
    )


def _sign_out(client, name):
    # Only an SSO session the CLI tagged, as aws sso logout does.
    row = find_credential_row(client.list_credentials(), name)
    if row is not None and not is_cli_sso_row(row):
        return _Kept("it isn't an SSO session.")
    if row is not None and not created_by_cli(row):
        return _Kept("it isn't tagged as created by the AWS CLI.")
    return client.logout(name)


@dataclass(frozen=True)
class _Kept:
    """What _sign_out returns for a credential it leaves."""

    reason: str


def _shown(text):
    return strip_control_characters(text)
