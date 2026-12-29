# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from botocore.exceptions import (
    CredentialDaemonError,
    CredentialDaemonNotRunningError,
    CredentialDaemonProtocolError,
    CredentialDaemonProviderUnavailableError,
)
from prompt_toolkit.document import Document
from prompt_toolkit.validation import ValidationError

from awscli.customizations.configure.credential_daemon_sso import (
    ConfigurePrompts,
    CredentialDaemonConfigureSSO,
    _typed_value_validator,
)
from awscli.customizations.exceptions import (
    ConfigurationError,
    ParamValidationError,
)
from tests import mock


def part(typed=None, account='555555555555', role='ReadOnly', tty=True):
    typed = typed or {}
    prompts = ConfigurePrompts(
        get_value=mock.Mock(
            side_effect=lambda current, text, **kwargs: typed.get(text)
        ),
        choose_account=mock.Mock(return_value=account),
        choose_role=mock.Mock(return_value=role),
    )
    flow = mock.Mock()
    flow.storage.in_a_terminal.return_value = tty
    return CredentialDaemonConfigureSSO(mock.Mock(), prompts, flow=flow)


class TestPickers:
    def test_the_accounts_go_to_the_commands_picker(self):
        configure = part()
        answers = {}
        reply = configure._answer_step(
            {
                'type': 'select_account',
                'accounts': [
                    {'id': '555555555555', 'name': 'prod', 'email': None},
                    {'id': '123456789012'},
                ],
            },
            answers,
            {},
        )
        assert reply == {'selection': '555555555555'}
        assert configure._prompts.choose_account.call_args[0][0] == [
            {'accountId': '555555555555', 'accountName': 'prod'},
            {'accountId': '123456789012'},
        ]
        reply = configure._answer_step(
            {
                'type': 'select_role',
                'roles': ['ReadOnly'],
                'account_id': '555555555555',
            },
            answers,
            {},
        )
        assert reply == {'selection': 'ReadOnly'}
        # The picked account was named by its picker, so not again.
        configure._prompts.choose_account.assert_called_once()
        configure._prompts.choose_role.assert_called_once_with(
            [{'roleName': 'ReadOnly'}], '555555555555'
        )
        assert answers == {
            'account_id': '555555555555',
            'role_name': 'ReadOnly',
        }

    @pytest.mark.parametrize(
        'progress',
        [
            {'type': 'select_account', 'accounts': [{'id': '1234'}]},
            {'type': 'select_account', 'accounts': ['555555555555']},
            {'type': 'select_account', 'accounts': 'all'},
            {
                'type': 'select_role',
                'roles': ['Read Only\n'],
                'account_id': '555555555555',
            },
            {'type': 'select_role', 'roles': ['ReadOnly']},
            {
                'type': 'select_role',
                'roles': ['ReadOnly'],
                'account_id': '1234',
            },
        ],
    )
    def test_values_aws_never_gives_are_refused(self, progress):
        with pytest.raises(CredentialDaemonProtocolError):
            part()._answer_step(progress, {}, {})

    @pytest.mark.parametrize('answers', [{}, {'account_id': '555555555555'}])
    def test_a_role_step_without_its_account_is_refused(self, answers):
        # Also when the account was picked: an older daemon is to update.
        with pytest.raises(CredentialDaemonProtocolError) as e:
            part()._answer_step(
                {'type': 'select_role', 'roles': ['Admin', 'ReadOnly']},
                answers,
                {},
            )
        assert str(e.value) == (
            "This version of the credential daemon doesn't say which account "
            'the roles are in. Update it, then run aws configure sso again.'
        )

    def test_no_roles_for_a_picked_account_name_it(self):
        configure = part()
        configure._prompts.choose_role.side_effect = RuntimeError('No roles')
        with pytest.raises(RuntimeError):
            configure._answer_step(
                {
                    'type': 'select_role',
                    'roles': [],
                    'account_id': '555555555555',
                },
                {'account_id': '555555555555'},
                {},
            )
        configure._prompts.choose_role.assert_called_once_with(
            [], '555555555555'
        )

    def test_no_roles_for_the_only_account_name_it(self):
        configure = part()
        configure._prompts.choose_role.side_effect = RuntimeError('No roles')
        with pytest.raises(RuntimeError):
            configure._answer_step(
                {
                    'type': 'select_role',
                    'roles': [],
                    'account_id': '555555555555',
                },
                {},
                {},
            )
        configure._prompts.choose_role.assert_called_once_with(
            [], '555555555555'
        )

    def test_the_only_account_is_named_before_the_roles(self):
        configure = part()
        calls = mock.Mock()
        calls.attach_mock(configure._prompts.choose_account, 'choose_account')
        calls.attach_mock(configure._prompts.choose_role, 'choose_role')
        answers = {}
        reply = configure._answer_step(
            {
                'type': 'select_role',
                'roles': ['Admin', 'ReadOnly'],
                'account_id': '555555555555',
            },
            answers,
            {},
        )
        assert reply == {'selection': 'ReadOnly'}
        assert answers == {
            'account_id': '555555555555',
            'role_name': 'ReadOnly',
        }
        # The files flow's own picker names the only account, then the roles.
        assert calls.mock_calls == [
            mock.call.choose_account([{'accountId': '555555555555'}]),
            mock.call.choose_role(
                [{'roleName': 'Admin'}, {'roleName': 'ReadOnly'}],
                '555555555555',
            ),
        ]

    @pytest.mark.parametrize(
        'progress',
        [
            {'type': 'select_role', 'roles': ['ReadOnly']},
            {'type': 'enter_role_name', 'reason': 'listing_refused'},
        ],
    )
    def test_a_role_step_for_another_account_is_refused(
        self, progress, capsys
    ):
        configure = part(typed={'SSO role name': 'Admin'})
        with pytest.raises(CredentialDaemonProtocolError) as e:
            configure._answer_step(
                dict(progress, account_id='123456789012'),
                {'account_id': '555555555555'},
                {},
            )
        assert str(e.value) == (
            'The credential daemon asked for a role in an account other '
            'than the one chosen.'
        )
        configure._prompts.choose_role.assert_not_called()
        configure._prompts.get_value.assert_not_called()
        assert capsys.readouterr().out == ''


