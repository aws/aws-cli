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
import ast
import os
import subprocess
import sys

import pytest
from review_checks import cli, engine
from review_checks.core import FileContext, Rule, match_any, register
from review_checks.engine import check_file
from review_checks.testing import check_snippet

REPO_ROOT = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), *[os.pardir] * 3)
)


# Test-only rules.  They are not registered, so they never run on the repo.
class ForbiddenWord(Rule):
    id = 'no-forbidden-word'
    title = 'No FORBIDDEN'
    scope = ('**',)
    exclude = ('skip/**',)

    def check(self, ctx):
        for lineno, line in enumerate(ctx.lines, 1):
            col = line.find('FORBIDDEN')
            if col != -1:
                yield ctx.violation(lineno, 'found FORBIDDEN', col=col + 1)


class BadCall(Rule):
    id = 'no-bad-call'
    title = 'No bad()'
    scope = ('**/*.py',)

    def check(self, ctx):
        for node in ast.walk(ctx.tree):
            if isinstance(node, ast.Call) and getattr(node.func, 'id', '') == (
                'bad'
            ):
                yield ctx.violation(node, 'bad() called')


class OtherBadCall(BadCall):
    id = 'other-bad-call'


class Crashes(Rule):
    id = 'always-crashes'
    title = 'Crashes'
    scope = ('**/*.py',)

    def check(self, ctx):
        raise ValueError('boom')


TEST_RULES = (ForbiddenWord, BadCall, OtherBadCall, Crashes)
KNOWN_IDS = {r.id for r in TEST_RULES}


def check(text, path='pkg/mod.py', rules=(ForbiddenWord,)):
    return check_file(FileContext(path, text), [r() for r in rules], KNOWN_IDS)


def ids(violations):
    return [(v.rule_id, v.line) for v in violations]


class GitRepo:
    def __init__(self, root):
        self.root = str(root)
        os.makedirs(self.root)
        self.git('init', '-q')

    def git(self, *args):
        subprocess.run(
            ['git', *args], cwd=self.root, check=True, capture_output=True
        )

    def write(self, path, content, add=False):
        full = os.path.join(self.root, *path.split('/'))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        mode = 'wb' if isinstance(content, bytes) else 'w'
        kwargs = {} if mode == 'wb' else {'newline': ''}
        with open(full, mode, **kwargs) as f:
            f.write(content)
        if add:
            self.git('add', path)

    def run(self, *argv, cwd=None):
        return cli.main(
            list(argv), cwd=cwd or self.root, rules=(ForbiddenWord, BadCall)
        )


@pytest.fixture
def repo(tmp_path):
    return GitRepo(tmp_path / 'repo')


def paths(out):
    return [line.split(':', 1)[0] for line in out.splitlines()]


# Globs, scope and registration.


@pytest.mark.parametrize(
    'path, pattern, expected',
    [
        ('a.py', '**/*.py', True),
        ('a/b/c.py', '**/*.py', True),
        ('a/b/c.pyc', '**/*.py', False),
        ('awscli/x.py', 'awscli/*.py', True),
        ('awscli/x/y.py', 'awscli/*.py', False),
        ('awscli/x/y/z', 'awscli/**', True),
        ('awscli', 'awscli/**', False),
        ('awscli/x/test_y.py', 'awscli/**/test_*.py', True),
        ('awscli/test_y.py', 'awscli/**/test_*.py', True),
        ('a+b.py', 'a+b.py', True),
        ('a1.py', 'a?.py', False),
    ],
)
def test_glob(path, pattern, expected):
    assert match_any(path, (pattern,)) is expected


def test_scope_and_exclude():
    rule = ForbiddenWord()
    assert rule.applies_to('pkg/mod.py')
    assert rule.applies_to('bin/tool')
    assert not rule.applies_to('skip/mod.py')
    assert not BadCall().applies_to('pkg/mod.rst')


def test_register_rejects_duplicate_id():
    @register
    class First(Rule):
        id = 'test-only-duplicate'

    with pytest.raises(ValueError, match='duplicate rule id'):

        @register
        class Second(Rule):
            id = 'test-only-duplicate'


