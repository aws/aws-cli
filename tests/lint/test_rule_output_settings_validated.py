# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from lint.testing import check_snippet, lines_of

RULE = 'output-settings-validated-before-request'
PATH = 'awscli/clidriver.py'

BAD = '''\
class CLIOperationCaller:
    def invoke(self, service_name, operation_name, parameters, parsed_globals):
        client = self._session.create_client(service_name)
        response = self._make_client_call(
            client, operation_name, parameters, parsed_globals
        )
        self._display_response(operation_name, response, parsed_globals)
        return 0

    def _display_response(self, command_name, response, parsed_globals):
        formatter = get_formatter(parsed_globals.output, parsed_globals)
        formatter(command_name, response)
'''

GOOD_DIRECT = '''\
class CLIOperationCaller:
    def invoke(self, service_name, operation_name, parameters, parsed_globals):
        formatter = get_formatter(parsed_globals.output, parsed_globals)
        response = self._make_client_call(
            client, operation_name, parameters, parsed_globals
        )
        formatter(operation_name, response)
'''

GOOD_HELPER = '''\
class CLIOperationCaller:
    def invoke(self, service_name, operation_name, parameters, parsed_globals):
        formatter = self._formatter_for(parsed_globals)
        response = self._make_client_call(
            client, operation_name, parameters, parsed_globals
        )
        formatter(operation_name, response)

    def _formatter_for(self, parsed_globals):
        return self._resolve(parsed_globals)

    def _resolve(self, parsed_globals):
        return get_formatter(parsed_globals.output, parsed_globals)
'''


def test_formatter_resolved_after_request_is_flagged():
    vs = check_snippet(RULE, PATH, BAD)
    assert lines_of(vs) == [4]


def test_formatter_resolved_first():
    assert check_snippet(RULE, PATH, GOOD_DIRECT) == []
    assert check_snippet(RULE, PATH, GOOD_HELPER) == []


def test_other_classes_are_ignored():
    src = BAD.replace('CLIOperationCaller', 'OtherCaller')
    assert check_snippet(RULE, PATH, src) == []


def test_unfixed_base_is_not_blocking_but_regression_is():
    unrelated = BAD + '\n\nX = 1\n'
    vs = check_snippet(
        RULE,
        PATH,
        unrelated,
        mode='diff',
        status='M',
        added_lines={13, 14, 15},
        base_source=BAD,
    )
    assert vs == []
    vs = check_snippet(
        RULE,
        PATH,
        BAD,
        mode='diff',
        status='M',
        added_lines={4},
        base_source=GOOD_DIRECT,
    )
    assert lines_of(vs) == [4]
