# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Runs a ``storage_cases`` case against the storage API: ``decide``
through ``profiles.decide_profile``, and the ``CredentialStorage``,
command and hint modules.

This is the only file the storage table tests share with the code they
pin. A refactor of the storage code replaces this file and nothing else, so
the cases and ``test_storage_table.py`` keep passing unchanged.

Every function reads the environment and the config files the test set
up (``os.environ``, ``AWS_CONFIG_FILE``, ``AWS_SHARED_CREDENTIALS_FILE``,
HOME), so nothing here takes an ``environ`` or a client: the credential
daemon is found as for a customer.
"""

import contextlib
import io
from argparse import Namespace
from dataclasses import dataclass
from types import SimpleNamespace

from botocore.session import Session

from awscli.clidriver import create_clidriver
from awscli.customizations.configure.configure import ConfigureCommand
from awscli.customizations.configure.credential_daemon_keys import (
    Saved,
    TypedKeys,
)
from awscli.customizations.credential_daemon import hint
from awscli.customizations.credential_daemon.advice import explain_error
from awscli.customizations.credential_daemon.keys.actions import Store
from awscli.customizations.credential_daemon.keys.profile_keys import (
    key_section,
)
from awscli.customizations.credential_daemon.keys.typed import (
    CONFIGURE,
    typed_from,
)
from awscli.customizations.credential_daemon.messages import (
    raise_if_refused,
)
from awscli.customizations.credential_daemon.storage.ask import (
    Choice,
    CredentialStorage,
)
from awscli.customizations.credential_daemon.storage.decide import (
    StorageDecision,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    decide_profile,
    read_target,
)
from awscli.customizations.credential_daemon.storage.values import (
    CredentialLocation,
    StorageContext,
    StorageDecisionSource,
    StorageQuestionKind,
)
from awscli.customizations.login.backends import (
    SignInRequest,
    SignInResult,
)
from awscli.customizations.login.credential_daemon import _SignedIn
from awscli.customizations.login.login import LoginCommand
from awscli.customizations.login.signup import SignupCommand
from awscli.errorhandler import construct_cli_error_handlers_chain
from tests import mock
from tests.unit.customizations.credential_daemon import storage_cases as c

ACCESS_KEY = 'AKIAIOSFODNN7EXAMPLE'
SECRET_KEY = 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY'
GLOBALS = Namespace(region='us-west-2', endpoint_url=None, verify_ssl=None)


@dataclass
class Outcome:
    storage: str = None
    source: str = None
    refusal: str = None
    exit_code: int = None
    # The storage question's text, if it was asked, and its default (the
    # answer Enter gives).
    question: str = None
    default: object = None


def decide(inputs):
    """T1: the decision a profile already has, without asking."""
    session = Session(profile=inputs.profile)
    try:
        decision = raise_if_refused(decide_profile(session, inputs.profile))
    except Exception as e:
        return _refused(e)
    if decision.storage is None:
        return Outcome()
    return Outcome(decision.storage.value, decision.source.name)


def prepare(inputs, on_question=None):
    """T2, T3 and T1 through a command: everything the command does before
    the browser (aws login, aws signup) or before the files are written
    (aws configure for a new profile), to its storage decision or
    refusal. ``on_question(text)`` is called when the question is asked,
    before it's answered."""
    _check_command(inputs)
    session = Session(profile=inputs.profile)
    asked = []

    def ask(question, default):
        asked.append((question, default))
        if on_question is not None:
            on_question(question)
        if inputs.answer == c.EOF:
            raise EOFError()
        return inputs.answer

    storage = CredentialStorage(session, ask=ask)
    try:
        with _streams(inputs):
            choice = _prepare(session, storage, inputs)
    except BaseException as e:
        outcome = _refused(e)
    else:
        outcome = Outcome()
        if choice is not None:
            outcome = Outcome(choice.storage.value, choice.source.name)
    if asked:
        [(outcome.question, outcome.default)] = asked
    return outcome