def test_every_rule_module_has_a_test_module():
    here = os.path.dirname(os.path.abspath(__file__))
    for cls in engine.load_rules().values():
        if not cls.__module__.startswith('review_checks.rules.'):
            continue
        module = cls.__module__.rsplit('.', 1)[-1]
        test_module = os.path.join(here, f'test_rule_{module}.py')
        assert os.path.isfile(test_module), f'{cls.id}: add {test_module}'


# Running rules on one file.


def test_violation_location_from_node_and_line():
    [v] = check('x = 1\nif y:\n    bad()\n', rules=(BadCall,))
    assert (v.path, v.line, v.col, v.rule_id) == (
        'pkg/mod.py',
        3,
        5,
        'no-bad-call',
    )
    assert str(v) == 'pkg/mod.py:3:5: no-bad-call bad() called'
    [v] = check('a FORBIDDEN\n')
    assert (v.line, v.col) == (1, 3)


def test_out_of_scope_rule_does_not_run():
    assert check('FORBIDDEN\n', path='skip/mod.py') == []


def test_parse_error_reported_once_and_text_rules_still_run():
    text = 'def (:\nFORBIDDEN\n'
    violations = check(text, rules=(BadCall, OtherBadCall, ForbiddenWord))
    assert ids(violations) == [('parse-error', 1), ('no-forbidden-word', 2)]


def test_python_310_syntax_is_a_parse_error():
    text = 'match x:\n    case 1:\n        pass\n'
    # The reported line differs between Python versions.
    violations = check(text, rules=(BadCall,))
    assert [v.rule_id for v in violations] == ['parse-error']


def test_rule_crash_names_the_rule_and_file():
    with pytest.raises(RuntimeError, match='always-crashes crashed on pkg'):
        check('x = 1\n', rules=(Crashes,))


def test_crlf_missing_final_newline_and_empty_file():
    assert ids(check('a\r\nFORBIDDEN\r\n')) == [('no-forbidden-word', 2)]
    assert ids(check('a\nFORBIDDEN')) == [('no-forbidden-word', 2)]
    assert check('') == []
    assert check('', rules=(BadCall,)) == []


def test_python_file_with_bom():
    text = '\ufeff# review-check: allow no-bad-call\nbad()\n'
    assert check(text, rules=(BadCall,)) == []


# Suppressions.


def test_trailing_suppression_covers_its_line():
    text = 'FORBIDDEN  # review-check: allow no-forbidden-word\nFORBIDDEN\n'
    assert ids(check(text)) == [('no-forbidden-word', 2)]


def test_own_line_suppression_covers_next_code_line():
    text = (
        '# review-check: allow no-forbidden-word\n'
        '\n'
        '# another comment\n'
        'FORBIDDEN\n'
        'FORBIDDEN\n'
    )
    assert ids(check(text)) == [('no-forbidden-word', 5)]


def test_suppression_with_several_ids():
    text = '# review-check: allow no-forbidden-word, no-bad-call\nbad(FORBIDDEN)\n'
    assert check(text, rules=(ForbiddenWord, BadCall)) == []


def test_suppression_only_covers_named_rule():
    text = '# review-check: allow no-bad-call\nbad(FORBIDDEN)\n'
    assert ids(check(text, rules=(ForbiddenWord, BadCall))) == [
        ('no-forbidden-word', 2)
    ]


def test_suppression_text_in_a_string_is_not_a_comment():
    text = "x = '# review-check: allow no-forbidden-word'\nFORBIDDEN\n"
    assert ids(check(text)) == [('no-forbidden-word', 2)]


