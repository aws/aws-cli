# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""aws configure's part for the credential daemon."""

from dataclasses import dataclass

from botocore.credential_daemon.config import CREDENTIAL_DAEMON_KEY
from botocore.credential_daemon.text import (
    end_sentence,
    strip_control_characters,
)
from botocore.exceptions import (
    CredentialDaemonApprovalRequiredError,
    CredentialDaemonError,
)

from awscli.customizations.configure import profile_to_section
from awscli.customizations.credential_daemon.command import (
    CredentialDaemonCommandSupport,
)
from awscli.customizations.credential_daemon.keys import profile_keys
from awscli.customizations.credential_daemon.messages import (
    CREDENTIAL_DAEMON,
    DAEMON_UNAVAILABLE_ERRORS,
    daemon_down_message,
    mark_created_by_cli,
)
from awscli.customizations.credential_daemon.model import (
    find_credential_row,
)
from awscli.customizations.credential_daemon.names import (
    KEYS_TAG,
    tagged_credential_name,
)
from awscli.customizations.credential_daemon.storage.ask import (
    CredentialStorage,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    profile_or_default,
)
from awscli.customizations.credential_daemon.storage.values import (
    Kind,
    Mode,
    Storage,
)
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.utils import uni_print

# Where the credential daemon makes its STS calls with the keys when no
# region is typed or configured: GetSessionToken's global endpoint.
DEFAULT_REGION = 'us-east-1'


class NewProfileKeys(CredentialDaemonCommandSupport):
    """Stores a new profile's access keys in the credential daemon, if the
    storage question (or ``AWS_CREDENTIAL_STORAGE``) chooses it."""

    def __init__(self, session, storage=None, client=None):
        super().__init__(session, client)
        self._storage = storage or CredentialStorage(session)

    def save(self, profile_name, new_values, region):
        """Decide where the typed keys go, before any file is written.

        Returns None when aws configure writes the files as before: the
        profile isn't new (``typed_keys_action``), or no long-term pair was
        typed. Else a ``Saved``, whose ``values`` go into the profile's
        config write. When the keys went to the credential daemon
        (``Saved.name``), aws configure leaves them out of the files.
        """
        profile_name = profile_or_default(profile_name)
        if not _long_term_pair(new_values):
            return None
        action = typed_keys_action(
            profile_keys.read(self._session, profile_name)
        )
        if isinstance(action, KeepFiles):
            # For example, keys typed for a profile with
            #   credential_daemon = keys.dev
            # go to ~/.aws/credentials as before, and aren't used while
            # credential_daemon is set.
            return None
        decision = self._storage.decision_for(
            profile_name,
            Mode(
                kind=Kind.STATIC_KEYS,
                may_ask=True,
                mfa_device=action.mfa_device,
            ),
        )
        choice = self._storage.choose(decision)
        saved = Saved(choice, self._storage.values_for_write(choice))
        if choice.storage is Storage.DAEMON:
            name = tagged_credential_name(KEYS_TAG, profile_name)
            # The keys are stored before the config write, and stay stored
            # if the store is interrupted or that write fails. For example,
            # Ctrl-C while the keys are sent, or a full disk after the
            # store, can leave keys.dev in the credential daemon with no
            # profile naming it; if aws configure --profile dev stores in
            # the credential daemon again, it says the name is taken and
            # to use another profile name. Not undone: only the normal
            # path is handled in this release.
            self._store(
                profile_name,
                name,
                new_values['aws_access_key_id'],
                new_values['aws_secret_access_key'],
                region or DEFAULT_REGION,
                action.mfa_device,
            )
            saved.name = name
        return saved

    def _store(
        self, profile_name, name, access_key_id, secret, region, mfa_device
    ):
        client = self.client()
        try:
            # A name already there, such as one a deleted profile left, is
            # refused rather than replaced: replacing it needs the
            # customer's approval in the credential daemon.
            if find_credential_row(client.list_credentials(), name) is None:
                # The device is sent as the config has it, as aws
                # configure mfa-login sends mfa_serial to STS: the
                # credential daemon and STS check it, not the CLI.
                client.store_keys(
                    name, access_key_id, secret, region, mfa_serial=mfa_device
                )
                mark_created_by_cli(
                    client, name, done='Stored the keys', clears=None
                )
                return
        except CredentialDaemonApprovalRequiredError:
            # Stored by something else since the list.
            pass
        except DAEMON_UNAVAILABLE_ERRORS as e:
            raise ConfigurationError(
                f'{daemon_down_message(e)} {self._not_stored(profile_name)}'
            ) from e
        except CredentialDaemonError as e:
            # Such as a refused store; the message may quote the daemon.
            raise ConfigurationError(
                f'{end_sentence(_shown(str(e)))} '
                f'{self._not_stored(profile_name)}'
            ) from e
        taken_hint = ''
        if mfa_device is not None:
            # The other profile needs the device too, or its keys are
            # stored without one.
            taken_hint = ' Set mfa_serial on it first.'
        raise ConfigurationError(
            f"The {CREDENTIAL_DAEMON} already has a credential named "
            f"'{_shown(name)}'. {self._not_stored(profile_name)} Use another "
            f'profile name.{taken_hint}'
        )

    def _not_stored(self, profile_name):
        return (
            f"The keys for profile '{_shown(profile_name)}' may not have "
            f'been stored in the {CREDENTIAL_DAEMON}, and nothing was saved '
            'to ~/.aws.'
        )

    def after_write(self, saved):
        """After the config write: what the customer is told."""
        if saved is None:
            return
        storage_line = self._storage.storage_line(saved.choice)
        if storage_line is not None:
            uni_print(f'{storage_line}\n')
        saved_line = self._storage.saved_line(saved.choice)
        if saved_line is not None:
            uni_print(f'{saved_line}\n')


