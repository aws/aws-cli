# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
import pytest
from review_checks.rules.examples_style import ExamplesStyle
from review_checks.testing import check_snippet

PATH = 'awscli/examples/sqs/receive-message.rst'
FMI = (
    'For more information, see `Receiving messages '
    '<https://docs.aws.amazon.com/sqs/receive.html>`__ in the *Guide*.'
)


def check(text, path=PATH):
    return [
        (v.rule_id, v.line, v.col)
        for v in check_snippet(ExamplesStyle, path, text)
    ]


def example(title, command, fmi=FMI):
    return (
        f'{title}\n'
        '\n'
        'The following ``receive-message`` example receives a message. ::\n'
        '\n'
        f'{command}'
        '\n'
        'This command produces no output.\n'
        '\n'
        f'{fmi}\n'
    )


COMMAND = '    aws sqs receive-message \\\n        --queue-url url\n'


def test_clean_example():
    assert check(example('**To receive a message**', COMMAND)) == []


def test_scope_is_examples_rst_only():
    rule = ExamplesStyle()
    assert rule.applies_to('awscli/examples/s3/cp.rst')
    assert rule.applies_to('awscli/examples/ec2/wait/instance-running.rst')
    assert not rule.applies_to('doc/source/index.rst')
    assert not rule.applies_to('awscli/examples/s3/cp.txt')


# Repeated titles.


def test_repeated_title_is_flagged():
    first = example('**Example 1: To receive**', COMMAND)
    second = example('**Example 2: To receive more**', COMMAND)
    # PR 9452: the second example was pasted twice.
    text = first + '\n' + second + '\n' + second
    assert check(text) == [('examples-style', 23, 1)]


def test_distinct_titles_are_allowed():
    text = (
        example('**Example 1: To receive (Linux)**', COMMAND)
        + '\n'
        + example('**Example 2: To receive (Windows)**', COMMAND)
    )
    assert check(text) == []


def test_bold_text_inside_a_paragraph_is_not_a_title():
    text = example('**To receive**', COMMAND) + '\n**Note**\nmore text\n'
    text += '\n**Note**\nmore text\n'
    assert check(text) == []


def test_bold_line_in_literal_block_is_not_a_title():
    command = '    aws sqs receive-message \\\n        --queue-url url\n'
    text = (
        '**To receive**\n\nThe following example. ::\n\n'
        + command
        + '\nOutput::\n\n    **To receive**\n'
    )
    assert check(text) == []


# Repeated "For more information" lines.


def test_repeated_fmi_in_one_example_is_flagged():
    text = example('**To receive**', COMMAND) + '\n' + FMI + '\n'
    assert check(text) == [('examples-style', 12, 1)]


def test_repeated_multiline_fmi_is_flagged():
    fmi = 'For more information, see `Receiving\nmessages <url>`__.'
    text = example('**To receive**', COMMAND, fmi=fmi) + '\n' + fmi + '\n'
    assert check(text) == [('examples-style', 13, 1)]


def test_same_fmi_in_each_example_is_allowed():
    text = (
        example('**Example 1: To receive**', COMMAND)
        + '\n'
        + example('**Example 2: To receive more**', COMMAND)
    )
    assert check(text) == []


def test_same_fmi_after_each_command_is_allowed():
    text = (
        example('**To receive**', COMMAND)
        + '\nThen run this. ::\n\n'
        + COMMAND
        + '\n'
        + FMI
        + '\n'
    )
    assert check(text) == []


def test_different_fmi_lines_are_allowed():
    other = FMI.replace('*Guide*', '*Other Guide*')
    text = example('**To receive**', COMMAND) + '\n' + other + '\n'
    assert check(text) == []


# Text after a continuation backslash.


def test_text_after_backslash_is_flagged():
    # PR 10266: two lines were joined, leaving "\" mid-line.
    command = (
        '    aws comprehend create-document-classifier \\\n'
        '        --data-access-role-arn arn \\        --input-data-config '
        'S3Uri=s3://bucket/ \\\n'
        '        --language-code en\n'
    )
    assert check(example('**To create**', command)) == [
        ('examples-style', 6, 36)
    ]


def test_tab_after_backslash_is_flagged():
    command = '    aws sqs receive-message \\\t--queue-url url\n'
    assert check(example('**To receive**', command)) == [
        ('examples-style', 5, 29)
    ]


@pytest.mark.parametrize(
    'line',
    [
        # Trailing whitespace after the backslash is not text.
        '        --queue-url url \\  ',
        # Backslashes inside quotes are part of a value.
        '        --query "Messages[?Body==\'a\\ b\']" \\',
        '        --message-body \'C:\\ dir\' \\',
        '        --message-body "say \\"hi\\" there" \\',
        # An escaped backslash is not a continuation.
        '        --message-body a\\\\ b \\',
    ],
)
def test_backslashes_that_are_not_continuations_are_allowed(line):
    command = f'    aws sqs receive-message \\\n{line}\n        --x y\n'
    assert check(example('**To receive**', command)) == []


def test_output_blocks_are_not_checked():
    text = example('**To receive**', COMMAND).replace(
        'This command produces no output.',
        'Output::\n\n    C:\\ temp \\ files',
    )
    assert check(text) == []


@pytest.mark.parametrize('marker', ['^', '`'])
def test_windows_continuations_are_not_checked(marker):
    command = (
        f'    aws sqs receive-message {marker}\n'
        '        --queue-url C:\\ x\n'
    )
    assert check(example('**To receive (Windows)**', command)) == []


# Suppressions.


def test_suppressed_with_rst_comment():
    text = (
        example('**To receive**', COMMAND)
        + '\n.. review-check: allow examples-style\n'
        + '\n'
        + FMI
        + '\n'
    )
    assert check(text) == []


def test_unused_suppression_is_reported():
    text = example('**To receive**', COMMAND) + (
        '\n.. review-check: allow examples-style\n'
    )
    assert check(text) == [('bad-suppression', 12, 1)]
