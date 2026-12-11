# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential daemon's part of ``aws configure sso``."""

import logging
import sys
from collections import namedtuple
from urllib.parse import urlparse

from botocore.credential_daemon.config import CREDENTIAL_DAEMON_KEY
from botocore.credential_daemon.text import (
    end_sentence,
    strip_control_characters,
)
from botocore.exceptions import (
    CredentialDaemonError,
    CredentialDaemonProtocolError,
    CredentialDaemonReauthRequiredError,
)

from awscli.customizations.credential_daemon.client import (
    daemon_down_is_configuration_error,
)
from awscli.customizations.credential_daemon.messages import (
    CREDENTIAL_DAEMON,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    profile_config,
    refuse_shadowed_write,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    Section,
    SectionKind,
    Storage,
)
from awscli.customizations.exceptions import (
    ConfigurationError,
    ParamValidationError,
)
from awscli.customizations.sso.credential_daemon import (
    ACCOUNT_ID_FORM,
    ROLE_NAME_FORM,
)
from awscli.customizations.sso.resolve import (
    is_aws_owned_domain,
    resolve_start_url,
)
from awscli.customizations.sso.storage_flow import (
    WRITE_ERRORS,
    SSOStorageFlow,
)
from awscli.customizations.utils import uni_print

LOG = logging.getLogger(__name__)

# The command's prompt and pickers: ``get_value(current, text,
# validator=...)``, ``choose_account(accounts)``, which takes ListAccounts
# rows, and ``choose_role(roles, account_id)``, which takes ListAccountRoles
# rows. Each returns what was chosen and prints it, as for files.
ConfigurePrompts = namedtuple(
    'ConfigurePrompts', ['get_value', 'choose_account', 'choose_role']
)


