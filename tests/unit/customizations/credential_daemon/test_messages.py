# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from botocore.credential_daemon.discovery import (
    NO_SOCKET_REMEDY,
    START_REMEDY,
    SocketSituation,
)
from botocore.exceptions import (
    CredentialDaemonNotRunningError,
    CredentialDaemonRequestRejectedError,
    CredentialDaemonTimeoutError,
    CredentialDaemonUnsupportedPlatformError,
    CredentialDaemonUntrustedSocketError,
)

from awscli.compat import compat_shell_quote
from awscli.customizations.credential_daemon import messages
from awscli.customizations.credential_daemon.keys.store import (
    ApprovalNeeded,
    NameTaken,
    StoreFailed,
)
from awscli.customizations.credential_daemon.messages import (
    LINK_REMOVE_COMMAND,
    NO_SOCKET_HINT,
    PREVIEW_NOTICE,
    USE_FILES_HERE_HINT,
    approval_message,
    command_arg,
    confirm_delete_leftover,
    confirm_session_overwrite,
    copy_not_cleared_message,
    daemon_down_is_configuration_error,
    daemon_down_message,
    moved_out_message,
    profile_subject,
    quoted_names,
    signed_out_count_message,
    unavailable_here_error,
    use_files_hint,
    with_cli_advice,
)
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.exceptions import ConfigurationError
from tests import mock


@pytest.mark.parametrize(
    'platform, name, quoted',
    [
        ('linux', 'my dev', "'my dev'"),
        ('linux', 'a&b', "'a&b'"),
        ('linux', 'dev\x1b[2J', "'dev[2J'"),
        ('win32', 'my dev', '"my dev"'),
        # Known gap: on Windows only a space or a tab gets quotes, so a
        # cmd.exe metacharacter such as & is printed as it is.
        ('win32', 'a&b', 'a&b'),
        ('win32', 'my\x07 dev', '"my dev"'),
    ],
)
def test_command_arg_quotes_for_the_shell(platform, name, quoted):
    assert command_arg(name, platform=platform) == quoted


def test_command_arg_quotes_for_the_host_shell_by_default():
    assert command_arg('my dev') == compat_shell_quote('my dev')


def test_quoted_names_quotes_and_joins():
    assert quoted_names(['a', 'b']) == "'a', 'b'"


def test_quoted_names_strips_control_characters():
    # Names come from config files and the credential daemon's
    # credential/list, so an escape sequence could rewrite the terminal.
    assert quoted_names(['dev\x1b[2J', 'ops\x07']) == "'dev[2J', 'ops'"


def test_moved_out_message():
    assert moved_out_message("the keys for 'ci'", '~/.aws/credentials') == (
        "Moved the keys for 'ci' out of the credential daemon and into "
        '~/.aws/credentials.'
    )


@pytest.mark.parametrize(
    'hint', ['', " Run 'aws logout --all' to sign it out."]
)
def test_copy_not_cleared_message(hint):
    # The error's message ends its sentence, then the credential's name,
    # then what to run.
    error = CredentialDaemonRequestRejectedError(error_msg='busy')
    assert copy_not_cleared_message(
        "this profile's session", '~/.aws/login/cache', error, 'login.ci', hint
    ) == (
        "Moved this profile's session to ~/.aws/login/cache, but the copy in "
        "the credential daemon wasn't cleared: busy. It's still there as "
        f"credential 'login.ci'.{hint}"
    )


def test_confirm_session_overwrite_strips_the_profile_name():
    # The name comes from --profile or the config file.
    ask = mock.Mock(return_value=True)
    assert confirm_session_overwrite(
        'dev\x1b[2J', 'alice', 'bob', is_tty=lambda: True, ask=ask
    )
    ask.assert_called_once_with(
        '\nProfile dev[2J is already configured to use session alice. Do '
        'you want to overwrite it to use bob instead? (y/n): '
    )


def test_confirm_session_overwrite_without_a_terminal_strips_it_too():
    notices = []
    assert not confirm_session_overwrite(
        'dev\x07', 'alice', 'bob', is_tty=lambda: False, notice=notices.append
    )
    assert notices == [
        '\nProfile dev is already configured to use session alice. Run '
        '\'aws login\' in a terminal to overwrite it to use bob.\n'
    ]


def test_confirm_delete_leftover_strips_the_profile_name(capsys):
    assert not confirm_delete_leftover(
        'dev\x1b[2J', '/home/u/.aws/login/cache/x.json', is_tty=lambda: False
    )
    name = compat_shell_quote('dev[2J')
    assert capsys.readouterr().err == (
        'Run aws login in a terminal to delete it, or run aws logout '
        f'--profile {name} to sign out and delete it.\n'
    )


