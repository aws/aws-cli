# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet, lines_of

RULE = 'validates-models-one-record-per-case'
PATH = 'tests/functional/test_no_event_streams.py'

# The test as PR 10679 first proposed it.
PR_10679 = '''\
@pytest.mark.validates_models
@pytest.mark.parametrize(
    'command_name',
    tuple(create_clidriver().create_help_command().command_table),
)
def test_no_event_stream_unless_allowed(
    command_name, cli_driver, record_property
):
    disallowed = []
    for _, sub_name, model in _generate_command_tests(
        cli_driver, command_name
    ):
        full_command = f'{command_name} {sub_name}'
        record_property('aws_service', model['service_name'])
        record_property('aws_operation', model['name'])
'''


def test_flags_the_pr_10679_loop():
    vs = check_snippet(RULE, PATH, PR_10679, dedent=False)
    assert lines_of(vs) == [14, 15]
    assert vs[0].message == (
        'record_property inside a for loop of a validates_models test'
    )


@pytest.mark.parametrize(
    'body',
    [
        '''\
            while more():
                record_property('shape', next_shape())
        ''',
        '''\
            [record_property('shape', s) for s in shapes]
        ''',
        '''\
            check = lambda s: record_property('shape', s)
        ''',
        '''\
            def inner(s):
                record_property('shape', s)
        ''',
        '''\
            for s in shapes:
                _validate(s, record_property)
        ''',
        '''\
            record_property('aws_service', a)
            record_property('aws_service', b)
        ''',
    ],
)
def test_bad(body):
    src = (
        '@pytest.mark.validates_models\n'
        'def test_x(record_property):\n' + body
    )
    vs = check_snippet(RULE, PATH, src)
    assert len(vs) == 1, vs


def test_helper_that_records_in_a_loop():
    src = '''\
        def _check_shapes(shapes, record):
            for shape in shapes:
                record('shape', shape.name)


        @pytest.mark.validates_models
        def test_x(record_property):
            _check_shapes(SHAPES, record_property)
        '''
    vs = check_snippet(RULE, PATH, src)
    assert lines_of(vs) == [3]
    assert '_check_shapes records `record`' in vs[0].message


@pytest.mark.parametrize(
    'src',
    [
        # The parametrized fix.
        '''\
        @pytest.mark.validates_models
        @pytest.mark.parametrize('op', OPS)
        def test_op(op, record_property):
            record_property('aws_operation', op)
        ''',
        # Not a validates_models test.
        '''\
        def test_op(record_property):
            for op in OPS:
                record_property('aws_operation', op)
        ''',
        # A record directly followed by raise is single-shot
        # (test_paginator_config.py _validate_new_numeric_keys).
        '''\
        def _validate(keys, record_property):
            for key in keys:
                if bad(key):
                    record_property('shape', key)
                    raise AssertionError(key)


        @pytest.mark.validates_models
        def test_x(record_property):
            record_property('aws_service', 's3')
            _validate(KEYS, record_property)
        ''',
        '''\
        @pytest.mark.validates_models
        def test_x(record_property):
            for shape in shapes:
                if bad(shape):
                    record_property('shape', shape)
                    break
        ''',
    ],
)
def test_good(src):
    assert check_snippet(RULE, PATH, src) == []


@pytest.mark.parametrize(
    'prefix, indent',
    [
        ('pytestmark = [pytest.mark.validates_models]\n\n', ''),
        ('@pytest.mark.validates_models\nclass TestModels:\n', '    '),
    ],
)
def test_module_and_class_marks(prefix, indent):
    body = (
        f'{indent}def test_x(self, record_property):\n'
        f'{indent}    for op in OPS:\n'
        f"{indent}        record_property('aws_operation', op)\n"
    )
    vs = check_snippet(RULE, PATH, prefix + body, dedent=False)
    assert len(vs) == 1


def test_scope_is_functional_tests():
    with pytest.raises(AssertionError):
        check_snippet(RULE, 'tests/unit/test_x.py', 'x = 1\n')