@pytest.mark.parametrize(
    'path, text',
    [
        ('a.yml', 'k: FORBIDDEN  # review-check: allow no-forbidden-word\n'),
        ('a.yml', '# review-check: allow no-forbidden-word\nk: FORBIDDEN\n'),
        ('a.cfg', '# review-check: allow no-forbidden-word\nk = FORBIDDEN\n'),
        ('Makefile', '# review-check: allow no-forbidden-word\nFORBIDDEN:\n'),
        (
            'bin/tool',
            '#!/bin/bash\n# review-check: allow no-forbidden-word\nFORBIDDEN\n',
        ),
        (
            'bin/tool',
            '#!/usr/bin/env python3\nFORBIDDEN  # review-check: allow '
            'no-forbidden-word\n',
        ),
        (
            'a.rst',
            '.. review-check: allow no-forbidden-word\n\nFORBIDDEN text\n',
        ),
    ],
)
def test_suppression_in_other_file_types(path, text):
    assert check(text, path=path) == []


@pytest.mark.parametrize(
    'path, text',
    [
        ('a.json', '{"k": "# review-check: allow no-forbidden-word"}\n'),
        ('a.txt', '# review-check: allow no-forbidden-word\n'),
        ('a.rst', 'Text .. review-check: allow no-forbidden-word\n'),
    ],
)
def test_no_suppressions_where_the_file_type_has_no_comment(path, text):
    assert check(text + 'FORBIDDEN\n', path=path) != []


@pytest.mark.parametrize(
    'path, first_line, expected',
    [
        ('a/b.py', '', 'python'),
        ('a.rst', '', 'rst'),
        ('a.yaml', '', 'yaml'),
        ('a.json', '', 'json'),
        ('docker/Dockerfile', '', 'dockerfile'),
        ('bin/aws', '#!/usr/bin/env python', 'python'),
        ('install', '#!/bin/sh', 'shell'),
        ('bin/aws.cmd', '', None),
        ('LICENSE', 'Apache License', None),
        ('.gitignore', '', None),
    ],
)
def test_file_type(path, first_line, expected):
    assert FileContext(path, first_line + '\n').file_type == expected


@pytest.mark.parametrize(
    'comment',
    [
        '# review-check: allow',
        '# review-check: alow no-forbidden-word',
        '# review-check: allow no-forbidden-word -- why',
    ],
)
def test_malformed_suppression_suppresses_nothing(comment):
    violations = check(f'{comment}\nFORBIDDEN\n')
    assert ids(violations) == [
        ('bad-suppression', 1),
        ('no-forbidden-word', 2),
    ]


def test_unknown_rule_id():
    [v] = check('x = 1  # review-check: allow nope\n')
    assert (v.rule_id, v.message) == (
        'bad-suppression',
        "unknown rule id 'nope'",
    )


def test_unused_suppression():
    text = '# review-check: allow no-forbidden-word, no-bad-call\nbad()\n'
    [v] = check(text, rules=(ForbiddenWord, BadCall))
    assert (v.line, v.message) == (
        1,
        'suppression of no-forbidden-word matched nothing',
    )


def test_suppression_of_rule_that_did_not_run_is_not_unused():
    text = '# review-check: allow no-bad-call\nx = 1\n'
    assert check(text) == []
    out_of_scope = '# review-check: allow no-forbidden-word\nx = 1\n'
    assert check(out_of_scope, path='skip/mod.py') == []
    broken = '# review-check: allow no-bad-call\ndef (:\n'
    assert ids(check(broken, rules=(BadCall,))) == [('parse-error', 2)]


def test_check_snippet_runs_suppressions():
    text = 'bad()  # review-check: allow no-bad-call\nbad()\n'
    assert ids(check_snippet(BadCall, 'pkg/mod.py', text)) == [
        ('no-bad-call', 2)
    ]


def test_check_snippet_requires_path_in_scope():
    with pytest.raises(AssertionError, match='does not apply'):
        check_snippet(BadCall, 'notes.txt', 'bad()\n')


# The command line.


def test_clean_repo(repo, capsys):
    repo.write('a.py', 'x = 1\n', add=True)
    assert repo.run() == cli.EXIT_OK
    assert capsys.readouterr().err == 'All checks passed!\n'


def test_output_and_exit_status(repo, capsys):
    repo.write('a.py', 'bad()\nFORBIDDEN\n', add=True)
    repo.write('b.txt', 'FORBIDDEN\n', add=True)
    assert repo.run() == cli.EXIT_VIOLATIONS
    out, err = capsys.readouterr()
    assert out == (
        'a.py:1:1: no-bad-call bad() called\n'
        'a.py:2:1: no-forbidden-word found FORBIDDEN\n'
        'b.txt:1:1: no-forbidden-word found FORBIDDEN\n'
    )
    assert err == '3 violation(s) in 2 file(s)\n'