def test_profile_subject_strips_control_characters():
    assert profile_subject('dev\x1b[2J') == "profile 'dev[2J'"


@pytest.mark.parametrize(
    'files_command, hint',
    [
        (
            'aws configure set credential_storage file --profile dev',
            'To use files for it: aws configure set credential_storage file '
            '--profile dev',
        ),
        (
            None,
            'To use files for it, run the command again with '
            'AWS_CREDENTIAL_STORAGE=file.',
        ),
    ],
)
def test_use_files_hint_names_only_what_works(files_command, hint):
    assert use_files_hint(files_command) == hint


def test_no_hint_names_a_credential_storage_option():
    # No command has a --credential-storage option, so a hint that names
    # it would fail with "unknown option".
    texts = [
        value
        for module in (messages, lines)
        for value in vars(module).values()
        if isinstance(value, str)
    ]
    texts += [
        use_files_hint(),
        use_files_hint(
            'aws configure set credential_storage file --profile dev'
        ),
    ]
    assert [text for text in texts if '--credential-storage' in text] == []


def test_daemon_down_message_where_it_doesnt_run():
    # Starting or installing the credential daemon can't help there.
    error = CredentialDaemonUnsupportedPlatformError(error_msg='x')
    assert daemon_down_message(error) == (
        "The credential daemon isn't available on this platform."
    )


FILES_COMMAND = 'aws configure set credential_storage file --profile dev'


def test_daemon_down_message_ends_with_the_files_command():
    # A saved daemon answer refuses rather than using files, so the error
    # says how to use files too.
    error = CredentialDaemonNotRunningError(error_msg='Not running.')
    without = daemon_down_message(error)
    assert without.endswith(' Then try again.')
    assert daemon_down_message(error, FILES_COMMAND) == (
        without[: -len('Then try again.')]
        + 'Then try again, or to use files: aws configure set '
        'credential_storage file --profile dev'
    )


def test_daemon_down_message_for_an_untrusted_socket_names_only_files():
    # Starting the credential daemon wouldn't help, so the error says
    # nothing about trying again.
    error = CredentialDaemonUntrustedSocketError(error_msg='Not yours')
    assert daemon_down_message(error) == 'Not yours'
    assert daemon_down_message(error, FILES_COMMAND) == (
        'Not yours. To use files instead: aws configure set '
        'credential_storage file --profile dev'
    )


def test_daemon_down_is_configuration_error_with_a_files_command():
    error = CredentialDaemonNotRunningError(error_msg='x')
    with pytest.raises(ConfigurationError) as raised:
        with daemon_down_is_configuration_error(files_command=FILES_COMMAND):
            raise error
    assert str(raised.value) == daemon_down_message(error, FILES_COMMAND)


def test_daemon_down_is_configuration_error():
    error = CredentialDaemonNotRunningError(error_msg='x')
    with pytest.raises(ConfigurationError) as raised:
        with daemon_down_is_configuration_error():
            raise error
    assert str(raised.value) == daemon_down_message(error)
    assert raised.value.__cause__ is error


def test_daemon_down_is_configuration_error_leaves_other_errors():
    error = CredentialDaemonRequestRejectedError(error_msg='refused')
    with pytest.raises(CredentialDaemonRequestRejectedError):
        with daemon_down_is_configuration_error():
            raise error


def test_daemon_down_is_configuration_error_with_other_errors():
    error = CredentialDaemonRequestRejectedError(error_msg='refused')
    with pytest.raises(ConfigurationError) as raised:
        with daemon_down_is_configuration_error(other_errors=True):
            raise error
    assert str(raised.value) == str(error)
    assert raised.value.__cause__ is error
    down = CredentialDaemonNotRunningError(error_msg='down')
    with pytest.raises(ConfigurationError) as raised:
        with daemon_down_is_configuration_error(other_errors=True):
            raise down
    assert str(raised.value) == daemon_down_message(down)


@pytest.mark.parametrize(
    'count, what, message',
    [
        (1, 'session', 'Signed out of 1 session in the credential daemon.\n'),
        (
            2,
            'SSO session',
            'Signed out of 2 SSO sessions in the credential daemon.\n',
        ),
    ],
)
def test_signed_out_count_message(count, what, message):
    assert signed_out_count_message(count, what) == message


