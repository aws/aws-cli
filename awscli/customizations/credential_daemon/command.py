# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What the commands that use the credential daemon share."""

import sys

from botocore.credential_daemon.text import (
    end_sentence,
    strip_control_characters,
)
from botocore.exceptions import (
    CredentialDaemonApprovalRequiredError,
    CredentialDaemonConnectionError,
    CredentialDaemonCredentialNotFoundError,
    CredentialDaemonError,
    CredentialDaemonUnsupportedPlatformError,
    CredentialDaemonUntrustedSocketError,
)

from awscli.customizations.credential_daemon.client import command_client
from awscli.customizations.credential_daemon.messages import (
    CREDENTIAL_DAEMON,
    USE_FILES_HERE_ENV_HINT,
    USE_FILES_HERE_HINT,
    approval_message,
    check_credential_daemon_ready,
    profile_subject,
    quoted_names,
    redirect_port_refused_error,
    run_hint_start,
    signed_out_count_message,
    unavailable_here_error,
    use_files_hint,
    warn_unsupported_platform,
)
from awscli.customizations.credential_daemon.model import is_logout_unsupported
from awscli.customizations.credential_daemon.names import CLI_TAGS
from awscli.customizations.credential_daemon.results import (
    Cleared,
    ClearOutcome,
    SweepResult,
)
from awscli.customizations.credential_daemon.sessions import has_session
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.presence import (
    credential_daemon_absent,
    credential_daemon_runs_here,
    socket_path_present,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    credentials_file_profile,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    ConfigSectionKind,
    CredentialLocation,
    StorageDecisionSource,
)
from awscli.customizations.credential_daemon.storage.view import ProfileView
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.utils import uni_print

# How an approval message says to finish the command.
RUN_AGAIN = "Once it's approved, run this command again."


def _files_command(session, decision):
    """The command that moves ``decision``'s next sign-in to files, if that alone is the way."""
    target = decision.target
    if target.group is not None:
        # An SSO sign-in's answer is its group's, so setting file there
        # moves the whole group to files.
        if decision.source in (
            StorageDecisionSource.SAVED,
            StorageDecisionSource.PROFILE,
        ):
            if target.answer_section.name is None:
                # A legacy group's profile has no name yet.
                return None
            return lines.file_command(target.answer_section)
        return None
    # Only a saved answer has a section to name. AWS_CREDENTIAL_STORAGE and a
    # profile's credential_daemon keep their own hints.
    if decision.source is not StorageDecisionSource.SAVED or target.own_key:
        return None
    section = target.answer_section
    # aws configure set writes ~/.aws/config, which the credentials file
    # overrides, so the command wouldn't help for a profile set there.
    if section.kind is ConfigSectionKind.PROFILE and (
        CREDENTIAL_STORAGE in credentials_file_profile(session, section.name)
    ):
        return None
    return lines.file_command(section)


def refuses_redirect_port(redirect_port, listens):
    """Whether the credential daemon can't listen on ``redirect_port``."""
    # The daemon's own error names its callback_port field, so the CLI
    # refuses first.
    return (
        redirect_port is not None
        and listens
        and not 1024 <= redirect_port <= 65535
    )