class CredentialDaemonConfigureSSO:
    """One aws configure sso run's storage decision, sign-in through the
    credential daemon, and the writes that go with it."""

    def __init__(self, session, prompts, flow=None, config_writer=None):
        self._session = session
        self._prompts = prompts
        # The rest of the writes go through the command's own writer.
        self._flow = flow or SSOStorageFlow(
            session, config_writer=config_writer
        )
        # A credential this run created in the credential daemon, until the
        # command's own writes have all worked (unclaimed_credential_guard).
        self._unclaimed = None

    def choose(
        self, parsed_args, registration_args, session_config, profile_name
    ):
        """The ``Choice`` for the group ``registration_args`` names, asked
        if needed, before the browser: its session, or for the legacy
        format (no session), its start URL. ``session_config`` is the
        session's settings as just entered, and ``profile_name`` is
        ``--profile``, or None."""
        session_name = registration_args.get('session_name')
        # The profile isn't named yet (upstream asks for its name last), so
        # the target is the group's, and says a profile is being added: a
        # new group is asked, even with no profile in it.
        if session_name is not None:
            group = {
                'sso_session': session_name,
                'session_config': session_config,
            }
        else:
            # A legacy profile joins the others on its start URL, as
            # written, and the answer is the profile's own: --profile's, if
            # it has one, and the new profile's once it's written.
            group = {
                'start_url': registration_args['start_url'],
                'session_config': {
                    'sso_start_url': registration_args['start_url'],
                    'sso_region': registration_args['sso_region'],
                },
            }
        choice = self._flow.choose(
            profile_name if session_name is None else None,
            redirect_port=parsed_args.redirect_port,
            use_device_code=parsed_args.use_device_code,
            adds_profile=True,
            **group,
        )
        if choice is None:
            # Files, as before: such as a session typed as a]b, whose
            # section the config writer can't find
            # (sso.facts.session_writable).
            return None
        if profile_name is not None:
            # With --profile, asked before the browser, as aws sso login
            # asks: for example, aws configure sso --profile admin, where
            # admin has credential_daemon = login.admin from an aws login,
            # with the credential daemon stopped. The account and role
            # aren't picked yet, so admin is read as it will be written
            # (_as_written), by the rule writes_for reads it with: the two
            # agree on whether there's a pointer to replace. Without
            # --profile, the profile is named after the browser, and asked
            # then (writes_for).
            preview = self._flow.with_profile(
                choice,
                profile_name,
                _as_written(self._session, profile_name, registration_args),
            )
            # The preview, so a note before the question reads admin as
            # written too: ci, given an account and a role, no longer reads
            # the token.
            self._flow.confirm_pointer_removal(
                preview, profile_name, preview.target.sso.peers.signer_replaces
            )
        # Before the browser: a write the credentials file would override
        # is refused now. The plan is made again once the profile has a
        # name (writes_for).
        self._flow.plan(choice)
        if profile_name is not None:
            # With --profile, the profile the command writes is known now,
            # so its storage keys are checked before the browser too. For
            # example, credential_daemon = login.admin under [admin] in
            # ~/.aws/credentials would keep admin off the new credential.
            refuse_shadowed_write(
                self._session, profile_name, _profile_keys(choice)
            )
        return choice

    def uses_daemon(self, choice):
        """Whether ``choice`` (None: files, as before) signs in through the
        credential daemon."""
        return choice is not None and choice.storage is Storage.DAEMON

    def sign_in(
        self,
        choice,
        parsed_args,
        on_pending_authorization,
        args,
        current,
        verify=None,
    ):
        """Sign ``choice``'s session in through the credential daemon, and
        return the account ID and role name for the new profile.
        ``current`` is the config of the profile the command writes, or {}
        when it isn't named yet. ``verify`` is for following a vanity
        start URL."""
        start_url, sso_region = self._resolved(args, verify)

        def sign_in(**options):
            return self._flow.sign_in(
                choice,
                start_url,
                sso_region,
                on_pending_authorization=on_pending_authorization,
                use_device_code=parsed_args.use_device_code,
                redirect_port=parsed_args.redirect_port,
                **options,
            )

        if self._flow.existing:
            return self._sign_in_existing(
                choice.target.sso.peers.credential_name, sign_in, current
            )
        answers = {}
        result = sign_in(
            on_select=lambda progress: self._answer_step(
                progress, answers, current
            )
        )
        # Made by this run, and named by no profile until the command's
        # own writes: a run that stops before them removes it.
        self._unclaimed = result.get('name')
        return self._signed_in_pair(result, answers)

    def unclaimed_credential_guard(self):
        """A context for the command's steps from the sign-in through its
        own writes: a credential this run created is signed out and removed
        if they don't finish, such as after Ctrl-C at the region prompt.
        Nothing else names it, and a run again would otherwise find it and
        need the credential daemon's approval."""
        return _UnclaimedCredentialGuard(self)

    def _remove_unclaimed(self, named=False):
        # Returns whether there was one. ``named``: a write that worked
        # already names it, such as [profile admin] before the sso-session
        # write failed.
        name, self._unclaimed = self._unclaimed, None
        if name is None:
            return False
        client = self._flow.sign_in_backend.client()
        try:
            client.logout(name)
            client.remove(name)
        except CredentialDaemonError as e:
            # The error that stopped the command matters more: say what's
            # left, and let it through.
            unused = '' if named else ', which no profile uses'
            uni_print(
                f"The {CREDENTIAL_DAEMON} still holds credential '"
                f"{strip_control_characters(name)}'{unused}: "
                f'{end_sentence(strip_control_characters(str(e)))}\n',
                sys.stderr,
            )
        return True

    def _resolved(self, args, verify):
        # The credential daemon doesn't follow a vanity start URL's
        # redirect, so it gets the portal URL and its region, as aws sso
        # login sends them. The prompts resolve a URL just entered; one from
        # an existing [sso-session] is resolved here. One that can't be
        # resolved is sent as written, as the prompts fall back.
        start_url = args['start_url']
        if args.get('resolved_start_url'):
            return args['resolved_start_url'], args['sso_region']
        hostname = urlparse(start_url).hostname
        if not hostname or is_aws_owned_domain(hostname):
            return start_url, args['sso_region']
        try:
            return resolve_start_url(
                start_url,
                session=self._session,
                configured_region=args['sso_region'],
                verify=verify,
            )
        except Exception as e:
            LOG.debug("Failed to resolve vanity URL '%s': %s", start_url, e)
            return start_url, args['sso_region']

    def writes_for(self, choice, name, values):
        """Once the profile has its ``name`` and ``values``: ``(choice,
        writes, session_values, profile_values)``. The command adds
        ``session_values`` to its sso-session write and ``profile_values``
        to its profile write; ``write`` writes them and the rest."""
        choice = self._flow.with_profile(choice, name, values)
        # A profile named only now, such as admin typed at the profile name
        # prompt, is asked now, after the browser, since only now is it
        # known; the write hasn't happened, so a no still keeps its
        # pointer. One named with --profile was asked in choose. The note
        # before the question says what the sign-in did: "Signed in with
        # files: ...".
        self._flow.confirm_pointer_removal(
            choice,
            name,
            choice.target.sso.peers.signer_replaces,
            before_sign_in=False,
        )
        writes = self._flow.plan(choice)
        session_values = {}
        session_name = choice.target.sso.group.session_name
        if session_name is not None:
            session_values = writes.pop_for(
                Section(SectionKind.SSO_SESSION, session_name)
            )
        # A legacy profile's answer is its own, so it's in this write too.
        profile_values = writes.pop_for(Section(SectionKind.PROFILE, name))
        return choice, writes, session_values, profile_values

    def write(self, choice, writes, own_writes):
        """The command's own writes, ``own_writes`` (``(section, write)``
        pairs, in order), then the rest of the writes, the steps after
        them, and the summary lines. Returns the exit code."""
        written = []
        try:
            for section, write in own_writes:
                write()
                written.append(section)
        except WRITE_ERRORS as e:
            if not self.uses_daemon(choice):
                # With files, the error goes up as upstream's does.
                raise
            # The same failure path as a write of the rest that fails, and
            # no step runs. The run didn't finish, so a credential it made
            # is removed, as for Ctrl-C at a prompt: a run again starts
            # over. For example, a full disk at the [profile admin] write,
            # or at the [sso-session acme] write after it: admin may then
            # name sso.acme, and the next run signs in and writes it again.
            exit_code = self._flow.write_failed(writes, written, e)
            removed = self._remove_unclaimed(named=bool(written))
            # Without "Credentials are stored in the credential daemon."
            # once the credential is gone.
            self._print_summary(choice, writes, storage_line=not removed)
            return exit_code
        # The command's own writes name the credential now: a write of the
        # rest that fails mustn't remove what they name.
        self._unclaimed = None
        exit_code = self._flow.finish(choice, writes, written)
        self._print_summary(choice, writes)
        return exit_code

    def _print_summary(self, choice, writes, storage_line=True):
        out, err = self._flow.summary_lines(choice, writes)
        if not storage_line:
            # After a failed write, the storage line is all of ``out``.
            out = []
        for line in out:
            uni_print(f'{line}\n')
        for line in err:
            uni_print(f'{line}\n', sys.stderr)

    def _sign_in_existing(self, name, sign_in, current):
        # Signing in again keeps the credential's stored account and role
        # and asks nothing, so they're picked from the credential daemon's
        # lists first. The pick joins allowed_roles in the same sign-in:
        # one the credential doesn't serve yet needs the credential
        # daemon's approval before anything is written.
        try:
            pair, _ = self._picked_from_daemon(name, current)
        except CredentialDaemonReauthRequiredError:
            # The session has ended, so there's no token to list with,
            # such as a week after the last sign-in. Signing in again first
            # keeps what the credential serves and needs no approval; then
            # the lists are read with the new token. A pick it doesn't
            # serve takes a second sign-in, with the approval.
            uni_print(
                f'Your session in the {CREDENTIAL_DAEMON} has ended. Sign '
                'in again, then choose the account and role.\n'
            )
            sign_in()
            pair, served = self._picked_from_daemon(name, current)
            if served:
                return pair
        sign_in(extra_pairs=(pair,))
        return pair

    def _picked_from_daemon(self, name, current):
        # The command's own pickers, as for files, over the accounts and
        # roles the credential daemon lists for the session it holds.
        # Returns the pair and whether the credential serves it already.
        client = self._flow.sign_in_backend.client()
        answers = {}
        try:
            # As for the sign-in: a credential daemon that stopped since
            # the command checked the credential gets the same advice.
            with daemon_down_is_configuration_error():
                accounts = client.list_accounts(name)
            listed = _listed(accounts, 'accounts')
        except CredentialDaemonError as e:
            failed = _listing_failure(e)
            if failed is None:
                raise
            # As the credential daemon asks in a new sign-in when IAM
            # Identity Center won't list them: both are typed.
            for key in _PAIR_KEYS:
                answers[key] = self._entered_value(
                    failed, key, answers, current
                )
            return (answers['account_id'], answers['role_name']), False
        account_id = self._prompts.choose_account(
            [_picker_account(account) for account in listed]
        )
        answers['account_id'] = account_id
        try:
            with daemon_down_is_configuration_error():
                roles = client.list_roles(name, account_id)
            listed = _listed(roles, 'roles')
        except CredentialDaemonError as e:
            failed = _listing_failure(e)
            if failed is None:
                raise
            role_name = self._entered_value(
                failed, 'role_name', answers, current
            )
            return (account_id, role_name), False
        served = {}
        for role in listed:
            if not isinstance(role, dict):
                raise CredentialDaemonProtocolError(
                    error_msg="The credential daemon sent a role that isn't "
                    'an object.'
                )
            role_name = _checked_from_daemon(role.get('name'), 'role_name')
            served[role_name] = role.get('servable') is True
        role_name = self._prompts.choose_role(
            [{'roleName': role_name} for role_name in served], account_id
        )
        if not served.get(role_name):
            # For example, ReadOnly in 555555555555 when the session was
            # signed in for Admin in 123456789012 only: the sign-in adds it
            # to the pairs the credential serves, which the credential
            # daemon approves first. Said now, before the browser.
            uni_print(
                f'The {CREDENTIAL_DAEMON} needs your approval to serve role '
                f'"{role_name}" in account {account_id} from this session.\n'
            )
        return (account_id, role_name), served.get(role_name, False)

    def _answer_step(self, progress, answers, current):
        # The credential daemon's account or role question, shown with the
        # command's own picker, as for files; or, when IAM Identity Center
        # wouldn't list them, typed.
        kind = progress.get('type')
        if kind in _ENTER_STEPS:
            key = _ENTER_STEPS[kind]
            value = self._entered_value(progress, key, answers, current)
            answers[key] = value
            return {'selection': value}
        if kind == 'select_account':
            accounts = [
                _picker_account(account)
                for account in _picker_list(progress, 'accounts')
            ]
            account_id = self._prompts.choose_account(accounts)
            answers['account_id'] = account_id
            return {'selection': account_id}
        roles = [
            {'roleName': _checked_from_daemon(role, 'role_name')}
            for role in _picker_list(progress, 'roles')
        ]
        role_name = self._prompts.choose_role(roles, answers.get('account_id'))
        answers['role_name'] = role_name
        return {'selection': role_name}

    def _entered_value(self, progress, key, answers, current):
        # For example, an IAM Identity Center instance whose permissions
        # don't allow ListAccounts: the credential daemon asks for the
        # account ID, then the role name. The reason is keyed on its
        # value, never on IAM Identity Center's text, which is shown as
        # given. The credential daemon checks the form and asks once, so a
        # wrong one ends the sign-in; the prompt checks it first.
        reason = _listing_failed(progress, key)
        if not self._flow.storage.in_a_terminal():
            raise ConfigurationError(_NO_TERMINAL[key].format(reason=reason))
        intro = _ENTER_INTROS[key]
        if key == 'role_name' and answers.get(_ACCOUNT_TYPED):
            # The accounts listing failed, so no roles listing was tried:
            # for example, ListAccounts denied while ListAccountRoles is
            # allowed. Saying IAM Identity Center refused the roles too
            # would send the customer after the wrong permission.
            intro = _ENTER_ROLE_AFTER_TYPED_ACCOUNT
        elif key == 'role_name' and not answers.get('account_id'):
            intro = _ENTER_ROLE_ANY_ACCOUNT
        uni_print(
            intro.format(reason=reason, account_id=answers.get('account_id'))
        )
        value = _profile_value(current, key)
        entered = self._prompts.get_value(
            value, _PROMPTS[key], validator=_typed_value_validator(key, value)
        )
        label, _ = _FORMS[key]
        if not entered and not value:
            raise ParamValidationError(f'No {label} was entered.')
        # Checked again after the prompt: the value goes into
        # ~/.aws/config and the profile's name, and a pair that isn't one
        # never reaches allowed_roles, so it would skip the approval. The
        # message says where the value came from: for example, Enter on a
        # profile whose sso_account_id = 1234 is the profile's to fix.
        problem = _typed_value_problem(entered or value, key)
        if problem is not None:
            if entered:
                raise ParamValidationError(
                    f"The {label} you entered isn't valid. {problem}"
                )
            raise ConfigurationError(
                f"The profile's sso_{key} isn't valid. {problem}"
            )
        value = entered or value
        if key == 'account_id':
            answers[_ACCOUNT_TYPED] = True
        uni_print(_USING[key].format(value))
        return value

    def _signed_in_pair(self, result, answers):
        # What the pickers chose or was typed, which the result must
        # match, or the pair the credential daemon picked itself: the only
        # account, or the only role, shown as for files.
        chosen = {}
        for key in _PAIR_KEYS:
            reported = result.get(key) if isinstance(result, dict) else None
            if reported is None:
                raise CredentialDaemonProtocolError(
                    error_msg=(
                        "The credential daemon didn't say which account and "
                        'role it signed in with.'
                    )
                )
            reported = _checked_from_daemon(reported, key)
            picked = answers.get(key)
            if picked is not None and picked != reported:
                raise CredentialDaemonProtocolError(
                    error_msg=(
                        "The credential daemon didn't confirm the account "
                        'and role chosen.'
                    )
                )
            if picked is None:
                uni_print(_ONLY[key].format(reported))
                uni_print(_USING[key].format(reported))
            chosen[key] = reported
        return chosen['account_id'], chosen['role_name']


