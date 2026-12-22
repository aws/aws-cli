# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet, lines_of

RULE = 'error-code-via-get-parsed-error-code'

# Before PR 11193 (awscli/botocore/client.py).
PR_11193_BEFORE = '''\
class AuthErrorInvalidationHandler:
    def invalidate_on_auth_error(
        self, parsed_response, context, response_dict, **kwargs
    ):
        error_code = (parsed_response or {}).get('Error', {}).get('Code')
        if error_code not in INVALID_CREDENTIAL_ERROR_CODES:
            return
'''

# Before PR 10745 (awscli/customizations/s3/results.py).
PR_10745_BEFORE = '''\
class DoneResultSubscriber(BaseResultSubscriber):
    def _is_existing_object_skipped(self, future, exception):
        return (
            hasattr(exception, 'response')
            and exception.response.get('Error', {}).get('Code')
            == 'PreconditionFailed'
            and 'IfNoneMatch' in future.meta.call_args.extra_args
        )
'''


def test_flags_the_pr_11193_code():
    vs = check_snippet(
        RULE, 'awscli/botocore/client.py', PR_11193_BEFORE, dedent=False
    )
    assert lines_of(vs) == [5]
    assert vs[0].message == (
        "`(parsed_response or {}).get('Error', {}).get(...)` assumes "
        '`Error` is a dict'
    )


def test_flags_the_pr_10745_code():
    vs = check_snippet(
        RULE,
        'awscli/customizations/s3/results.py',
        PR_10745_BEFORE,
        dedent=False,
    )
    assert lines_of(vs) == [5]


def test_function_receiving_an_arbitrary_exception_is_not_exempt():
    vs = check_snippet(
        RULE,
        'awscli/customizations/x.py',
        '''\
        def _is_throttle(error):
            return error.response.get('Error', {}).get('Code') == 'Throttling'
        ''',
    )
    assert lines_of(vs) == [2]


@pytest.mark.parametrize(
    'src',
    [
        # The fix.
        '''\
        def _is_throttle(error):
            code = get_parsed_error_code(getattr(error, 'response', None))
            return code == 'Throttling'
        ''',
        # ClientError.response['Error'] is always a parser-built dict.
        '''\
        def f():
            try:
                call()
            except ClientError as e:
                return e.response.get('Error', {}).get('Code')
        ''',
        '''\
        def f():
            try:
                call()
            except (botocore.exceptions.ClientError, OSError) as e:
                return e.response.get('Error', {}).get('Code')
        ''',
        '''\
        def f(error):
            if not isinstance(error, ClientError):
                return None
            return error.response.get('Error', {}).get('Code')
        ''',
        # Error-path parse.
        '''\
        def f(http, parsed):
            if http.status_code >= 300:
                return parsed.get('Error', {}).get('Code')
        ''',
        # Already checks the shape.
        '''\
        def f(parsed):
            error = parsed.get('Error', {}).get('Code')
            if not isinstance(parsed, dict):
                return None
            return error
        ''',
        # Not the chained form.
        "x = response.get('Error', {})\n",
        "x = response.get('Errors', {}).get('Code')\n",
        "x = response.get('Error', {'Code': 'x'}).get('Code')\n",
    ],
)
def test_good(src):
    assert check_snippet(RULE, 'awscli/customizations/x.py', src) == []


def test_except_exception_is_not_exempt():
    vs = check_snippet(
        RULE,
        'awscli/customizations/x.py',
        '''\
        def f():
            try:
                call()
            except Exception as e:
                return e.response.get('Error', {}).get('Code')
        ''',
    )
    assert lines_of(vs) == [5]


def test_get_parsed_error_code_itself_is_exempt():
    src = '''\
        def get_parsed_error_code(parsed_response):
            return (parsed_response or {}).get('Error', {}).get('Code')
        '''
    assert check_snippet(RULE, 'awscli/botocore/utils.py', src) == []


def test_diff_only():
    src = '''\
        def a(r):
            return r.get('Error', {}).get('Code')

        def b(r):
            return r.get('Error', {}).get('Code')
        '''
    vs = check_snippet(
        RULE,
        'awscli/botocore/x.py',
        src,
        mode='diff',
        status='M',
        added_lines={5},
    )
    assert lines_of(vs) == [5]