# Per key: step, prompt, label, listing text, (bad value, problem).
ENTER = {
    'account_id': (
        'enter_account_id',
        'SSO account ID',
        'account ID',
        'your AWS accounts',
        ('1234', 'An account ID is 12 digits.'),
    ),
    'role_name': (
        'enter_role_name',
        'SSO role name',
        'role name',
        'your roles',
        (
            'Read Only',
            'A role name is 1 to 64 letters, digits, or the characters '
            '+=,.@_-.',
        ),
    ),
}


def step_params(step):
    # credsd's enter_role_name always names its account.
    params = {'type': step, 'reason': 'listing_refused'}
    if step == 'enter_role_name':
        params['account_id'] = '555555555555'
    return params


class TestEnteredValues:
    def test_a_refused_listing_says_why_and_asks(self, capsys):
        configure = part(typed={'SSO account ID': '555555555555'})
        answers = {}
        reply = configure._answer_step(
            {
                'type': 'enter_account_id',
                'reason': 'listing_refused',
                'detail': 'ForbiddenException: No access\x1b[2J',
            },
            answers,
            {},
        )
        assert reply == {'selection': '555555555555'}
        assert answers == {'account_id': '555555555555', 'account_typed': True}
        out = capsys.readouterr().out
        # The ESC is dropped; "[2J" stays as plain text.
        assert out == (
            'IAM Identity Center refused to list your AWS accounts: '
            'ForbiddenException: No access[2J. Enter the account ID.\n'
            'Using the account ID 555555555555\n'
        )

    def test_an_unavailable_listing_names_the_account(self, capsys):
        configure = part(typed={'SSO role name': 'Admin'})
        reply = configure._answer_step(
            {
                'type': 'enter_role_name',
                'reason': 'listing_unavailable',
                'account_id': '555555555555',
            },
            {'account_id': '555555555555'},
            {},
        )
        assert reply == {'selection': 'Admin'}
        assert capsys.readouterr().out == (
            "IAM Identity Center couldn't list your roles. Enter the role "
            'name in account 555555555555.\n'
            'Using the role name "Admin"\n'
        )

    def test_the_account_the_daemon_picked_is_named_first(self, capsys):
        configure = part(typed={'SSO role name': 'Admin'})
        answers = {}
        configure._answer_step(
            {
                'type': 'enter_role_name',
                'reason': 'listing_unavailable',
                'account_id': '555555555555',
            },
            answers,
            {},
        )
        assert answers['account_id'] == '555555555555'
        # The files flow's picker names the only account.
        configure._prompts.choose_account.assert_called_once_with(
            [{'accountId': '555555555555'}]
        )
        assert capsys.readouterr().out == (
            "IAM Identity Center couldn't list your roles. Enter the role "
            'name in account 555555555555.\n'
            'Using the role name "Admin"\n'
        )

    @pytest.mark.parametrize('account_id', [None, '1234', 5555])
    def test_a_role_step_without_a_valid_account_fails(self, account_id):
        progress = {'type': 'enter_role_name', 'reason': 'listing_refused'}
        if account_id is not None:
            progress['account_id'] = account_id
        configure = part(typed={'SSO role name': 'Admin'})
        with pytest.raises(CredentialDaemonProtocolError):
            configure._answer_step(progress, {}, {})
        configure._prompts.get_value.assert_not_called()

    def test_the_profiles_value_is_the_default(self):
        configure = part()
        reply = configure._answer_step(
            {
                'type': 'enter_role_name',
                'reason': 'listing_refused',
                'account_id': '555555555555',
            },
            {},
            {'sso_role_name': 'ReadOnly'},
        )
        assert reply == {'selection': 'ReadOnly'}
        assert configure._prompts.get_value.call_args[0][0] == 'ReadOnly'

    @pytest.mark.parametrize('key', ['account_id', 'role_name'])
    def test_nothing_typed_and_nothing_set_is_refused(self, key):
        step, _, label, _, _ = ENTER[key]
        with pytest.raises(ParamValidationError) as e:
            part()._answer_step(
                step_params(step),
                {'account_id': '555555555555'},
                {},
            )
        assert str(e.value) == f'No {label} was entered.'

    @pytest.mark.parametrize('key', ['account_id', 'role_name'])
    def test_no_terminal_says_why_and_asks_nothing(self, key):
        step, _, label, listed, _ = ENTER[key]
        configure = part(tty=False)
        with pytest.raises(ConfigurationError) as e:
            configure._answer_step(
                step_params(step),
                {'account_id': '555555555555'},
                {},
            )
        assert str(e.value) == (
            f'IAM Identity Center refused to list {listed}. '
            f"There's no terminal to enter the {label} in. Run aws "
            'configure sso in a terminal, with its output on the screen.'
        )
        configure._prompts.get_value.assert_not_called()

    def test_no_terminal_names_no_account_the_daemon_picked(self, capsys):
        configure = part(tty=False)
        with pytest.raises(ConfigurationError):
            configure._answer_step(
                {
                    'type': 'enter_role_name',
                    'reason': 'listing_refused',
                    'account_id': '555555555555',
                },
                {},
                {},
            )
        configure._prompts.choose_account.assert_not_called()
        assert capsys.readouterr().out == ''

    @pytest.mark.parametrize('key', ['account_id', 'role_name'])
    def test_a_value_of_the_wrong_form_is_refused_after_the_prompt(self, key):
        step, prompt, label, _, (bad, problem) = ENTER[key]
        configure = part(typed={prompt: bad})
        with pytest.raises(ParamValidationError) as e:
            configure._answer_step(
                step_params(step),
                {'account_id': '555555555555'},
                {},
            )
        assert str(e.value) == (
            f"The {label} you entered isn't valid. {problem}"
        )

    @pytest.mark.parametrize('key', ['account_id', 'role_name'])
    def test_the_profiles_value_of_the_wrong_form_is_the_profiles_to_fix(
        self, key
    ):
        step, _, _, _, (bad, problem) = ENTER[key]
        with pytest.raises(ConfigurationError) as e:
            part()._answer_step(
                step_params(step),
                {'account_id': '555555555555'},
                {f'sso_{key}': bad},
            )
        assert str(e.value) == (
            f"The profile's sso_{key} isn't valid. {problem}"
        )

    @pytest.mark.parametrize(
        'key,typed,default,ok',
        [
            ('account_id', '1234', None, False),
            ('account_id', '', '1234', False),
            ('account_id', '', '555555555555', True),
            ('account_id', '555555555555', '1234', True),
            ('role_name', 'Read Only', None, False),
            ('role_name', '', 'Read Only', False),
            ('role_name', '', 'ReadOnly', True),
            ('role_name', 'ReadOnly', 'Read Only', True),
        ],
    )
    def test_the_prompt_asks_again_for_the_wrong_form(
        self, key, typed, default, ok
    ):
        validator = _typed_value_validator(key, default)
        document = Document(typed)
        if ok:
            validator.validate(document)
        else:
            with pytest.raises(ValidationError):
                validator.validate(document)