# The account and role, as the credential daemon's fields name them, with
# the profile keys sso_ + each.
_PAIR_KEYS = ('account_id', 'role_name')
_PROMPTS = {'account_id': 'SSO account ID', 'role_name': 'SSO role name'}
_USING = {
    'account_id': 'Using the account ID {}\n',
    'role_name': 'Using the role name "{}"\n',
}
# What the files flow says when there's only one, as the credential daemon
# picks it itself.
_ONLY = {
    'account_id': 'The only AWS account available to you is: {}\n',
    'role_name': 'The only role available to you is: {}\n',
}
# The credential daemon's steps when IAM Identity Center won't list the
# accounts or roles, and the value each asks for.
_ENTER_STEPS = {
    'enter_account_id': 'account_id',
    'enter_role_name': 'role_name',
}
_LISTING_REFUSED = 'listing_refused'
_LISTING_FAILURES = {
    'PROVIDER_REFUSED': _LISTING_REFUSED,
    'PROVIDER_UNAVAILABLE': 'listing_unavailable',
}
_LISTS = {'account_id': 'your AWS accounts', 'role_name': 'your roles'}
_ENTER_INTROS = {
    'account_id': '{reason} Enter the account ID.\n',
    'role_name': '{reason} Enter the role name in account {account_id}.\n',
}
# The credential daemon picked the only account itself and doesn't name it
# in the step, so the account is known only from the result.
_ENTER_ROLE_ANY_ACCOUNT = '{reason} Enter the role name.\n'
_ENTER_ROLE_AFTER_TYPED_ACCOUNT = (
    'Enter the role name in account {account_id}.\n'
)
# Marks, among the answers, an account ID that was typed, not picked.
_ACCOUNT_TYPED = 'account_typed'

