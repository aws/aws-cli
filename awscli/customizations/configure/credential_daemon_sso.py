# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential daemon's part of ``aws configure sso``."""

import sys
from collections import namedtuple
from urllib.parse import urlparse

from botocore.credential_daemon.config import (
    CREDENTIAL_DAEMON_KEY,
    get_credential_daemon_name,
    is_sso_profile_without_role,
)
from botocore.credential_daemon.text import (
    end_sentence,
    strip_control_characters,
)
from botocore.exceptions import (
    CredentialDaemonError,
    CredentialDaemonProtocolError,
    CredentialDaemonReauthRequiredError,
    InvalidConfigError,
)

from awscli.customizations.credential_daemon.messages import (
    CREDENTIAL_DAEMON,
    daemon_down_is_configuration_error,
)
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.profiles import (
    ACCOUNT_ID_FORM,
    ROLE_NAME_FORM,
    credentials_file_note,
    credentials_file_origin,
    is_role_pair,
    profile_config,
    refuse_shadowed_write,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    ConfigSection,
    ConfigSectionKind,
    CredentialLocation,
)
from awscli.customizations.exceptions import (
    ConfigurationError,
    ParamValidationError,
)
from awscli.customizations.sso.resolve import (
    is_aws_owned_domain,
    resolve_start_url,
)
from awscli.customizations.sso.storage_flow import (
    SSOStorageFlow,
    SSOWrites,
)
from awscli.customizations.utils import uni_print

# The command's prompt and pickers; each returns what was chosen.
ConfigurePrompts = namedtuple(
    'ConfigurePrompts', ['get_value', 'choose_account', 'choose_role']
)