@dataclass(frozen=True)
class StoreNew:
    """The profile is new: the typed keys may go to the credential daemon,
    with ``mfa_device`` (None for none), as the storage question or
    ``AWS_CREDENTIAL_STORAGE`` decides."""

    mfa_device: str = None


@dataclass(frozen=True)
class KeepFiles:
    """The profile isn't new: the typed keys go to ~/.aws/credentials, as
    before."""


def typed_keys_action(facts):
    """What aws configure does with long-term keys typed for the profile
    whose files say ``facts`` (``profile_keys.KeyFacts``): ``StoreNew`` or
    ``KeepFiles``.

    The CLI never writes or removes mfa_serial here: it's the customer's,
    read once when the keys are stored.
    """
    if not facts.in_session:
        # In neither file: a new profile, with no device.
        return StoreNew()
    if facts.credentials is not None:
        # Anything in ~/.aws/credentials, mfa_serial included, means the
        # profile isn't new. For example, keys typed for [ci] there are
        # replaced in that file as before.
        return KeepFiles()
    if facts.config_headers > 1:
        # Two sections for one profile, such as [default] with region and
        # [profile default] with mfa_serial: the session reads only the
        # last, while aws configure writes to the first, so the stored
        # keys would have a pointer nothing reads. Files, as before.
        return KeepFiles()
    if facts.config_section not in (None, profile_to_section(facts.profile)):
        # One section the session reads as the profile, but not the one
        # aws configure writes to, such as [profile default] for the
        # default profile, [profile  ci] (two spaces) or [profiles ci] for
        # ci, or [profile "my dev"] for 'my dev' (aws configure writes
        # [profile 'my dev']). A store would add that section after it
        # with credential_daemon, and the session, reading only the last,
        # would lose mfa_serial. Files, as before.
        return KeepFiles()
    config = facts.config or {}
    device = facts.mfa_serial
    if not device or not isinstance(device, str):
        # Settings with no device, such as a [profile ci] with only
        # region = us-west-2, or none at all, keep today's behavior: the
        # profile exists, so its keys go to files. An empty mfa_serial,
        # or one with an indented block under it, names no device to
        # store, so it's the same.
        return KeepFiles()
    others = set(config) - {profile_keys.MFA_SERIAL_KEY}
    if not others <= profile_keys.NON_CREDENTIAL_KEYS:
        # A setting that gets credentials some other way, or one the CLI
        # doesn't know, means the profile isn't new. For example,
        #   [profile ci]
        #   mfa_serial = arn:aws:iam::111122223333:mfa/ci
        #   role_arn = arn:aws:iam::111122223333:role/admin
        # is a role profile, and keys typed for it go to files as before.
        return KeepFiles()
    # A profile set up for its keys with only mfa_serial (and settings
    # such as region) is new: its keys may be stored with that device.
    # For example, after
    #   aws configure set mfa_serial arn:aws:iam::111122223333:mfa/ci \
    #       --profile ci
    # aws configure --profile ci asks the storage question, and a yes
    # stores the keys with that device. mfa_serial has to come first:
    # the credential daemon fixes a device when it stores the keys.
    return StoreNew(mfa_device=device)


class Saved:
    """Where a new profile's keys went: the storage ``choice``, its
    ``plan`` (``WritePlan``), and the credential's ``name`` in the
    credential daemon, or None for files."""

    def __init__(self, choice, plan, name=None):
        self.choice = choice
        self.plan = plan
        self.name = name

    @property
    def values(self):
        """The config values to write with the profile: the plan's, and
        ``credential_daemon`` when the keys went to the credential
        daemon."""
        values = dict(self.plan.profile_values)
        if self.name is not None:
            values[CREDENTIAL_DAEMON_KEY] = self.name
        return values


def _long_term_pair(new_values):
    # Only both keys, typed together: a lone key ID or secret, or
    # temporary keys (an ASIA key ID, or a session token), go to the files
    # as before.
    key_id = new_values.get('aws_access_key_id')
    return (
        bool(key_id)
        and bool(new_values.get('aws_secret_access_key'))
        and not key_id.startswith('ASIA')
        and not new_values.get('aws_session_token')
    )


def _shown(name):
    return strip_control_characters(name)