_NO_TERMINAL = {
    'account_id': (
        "{reason} There's no terminal to enter the account ID in. Run aws "
        'configure sso in a terminal.'
    ),
    'role_name': (
        "{reason} There's no terminal to enter the role name in. Run aws "
        'configure sso in a terminal.'
    ),
}
# What AWS gives each, so a value from the credential daemon or typed can't
# change the shape of ~/.aws/config or of the profile name made from it.
_FORMS = {
    'account_id': ('account ID', ACCOUNT_ID_FORM),
    'role_name': ('role name', ROLE_NAME_FORM),
}
_PROBLEMS = {
    'account_id': 'An account ID is 12 digits.',
    'role_name': (
        'A role name is 1 to 64 letters, digits, or the characters +=,.@_-.'
    ),
}


def _as_written(session, profile_name, registration_args):
    """The keys aws configure sso will write to ``profile_name`` that
    decide whether its sign-in replaces its credential_daemon: its group's,
    and an account and a role, which the pickers choose after the browser
    (the profile's own until then, else a stand-in: only whether they're
    set matters)."""
    session_name = registration_args.get('session_name')
    if session_name is not None:
        values = {'sso_session': session_name}
    else:
        values = {
            'sso_start_url': registration_args['start_url'],
            'sso_region': registration_args['sso_region'],
        }
    current = profile_config(session, profile_name)
    for key in ('sso_account_id', 'sso_role_name'):
        values[key] = current.get(key) or 'not-picked-yet'
    return values