class CredentialDaemonConfigureSSO:
    """The credential daemon's side of one aws configure sso run."""

    def __init__(self, session, prompts, flow=None, config_writer=None):
        self._session = session
        self._prompts = prompts
        self._flow = flow or SSOStorageFlow(
            session, config_writer=config_writer
        )
        # A credential this run created, until finish has written or failed.
        self._unclaimed = None

    def choose(
        self, parsed_args, registration_args, session_config, profile_name
    ):
        """The ``Choice`` for the group ``registration_args`` names, asked
        if needed, before the browser."""
        session_name = registration_args.get('session_name')
        if session_name is not None:
            group = {
                'sso_session': session_name,
                'session_config': session_config,
            }
        else:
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
            configured_profile=profile_name,
            **group,
        )
        if choice is None:
            # Files, as before.
            return None
        if profile_name is not None:
            # With --profile, asked before the browser, reading the profile
            # as it will be written (_as_written).
            preview = self._flow.with_profile(
                choice,
                profile_name,
                _as_written(self._session, profile_name, registration_args),
            )
            self._confirm_daemon_setting_removal(preview, profile_name)
        # A write the credentials file would override is refused now.
        self._flow.plan(choice)
        if profile_name is not None:
            # The profile is known now, so its keys are checked too.
            refuse_shadowed_write(
                self._session, profile_name, _profile_keys(choice)
            )
        return choice

    def _confirm_daemon_setting_removal(
        self, choice, profile, before_sign_in=True
    ):
        replaces = choice.target.session_profiles.signer_replaces
        if self._flow.asks_daemon_setting_removal(
            choice, profile, replaces
        ) and credentials_file_origin(self._session, profile):
            # A yes can't remove a setting in the credentials file, and a
            # no stops too, so it isn't asked.
            raise self._daemon_setting_refusal(profile, replaces, asked=False)
        self._flow.confirm_daemon_setting_removal(
            choice, profile, replaces, before_sign_in=before_sign_in
        )
        # A no keeps the setting, and the SSO pair can't go next to it.
        if self._flow.keeps_daemon_setting(profile):
            raise self._daemon_setting_refusal(profile, replaces, asked=True)

    def refuse_daemon_setting(self, choice, profile_name):
        """With no ``choice`` (files, as before), refuse to write SSO to a
        profile with a credential_daemon."""
        if choice is not None:
            return
        try:
            name = credential_daemon_with_pair(self._session, profile_name)
        except InvalidConfigError as e:
            raise ConfigurationError(str(e)) from e
        if name is not None:
            raise self._daemon_setting_refusal(profile_name, name, asked=False)

    def _daemon_setting_refusal(self, profile, credential, asked):
        return ConfigurationError(
            lines.daemon_setting_refusal(
                profile,
                credential,
                asked=asked,
                origin=credentials_file_note(self._session, profile),
                unpaired=is_sso_profile_without_role(
                    profile_config(self._session, profile)
                ),
                fails=self._flow.sign_in_backend.lists_other_kind(credential),
            )
        )

    def uses_daemon(self, choice):
        """Whether ``choice`` signs in through the credential daemon."""
        return (
            choice is not None and choice.storage is CredentialLocation.DAEMON
        )

    def sign_in(
        self,
        choice,
        parsed_args,
        on_pending_authorization,
        args,
        current,
        verify=None,
    ):
        """Sign ``choice``'s session in and return the account ID and role
        name."""
        resolved = []

        def sign_in(**options):
            # Only a sign-in needs the URL, so a served pick never resolves.
            if not resolved:
                resolved.append(self._resolved(args, verify))
            start_url, sso_region = resolved[0]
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
                choice.target.group.credential_name(),
                sign_in,
                current,
                self._flow.sign_in_backend.files_command(choice.decision),
                args.get('force_refresh', False),
            )
        answers = {}
        result = sign_in(
            on_select=lambda progress: self._answer_step(
                progress, answers, current
            )
        )
        # Named by no profile until the command writes; a run that stops
        # before then signs it out.
        self._unclaimed = result.get('name')
        return self._signed_in_pair(result, answers)

    def unclaimed_credential_guard(self):
        """A context that signs out a credential this run created if the
        run stops before finish returns."""
        return _UnclaimedCredentialGuard(self)

    def _sign_out_unclaimed(self):
        # Only signs out: the credential daemon asks for approval before any
        # remove.
        name, self._unclaimed = self._unclaimed, None
        if name is None:
            return
        try:
            self._flow.sign_in_backend.client().logout(name)
        except CredentialDaemonError as e:
            uni_print(
                f"The {CREDENTIAL_DAEMON} still holds credential '"
                f"{strip_control_characters(name)}', which no profile uses: "
                f'{end_sentence(strip_control_characters(str(e)))}\n',
                sys.stderr,
            )

    def _resolved(self, args, verify):
        # The credential daemon doesn't follow a vanity URL's redirect.
        start_url = args['start_url']
        if args.get('resolved_start_url'):
            return args['resolved_start_url'], args['sso_region']
        hostname = urlparse(start_url).hostname
        if not hostname or is_aws_owned_domain(hostname):
            return start_url, args['sso_region']
        return resolve_start_url(
            start_url,
            session=self._session,
            configured_region=args['sso_region'],
            verify=verify,
        )

    def writes_for(self, choice, name, profile_values, session_values):
        """``(choice, writes)`` for the profile ``name``: the command's own
        profile and sso-session writes, then the plan's."""
        choice = self._flow.with_profile(choice, name, profile_values)
        # A profile named only now is asked now; --profile's was asked in
        # choose.
        self._confirm_daemon_setting_removal(
            choice, name, before_sign_in=False
        )
        # Added first, in the files order, unless a planner moves one last;
        # the plan's values go over them.
        own = SSOWrites()
        own.add_own(
            ConfigSection(ConfigSectionKind.PROFILE, name), profile_values
        )
        session_name = choice.target.group.session_name
        if session_name is not None:
            own.add_own(
                ConfigSection(ConfigSectionKind.SSO_SESSION, session_name),
                session_values,
            )
        return choice, self._flow.plan(choice, own)

    def finish(self, choice, writes):
        """Write ``writes``, print the summary, and return the exit code."""
        # With files, a failed own write fails as upstream's does.
        exit_code = self._flow.finish(
            choice,
            writes,
            raise_own_errors=not self.uses_daemon(choice),
            # Signing in doesn't write the command's own sections.
            retry='Fix the problem and run aws configure sso again.',
        )
        # finish's own cleanup has run, so the guard has nothing to do.
        self._unclaimed = None
        out, err = self._flow.summary_lines(choice, writes)
        for line in out:
            uni_print(f'{line}\n')
        for line in err:
            uni_print(f'{line}\n', sys.stderr)
        return exit_code

    def _sign_in_existing(
        self, name, sign_in, current, files_command, force_refresh
    ):
        # Pick from the daemon's lists first; the pick joins allowed_roles,
        # and a pair not served yet needs approval.
        try:
            pair, served = self._picked_from_daemon(
                name, current, files_command
            )
        except CredentialDaemonReauthRequiredError:
            # The session ended: sign in again, then read the lists. A pick
            # it doesn't serve needs a second sign-in.
            uni_print(
                f'Your session in the {CREDENTIAL_DAEMON} has ended. Sign '
                'in again, then choose the account and role.\n'
            )
            sign_in(before_pick=True)
            pair, served = self._picked_from_daemon(
                name, current, files_command
            )
            if served:
                return pair
        else:
            if served and not force_refresh:
                # Signed in already, as files reuse the cached token.
                return pair
        # The approval is for this exact request, so the rerun must match.
        sign_in(
            extra_pairs=(pair,),
            rerun=(
                "Once it's approved, run this command again with the same "
                'account and role.'
            ),
        )
        return pair

    def _picked_from_daemon(self, name, current, files_command):
        # Pick with the command's own pickers; returns the pair and whether
        # the credential serves it already.
        client = self._flow.sign_in_backend.client()
        answers = {}
        try:
            with daemon_down_is_configuration_error(
                files_command=files_command
            ):
                accounts = client.list_accounts(name)
            listed = _listed(accounts, 'accounts')
        except CredentialDaemonError as e:
            failed = _listing_failure(e)
            if failed is None:
                raise
            # IAM Identity Center won't list: both are typed.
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
            with daemon_down_is_configuration_error(
                files_command=files_command
            ):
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
            # Said now, before the browser: the sign-in adds this pair and
            # needs approval.
            uni_print(
                f'The {CREDENTIAL_DAEMON} may need your approval to serve '
                f'role "{role_name}" in account {account_id} from this '
                'session.\n'
            )
        return (account_id, role_name), served.get(role_name, False)

    def _answer_step(self, progress, answers, current):
        # Pickers as for files; typed when IAM Identity Center won't list.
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
        if not roles and not answers.get('account_id'):
            # The picker's error names the account, which the daemon sends
            # only when it didn't pick it.
            raise CredentialDaemonProtocolError(
                error_msg='The credential daemon sent no roles to choose from.'
            )
        role_name = self._prompts.choose_role(roles, answers.get('account_id'))
        answers['role_name'] = role_name
        return {'selection': role_name}

    def _entered_value(self, progress, key, answers, current):
        # The reason is keyed on its value, never on IAM Identity Center's
        # text. The daemon asks once, so the prompt checks first.
        reason = _listing_failed(progress, key)
        if not self._flow.storage.in_a_terminal():
            raise ConfigurationError(_NO_TERMINAL[key].format(reason=reason))
        intro = _ENTER_INTROS[key]
        if key == 'role_name' and answers.get(_ACCOUNT_TYPED):
            # No roles listing was tried, so don't say it refused roles.
            intro = _ENTER_ROLE_AFTER_TYPED_ACCOUNT
        elif key == 'role_name' and not answers.get('account_id'):
            # The daemon picked the only account and names it in the step.
            account_id = _checked_from_daemon(
                progress.get('account_id'), 'account_id'
            )
            uni_print(_ONLY['account_id'].format(account_id))
            uni_print(_USING['account_id'].format(account_id))
            answers['account_id'] = account_id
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
        # The value goes into ~/.aws/config, and a bad pair would skip
        # approval.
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
        # What was picked or typed, or the only one the daemon picked.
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


