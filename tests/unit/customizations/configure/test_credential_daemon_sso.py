# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from botocore.exceptions import CredentialDaemonProtocolError

from awscli.customizations.configure.credential_daemon_sso import (
    ConfigurePrompts,
    CredentialDaemonConfigureSSO,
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
        # As ListAccounts rows; what wasn't sent is left out.
        assert configure._prompts.choose_account.call_args[0][0] == [
            {'accountId': '555555555555', 'accountName': 'prod'},
            {'accountId': '123456789012'},
        ]
        reply = configure._answer_step(
            {'type': 'select_role', 'roles': ['ReadOnly']}, answers, {}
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
            part()._answer_step(progress, {}, {})


class TestSignedInPair:
    def test_what_the_pickers_chose(self, capsys):
        pair = {'account_id': '555555555555', 'role_name': 'ReadOnly'}
        assert part()._signed_in_pair(pair, dict(pair)) == (
            '555555555555',
            'ReadOnly',
        )
        assert capsys.readouterr().out == ''

    def test_a_result_that_disagrees_is_refused(self):
        with pytest.raises(CredentialDaemonProtocolError):
            part()._signed_in_pair(
                {'account_id': '123456789012', 'role_name': 'ReadOnly'},
                {'account_id': '555555555555', 'role_name': 'ReadOnly'},
            )

    def test_one_the_daemon_picked_itself_is_shown_as_for_files(self, capsys):
        # The only account, then the role picked from several.
        configure = part()
        pair = configure._signed_in_pair(
            {'account_id': '555555555555', 'role_name': 'ReadOnly'},
            {'role_name': 'ReadOnly'},
        )
        assert pair == ('555555555555', 'ReadOnly')
        configure._prompts.get_value.assert_not_called()
        assert capsys.readouterr().out == (
            'The only AWS account available to you is: 555555555555\n'
            'Using the account ID 555555555555\n'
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
