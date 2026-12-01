# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from botocore.exceptions import CredentialDaemonProtocolError

from awscli.customizations.configure.credential_daemon_sso import (
    ConfigurePrompts,
    CredentialDaemonConfigureSSO,
)
from awscli.customizations.exceptions import ParamValidationError
from tests import mock


def part(typed=None, account='555555555555', role='ReadOnly'):
    typed = typed or {}
    prompts = ConfigurePrompts(
        get_value=mock.Mock(
            side_effect=lambda current, text, **kwargs: typed.get(text)
        ),
        choose_account=mock.Mock(return_value=account),
        choose_role=mock.Mock(return_value=role),
    )
    return CredentialDaemonConfigureSSO(mock.Mock(), prompts, flow=mock.Mock())


class TestPickers:
    def test_the_accounts_go_to_the_commands_picker(self):
        configure = part()
        answers = {}
        reply = configure._answer_picker(
            {
                'type': 'select_account',
                'accounts': [
                    {'id': '555555555555', 'name': 'prod', 'email': None},
                    {'id': '123456789012'},
                ],
            },
            answers,
        )
        assert reply == {'selection': '555555555555'}
        # As ListAccounts rows; what wasn't sent is left out.
        assert configure._prompts.choose_account.call_args[0][0] == [
            {'accountId': '555555555555', 'accountName': 'prod'},
            {'accountId': '123456789012'},
        ]
        reply = configure._answer_picker(
            {'type': 'select_role', 'roles': ['ReadOnly']}, answers
        )
        assert reply == {'selection': 'ReadOnly'}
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
            {'type': 'select_role', 'roles': ['Read Only\n']},
        ],
    )
    def test_values_aws_never_gives_are_refused(self, progress):
        # They go into ~/.aws/config, and back to the credential daemon.
        with pytest.raises(CredentialDaemonProtocolError):
            part()._answer_picker(progress, {})


class TestChosenPair:
    def test_what_the_pickers_chose(self):
        assert part()._chosen_pair(
            {}, {'account_id': '555555555555', 'role_name': 'ReadOnly'}, {}
        ) == ('555555555555', 'ReadOnly')

    def test_a_result_that_disagrees_is_refused(self):
        with pytest.raises(CredentialDaemonProtocolError):
            part()._chosen_pair(
                {'account_id': '123456789012', 'role_name': 'ReadOnly'},
                {'account_id': '555555555555', 'role_name': 'ReadOnly'},
                {},
            )

    def test_one_the_daemon_picked_without_naming_is_typed(self, capsys):
        # The credential daemon picks the only account and role itself and,
        # today, doesn't say which: they're typed, with the profile's as
        # the default.
        configure = part(typed={'SSO account ID': '555555555555'})
        pair = configure._chosen_pair({}, {}, {'sso_role_name': 'ReadOnly'})
        assert pair == ('555555555555', 'ReadOnly')
        out = capsys.readouterr().out
        assert (
            'The credential daemon chose the only AWS account available to '
            "you, but didn't say which. Enter its account ID.\n"
        ) in out
        assert (
            'The credential daemon chose the only role available to you in '
            "account 555555555555, but didn't say which. Enter its name.\n"
        ) in out

    def test_only_what_the_daemon_picked_itself_is_typed(self, capsys):
        # The only account, picked without naming it, then the role picked
        # from several: only the account is typed.
        configure = part(typed={'SSO account ID': '555555555555'})
        pair = configure._chosen_pair({}, {'role_name': 'ReadOnly'}, {})
        assert pair == ('555555555555', 'ReadOnly')
        texts = [
            c.args[1] for c in configure._prompts.get_value.call_args_list
        ]
        assert texts == ['SSO account ID']
        assert 'chose the only role' not in capsys.readouterr().out

    def test_a_typed_value_of_the_wrong_form_is_refused(self):
        configure = part(
            typed={'SSO account ID': '5555', 'SSO role name': 'ReadOnly'}
        )
        with pytest.raises(ParamValidationError) as e:
            configure._chosen_pair({}, {}, {})
        assert 'An account ID is 12 digits.' in str(e.value)

    def test_nothing_typed_and_nothing_set_is_refused(self):
        with pytest.raises(ParamValidationError):
            part()._chosen_pair({}, {}, {})