class CredentialDaemonCommandSupport:
    def __init__(self, session, client=None):
        self._session = session
        self._client = client

    def client(self):
        """The command's client, made on first use and shared by its calls."""
        if self._client is None:
            self._client = command_client()
        return self._client

    def profile_config(self, profile_name):
        """The profile's config, from both the config and credentials files."""
        return ProfileView.of(self._session).profile(profile_name)

    def check_ready(self, decision):
        """Fail now if ``decision`` sends the credentials to the daemon and it isn't there."""
        if decision.storage is CredentialLocation.DAEMON:
            self.require_daemon(
                unavailable=lambda: self.unavailable_here(decision),
                files_command=self.files_command(decision),
            )

    def files_command(self, decision):
        """The command that moves ``decision``'s next sign-in to files, or None."""
        return _files_command(self._session, decision)

    def require_daemon(self, unavailable, files_command=None):
        """Fail now if the daemon isn't there for the command's next call."""
        if not credential_daemon_runs_here():
            raise unavailable()
        check_credential_daemon_ready(self.client(), files_command)

    def unavailable_here(self, decision):
        """The ``ConfigurationError`` for a command using the daemon where it doesn't run."""
        target = decision.target
        if target.group is not None:
            # The group holds the answer, so the error names it.
            return unavailable_here_error(
                strip_control_characters(target.group.label()),
                use_files_hint(self.files_command(decision)),
            )
        subject = profile_subject(target.profile)
        from_env = decision.source is StorageDecisionSource.ENV
        if target.own_key:
            if from_env and decision.storage is CredentialLocation.DAEMON:
                # The variable wins over the profile, so editing the
                # profile alone would be refused again.
                return unavailable_here_error(subject, USE_FILES_HERE_ENV_HINT)
            return unavailable_here_error(subject, USE_FILES_HERE_HINT)
        return unavailable_here_error(
            subject, use_files_hint(self.files_command(decision))
        )

    def bootstrap(
        self,
        provider,
        handler,
        unchanged_text,
        rerun=RUN_AGAIN,
        **naming,
    ):
        """Sign in with ``provider``; a replace held for approval fails with a message."""
        try:
            return self.client().bootstrap(
                provider, on_progress=handler, **naming
            )
        except CredentialDaemonApprovalRequiredError as e:
            raise ConfigurationError(
                approval_message(e, f'{rerun} {unchanged_text}')
            ) from e

    def refuse_redirect_port(self, decision, port_refused):
        """Refuse a --redirect-port the daemon can't listen on."""
        if port_refused and decision.storage is CredentialLocation.DAEMON:
            raise redirect_port_refused_error()

    def runs_here(self):
        """Whether the credential daemon runs on this platform."""
        return credential_daemon_runs_here()

    def clear_old_copy(self, call):
        """Clear a credential's old copy from the daemon with ``call(client)``."""
        client = self.client()
        if not self.runs_here():
            return Cleared(ClearOutcome.UNSUPPORTED_PLATFORM)
        socket_path = getattr(client, 'socket_path', None)
        if not socket_path_present(socket_path):
            return Cleared(ClearOutcome.ABSENT, socket_path=socket_path)
        try:
            result = call(client)
        except CredentialDaemonCredentialNotFoundError:
            return Cleared(ClearOutcome.NOT_FOUND)
        except CredentialDaemonUnsupportedPlatformError:
            return Cleared(ClearOutcome.UNSUPPORTED_PLATFORM)
        except CredentialDaemonError as e:
            return Cleared(ClearOutcome.FAILED, error=e)
        return Cleared(ClearOutcome.CLEARED, result=result)

    def sign_out_tagged(
        self,
        select,
        what,
        command,
        profiles_using,
        log,
        log_message,
        name_left=False,
        on_signed_out=None,
    ):
        """Sign out of the sessions the CLI made, whatever they're named."""
        if not self.runs_here():
            return _unsupported_platform_sweep(profiles_using)
        label = f'{what[0].upper()}{what[1:]}s'
        client = None
        try:
            client = self.client()
            rows = client.list_credentials(tags=CLI_TAGS)
            names = [
                row.name for row in rows if has_session(row) and select(row)
            ]
        except CredentialDaemonUnsupportedPlatformError:
            return _unsupported_platform_sweep(profiles_using)
        except CredentialDaemonError as e:
            # With no profile using the daemon, a broken one only warns, so
            # scripts on machines that use it for other tools don't fail.
            if profiles_using():
                self.report_uncleared(label, e, "weren't", command)
                return SweepResult(False, 0, [])
            path = getattr(client, 'socket_path', None)
            if credential_daemon_absent(e, path):
                log.debug(log_message, e)
                return SweepResult(True, 0, [])
            self.warn_unchecked(f'{what}s', e, command)
            return SweepResult(True, None, [])
        cleared = 0
        left = []
        error = None
        for i, name in enumerate(names):
            try:
                result = client.logout(name)
            except CredentialDaemonCredentialNotFoundError:
                # Removed since the listing: not counted, as this command
                # didn't sign it out.
                continue
            except CredentialDaemonError as e:
                if is_logout_unsupported(e):
                    # No sign-in to clear, as for access keys.
                    continue
                error = e
                if isinstance(e, CredentialDaemonConnectionError):
                    left.extend(names[i:])
                    break
                left.append(name)
                continue
            if on_signed_out is not None:
                on_signed_out(name, result)
            if result.signed_out:
                cleared += 1
        if cleared:
            uni_print(signed_out_count_message(cleared, what))
        if error is not None:
            verb = "weren't"
            if name_left:
                quoted = quoted_names(
                    strip_control_characters(n) for n in left
                )
                if len(left) == 1:
                    label, verb = f'{what} {quoted}', "wasn't"
                else:
                    label = f'{what}s {quoted}'
            self.report_uncleared(label, error, verb, command)
            return SweepResult(False, cleared, left)
        return SweepResult(True, cleared, left)

    def report_uncleared(self, what, error, verb, command):
        """Say that ``what`` ``verb`` cleared, and how to run ``command`` again."""
        uni_print(
            f"{what} in the {CREDENTIAL_DAEMON} {verb} cleared: "
            f"{end_sentence(strip_control_characters(str(error)))}"
            f"{self.run_again_hint(error, command)}\n",
            sys.stderr,
        )

    def run_again_hint(self, error, command, tail='again.'):
        """How to say to run ``command``, or nothing where running it can't help."""
        if isinstance(
            error,
            (
                CredentialDaemonUntrustedSocketError,
                CredentialDaemonUnsupportedPlatformError,
            ),
        ):
            return ''
        return f" {run_hint_start(error)} '{command}' {tail}"

    def logout_all_hint(self, error):
        """How to sign out a session left in the daemon after ``error``."""
        return self.run_again_hint(
            error, 'aws logout --all', 'to sign it out.'
        )

    def warn_unchecked(self, what, error, command):
        """Warn that ``what`` in the daemon weren't checked because of ``error``."""
        hint = self.run_again_hint(error, command, 'again to clear them.')
        uni_print(
            f"warning: {what} in the {CREDENTIAL_DAEMON} weren't checked: "
            f"{end_sentence(strip_control_characters(str(error)))} "
            f"No profile uses it.{hint}\n",
            sys.stderr,
        )


def _unsupported_platform_sweep(profiles_using):
    # Signing out can't succeed here, so daemon profiles only warn.
    profiles = profiles_using()
    if profiles:
        warn_unsupported_platform(profiles)
    return SweepResult(True, 0, [])
