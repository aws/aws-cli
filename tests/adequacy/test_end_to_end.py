# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Run the whole check on small synthetic repositories."""

import json
import os

from adequacy import cli, gitutil

FIXED_CALC = '''
def add(a, b):
    return a + b


def neg(a):
    return -a
'''


def fix_add(repo):
    repo.write('awscli/calc.py', FIXED_CALC)


def add_test(repo, body):
    with open(os.path.join(repo.root, 'tests/unit/test_calc.py'), 'a') as f:
        f.write('\n\n' + body.strip() + '\n')


def run_json(repo, capsys, *args):
    code, out = repo.check(
        '--base', 'main', '--format', 'json', *args, capsys=capsys
    )
    return code, json.loads(out)


def classes(report):
    return {
        t['nodeid'].split('::')[-1]: t['classification']
        for t in report['tests']
    }


def no_worktrees_left(repo):
    listing = gitutil.git(repo.root, 'worktree', 'list', '--porcelain')
    return listing.count('worktree ') == 1


def test_bugfix_with_failing_test_passes(repo, capsys):
    fix_add(repo)
    add_test(repo, 'def test_add_large():\n    assert add(200, 1) == 201')
    head = repo.commit('fix')
    code, report = run_json(repo, capsys, '--head', head)
    assert code == 0
    assert report['verdict'] == 'pass'
    assert classes(report) == {'test_add_large': 'fail-to-pass'}
    assert no_worktrees_left(repo)


def test_working_tree_mode_includes_untracked_tests(repo, capsys):
    fix_add(repo)
    repo.write(
        'tests/unit/test_more.py',
        'from awscli.calc import add\n\n\n'
        'def test_add_large():\n    assert add(101, 0) == 101\n',
    )
    code, report = run_json(repo, capsys)
    assert code == 0
    assert classes(report) == {'test_add_large': 'fail-to-pass'}
    assert report['head_ref'] == 'working tree'


def test_tests_that_pass_on_base_fail_the_check(repo, capsys):
    fix_add(repo)
    add_test(repo, 'def test_add_more():\n    assert add(2, 2) == 4')
    code, report = run_json(repo, capsys, '--head', repo.commit('fix'))
    assert code == 1
    assert classes(report) == {'test_add_more': 'pass-to-pass'}
    assert report['verdict'] == 'fail'


def test_new_feature_tests_are_not_runnable_not_failures(repo, capsys):
    repo.write(
        'awscli/calc.py',
        FIXED_CALC + '\n\ndef mul(a, b):\n' '    return a * b\n',
    )
    repo.write(
        'tests/unit/test_mul.py',
        'from awscli.calc import mul\n\n\n'
        'def test_mul():\n    assert mul(2, 3) == 6\n',
    )
    add_test(
        repo,
        'def test_mul_lazy():\n'
        '    from awscli import calc\n'
        '    assert calc.mul(1, 1) == 1',
    )
    code, report = run_json(repo, capsys, '--head', repo.commit('feature'))
    assert code == 0
    assert classes(report) == {
        'test_mul': 'not-runnable',
        'test_mul_lazy': 'not-runnable',
    }


def test_test_failing_on_head_fails_the_check(repo, capsys):
    fix_add(repo)
    add_test(repo, 'def test_wrong():\n    assert add(1, 1) == 3')
    code, report = run_json(repo, capsys, '--head', repo.commit('broken'))
    assert code == 1
    assert classes(report) == {'test_wrong': 'broken-on-head'}


def test_modified_test_and_parametrize_ids(repo, capsys):
    fix_add(repo)
    repo.write(
        'tests/unit/test_calc.py',
        '''
        import pytest

        from awscli.calc import add, neg


        @pytest.mark.parametrize('a,want', [(1, 3), (150, 152)])
        def test_add_small(a, want):
            assert add(a, 2) == want


        def test_neg():
            assert neg(1) == -1
        ''',
    )
    code, report = run_json(repo, capsys, '--head', repo.commit('fix'))
    assert code == 0
    assert classes(report) == {
        'test_add_small[1-3]': 'pass-to-pass',
        'test_add_small[150-152]': 'fail-to-pass',
    }


def test_test_only_change_does_not_run_base(repo, capsys):
    add_test(repo, 'def test_neg_zero():\n    assert neg(0) == 0')
    code, report = run_json(repo, capsys, '--head', repo.commit('tests'))
    assert code == 0
    assert classes(report) == {'test_neg_zero': 'passes-on-head'}
    assert [r['label'] for r in report['runs']] == ['head']


def test_source_change_without_tests_is_informational(repo, capsys):
    fix_add(repo)
    code, report = run_json(repo, capsys, '--head', repo.commit('fix'))
    assert code == 0
    assert report['tests'] == []
    assert 'informational' in report['summary']


def test_markdown_summary_file(repo, capsys, tmp_path):
    fix_add(repo)
    add_test(repo, 'def test_add_large():\n    assert add(200, 1) == 201')
    summary = tmp_path / 'summary.md'
    code, out = repo.check(
        '--base',
        'main',
        '--head',
        repo.commit('fix'),
        '--summary-file',
        str(summary),
        capsys=capsys,
    )
    assert code == 0
    assert 'FAIL-TO-PASS' in out
    text = summary.read_text()
    assert text.startswith('## Test adequacy: PASS')
    assert '| fail-to-pass |' in text


def test_bad_ref_is_a_usage_error(repo, capsys):
    code, _ = repo.check('--base', 'no-such-ref', capsys=capsys)
    assert code == 2


def test_run_importing_awscli_from_elsewhere_is_an_error(repo, capsys):
    # Without its own awscli package the tree would silently test whatever
    # awscli is installed; the probe must catch that.
    os.remove(os.path.join(repo.root, 'awscli', '__init__.py'))
    repo.write('awscli/calc.py', '')
    add_test(repo, 'def test_x():\n    pass')
    head = repo.commit('x')
    code = cli.main(['--repo', repo.root, '--base', 'main', '--head', head])
    assert code == 2
    assert 'Something on the path shadows' in capsys.readouterr().err


def test_one_module_failing_to_import_on_base_does_not_stop_others(
    repo, capsys
):
    repo.write(
        'awscli/calc.py', FIXED_CALC + '\n\ndef mul(a, b):\n    return a * b\n'
    )
    repo.write(
        'tests/unit/test_mul.py',
        'from awscli.calc import mul\n\n\n'
        'def test_mul():\n    assert mul(2, 3) == 6\n',
    )
    add_test(repo, 'def test_add_large():\n    assert add(200, 1) == 201')
    code, report = run_json(repo, capsys, '--head', repo.commit('both'))
    assert code == 0
    assert classes(report) == {
        'test_add_large': 'fail-to-pass',
        'test_mul': 'not-runnable',
    }


def test_docstring_only_source_change_needs_no_failing_test(repo, capsys):
    repo.write(
        'awscli/calc.py',
        '"""Arithmetic."""\n'
        + open(os.path.join(repo.root, 'awscli/calc.py')).read()
        + '\n# trailing comment\n',
    )
    add_test(repo, 'def test_add_more():\n    assert add(2, 2) == 4')
    code, report = run_json(repo, capsys, '--head', repo.commit('docs'))
    assert code == 0
    assert report['source_paths'] == []
    assert report['docs_only_paths'] == ['awscli/calc.py']
    assert classes(report) == {'test_add_more': 'passes-on-head'}