@pytest.mark.parametrize(
    'subject, way_out, message',
    [
        (
            None,
            None,
            "The credential daemon isn't available on this platform.",
        ),
        (
            "profile 'dev'",
            USE_FILES_HERE_HINT,
            "The credential daemon isn't available on this platform, so "
            "profile 'dev' can't be used here. To use it on this machine, "
            'use files for it: remove credential_daemon from the profile and '
            'any credential_storage = daemon (or set it to file), then sign in '
            "again or enter its keys with 'aws configure'.",
        ),
    ],
)
def test_unavailable_here_error(subject, way_out, message):
    error = unavailable_here_error(subject, way_out)
    assert isinstance(error, ConfigurationError)
    assert str(error) == message


class TestApprovalMessage:
    def error(self, daemon_message='Replace it?', remediation='creds approve'):
        error = mock.Mock(daemon_message=daemon_message)
        error.__str__ = mock.Mock(return_value='held for approval')
        error.data = {'remediation': remediation}
        return error

    def test_the_daemon_message_says_why(self):
        with mock.patch(
            'awscli.customizations.credential_daemon.messages.'
            'approval_instructions',
            return_value='Run: creds approve',
        ):
            message = approval_message(self.error(), 'Then run it again.')
        assert message == (
            'Replace it?\n  Run: creds approve\nThen run it again.'
        )

    def test_without_a_daemon_message_the_error_says_it(self):
        with mock.patch(
            'awscli.customizations.credential_daemon.messages.'
            'approval_instructions',
            return_value='Run: creds approve',
        ):
            message = approval_message(self.error(''), 'Then run it again.')
        assert message == 'held for approval\nThen run it again.'

    def test_why_given(self):
        with mock.patch(
            'awscli.customizations.credential_daemon.messages.'
            'approval_instructions',
            return_value='Run: creds approve',
        ):
            message = approval_message(self.error(''), 'Until.', why='Why:')
        assert message == 'Why:\n  Run: creds approve\nUntil.'


class TestWithCliAdvice:
    def no_socket(self):
        return CredentialDaemonNotRunningError(
            error_msg=(
                "The credential daemon isn't running: there's no socket at "
                f'/h/.aws/credential-daemon.sock. {NO_SOCKET_REMEDY}'
            ),
            situation=SocketSituation.NO_SOCKET,
        )

    def test_no_socket_gets_the_clis_remedy_in_place_of_botocores(self):
        advised = with_cli_advice(self.no_socket())
        assert str(advised) == (
            "The credential daemon isn't running: there's no socket at "
            f'/h/.aws/credential-daemon.sock. {NO_SOCKET_HINT}'
        )
        assert advised.hint == ''

    @pytest.mark.parametrize(
        'situation, field',
        [
            (SocketSituation.DANGLING_LINK, 'message'),
            (SocketSituation.LINK_NOT_ANSWERING, 'hint'),
        ],
    )
    def test_a_link_gets_the_link_remove_hint(self, situation, field):
        error = CredentialDaemonNotRunningError(
            error_msg="The credential daemon isn't running: x.",
            situation=situation,
        )
        advised = with_cli_advice(error)
        if field == 'message':
            assert str(advised).endswith(LINK_REMOVE_COMMAND + "'.")
            assert advised.hint == ''
        else:
            assert str(advised) == str(error)
            assert advised.hint.endswith(LINK_REMOVE_COMMAND + "'.")

    @pytest.mark.parametrize(
        'error_class, before, situation',
        [
            (
                CredentialDaemonNotRunningError,
                "The credential daemon isn't running: can't connect to "
                '/h/d.sock: Connection refused.',
                None,
            ),
            (
                CredentialDaemonNotRunningError,
                "The credential daemon isn't running: can't connect to "
                '/h/.aws/credential-daemon.sock: Connection refused.',
                SocketSituation.LINK_NOT_ANSWERING,
            ),
            (
                CredentialDaemonTimeoutError,
                "The credential daemon didn't accept the connection on "
                '/h/d.sock within the 1-second connect timeout.',
                None,
            ),
            (
                CredentialDaemonTimeoutError,
                "The credential daemon on /h/d.sock didn't respond within "
                'the 5-second call timeout.',
                None,
            ),
        ],
        ids=[
            'refused',
            'refused-at-a-link',
            'connect-timeout',
            'call-timeout',
        ],
    )
    def test_botocores_start_remedy_leaves_the_cli_output_as_it_was(
        self, error_class, before, situation
    ):
        # ``before`` is botocore's message without the remedy.
        def shown(message):
            error = error_class(error_msg=message, situation=situation)
            return daemon_down_message(with_cli_advice(error))

        after = shown(f'{before} {START_REMEDY}')
        assert after == shown(before)
        assert START_REMEDY not in after

    def test_dropping_the_start_remedy_keeps_the_hint(self):
        error = CredentialDaemonNotRunningError(
            error_msg=f"The credential daemon isn't running: x. {START_REMEDY}",
            hint='',
        )
        advised = with_cli_advice(error)
        assert str(advised) == "The credential daemon isn't running: x."
        assert advised.hint == ''

    def test_advice_is_added_once(self):
        # An error already advised, such as from the CLI's own client,
        # gets nothing more on a second pass.
        once = with_cli_advice(self.no_socket())
        assert with_cli_advice(once) is once

    def test_an_error_with_no_situation_is_kept(self):
        error = CredentialDaemonNotRunningError(error_msg='x')
        assert with_cli_advice(error) is error