def existing(accounts=None, roles=None, tty=True):
    configure = part(account='555555555555', role='ReadOnly', tty=tty)
    client = configure._flow.sign_in_backend.client.return_value
    for method, listing in (
        (client.list_accounts, accounts),
        (client.list_roles, roles),
    ):
        if isinstance(listing, Exception):
            method.side_effect = listing
        else:
            method.return_value = listing
    return configure


ACCOUNTS = {'accounts': [{'id': '555555555555', 'servable': True}]}


class TestPickedFromDaemon:
    def test_a_pick_the_session_serves(self):
        configure = existing(
            ACCOUNTS, {'roles': [{'name': 'ReadOnly', 'servable': True}]}
        )
        assert configure._picked_from_daemon('sso.acme', {}, None) == (
            ('555555555555', 'ReadOnly'),
            True,
        )

    @pytest.mark.parametrize('servable', [False, None, 'true', 1])
    def test_only_servable_true_is_served(self, servable, capsys):
        configure = existing(
            ACCOUNTS, {'roles': [{'name': 'ReadOnly', 'servable': servable}]}
        )
        _, served = configure._picked_from_daemon('sso.acme', {}, None)
        assert served is False
        assert 'may need your approval' in capsys.readouterr().out

    @pytest.mark.parametrize(
        'accounts,roles',
        [
            ({'accounts': 'all'}, None),
            (None, None),
            ({'accounts': [{'id': '1234'}]}, None),
            ({'accounts': ['555555555555']}, None),
            (ACCOUNTS, {'roles': {}}),
            (ACCOUNTS, {'roles': ['ReadOnly']}),
            (ACCOUNTS, {'roles': [{'name': 'Read Only\n'}]}),
        ],
    )
    def test_listings_aws_never_gives_are_refused(self, accounts, roles):
        with pytest.raises(CredentialDaemonProtocolError):
            existing(accounts, roles)._picked_from_daemon('sso.acme', {}, None)

    def test_listed_names_and_emails_lose_control_characters(self):
        configure = existing(
            {
                'accounts': [
                    {
                        'id': '555555555555',
                        'name': 'prod\x1b[2J',
                        'email': 'ops@example.com\u202e',
                    }
                ]
            },
            {'roles': [{'name': 'ReadOnly', 'servable': True}]},
        )
        configure._picked_from_daemon('sso.acme', {}, None)
        configure._prompts.choose_account.assert_called_once_with(
            [
                {
                    'accountId': '555555555555',
                    'accountName': 'prod[2J',
                    'emailAddress': 'ops@example.com',
                }
            ]
        )

    def test_another_error_isnt_a_listing_failure(self):
        error = CredentialDaemonError(
            error_msg='not SSO', code='ROLE_SELECTION_UNSUPPORTED'
        )
        with pytest.raises(CredentialDaemonError) as e:
            existing(error)._picked_from_daemon('sso.acme', {}, None)
        assert e.value is error

    def test_a_stopped_daemon_gets_the_sign_ins_advice(self):
        configure = existing(
            ACCOUNTS, CredentialDaemonNotRunningError(error_msg='gone')
        )
        with pytest.raises(ConfigurationError):
            configure._picked_from_daemon('sso.acme', {}, None)

    def test_an_unavailable_role_listing_asks_for_the_role(self, capsys):
        configure = existing(
            ACCOUNTS,
            CredentialDaemonProviderUnavailableError(
                code='PROVIDER_UNAVAILABLE',
                daemon_message='TooManyRequestsException: Rate exceeded',
            ),
        )
        configure._prompts.get_value.side_effect = lambda *a, **k: 'Admin'
        assert configure._picked_from_daemon('sso.acme', {}, None) == (
            ('555555555555', 'Admin'),
            False,
        )
        assert capsys.readouterr().out.startswith(
            "IAM Identity Center couldn't list your roles: "
            'TooManyRequestsException: Rate exceeded. Enter the role name '
            'in account 555555555555.\n'
        )

    def test_a_refused_account_listing_asks_for_both(self, capsys):
        configure = existing(
            CredentialDaemonError(
                error_msg='refused',
                code='PROVIDER_REFUSED',
                daemon_message='ForbiddenException: No access',
            )
        )
        configure._prompts.get_value.side_effect = [
            '555555555555',
            'Admin',
        ]
        assert configure._picked_from_daemon('sso.acme', {}, None) == (
            ('555555555555', 'Admin'),
            False,
        )
        out = capsys.readouterr().out
        assert (
            'IAM Identity Center refused to list your AWS accounts: '
            'ForbiddenException: No access. Enter the account ID.\n'
        ) in out
        # No role listing was tried, so no reason is given for the role.
        assert 'your roles' not in out
        assert 'Enter the role name in account 555555555555.\n' in out

    def test_only_identity_centers_text_is_shown(self, capsys):
        configure = existing(
            CredentialDaemonProviderUnavailableError(
                code='PROVIDER_UNAVAILABLE'
            )
        )
        configure._prompts.get_value.side_effect = [
            '555555555555',
            'Admin',
        ]
        configure._picked_from_daemon('sso.acme', {}, None)
        out = capsys.readouterr().out
        assert out.startswith(
            "IAM Identity Center couldn't list your AWS accounts. Enter "
            'the account ID.\n'
        )
        assert 'proxy' not in out