# The command class each sign-in command constant runs.
SIGN_IN_COMMANDS = {
    c.LOGIN: LoginCommand,
    c.LOGIN_PORT_REFUSED: LoginCommand,
    c.SIGNUP: SignupCommand,
}
CONFIGURE_COMMANDS = (c.CONFIGURE_NEW, c.CONFIGURE_EXISTING)


def _check_command(inputs):
    # A command constant with no runner here fails the case, rather than
    # running another command.
    if (
        inputs.command not in SIGN_IN_COMMANDS
        and inputs.command not in CONFIGURE_COMMANDS
    ):
        raise ValueError(f'No runner for command {inputs.command!r}')


def _sign_in_command(inputs):
    return SIGN_IN_COMMANDS[inputs.command]


def _prepare(session, storage, inputs):
    if inputs.command in CONFIGURE_COMMANDS:
        # None for an existing profile: aws configure writes the files as
        # before, and decides nothing.
        keys = TypedKeys(session, storage=storage)
        new_values = {
            'aws_access_key_id': ACCESS_KEY,
            'aws_secret_access_key': SECRET_KEY,
        }
        typed = typed_from(
            CONFIGURE, new_values, key_section(session, inputs.profile)
        )
        saved = keys.save(inputs.profile, typed, 'us-west-2')
        return None if saved is None else saved.choice
    command = _sign_in_command(inputs)(session, storage=storage)
    port = 80 if inputs.command == c.LOGIN_PORT_REFUSED else None
    args = Namespace(remote=False, redirect_port=port)
    return command._resolve(args, GLOBALS).choice


def after(inputs):
    """T4: what's printed after a sign-in or store worked, for the
    decision ``inputs.storage``/``inputs.source``."""
    _check_command(inputs)
    with _streams(inputs):
        _after(inputs)


def _after(inputs):
    session = Session(profile=inputs.profile)
    storage = CredentialStorage(session)
    choice = _choice(session, inputs)
    if inputs.command == c.CONFIGURE_NEW:
        saved = Saved(choice, storage.values_for_write(choice))
        if choice.storage is CredentialLocation.DAEMON:
            saved.name = 'keys.dev'
            saved.action = Store('keys.dev')
        TypedKeys(session, storage=storage).after_write(saved)
        return
    if inputs.command != c.LOGIN:
        raise ValueError(f'No T4 runner for command {inputs.command!r}')
    # aws login's own after_write, for the backend the choice picks, once
    # the sign-in worked and the profile is written.
    command = LoginCommand(session, storage=storage)
    request = SignInRequest(
        profile_name=choice.profile,
        region='us-west-2',
        sign_in_type=None,
        is_new_profile=False,
        parsed_args=None,
        parsed_globals=GLOBALS,
        choice=choice,
    )
    backend = command._sign_in_backend(request)
    if choice.storage is CredentialLocation.DAEMON:
        name = f'login.{choice.profile}'
        # What DaemonSignIn.sign_in leaves for after_write, as it builds
        # it after a sign-in that worked. A field added there fails here.
        backend._signed_in = _SignedIn(
            pending=SimpleNamespace(clear_on_failure=True),
            name=name,
            others=(),
            principal=c.PRINCIPAL,
            leftover=None,
            leftover_keys=False,
        )
        values = {'credential_daemon': name}
    else:
        values = {'login_session': c.SESSION_ID}
    backend.after_write(
        request, SignInResult(ok=True, exit_code=None, profile_values=values)
    )


def install_hint(inputs):
    """T5: the install hint after the file write."""
    _check_command(inputs)
    session = Session(profile=inputs.profile)
    with (
        _streams(inputs),
        mock.patch.object(
            hint,
            'install_supported',
            return_value=inputs.install_supported,
        ),
    ):
        if inputs.command in CONFIGURE_COMMANDS:
            # Through aws configure itself, which decides from the files
            # and the environment.
            _run_configure(inputs)
            return
        # The sign-in command's own hint, after the file write.
        command = _sign_in_command(inputs)(session)
        command._files._print_install_hint(_choice(session, inputs))