class TestPreviewNotice:
    def test_the_notice_text(self):
        # As the credential daemon docs word it.
        assert PREVIEW_NOTICE == (
            'Note: The credential daemon support in this build is a '
            'developer preview under active development. Don\'t use it in '
            'production environments. For more information, see '
            'https://docs.aws.amazon.com/cli/latest/userguide/'
            'cli-authentication-credsd.html'
        )


def test_confirm_delete_leftover_quotes_a_profile_name_with_a_space(capsys):
    assert not confirm_delete_leftover(
        'my dev', '/home/u/.aws/login/cache/x.json', is_tty=lambda: False
    )
    quoted = compat_shell_quote('my dev')
    assert f'aws logout --profile {quoted} to sign out' in (
        capsys.readouterr().err
    )


class TestSecureKeysError:
    @pytest.mark.parametrize('error_type', [NameTaken, ApprovalNeeded])
    def test_a_name_taken_says_to_rename_the_profile(self, error_type):
        assert messages.secure_keys_error(error_type('keys.ci'), 'ci') == (
            "Profile 'ci' would store its keys as 'keys.ci', but the "
            'credential daemon already has a credential with that name. '
            'Rename the profile, then run this command again.'
        )

    def test_a_refused_store_doesnt_mention_another_name(self):
        error = StoreFailed('keys.ci', Exception('Refused (PROVIDER_REFUSED)'))
        assert messages.secure_keys_error(error, 'ci') == (
            'Refused (PROVIDER_REFUSED).'
        )


class TestSecureError:
    @pytest.mark.parametrize(
        'code,args',
        [
            (messages.SecureErrorCode.TWO_SECTIONS, ('~/.aws/config', 'ci')),
            (
                messages.SecureErrorCode.NAME_IN_USE,
                ('ci', 'keys.ci', ('other',), True),
            ),
            (messages.SecureErrorCode.NO_TERMINAL, ()),
        ],
    )
    def test_nothing_was_moved_comes_last(self, code, args):
        text = messages.secure_error(code, *args)
        assert text.endswith('. Nothing was moved.')
        assert text.count('Nothing was moved.') == 1
        assert 'Nothing was moved' not in messages.secure_error(
            code, *args, nothing_moved=False
        )

    def test_a_profile_is_named_first(self):
        assert messages.secure_error(
            messages.SecureErrorCode.TWO_SECTIONS, '~/.aws/config', 'ci'
        ).startswith("Profile 'ci' has two sections in ~/.aws/config.")

    def test_daemon_down_with_another_error_shows_its_text(self):
        text = messages.secure_error(
            messages.SecureErrorCode.DAEMON_DOWN, ValueError('bad reply')
        )
        assert text == 'bad reply. Nothing was moved.'

    def test_a_read_error_without_a_file_names_no_file(self):
        text = messages.secure_error(
            messages.SecureErrorCode.FILES_UNREADABLE, OSError(5, 'I/O error')
        )
        assert text == '[Errno 5] I/O error. Nothing was moved.'

    def test_stored_keys_arent_said_to_be_not_moved(self):
        text = messages.secure_error(
            messages.SecureErrorCode.READ_BACK_FAILED, 'ci', Exception('x')
        )
        assert 'Nothing was moved' not in text


class TestFileErrorText:
    def test_an_os_error_shows_its_reason(self):
        error = OSError(13, 'Permission denied', '/home/me/.aws/config')
        assert messages.file_error_text('~/.aws/config', error, 'read') == (
            "~/.aws/config couldn't be read (Permission denied)."
        )

    def test_another_error_is_one_sentence(self):
        assert messages.file_error_text('x', ValueError('bad'), 'written') == (
            'bad.'
        )