def _profile_value(current, key):
    value = current.get(f'sso_{key}')
    return value if isinstance(value, str) else None


def _picker_account(account):
    """A credential daemon account row in the shape the command's picker
    takes (ListAccounts'). A name or email it didn't send is left out, so
    the picker shows the account ID alone rather than "None"."""
    if not isinstance(account, dict):
        raise CredentialDaemonProtocolError(
            error_msg="The credential daemon sent an account that isn't an "
            'object.'
        )
    row = {'accountId': _checked_from_daemon(account.get('id'), 'account_id')}
    for key, field in (('accountName', 'name'), ('emailAddress', 'email')):
        value = account.get(field)
        if isinstance(value, str) and strip_control_characters(value):
            row[key] = strip_control_characters(value)
    return row


def _picker_list(progress, key):
    """The picker's ``accounts`` or ``roles``, refused unless a list."""
    values = progress.get(key)
    if values is None:
        return []
    if not isinstance(values, list):
        raise CredentialDaemonProtocolError(
            error_msg=f"The credential daemon sent {key} that aren't a list."
        )
    return values


def _listed(result, key):
    """A listing's ``accounts`` or ``roles``, refused unless a list."""
    values = result.get(key) if isinstance(result, dict) else None
    if not isinstance(values, list):
        raise CredentialDaemonProtocolError(
            error_msg=f"The credential daemon sent {key} that aren't a list."
        )
    return values