class TestSignedInPair:
    def test_what_the_pickers_chose(self, capsys):
        pair = {'account_id': '555555555555', 'role_name': 'ReadOnly'}
        assert part()._signed_in_pair(pair, dict(pair)) == (
            '555555555555',
            'ReadOnly',
        )
        assert capsys.readouterr().out == ''

    def test_a_result_that_disagrees_is_refused(self):
        with pytest.raises(CredentialDaemonProtocolError) as e:
            part()._signed_in_pair(
                {'account_id': '123456789012', 'role_name': 'ReadOnly'},
                {'account_id': '555555555555', 'role_name': 'ReadOnly'},
            )
        assert str(e.value) == (
            "The credential daemon didn't confirm the account and role "
            'chosen.'
        )

    def test_one_the_daemon_picked_itself_is_shown_as_for_files(self):
        configure = part()
        pair = configure._signed_in_pair(
            {'account_id': '555555555555', 'role_name': 'ReadOnly'},
            {'role_name': 'ReadOnly'},
        )
        assert pair == ('555555555555', 'ReadOnly')
        configure._prompts.get_value.assert_not_called()
        configure._prompts.choose_account.assert_called_once_with(
            [{'accountId': '555555555555'}]
        )
        configure._prompts.choose_role.assert_not_called()

    def test_both_the_daemon_picked_go_to_the_files_pickers(self):
        configure = part()
        configure._signed_in_pair(
            {'account_id': '555555555555', 'role_name': 'ReadOnly'}, {}
        )
        configure._prompts.choose_account.assert_called_once_with(
            [{'accountId': '555555555555'}]
        )
        configure._prompts.choose_role.assert_called_once_with(
            [{'roleName': 'ReadOnly'}], '555555555555'
        )

    @pytest.mark.parametrize(
        'result',
        [
            {},
            {'account_id': '555555555555'},
            {'account_id': '5555', 'role_name': 'ReadOnly'},
            None,
        ],
    )
    def test_a_result_without_a_valid_pair_is_refused(self, result):
        with pytest.raises(CredentialDaemonProtocolError):
            part()._signed_in_pair(result, {})
