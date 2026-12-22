# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for the lint framework itself: globbing, diff parsing, the
registry, suppressions, diff scoping and the CLI contract."""

import io
import json
import os
import subprocess
import sys

import pytest
from lint import cli, core, diffscope, engine
from lint.testing import check_snippet, lines_of, rule_hits

from tests.lint.helpers import LICENSE, REPO_ROOT

RUN_PY = os.path.join(REPO_ROOT, 'scripts', 'lint', 'run.py')
EXIT = 'no-sys-exit-in-customizations'
CUSTOM = 'awscli/customizations/x.py'


@pytest.mark.parametrize(
    'path, pattern, expected',
    [
        ('awscli/a.py', 'awscli/**/*.py', True),
        ('awscli/x/y/a.py', 'awscli/**/*.py', True),
        ('awscli/a.pyc', 'awscli/**/*.py', False),
        ('tests/a.py', 'awscli/**/*.py', False),
        ('.changes/next-release/a.json', '.changes/next-release/*.json', True),
        (
            '.changes/next-release/x/a.json',
            '.changes/next-release/*.json',
            False,
        ),
        ('awscli/botocore/data/s3/x.json', 'awscli/botocore/data/**', True),
        ('README.rst', '**', True),
        ('a/b.md', '**/*.md', True),
        ('b.md', '**/*.md', True),
        ('.changes/2.1.json', '.changes/2.*.json', True),
    ],
)
def test_glob_match(path, pattern, expected):
    assert core.glob_match(path, pattern) is expected


def test_parse_unified_diff_tracks_added_and_removed_lines():
    patch = '\n'.join(
        [
            'diff --git a/x.py b/x.py',
            'index 1..2 100644',
            '--- a/x.py',
            '+++ b/x.py',
            '@@ -2,0 +3,2 @@ def f():',
            '+a = 1',
            '+--- not a header',
            '@@ -10 +11 @@',
            '--- removed line that looks like a header',
            '+new',
            'diff --git a/gone.py b/gone.py',
            'deleted file mode 100644',
            '--- a/gone.py',
            '+++ /dev/null',
            '@@ -1 +0,0 @@',
            '-# Licensed under the Apache License',
            'diff --git a/new.py b/new.py',
            'new file mode 100644',
            '--- /dev/null',
            '+++ b/new.py',
            '@@ -0,0 +1 @@',
            '+x',
            '\\ No newline at end of file',
        ]
    )
    parsed = diffscope.parse_unified_diff(patch)
    assert parsed['x.py'][0] == {3, 4, 11}
    assert parsed['x.py'][1] == ['-- removed line that looks like a header']
    assert parsed['gone.py'] == (
        set(),
        ['# Licensed under the Apache License'],
    )
    assert parsed['new.py'][0] == {1}


def test_registry_rejects_incomplete_rules():
    with pytest.raises(core.RuleDefinitionError) as e:

        @core.register
        class Broken(core.AstRule):
            id = 'Bad_ID'
            scope = 'awscli/**'

    message = str(e.value)
    assert 'kebab-case' in message
    assert 'rationale is required' in message
    assert 'scope must be a non-empty tuple' in message


def test_registry_rejects_duplicate_ids():
    engine.load_rules()
    with pytest.raises(core.RuleDefinitionError, match='duplicate'):

        @core.register
        class Dup(core.AstRule):
            id = EXIT
            title = 't'
            rationale = 'r'
            scope = ('**/*.py',)


def test_every_registered_rule_is_documented():
    rules = engine.load_rules()
    assert len(rules) >= 12
    for rule_id, cls in rules.items():
        assert cls.id == rule_id
        assert cls.title and cls.rationale
        if rule_id not in engine.META_RULES:
            assert cls.evidence_prs, rule_id
            assert cls.fix, rule_id


def test_select_rules_unknown_id():
    with pytest.raises(engine.UsageError, match='nope'):
        engine.select_rules(engine.load_rules(), ['nope'])


def test_select_rules_always_includes_meta_rules():
    selected = engine.select_rules(engine.load_rules(), [EXIT])
    ids = [r.id for r in selected]
    assert ids[0] == EXIT
    assert set(engine.META_RULES) <= set(ids)


# Suppressions ------------------------------------------------------------

BAD_EXIT = '''\
import sys


def f():
    sys.exit(1){comment}
'''


def _finally(comment):
    return check_snippet(
        'no-sys-exit-in-customizations',
        'awscli/customizations/x.py',
        BAD_EXIT.format(comment=comment),
    )


def test_unsuppressed_violation_is_reported():
    vs = _finally('')
    assert lines_of(vs) == [5]


def test_trailing_suppression_with_reason_suppresses():
    vs = _finally(
        '  # lint: allow no-sys-exit-in-customizations -- legacy, tracked in #1'
    )
    assert vs == []


def test_suppression_without_reason_is_rejected():
    vs = _finally('  # lint: allow no-sys-exit-in-customizations')
    assert lines_of(vs, EXIT) == [5]
    bad = rule_hits(vs, 'bad-suppression')
    assert len(bad) == 1
    assert 'no reason' in bad[0].message


def test_suppression_with_empty_reason_is_rejected():
    vs = _finally('  # lint: allow no-sys-exit-in-customizations --   ')
    assert rule_hits(vs, 'bad-suppression')
    assert rule_hits(vs, EXIT)


def test_suppression_of_unknown_rule_is_reported():
    vs = _finally('  # lint: allow no-such-rule -- because')
    assert 'unknown rule' in rule_hits(vs, 'bad-suppression')[0].message
    assert rule_hits(vs, EXIT)


def test_malformed_lint_comment_is_reported():
    vs = _finally('  # lint: disable no-sys-exit-in-customizations -- x')
    assert rule_hits(vs, 'bad-suppression')


def test_unused_suppression_is_reported():
    vs = check_snippet(
        'no-sys-exit-in-customizations',
        'awscli/customizations/x.py',
        'x = 1  # lint: allow no-sys-exit-in-customizations -- not needed\n',
    )
    assert [(v.rule, v.line) for v in vs] == [('unused-suppression', 1)]


def test_standalone_suppression_covers_next_code_line():
    src = '''\
    import sys


    def f():
        # lint: allow no-sys-exit-in-customizations -- ok here
        # (a second comment line)

        sys.exit(1)
    '''
    assert check_snippet(EXIT, CUSTOM, src) == []


def test_file_level_suppression():
    src = '''\
    # lint: allow-file no-sys-exit-in-customizations -- generated code
    import sys


    def f():
        sys.exit(1)
    '''
    assert check_snippet(EXIT, CUSTOM, src) == []


def test_suppression_text_inside_a_string_is_ignored():
    src = '''\
    X = "# lint: allow no-sys-exit-in-customizations"
    '''
    assert check_snippet(EXIT, CUSTOM, src) == []


def test_noqa_with_ported_code_suppresses():
    def params(comment):
        return check_snippet(
            'unused-function-params',
            'awscli/x.py',
            f'def f(x):{comment}\n    return 1\n',
        )

    assert params('  # noqa: ARG001') == []
    assert params('  # noqa') == []
    assert lines_of(params('  # noqa: E501')) == [1]


def test_parse_error_is_reported_once():
    vs = check_snippet(EXIT, CUSTOM, 'def f(:\n')
    assert [v.rule for v in vs] == ['parse-error']


def test_check_snippet_refuses_out_of_scope_path():
    with pytest.raises(AssertionError, match='does not apply'):
        check_snippet('blackbox-implementation-independent', 'awscli/x.py', '')


def test_violation_text_format():
    v = core.Violation('some-rule', 'a/b.py', 3, 7, 'msg', fix='do x')
    assert v.format_text() == 'a/b.py:3:7: some-rule msg (fix: do x)'
    w = core.Violation('r', 'p', 1, 1, 'm', severity='warning')
    assert w.format_text() == 'p:1:1: r warning: m'


# Diff scoping, end to end on a real git repo -----------------------------

LEGACY = LICENSE + 'def f(x, y):\n    return 1\n'


def test_diff_only_rule_ignores_unchanged_lines(repo):
    repo.write('awscli/legacy.py', LEGACY)
    repo.commit()
    repo.git('checkout', '-q', '-b', 'feature')
    # Touch an unrelated line: the legacy unused parameters stay unreported.
    repo.write('awscli/legacy.py', LEGACY.replace('return 1', 'return 2'))
    code, data = repo.lint_json('--diff', 'main')
    assert code == 0, data
    assert data['violations'] == []
    # --all still sees the legacy debt.
    code, data = repo.lint_json('--all', '--rule', 'unused-function-params')
    assert code == 1
    assert data['summary'] == {'unused-function-params': 2}


def test_diff_only_rule_flags_added_lines(repo):
    repo.write('awscli/legacy.py', LEGACY)
    repo.commit()
    repo.git('checkout', '-q', '-b', 'feature')
    repo.write(
        'awscli/legacy.py',
        LEGACY + '\n\ndef g(z):\n    return 1\n',
    )
    code, data = repo.lint_json(
        '--diff', 'main', '--rule', 'unused-function-params'
    )
    assert code == 1
    assert [(v['path'], v['line']) for v in data['violations']] == [
        ('awscli/legacy.py', 7)
    ]


def test_committed_staged_and_untracked_changes_are_all_seen(repo):
    repo.git('checkout', '-q', '-b', 'feature')
    repo.write('tests/committed.py', 'x = 1\n')
    repo.commit()
    repo.write('tests/staged.py', 'x = 1\n')
    repo.git('add', 'tests/staged.py')
    repo.write('tests/untracked.py', 'x = 1\n')
    code, data = repo.lint_json(
        '--diff', 'main', '--rule', 'license-header-new-files'
    )
    assert code == 1
    assert sorted(v['path'] for v in data['violations']) == [
        'tests/committed.py',
        'tests/staged.py',
        'tests/untracked.py',
    ]
    code, data = repo.lint_json(
        '--diff',
        'main',
        '--no-untracked',
        '--rule',
        'license-header-new-files',
    )
    assert sorted(v['path'] for v in data['violations']) == [
        'tests/committed.py',
        'tests/staged.py',
    ]


def test_renamed_file_is_not_treated_as_new(repo):
    body = LICENSE + ''.join(f'X{i} = {i}\n' for i in range(20))
    repo.write('awscli/old_name.py', body.replace(LICENSE, ''))
    repo.commit()
    repo.git('checkout', '-q', '-b', 'feature')
    repo.git('mv', 'awscli/old_name.py', 'awscli/new_name.py')
    repo.commit('rename')
    changes = diffscope.collect_changes(
        diffscope.Git(repo.root), repo.git('rev-parse', 'main').strip()
    )
    assert changes['awscli/new_name.py'].status == 'R'
    assert changes['awscli/new_name.py'].old_path == 'awscli/old_name.py'
    # A pure rename of a header-less legacy file is not a new file.
    code, data = repo.lint_json(
        '--diff', 'main', '--rule', 'license-header-new-files'
    )
    assert data['violations'] == []


def test_diff_against_head_with_no_changes_is_clean(repo):
    repo.write('awscli/legacy.py', LEGACY)
    repo.commit()
    code, out, err = repo.lint('--diff', 'HEAD')
    assert code == 0
    assert out == ''
    assert 'clean' in err


def test_path_filter_limits_reporting(repo):
    repo.write('tests/a/x.py', 'x = 1\n')
    repo.write('tests/b/y.py', 'y = 1\n')
    code, data = repo.lint_json(
        '--all', '--rule', 'license-header-new-files', 'tests/a'
    )
    assert [v['path'] for v in data['violations']] == ['tests/a/x.py']


def test_suppression_on_unchanged_line_is_not_reported_in_diff(repo):
    src = (
        LICENSE
        + 'X = 1  # lint: allow no-sys-exit-in-customizations -- stale\n'
    )
    repo.write('awscli/customizations/s.py', src)
    repo.commit()
    repo.git('checkout', '-q', '-b', 'feature')
    repo.write('awscli/customizations/s.py', src + 'Y = 2\n')
    code, data = repo.lint_json('--diff', 'main')
    assert data['violations'] == []
    code, data = repo.lint_json('--all', '--rule', EXIT)
    assert [v['rule'] for v in data['violations']] == ['unused-suppression']


# CLI contract --------------------------------------------------------------


def test_text_output_one_line_per_violation_and_exit_1(repo):
    repo.write('tests/x.py', 'x = 1\n')
    code, out, err = repo.lint('--all', '--rule', 'license-header-new-files')
    assert code == 1
    assert out == (
        'tests/x.py:1:1: license-header-new-files new file has no '
        'Apache-2.0 license header (fix: '
        + engine.load_rules()['license-header-new-files'].fix
        + ')\n'
    )
    assert 'license-header-new-files=1' in err


def test_json_output_shape(repo):
    repo.write('tests/x.py', 'x = 1\n')
    code, data = repo.lint_json('--all')
    assert code == 1
    assert data['mode'] == 'all'
    assert set(data) == {
        'base',
        'files_checked',
        'mode',
        'rules',
        'summary',
        'violations',
    }
    v = data['violations'][0]
    assert set(v) == {
        'col',
        'fix',
        'line',
        'message',
        'path',
        'rule',
        'severity',
    }


def test_warnings_do_not_fail_the_run(repo):
    repo.git('checkout', '-q', '-b', 'feature')
    repo.write(
        'tests/x.py',
        '# Copyright 2024 Amazon.com, Inc. or its affiliates.\n'
        '# Licensed under the Apache License, Version 2.0.\n'
        'x = 1\n',
    )
    code, data = repo.lint_json('--diff', 'main')
    assert code == 0
    assert [v['severity'] for v in data['violations']] == ['warning']


def test_unknown_rule_is_usage_error(repo):
    code, out, err = repo.lint('--rule', 'nope')
    assert code == 2
    assert 'unknown rule' in err


def test_bad_base_ref_is_usage_error(repo):
    code, out, err = repo.lint('--diff', 'no-such-ref')
    assert code == 2
    assert 'merge-base' in err


def test_list_json_describes_rules():
    out = io.StringIO()
    assert cli.main(['--list', '--format', 'json'], out=out) == 0
    rules = {r['id']: r for r in json.loads(out.getvalue())}
    assert rules[EXIT]['kind'] == 'ast'
    assert rules[EXIT]['diff_only'] is False
    assert 4890 in rules[EXIT]['evidence_prs']


def test_run_py_entry_point(repo):
    repo.write('tests/x.py', 'x = 1\n')
    proc = subprocess.run(
        [sys.executable, RUN_PY, '--repo', repo.root, '--all'],
        capture_output=True,
    )
    assert proc.returncode == 1
    assert proc.stdout.decode().startswith(
        'tests/x.py:1:1: license-header-new-files '
    )


def test_lint_package_is_clean_on_the_real_repo():
    """The linter's own files pass the linter."""
    out = io.StringIO()
    err = io.StringIO()
    code = cli.main(['--all', 'scripts/lint', 'tests/lint'], out=out, err=err)
    assert out.getvalue() == ''
    assert code == 0


def test_hash_comment_suppression_in_yaml_but_not_markdown():
    vs = check_snippet(
        'text-files-end-with-single-newline',
        '.github/workflows/ci.yml',
        'key: 1   # lint: allow text-files-end-with-single-newline -- x  \n',
        dedent=False,
    )
    assert vs == []
    vs = check_snippet(
        'text-files-end-with-single-newline',
        'docs/x.md',
        '# lint: allow text-files-end-with-single-newline\n',
        dedent=False,
    )
    # A markdown heading is not a comment, so no bad-suppression.
    assert vs == []


def test_crashing_rule_is_reported_not_swallowed():
    class Crashes(core.FileRule):
        id = 'crashes'
        scope = ('**',)

        def check(self, ctx):
            raise RuntimeError('boom')

    ctx = core.FileContext('awscli/x.py', 'x = 1\n')
    vs = engine.check_file(ctx, [Crashes()], set(engine.load_rules()))
    assert [(v.rule, v.message) for v in vs] == [
        ('internal-error', 'rule crashes crashed: RuntimeError: boom')
    ]
