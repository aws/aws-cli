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
import os
from argparse import Namespace
from dataclasses import dataclass

from botocore.session import Session

from awscli.clidriver import create_clidriver
from awscli.customizations.configure.configure import ConfigureCommand
from awscli.customizations.configure.credential_daemon_keys import (
    NewProfileKeys,
    Saved,
)
from awscli.customizations.credential_daemon import hint
from awscli.customizations.credential_daemon.advice import explain_error
from awscli.customizations.credential_daemon.messages import (
    raise_if_refused,
)
from awscli.customizations.credential_daemon.storage.ask import (
    Choice,
    CredentialStorage,
)
from awscli.customizations.credential_daemon.storage.decide import Decision
from awscli.customizations.credential_daemon.storage.profiles import (
    decide_profile,
    read_target,
)
from awscli.customizations.credential_daemon.storage.values import (
    Kind,
    Mode,
    Source,
    Storage,
)
from awscli.customizations.login.login import LoginCommand
from awscli.customizations.login.signup import SignupCommand
from awscli.customizations.login.utils import (
    get_login_token_cache_directory,
)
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
    # The storage question's text, if it was asked.
    question: str = None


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
    session = Session(profile=inputs.profile)
    asked = []

    def ask(question, default):
        asked.append(question)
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
        outcome = Outcome(choice.storage.value, choice.source.name)
    outcome.question = asked[0] if asked else None
    return outcome


def _prepare(session, storage, inputs):
    if inputs.command == c.CONFIGURE_NEW:
        keys = NewProfileKeys(session, storage=storage)
        new_values = {
            'aws_access_key_id': ACCESS_KEY,
            'aws_secret_access_key': SECRET_KEY,
        }
        return keys.save(inputs.profile, new_values, 'us-west-2').choice
    command_class = (
        SignupCommand if inputs.command == c.SIGNUP else LoginCommand
    )
    command = command_class(session, storage=storage)
    port = 80 if inputs.command == c.LOGIN_PORT_REFUSED else None
    args = Namespace(remote=False, redirect_port=port)
    return command._resolve(args, GLOBALS).choice


def after(inputs):
    """T4: what's printed after a sign-in or store worked, for the
    decision ``inputs.storage``/``inputs.source``."""
    with _streams(inputs):
        _after(inputs)


def _after(inputs):
    session = Session(profile=inputs.profile)
    storage = CredentialStorage(session)
    choice = _choice(session, inputs)
    if inputs.command == c.CONFIGURE_NEW:
        saved = Saved(choice, storage.values_for_write(choice))
        if choice.storage is Storage.DAEMON:
            saved.name = 'keys.dev'
        NewProfileKeys(session, storage=storage).after_write(saved)
        return
    # aws login's order (login.py after_write, credential_daemon.py
    # after_write): the storage line, then a saved no.
    line = storage.storage_line(choice)
    if line is not None:
        print(line)
    saved_line = storage.saved_line(choice)
    if saved_line is not None:
        print(saved_line)


def install_hint(inputs):
    """T5: the install hint after the file write."""
    session = Session(profile=inputs.profile)
    with (
        _streams(inputs),
        mock.patch.object(
            hint,
            'install_supported',
            return_value=inputs.install_supported,
        ),
    ):
        if inputs.command == c.LOGIN:
            hint.print_session_install_hint(
                _choice(session, inputs), get_login_token_cache_directory()
            )
        elif inputs.command == c.SIGNUP:
            SignupCommand(session)._files._print_install_hint(
                _choice(session, inputs)
            )
        else:
            choice = None
            if inputs.command == c.CONFIGURE_NEW:
                choice = _choice(session, inputs)
            hint.print_keys_install_hint(
                session,
                inputs.profile,
                os.path.expanduser('~/.aws/credentials'),
                choice,
            )


def configure_keys(profile):
    """aws configure, typing access keys for ``profile``, as a customer
    does. Returns the exit code."""

    class Prompter:
        def get_value(self, current_value, config_name, prompt_text=''):
            return {
                'aws_access_key_id': ACCESS_KEY,
                'aws_secret_access_key': SECRET_KEY,
            }.get(config_name)

    command = ConfigureCommand(Session(profile=profile), prompter=Prompter())
    with (
        mock.patch(
            'awscli.customizations.configure.configure.'
            'maybe_prompt_agent_toolkit'
        ),
        _streams(c.Inputs()),
        mock.patch.object(hint, 'install_supported', return_value=True),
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
    """Make stdin, stdout and stderr terminals or not, as ``inputs`` say,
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
        stack.enter_context(
            mock.patch(
                'awscli.customizations.credential_daemon.storage.ask.'
                'is_a_tty',
                return_value=inputs.stdout,
            )
        )
        stack.enter_context(
            mock.patch.object(
                hint, 'is_stderr_a_tty', return_value=inputs.stderr
            )
        )
        yield


def _choice(session, inputs):
    kind = Kind.SESSION
    if inputs.command in (c.CONFIGURE_NEW, c.CONFIGURE_EXISTING):
        kind = Kind.STATIC_KEYS
    # Undecided when the question or the default chose.
    target = read_target(session, inputs.profile)
    storage, source = Storage(inputs.storage), Source[inputs.source]
    decision = Decision(target, Mode(kind=kind))
    if source not in (Source.NEW_ANSWER, Source.DEFAULT):
        decision = Decision(target, Mode(kind=kind), storage, source)
    return Choice(
        decision, storage, source, new_answer=source is Source.NEW_ANSWER
    )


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