def test_discovery(repo, capsys):
    repo.write('tracked.py', 'FORBIDDEN\n', add=True)
    repo.write('untracked.py', 'FORBIDDEN\n')
    repo.write('ignored.py', 'FORBIDDEN\n')
    repo.write('.gitignore', 'ignored.py\n', add=True)
    repo.write('awscli/botocore/data/s3/x.py', 'FORBIDDEN\n')
    repo.write('awscli/botocore/vendored/x.py', 'FORBIDDEN\n')
    repo.write('blob.txt', b'FORBIDDEN\n\x00\n')
    repo.write('latin1.txt', b'caf\xe9 FORBIDDEN\n')
    repo.run()
    assert paths(capsys.readouterr().out) == [
        'awscli/botocore/data/s3/x.py',
        'awscli/botocore/vendored/x.py',
        'latin1.txt',
        'tracked.py',
        'untracked.py',
    ]


def test_symlinks_and_nested_repositories_are_skipped(repo, capsys):
    repo.write('real.py', 'FORBIDDEN\n', add=True)
    try:
        os.symlink('real.py', os.path.join(repo.root, 'link.py'))
    except (OSError, NotImplementedError):
        pytest.skip('cannot create symlinks')
    repo.git('add', 'link.py')
    nested = GitRepo(os.path.join(repo.root, 'nested'))
    nested.write('inner.py', 'FORBIDDEN\n')
    repo.run()
    assert paths(capsys.readouterr().out) == ['real.py']


def test_rule_option(repo, capsys):
    repo.write('a.py', 'bad()\nFORBIDDEN\n', add=True)
    assert repo.run('--rule', 'no-bad-call') == cli.EXIT_VIOLATIONS
    assert 'no-forbidden-word' not in capsys.readouterr().out
    assert repo.run('--rule', 'nope') == cli.EXIT_USAGE
    assert 'unknown rule id(s): nope' in capsys.readouterr().err


def test_list(repo, capsys):
    assert repo.run('--list') == cli.EXIT_OK
    assert capsys.readouterr().out == (
        'no-bad-call: No bad()\nno-forbidden-word: No FORBIDDEN\n'
    )


def test_paths_filter(repo, capsys):
    repo.write('a/x.py', 'FORBIDDEN\n', add=True)
    repo.write('ab/x.py', 'FORBIDDEN\n', add=True)
    repo.write('b/x.py', 'FORBIDDEN\n', add=True)
    repo.run('a', 'b/x.py')
    assert paths(capsys.readouterr().out) == ['a/x.py', 'b/x.py']
    repo.run('x.py', cwd=os.path.join(repo.root, 'a'))
    assert paths(capsys.readouterr().out) == ['a/x.py']


def test_bad_paths_are_usage_errors(repo, tmp_path, capsys):
    assert repo.run('missing') == cli.EXIT_USAGE
    assert repo.run(str(tmp_path)) == cli.EXIT_USAGE
    err = capsys.readouterr().err
    assert 'no such file or directory: missing' in err
    assert 'path is outside the repository' in err


def test_root_found_from_subdirectory(repo, capsys):
    repo.write('a.py', 'FORBIDDEN\n', add=True)
    repo.write('sub/b.py', 'x = 1\n', add=True)
    repo.run(cwd=os.path.join(repo.root, 'sub'))
    assert paths(capsys.readouterr().out) == ['a.py']


def test_not_a_git_checkout(tmp_path, capsys):
    code = cli.main([], cwd=str(tmp_path), rules=(ForbiddenWord,))
    assert code == cli.EXIT_USAGE
    assert 'not a git checkout' in capsys.readouterr().err


def test_entry_point():
    proc = subprocess.run(
        [sys.executable, os.path.join(REPO_ROOT, 'scripts', 'review-checks')]
        + ['--list'],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
