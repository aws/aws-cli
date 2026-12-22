# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from adequacy.classify import (
    BROKEN,
    FAIL_TO_PASS,
    HEAD_ONLY,
    NOT_COLLECTED,
    NOT_RUNNABLE,
    PASS_TO_PASS,
    SKIPPED,
    ResultRow,
    SourceIndex,
    classify,
    decide,
    missing_on_base,
)
from adequacy.runner import RunResult, clean_env
from adequacy.selection import Selected

PATH = 'tests/unit/test_x.py'


@pytest.fixture
def index(tmp_path):
    pkg = tmp_path / 'awscli'
    (pkg / 'sub').mkdir(parents=True)
    (pkg / '__init__.py').write_text('def existing_name(): pass\n')
    (pkg / 'sub' / '__init__.py').write_text('')
    return SourceIndex(str(tmp_path))


def outcome(status, exc_type='', message=''):
    return {
        'status': status,
        'exc_type': exc_type,
        'message': message,
        'longrepr': '',
    }


def run(label, outcomes, collection_errors=None):
    result = RunResult(label, '/tree')
    for name, rec in outcomes.items():
        nodeid = f'{PATH}::{name}'
        result.selected[nodeid] = [(PATH, name.split('[')[0])]
        if rec is not None:
            result.outcomes[nodeid] = rec
    result.collection_errors = collection_errors or {}
    return result


def selected(*names):
    return [Selected(PATH, n, 'new', 1) for n in names]


def by_name(results):
    return {r.nodeid.split('::', 1)[1]: r.classification for r in results}


@pytest.mark.parametrize(
    'exc_type,message,expected',
    [
        ('ImportError', "cannot import name 'brand_new' from 'awscli'", True),
        ('ImportError', "cannot import name 'existing_name'", True),
        ('ImportError', 'something odd', True),
        ('ModuleNotFoundError', "No module named 'awscli.newmod'", True),
        ('ModuleNotFoundError', "No module named 'awscli.sub'", False),
        ('AttributeError', "module 'awscli' has no attribute 'nope'", True),
        ('AttributeError', "'Foo' object has no attribute 'new_meth'", True),
        ('AttributeError', "object has no attribute 'existing_name'", False),
        (
            'AttributeError',
            "module 'awscli.sub' has no attribute 'existing_name'",
            True,
        ),
        (
            'AttributeError',
            "<module 'awscli'> does not have the attribute 'gone'",
            True,
        ),
        ('TypeError', "f() got an unexpected keyword argument 'flag'", True),
        ('TypeError', "f() got an unexpected keyword argument 'a'", True),
        ('TypeError', 'unsupported operand', False),
        ('AssertionError', "has no attribute 'nope'", False),
        ('Failed', "fixture 'newfix' not found", True),
    ],
)
def test_missing_on_base(index, exc_type, message, expected):
    assert bool(missing_on_base(exc_type, message, index)) is expected


def test_classifications(index):
    head = run(
        'head',
        {
            'test_f2p': outcome('passed'),
            'test_p2p': outcome('passed'),
            'test_new_api': outcome('passed'),
            'test_absent': outcome('passed'),
            'test_broken': outcome('failed', 'AssertionError', 'boom'),
            'test_skip': outcome('skipped'),
            'test_base_skip': outcome('passed'),
        },
    )
    base = run(
        'base',
        {
            'test_f2p': outcome('failed', 'AssertionError', 'x != y'),
            'test_p2p': outcome('passed'),
            'test_new_api': outcome(
                'failed', 'ImportError', "cannot import name 'shiny'"
            ),
            'test_absent': None,
            'test_broken': outcome('failed', 'AssertionError', 'boom'),
            'test_skip': outcome('passed'),
            'test_base_skip': outcome('skipped'),
        },
    )
    names = [
        'test_f2p',
        'test_p2p',
        'test_new_api',
        'test_absent',
        'test_broken',
        'test_skip',
        'test_base_skip',
        'test_mixin_only',
    ]
    results = classify(selected(*names), head, base, index)
    assert by_name(results) == {
        'test_f2p': FAIL_TO_PASS,
        'test_p2p': PASS_TO_PASS,
        'test_new_api': NOT_RUNNABLE,
        'test_absent': NOT_RUNNABLE,
        'test_broken': BROKEN,
        'test_skip': SKIPPED,
        'test_base_skip': NOT_RUNNABLE,
        'test_mixin_only': NOT_COLLECTED,
    }


