# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from lint.testing import check_snippet, lines_of

RULE = 'examples-style-extend-test-examples'
PATH = 'awscli/examples/organizations/accept-handshake.rst'

GOOD = '''\
**Example 1: To accept a handshake**

The following ``accept-handshake`` example accepts a handshake. ::

    aws organizations accept-handshake \\
        --handshake-id h-examplehandshakeid111 \\
        --master-user-password file://password.txt

Output::

    {
        "Handshake": {}
    }

For more information, see `Handshakes <https://docs.aws.amazon.com/organizations/latest/userguide/orgs_handshakes.html>`__ in the *AWS Organizations User Guide*.

**Example 2: To accept another handshake**

The following ``accept-handshake`` example accepts another handshake. ::

    aws organizations accept-handshake --handshake-id h-2

This command produces no output.

For more information, see `Handshake <https://docs.aws.amazon.com/organizations/latest/APIReference/API_Handshake.html>`__ in the *AWS Organizations API Reference*.
'''


def check(text, **kwargs):
    return check_snippet(RULE, PATH, text, dedent=False, **kwargs)


def test_good_example_is_clean():
    assert check(GOOD) == []


def test_pr_9452_repeated_title_and_for_more_information():
    text = (
        '**Example 2: To enable a baseline**\n'
        '\n'
        'For more information, see `B <https://x/userguide/b.html>`__.\n'
        '\n'
        'For more information, see `B <https://x/userguide/b.html>`__.\n'
        '\n'
        '**Example 2: To enable a baseline**\n'
    )
    vs = check(text)
    assert lines_of(vs) == [5, 7]


def test_pr_10417_api_reference_called_user_guide():
    text = (
        'For more information, see `ControlMapping <https://docs.aws.amazon'
        '.com/controlcatalog/latest/APIReference/API_ControlMapping.html>`__'
        ' in the *AWS Control Catalog User Guide*.\n'
    )
    vs = check(text)
    assert lines_of(vs) == [1]
    assert 'API Reference' in vs[0].message


def test_user_guide_called_api_reference():
    text = (
        'See `X <https://docs.aws.amazon.com/vpc/latest/userguide/x.html>`__'
        ' in the *Amazon EC2 API Reference*.\n'
    )
    assert lines_of(check(text)) == [1]


def test_pr_10643_inline_password_and_passcode_warning():
    text = (
        'The following example. ::\n'
        '\n'
        '    aws rds create-tenant-database \\\n'
        '        --master-user-password My-Secret-1 \\\n'
        '        --one-time-passcode a1b2c3 \\\n'
        '        --password-length 12\n'
    )
    vs = check(text)
    assert lines_of(vs) == [4, 5]
    assert vs[0].severity == 'error'
    assert vs[1].severity == 'warning'


def test_pr_10266_backslash_then_text_and_double_space():
    text = (
        'The following example. ::\n'
        '\n'
        '    aws sagemaker create-x \\\n'
        '        --role-arn role \\        --input-data-config x  \\\n'
        '        --y z\n'
    )
    vs = check(text)
    assert lines_of(vs) == [4, 4]


def test_pr_11085_text_after_output_new_files_only():
    text = (
        'The following example. ::\n'
        '\n'
        '    aws organizations resend-one-time-passcode --id h-1\n'
        '\n'
        'Output::\n'
        '\n'
        '    {\n'
        '        "PasscodesRemaining": 2\n'
        '    }\n'
        '\n'
        'The output shows that you can request two more passcodes.\n'
    )
    assert lines_of(check(text, mode='diff', status='A')) == [11]
    # Legacy files (and --all) are not held to this.
    assert check(text) == []
    assert check(text, mode='diff', status='M', added_lines={11}) == []


def test_diff_mode_scopes_to_added_lines():
    text = 'Run. ::\n\n    aws s3 ls  \\\n        --x y\n'
    assert check(text, mode='diff', status='M', added_lines={4}) == []
    assert lines_of(check(text, mode='diff', status='M', added_lines={3})) == [
        3
    ]
