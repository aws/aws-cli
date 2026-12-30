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
import textwrap

import pytest
from review_checks.testing import check_snippet

RULE = 'validates-models-one-record-per-case'
PATH = 'tests/functional/test_no_event_streams.py'
MARKED = '@pytest.mark.validates_models\ndef test_x(record_property):\n'


def check(src):
    return check_snippet(RULE, PATH, textwrap.dedent(src))


def check_body(body):
    return check(MARKED + textwrap.indent(textwrap.dedent(body), '    '))


def lines(violations):
    return [(v.line, v.rule_id) for v in violations]


def test_flags_the_pr_10679_loop():
    violations = check(
        """\
        @pytest.mark.validates_models
        @pytest.mark.parametrize('command_name', COMMANDS)
        def test_no_event_stream(command_name, cli_driver, record_property):
            for _, sub_name, model in _generate(cli_driver, command_name):
                record_property('aws_service', model['service_name'])
                record_property('aws_operation', model['name'])
        """
    )
    assert lines(violations) == [(5, RULE), (6, RULE)]
    assert violations[0].col == 9
    assert violations[0].message == (
        'record_property is called in a loop of a validates_models test; '
        'parametrize the test so each case records once'
    )


@pytest.mark.parametrize(
    'body',
    [
        """\
        while more():
            record_property('shape', next_shape())
        """,
        """\
        async for shape in shapes():
            record_property('shape', shape)
        """,
        """\
        [record_property('shape', s) for s in shapes]
        """,
        """\
        {s: record_property('shape', s) for s in shapes}
        """,
        """\
        for service in services:
            for op in service.ops:
                if op.bad:
                    record_property('aws_operation', op.name)
        """,
        """\
        for shape in shapes:
            if shape.bad:
                record_property('shape', shape.name)
                failures.append(shape)
        """,
        # Only a call to pytest.fail or fail, or assert False, exits.
        """\
        for shape in shapes:
            record_property('shape', shape.name)
            assert shape.ok, shape.name
        """,
        """\
        for shape in shapes:
            record_property('shape', shape.name)
            checker.fail(shape.name)
        """,
        """\
        for shape in shapes:
            def inner():
                record_property('shape', shape)
        """,
    ],
)
def test_flags_records_in_a_loop(body):
    src_lines = (MARKED + textwrap.dedent(body)).splitlines()
    violations = check_body(body)
    assert [v.rule_id for v in violations] == [RULE]
    assert "record_property('" in src_lines[violations[0].line - 1]


@pytest.mark.parametrize(
    'src',
    [
        # The decorator also counts when called or reached through ``mark``.
        """\
        @mark.validates_models
        async def test_x(record_property):
            for s in shapes:
                record_property('shape', s)
        """,
        """\
        @pytest.mark.validates_models()
        def test_x(record_property):
            for s in shapes:
                record_property('shape', s)
        """,
        # Module, class and class-level marks.
        """\
        pytestmark = [pytest.mark.validates_models]

        def test_x(record_property):
            for s in shapes:
                record_property('shape', s)
        """,
        """\
        @pytest.mark.validates_models
        class TestShapes:
            def test_x(self, record_property):
                for s in shapes:
                    record_property('shape', s)
        """,
        """\
        class TestShapes:
            pytestmark = pytest.mark.validates_models

            def test_x(self, record_property):
                for s in shapes:
                    record_property('shape', s)
        """,
    ],
)
def test_finds_marked_tests(src):
    assert len(check(src)) == 1


@pytest.mark.parametrize(
    'src',
    [
        # The parametrized fix.
        """\
        @pytest.mark.validates_models
        @pytest.mark.parametrize('op', OPS)
        def test_op(op, record_property):
            record_property('aws_service', op.service)
            record_property('aws_operation', op.name)
        """,
        # Not a validates_models test.
        """\
        @pytest.mark.slow
        def test_op(record_property):
            for op in OPS:
                record_property('aws_operation', op)
        """,
        """\
        class TestOps:
            def test_op(self, record_property):
                for op in OPS:
                    record_property('aws_operation', op)
        """,
        # Not a test function.
        """\
        pytestmark = pytest.mark.validates_models

        def _helper(record_property):
            for op in OPS:
                record_property('aws_operation', op)
        """,
        # Some other function or method named record_property.
        """\
        @pytest.mark.validates_models
        def test_op(recorder):
            for op in OPS:
                recorder.record_property('aws_operation', op)
        """,
    ],
)
def test_allows(src):
    assert check(src) == []


@pytest.mark.parametrize(
    'body',
    [
        # Recorded once, before or after the loop.
        """\
        record_property('aws_service', 's3')
        for op in ops:
            check(op)
        """,
        # Followed by raise, return, break, pytest.fail or assert False:
        # runs at most once.
        """\
        for shape in shapes:
            if shape.bad:
                record_property('shape', shape.name)
                raise AssertionError(shape.name)
        """,
        """\
        for shape in shapes:
            if shape.bad:
                record_property('shape', shape.name)
                return
        """,
        """\
        for shape in shapes:
            if shape.bad:
                record_property('shape', shape.name)
                pytest.fail(shape.name)
        """,
        """\
        for shape in shapes:
            if shape.bad:
                record_property('shape', shape.name)
                fail(shape.name)
        """,
        """\
        for shape in shapes:
            if shape.bad:
                record_property('shape', shape.name)
                assert False, shape.name
        """,
        """\
        while True:
            x = record_property('shape', pick())
            break
        """,
        # Several properties of one failure, then the exit.
        """\
        for svc, op in ops:
            if bad(op):
                record_property('aws_service', svc)
                record_property('aws_operation', op)
                raise AssertionError(op)
        """,
        # A loop's iterable and else clause run once.
        """\
        for shape in record_property('shape', 'x') or shapes:
            check(shape)
        else:
            record_property('aws_operation', 'y')
        """,
    ],
)
def test_allows_single_records(body):
    assert check_body(body) == []


def test_suppressed():
    violations = check_body(
        """\
        for shape in shapes:
            # review-check: allow validates-models-one-record-per-case
            record_property('shape', shape)
        """
    )
    assert violations == []


def test_unused_suppression_is_reported():
    violations = check_body(
        """\
        # review-check: allow validates-models-one-record-per-case
        record_property('shape', shape)
        """
    )
    assert [v.rule_id for v in violations] == ['bad-suppression']


def test_applies_only_to_tests():
    from review_checks.engine import load_rules

    rule = load_rules()[RULE]()
    assert rule.applies_to('tests/functional/botocore/test_endpoints.py')
    assert not rule.applies_to('awscli/clidriver.py')