def test_parametrized_cases_are_classified_individually(index):
    head = run(
        'head',
        {'test_p[1]': outcome('passed'), 'test_p[2]': outcome('passed')},
    )
    base = run(
        'base',
        {
            'test_p[1]': outcome('passed'),
            'test_p[2]': outcome('failed', 'AssertionError'),
        },
    )
    results = classify(selected('test_p'), head, base, index)
    assert by_name(results) == {
        'test_p[1]': PASS_TO_PASS,
        'test_p[2]': FAIL_TO_PASS,
    }


def test_base_collection_error_means_not_runnable(index):
    head = run('head', {'test_a': outcome('passed')})
    base = run(
        'base',
        {'test_a': None},
        {PATH: {'exc_type': 'ImportError', 'message': 'no', 'longrepr': ''}},
    )
    [result] = classify(selected('test_a'), head, base, index)
    assert result.classification == NOT_RUNNABLE
    assert 'does not import on base' in result.detail


def test_head_collection_error_is_broken(index):
    head = run(
        'head',
        {},
        {PATH: {'exc_type': 'SyntaxError', 'message': 'bad', 'longrepr': ''}},
    )
    [result] = classify(selected('test_a'), head, None, index)
    assert result.classification == BROKEN


def test_without_base_run_passing_tests_are_head_only(index):
    head = run('head', {'test_a': outcome('passed')})
    [result] = classify(selected('test_a'), head, None, index)
    assert result.classification == HEAD_ONLY


def results_of(*classes):
    return [
        ResultRow(f'{PATH}::t{i}', PATH, f't{i}', 'new', c)
        for i, c in enumerate(classes)
    ]


@pytest.mark.parametrize(
    'classes,source,notes,ok',
    [
        ((FAIL_TO_PASS, PASS_TO_PASS), ['awscli/a.py'], [], True),
        ((PASS_TO_PASS,), ['awscli/a.py'], [], False),
        ((PASS_TO_PASS, NOT_RUNNABLE), ['awscli/a.py'], [], True),
        ((NOT_RUNNABLE,), ['awscli/a.py'], [], True),
        ((FAIL_TO_PASS, BROKEN), ['awscli/a.py'], [], False),
        ((PASS_TO_PASS,), [], [], True),
        ((HEAD_ONLY, BROKEN), [], [], False),
        ((), ['awscli/a.py'], [], True),
        ((SKIPPED, NOT_COLLECTED), ['awscli/a.py'], [], True),
        ((), [], ['tests/unit/test_x.py: syntax error on head (x)'], False),
    ],
)
def test_decide(classes, source, notes, ok):
    assert decide(results_of(*classes), source, notes).ok is ok


def test_pass_to_pass_only_verdict_explains_the_fix():
    verdict = decide(results_of(PASS_TO_PASS), ['awscli/a.py'], [])
    assert 'pass on base' in verdict.summary
    assert any('fails without your source change' in h for h in verdict.hints)


def test_clean_env_drops_leaky_variables(monkeypatch):
    monkeypatch.setenv('AWS_REGION', 'us-west-2')
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')
    monkeypatch.setenv('PYTEST_ADDOPTS', '-x')
    monkeypatch.setenv('TESTS_REMOVE_REPO_ROOT_FROM_PATH', '1')
    monkeypatch.setenv('PYTHONPATH', '/elsewhere')
    env = clean_env('/tmp/home', '/tree')
    assert not [k for k in env if k.startswith(('AWS_', 'PYTEST_'))]
    assert 'TESTS_REMOVE_REPO_ROOT_FROM_PATH' not in env
    assert env['PYTHONPATH'] == '/tree'
    assert env['HOME'] == '/tmp/home'


def test_base_conftest_error_explains_absent_tests(index):
    head = run('head', {'test_a': outcome('passed')})
    base = run(
        'base',
        {'test_a': None},
        {
            'tests/unit/conftest.py': {
                'exc_type': 'ImportError',
                'message': "cannot import name 'x'",
                'longrepr': '',
            },
            'tests/functional/test_other.py': {
                'exc_type': 'ImportError',
                'message': 'unrelated',
                'longrepr': '',
            },
        },
    )
    [result] = classify(selected('test_a'), head, base, index)
    assert result.classification == NOT_RUNNABLE
    assert "cannot import name 'x'" in result.detail