_PAIR_KEYS = ('account_id', 'role_name')
_PROMPTS = {'account_id': 'SSO account ID', 'role_name': 'SSO role name'}
_USING = {
    'account_id': 'Using the account ID {}\n',
    'role_name': 'Using the role name "{}"\n',
}
# What the files flow says when there's only one.
_ONLY = {
    'account_id': 'The only AWS account available to you is: {}\n',
    'role_name': 'The only role available to you is: {}\n',
}
# Daemon steps asking for a typed value.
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
_ENTER_ROLE_AFTER_TYPED_ACCOUNT = (
    'Enter the role name in account {account_id}.\n'
)
# Marks, among the answers, an account ID that was typed, not picked.
_ACCOUNT_TYPED = 'account_typed'

_NO_TERMINAL = {
    'account_id': (
        "{reason} There's no terminal to enter the account ID in. Run aws "
        'configure sso in a terminal, with its output on the screen.'
    ),
    'role_name': (
        "{reason} There's no terminal to enter the role name in. Run aws "
        'configure sso in a terminal, with its output on the screen.'
    ),
}
# The shapes AWS gives, so untrusted values can't alter ~/.aws/config.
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


def credential_daemon_with_pair(session, profile_name):
    """The credential_daemon tools use for ``profile_name`` once the SSO
    pair is written, or None; botocore's error if they refuse it."""
    config = dict(profile_config(session, profile_name))
    config['sso_account_id'], config['sso_role_name'] = _STAND_IN_PAIR
    return get_credential_daemon_name(profile_name, config)


