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
from review_checks.rules.examples_no_doubled_words import (
    ExamplesNoDoubledWords,
)
from review_checks.testing import check_snippet

RULE = ExamplesNoDoubledWords
EXAMPLE = 'awscli/examples/logs/put-metric-filter.rst'
TOPIC = 'awscli/topics/s3-config.rst'


def found(text, path=EXAMPLE):
    return [
        (v.rule_id, v.line, v.col) for v in check_snippet(RULE, path, text)
    ]


@pytest.mark.parametrize(
    'text, col',
    [
        ('The example creates a a metric filter.\n', 21),
        ('It ends with a filter filter.\n', 16),
        ('Then a list list: one.\n', 8),
        ('The example returns returns a list.\n', 13),
        ('Use it to  to perform tasks.\n', 8),
        ('To view an AWS KMS KMS key, run it.\n', 16),
        ('Read The the guide.\n', 6),
        ('Start ``code`` then then end.\n', 16),
        ('Not\ttab\ttab separated.\n', 5),
    ],
)
def test_flags_doubled_word(text, col):
    assert found(text) == [(RULE.id, 1, col)]


def test_flags_in_topic_and_reports_each_line():
    text = 'Title\n=====\n\nSee the the docs.\n\nIt is is here.\n'
    assert found(text, TOPIC) == [(RULE.id, 4, 5), (RULE.id, 6, 4)]


def test_message_names_the_word():
    (v,) = check_snippet(RULE, EXAMPLE, 'It has a a typo.\n')
    assert "'a a'" in v.message
    assert "keep one 'a'" in v.message


@pytest.mark.parametrize(
    'text',
    [
        # Correct English repeats.
        'He said that that was fine.\n',
        'They had had enough.\n',
        # Different words, punctuation and line breaks in between.
        'The example lists the theme.\n',
        'Use it, it works.\n',
        'Ends with the\nthe next line.\n',
        # Numbers, identifiers, options, paths and URLs.
        'Ports 80 80 are open.\n',
        'Set my_value my_value here.\n',
        'Use --foo foo and a-b b.\n',
        'Under path/to to the file and key=value value.\n',
        'Call foo foo.bar or the the:x here.\n',
        'See https://example.com/a a link.\n',
        # Inline markup is not prose.
        'The ``foo foo`` value.\n',
        'The ``name`` name value.\n',
        'See `guide guide <https://example.com>`__ for details.\n',
        'See `guide <https://example.com/x>`__ guide.\n',
        'Use :ref:`table table` here.\n',
        'Unclosed ``literal literal\n',
    ],
)
def test_allows(text):
    assert found(text) == []


def test_skips_literal_blocks():
    text = (
        'The following example runs a command::\n'
        '\n'
        '    aws logs put-metric-filter --name name name\n'
        '\n'
        '        nested nested\n'
        '\n'
        'Output::\n'
        '\n'
        '    {"Key": "None None"}\n'
        '\n'
        'Back in prose prose.\n'
    )
    assert found(text) == [(RULE.id, 11, 9)]


def test_skips_directive_and_comment_bodies():
    text = (
        '.. code-block:: sh\n'
        '\n'
        '    echo echo hi\n'
        '\n'
        '.. a comment comment\n'
        '   that continues continues\n'
        '\n'
        '* A list item that\n'
        '  continues and and is prose.\n'
    )
    assert found(text, TOPIC) == [(RULE.id, 9, 13)]


def test_out_of_scope_paths():
    rule = RULE()
    assert not rule.applies_to('awscli/customizations/s3/README.rst')
    assert not rule.applies_to('awscli/examples/logs/put-metric-filter.txt')
    assert rule.applies_to('awscli/examples/s3/_concepts.rst')


def test_suppressed_on_next_line():
    text = (
        '.. review-check: allow examples-no-doubled-words\n'
        'The service returns "No No" for this case.\n'
    )
    assert found(text) == []


def test_unused_suppression_is_reported():
    text = (
        '.. review-check: allow examples-no-doubled-words\n'
        'Nothing doubled here.\n'
    )
    assert found(text) == [('bad-suppression', 1, 1)]