def _listing_failure(error):
    """A listing the credential daemon couldn't make, as the step a new
    sign-in sends for it, or None for any other error: IAM Identity Center
    refused it (``PROVIDER_REFUSED``) or couldn't answer
    (``PROVIDER_UNAVAILABLE``)."""
    reason = _LISTING_FAILURES.get(error.code)
    if reason is None:
        return None
    # Only IAM Identity Center's text, never the CLI's own advice for
    # the error, which would read as what IAM Identity Center said.
    return {'reason': reason, 'detail': error.daemon_message}


def _listing_failed(progress, key):
    """Why the credential daemon asks for ``key``: IAM Identity Center
    refused to list, or couldn't, with what it said, if anything."""
    if progress.get('reason') == _LISTING_REFUSED:
        said = f'IAM Identity Center refused to list {_LISTS[key]}'
    else:
        # listing_unavailable, or a reason added later: a retry may work.
        said = f"IAM Identity Center couldn't list {_LISTS[key]}"
    detail = progress.get('detail')
    if isinstance(detail, str) and strip_control_characters(detail):
        said += f': {strip_control_characters(detail)}'
    return end_sentence(said)


def _checked_from_daemon(value, key):
    """An account ID or role name from the credential daemon, refused
    unless it has the form AWS gives it. It goes back to the credential
    daemon and into ~/.aws/config as given."""
    label, form = _FORMS[key]
    if not isinstance(value, str) or not form.fullmatch(value):
        raise CredentialDaemonProtocolError(
            error_msg=f'The credential daemon offered an invalid {label}.'
        )
    return value


def _typed_value_problem(value, key):
    _, form = _FORMS[key]
    if isinstance(value, str) and form.fullmatch(value):
        return None
    return _PROBLEMS[key]


def _typed_value_validator(key, current):
    """A prompt validator that asks again for a value of the wrong form,
    typed or the profile's ``current`` when nothing is typed."""
    from awscli.customizations.configure.sso import RequiredInputValidator

    class TypedValueValidator(RequiredInputValidator):
        def validate(self, document):
            super().validate(document)
            value = document.text or self._default
            problem = _typed_value_problem(value, key)
            if problem is not None:
                self._raise_validation_error(document, problem)

    return TypedValueValidator(current)


class _UnclaimedCredentialGuard:
    def __init__(self, part):
        self._part = part

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        if kind is not None:
            self._part._remove_unclaimed()
        return False


def _profile_keys(choice):
    # The storage keys the command will write to the profile it adds, as
    # far as they're known before the browser.
    keys = {}
    if choice.storage is Storage.DAEMON:
        keys[CREDENTIAL_DAEMON_KEY] = choice.target.sso.peers.credential_name
    if choice.new_answer and choice.target.sso.group.members_hold_answer:
        keys[CREDENTIAL_STORAGE] = choice.storage.value
    return keys