def configure_keys(profile):
    """aws configure, typing access keys for ``profile``, as a customer
    does. Returns the exit code."""
    with mock.patch.object(hint, 'install_supported', return_value=True):
        return _run_configure(c.Inputs(profile=profile))


def _run_configure(inputs):
    class Prompter:
        def get_value(self, current_value, config_name, prompt_text=''):
            return {
                'aws_access_key_id': ACCESS_KEY,
                'aws_secret_access_key': SECRET_KEY,
            }.get(config_name)

    session = Session(profile=inputs.profile)
    command = ConfigureCommand(session, prompter=Prompter())
    with (
        mock.patch(
            'awscli.customizations.configure.configure.'
            'maybe_prompt_agent_toolkit'
        ),
        _streams(inputs),
    ):
        return command(
            [], Namespace(region=None, endpoint_url=None, verify_ssl=None)
        )


def aws(*args):
    """Run ``aws <args>``; returns the exit code. Output goes to the
    process's stdout and stderr."""
    return create_clidriver().main(list(args))


def unsupported_platform_advice(profile):
    """The provider's error for a credential daemon profile where the
    credential daemon doesn't run (advice.py's read of
    AWS_CREDENTIAL_STORAGE)."""
    from botocore.exceptions import CredentialDaemonUnsupportedPlatformError

    error = CredentialDaemonUnsupportedPlatformError(
        error_msg='unsupported platform'
    )
    return str(explain_error(error, None, profile, 'login.x'))


@contextlib.contextmanager
def _streams(inputs):
    """Make stdin and stderr terminals or not, as ``inputs`` say,
    where today's code checks them."""
    stdin = mock.Mock(return_value=inputs.stdin)
    with contextlib.ExitStack() as stack:
        for module in (
            'awscli.customizations.credential_daemon.storage.ask',
            'awscli.customizations.credential_daemon.hint',
            'awscli.customizations.credential_daemon.messages',
            'awscli.customizations.login.login',
            'awscli.customizations.login.credential_daemon',
        ):
            stack.enter_context(mock.patch(f'{module}.is_stdin_a_tty', stdin))
        # Only the checks patched here see a terminal: stdout is never
        # one, even under pytest -s.
        stack.enter_context(mock.patch('os.isatty', return_value=False))
        stack.enter_context(
            mock.patch(
                'awscli.customizations.credential_daemon.storage.ask.is_a_tty',
                return_value=False,
            )
        )
        stderr = mock.Mock(return_value=inputs.stderr)
        for module in (
            'awscli.customizations.credential_daemon.storage.ask',
            'awscli.customizations.credential_daemon.hint',
        ):
            stack.enter_context(
                mock.patch(f'{module}.is_stderr_a_tty', stderr)
            )
        # The credential daemon's own socket isn't there, so the install
        # hint names install, not link, even on a host where credsd runs
        # system-wide at /run/credsd/credsd.sock.
        stack.enter_context(
            mock.patch.object(hint, 'own_socket_path', return_value=None)
        )
        yield


def _choice(session, inputs):
    kind = StorageQuestionKind.SESSION
    if inputs.command in (c.CONFIGURE_NEW, c.CONFIGURE_EXISTING):
        kind = StorageQuestionKind.STATIC_KEYS
    # Undecided when the question or the default chose.
    target = read_target(session, inputs.profile)
    storage, source = (
        CredentialLocation(inputs.storage),
        StorageDecisionSource[inputs.source],
    )
    decision = StorageDecision(target, StorageContext(kind=kind))
    if source not in (
        StorageDecisionSource.NEW_ANSWER,
        StorageDecisionSource.DEFAULT,
    ):
        decision = StorageDecision(
            target, StorageContext(kind=kind), storage, source
        )
    return Choice(decision, storage, source)


def _refused(error):
    if not isinstance(error, Exception) and not isinstance(
        error, KeyboardInterrupt
    ):
        raise error
    rc = construct_cli_error_handlers_chain().handle_exception(
        error, stdout=io.StringIO(), stderr=io.StringIO()
    )
    refusal = None if isinstance(error, KeyboardInterrupt) else str(error)
    return Outcome(refusal=refusal, exit_code=rc)