# Any valid pair: only whether the profile has one matters.
_STAND_IN_PAIR = ('000000000000', 'not-picked-yet')


def _as_written(session, profile_name, registration_args):
    """The keys that decide whether the sign-in replaces the profile's
    credential_daemon, with a stand-in account and role if none yet."""
    session_name = registration_args.get('session_name')
    if session_name is not None:
        values = {'sso_session': session_name}
    else:
        values = {
            'sso_start_url': registration_args['start_url'],
            'sso_region': registration_args['sso_region'],
        }
    current = profile_config(session, profile_name)
    pair = (current.get('sso_account_id'), current.get('sso_role_name'))
    if not is_role_pair(pair):
        pair = _STAND_IN_PAIR
    values['sso_account_id'], values['sso_role_name'] = pair
    return values


def _profile_value(current, key):
    value = current.get(f'sso_{key}')
    return value if isinstance(value, str) else None


def _picker_account(account):
    """A credential daemon account row in the shape the picker takes."""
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
    """The step a new sign-in sends for a listing the daemon couldn't make."""
    reason = _LISTING_FAILURES.get(error.code)
    if reason is None:
        return None
    # Only IAM Identity Center's text, not the CLI's own advice.
    return {'reason': reason, 'detail': error.daemon_message}


def _listing_failed(progress, key):
    """Why the daemon asks for ``key``, with IAM Identity Center's detail."""
    if progress.get('reason') == _LISTING_REFUSED:
        said = f'IAM Identity Center refused to list {_LISTS[key]}'
    else:
        # listing_unavailable, or a reason added later.
        said = f"IAM Identity Center couldn't list {_LISTS[key]}"
    detail = progress.get('detail')
    if isinstance(detail, str) and strip_control_characters(detail):
        said += f': {strip_control_characters(detail)}'
    return end_sentence(said)


def _checked_from_daemon(value, key):
    """An account ID or role name from the credential daemon, refused
    unless it has the form AWS gives it."""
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
    """A prompt validator that rejects a value of the wrong form."""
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
            self._part._sign_out_unclaimed()
        return False


def _profile_keys(choice):
    # The storage keys known before the browser.
    keys = {}
    if choice.storage is CredentialLocation.DAEMON:
        keys[CREDENTIAL_DAEMON_KEY] = choice.target.group.credential_name()
    if choice.new_answer and choice.target.group.members_hold_answer:
        keys[CREDENTIAL_STORAGE] = choice.storage.value
    return keys
