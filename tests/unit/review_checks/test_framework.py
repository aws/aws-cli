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
import io
import json
import os
import subprocess
import sys
import warnings

import pytest
from review_checks import cli, core, engine
from review_checks.core import FileContext, Rule
from review_checks.engine import check_file
from review_checks.testing import check_snippet

REPO_ROOT = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), *[os.pardir] * 3)
)


# Test-only rules.  They are not registered, so they never run on the repo.
class ForbiddenWord(Rule):
    id = 'no-forbidden-word'
    title = 'No FORBIDDEN'
    why = 'Test rule.'
    source = ('https://example.invalid/review',)
    scope = ('**/*.py', '**/*.rst', '**/*.yml', '**/*.txt', 'bin/*')
    exclude = ('skip/**',)

    def check(self, ctx):
        for lineno, line in enumerate(ctx.lines, 1):
            col = line.find('FORBIDDEN')
            if col != -1:
                yield ctx.violation(lineno, 'found FORBIDDEN', col=col + 1)


class BadCall(Rule):
    id = 'no-bad-call'
    title = 'No bad()'
    why = 'Test rule.'
    source = ('https://example.invalid/review',)
    scope = ('**/*.py',)
    python = True

    def check(self, ctx):
        for node in ast.walk(ctx.tree):
            if isinstance(node, ast.Call) and getattr(node.func, 'id', '') == (
                'bad'
            ):
                yield ctx.violation(node, 'bad() called')


class OtherPythonRule(BadCall):
    id = 'other-python-rule'

    def check(self, ctx):
        return ()


class Crashes(Rule):
    id = 'always-crashes'
    title = 'Crashes'
    why = 'Test rule.'
    source = ('https://example.invalid/review',)
    scope = ('**/*.py',)

    def check(self, ctx):
        yield ctx.violation(1, 'never reported')
        raise RuntimeError('boom')


class LineEndings(Rule):
    id = 'line-endings'
    title = 'LF line endings and a final newline'
    why = 'Test rule.'
    source = ('https://example.invalid/review',)
    scope = ('**/*.txt',)

    def check(self, ctx):
        for lineno, raw in enumerate(ctx.text.split('\n'), 1):
            if raw.endswith('\r'):
                yield ctx.violation(lineno, 'CRLF')
        if ctx.text and not ctx.text.endswith('\n'):
            yield ctx.violation(len(ctx.lines), 'no final newline')


TEST_RULES = (ForbiddenWord, BadCall, OtherPythonRule, Crashes, LineEndings)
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

    def run(self, *argv, cwd=None, stdout=None):
        out = stdout or io.StringIO()
        err = io.StringIO()
        code = cli.main(
            list(argv),
            stdout=out,
            stderr=err,
            cwd=cwd or self.root,
            rules=(ForbiddenWord, BadCall),
        )
        if stdout is not None:
            return code, None, err.getvalue()
        return code, out.getvalue(), err.getvalue()


@pytest.fixture
def repo(tmp_path):
    return GitRepo(tmp_path / 'repo')


# Globs and scope.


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
        ('a1.py', 'a?.py', True),
        ('a/.py', 'a?.py', False),
        ('b.py', '[ab].py', True),
        ('c.py', '[!ab].py', True),
        ('a.py', '[!ab].py', False),
        ('a+b.py', 'a+b.py', True),
        ('a/b.py', 'a[/]b.py', False),
        ('x/y', 'x[!a]y', False),
        ('^.py', '[^a].py', True),
        ('b.py', '[^a].py', False),
        ('[a].py', '[[]a].py', True),
        ('a&.py', 'a[&~|].py', True),
    ],
)
def test_glob_match(path, pattern, expected):
    with warnings.catch_warnings():
        warnings.simplefilter('error')
        assert core.glob_match(path, pattern) is expected


def test_scope_and_exclude():
    rule = ForbiddenWord()
    assert rule.applies_to('pkg/mod.py')
    assert rule.applies_to('README.rst')
    assert not rule.applies_to('pkg/mod.json')
    assert not rule.applies_to('skip/mod.py')


# Registry.


def test_register_valid_rule():
    registry = core.Registry()
    assert registry.register(ForbiddenWord) is ForbiddenWord
    assert registry.rules() == {'no-forbidden-word': ForbiddenWord}


@pytest.mark.parametrize(
    'attrs, problem',
    [
        ({'id': 'Not_Kebab'}, 'kebab-case'),
        ({'id': None}, 'kebab-case'),
        ({'title': ''}, 'title'),
        ({'why': None}, 'why'),
        ({'source': ()}, 'source'),
        ({'source': 'https://example.invalid'}, 'source'),
        ({'scope': ()}, 'scope'),
        ({'scope': '**/*.py'}, 'scope'),
        ({'exclude': 'x/**'}, 'exclude'),
        ({'scope': ('x[!]',)}, 'bad glob'),
        ({'exclude': ('x[!]',)}, 'bad glob'),
    ],
)
def test_register_rejects_bad_definition(attrs, problem):
    cls = type('Broken', (ForbiddenWord,), attrs)
    with pytest.raises(core.RuleDefinitionError, match=problem):
        core.Registry().register(cls)


def test_register_rejects_duplicate_id():
    registry = core.Registry()
    registry.register(ForbiddenWord)
    with pytest.raises(core.RuleDefinitionError, match='duplicate'):
        registry.register(type('Again', (ForbiddenWord,), {}))


def test_registered_rules_include_meta_rules():
    rules = engine.load_rules()
    assert set(engine.META_RULES) <= set(rules)
    for rule_id in engine.META_RULES:
        assert rules[rule_id].source == ('framework',)


def test_every_rule_module_has_a_test_module():
    here = os.path.dirname(os.path.abspath(__file__))
    for cls in engine.load_rules().values():
        if cls.id in engine.META_RULES:
            continue
        module = cls.__module__.rsplit('.', 1)[-1]
        test_module = os.path.join(here, f'test_rule_{module}.py')
        assert os.path.isfile(test_module), f'{cls.id}: add {test_module}'


# Running rules and suppressions in Python files.


def test_violation_location_from_node_and_line():
    violations = check(
        'x = 1\ny = bad()  # FORBIDDEN\n', rules=(ForbiddenWord, BadCall)
    )
    assert [(v.rule_id, v.line, v.col) for v in violations] == [
        ('no-bad-call', 2, 5),
        ('no-forbidden-word', 2, 14),
    ]
    assert violations[0].path == 'pkg/mod.py'


def test_out_of_scope_rule_does_not_run():
    assert check('FORBIDDEN\n', path='skip/mod.py') == []
    assert check('FORBIDDEN\n', path='pkg/mod.json') == []


def test_python_rule_skips_non_python_files():
    assert check('bad()\n', path='notes.txt', rules=(BadCall,)) == []


def test_trailing_suppression_covers_its_line():
    text = (
        'x = "FORBIDDEN"  # review-check: allow no-forbidden-word -- ok\n'
        'y = "FORBIDDEN"\n'
    )
    assert ids(check(text)) == [('no-forbidden-word', 2)]


def test_own_line_suppression_covers_next_code_line():
    text = (
        '# review-check: allow no-forbidden-word -- ok\n'
        '\n'
        '# An explanation of why.\n'
        'x = "FORBIDDEN"\n'
        'y = "FORBIDDEN"\n'
    )
    assert ids(check(text)) == [('no-forbidden-word', 5)]


def test_suppression_with_several_ids():
    text = (
        'bad("FORBIDDEN")  # review-check: allow no-forbidden-word, '
        'no-bad-call -- ok\n'
    )
    assert check(text, rules=(ForbiddenWord, BadCall)) == []


def test_suppression_after_another_comment():
    text = (
        'x = "FORBIDDEN"  # noqa: E501  '
        '# review-check: allow no-forbidden-word -- ok\n'
    )
    assert check(text) == []


def test_file_suppression_covers_every_line():
    text = (
        'x = "FORBIDDEN"\n'
        '# review-check: allow-file no-forbidden-word -- generated\n'
        'y = "FORBIDDEN"\n'
    )
    assert check(text) == []


def test_suppression_only_covers_named_rule():
    text = 'bad("FORBIDDEN")  # review-check: allow no-forbidden-word -- ok\n'
    violations = check(text, rules=(ForbiddenWord, BadCall))
    assert ids(violations) == [('no-bad-call', 1)]


def test_suppression_text_in_python_string_is_not_a_comment():
    text = (
        'x = "FORBIDDEN # review-check: allow no-forbidden-word -- ok"\n'
        'y = """\n'
        '# review-check: allow no-forbidden-word -- ok\n'
        'FORBIDDEN\n'
        '"""\n'
        'z = "# review-check: nonsense"\n'
    )
    assert ids(check(text)) == [
        ('no-forbidden-word', 1),
        ('no-forbidden-word', 4),
    ]


def test_hash_comment_suppression_in_yaml():
    text = (
        'key: FORBIDDEN  # review-check: allow no-forbidden-word -- ok\n'
        '# review-check: allow no-forbidden-word -- ok\n'
        'other: FORBIDDEN\n'
        'last: FORBIDDEN\n'
    )
    assert ids(check(text, path='conf.yml')) == [('no-forbidden-word', 4)]


def test_rst_suppression_covers_next_line():
    text = (
        'Title\n'
        '=====\n'
        '\n'
        '.. review-check: allow no-forbidden-word -- quoting the API\n'
        '\n'
        'FORBIDDEN here is fine.\n'
        'FORBIDDEN here is not.\n'
    )
    assert ids(check(text, path='doc/page.rst')) == [('no-forbidden-word', 7)]


def test_rst_file_suppression():
    text = (
        '.. review-check: allow-file no-forbidden-word -- quoting the API\n'
        'FORBIDDEN\n'
        'FORBIDDEN\n'
    )
    assert check(text, path='doc/page.rst') == []


def test_rst_suppression_text_outside_comment_is_ignored():
    text = (
        'Write review-check: allow no-forbidden-word -- x to suppress.\n'
        '``.. review-check: allow no-forbidden-word -- x``\n'
        'FORBIDDEN\n'
    )
    assert ids(check(text, path='doc/page.rst')) == [('no-forbidden-word', 3)]


def test_hash_suppression_does_not_apply_in_rst():
    text = '# review-check: allow no-forbidden-word -- ok\nFORBIDDEN\n'
    assert ids(check(text, path='doc/page.rst')) == [('no-forbidden-word', 2)]


def test_no_suppressions_in_formats_without_comments():
    text = '# review-check: nonsense\nFORBIDDEN\n'
    assert ids(check(text, path='notes.txt')) == [('no-forbidden-word', 2)]


# Bad and unused suppressions.


@pytest.mark.parametrize(
    'comment, message',
    [
        ('# review-check: allow no-forbidden-word', 'missing reason'),
        ('# review-check: allow no-forbidden-word --', 'missing reason'),
        ('# review-check: allow no-forbidden-word --   ', 'missing reason'),
        ('# review-check: allow -- reason', 'malformed'),
        ('# review-check: allow a b -- reason', 'malformed'),
        ('# review-check: allow a, -- reason', 'malformed'),
        ('# review-check: disallow no-forbidden-word -- x', 'malformed'),
        ('# review-check:', 'malformed'),
        ('# review-check: allow no-such-rule -- reason', 'unknown rule'),
        (
            '# review-check: allow no-forbidden-word, nope -- reason',
            'unknown rule',
        ),
        ('# review-check: allow parse-error -- reason', 'framework rule'),
    ],
)
def test_bad_suppression_suppresses_nothing(comment, message):
    violations = check(f'x = "FORBIDDEN"  {comment}\n')
    assert ids(violations) == [
        ('no-forbidden-word', 1),
        ('bad-suppression', 1),
    ]
    assert message in violations[1].message
    assert violations[1].col == 18


def test_bad_rst_suppression():
    violations = check(
        '.. review-check: allow no-forbidden-word\nFORBIDDEN\n',
        path='doc/page.rst',
    )
    assert ids(violations) == [
        ('bad-suppression', 1),
        ('no-forbidden-word', 2),
    ]


def test_unused_suppression():
    text = (
        'x = 1  # review-check: allow no-forbidden-word -- ok\n'
        '# review-check: allow-file no-forbidden-word -- ok\n'
    )
    violations = check(text)
    assert ids(violations) == [
        ('unused-suppression', 1),
        ('unused-suppression', 2),
    ]
    assert violations[0].col == 8
    assert 'no-forbidden-word' in violations[0].message


def test_unused_only_names_the_unused_rule():
    text = (
        'x = "FORBIDDEN"  '
        '# review-check: allow no-forbidden-word, no-bad-call -- ok\n'
    )
    violations = check(text, rules=(ForbiddenWord, BadCall))
    assert ids(violations) == [('unused-suppression', 1)]
    assert violations[0].message == (
        'suppression of no-bad-call matched nothing'
    )


def test_suppression_of_out_of_scope_rule_is_unused():
    text = '# review-check: allow-file no-forbidden-word -- ok\n'
    violations = check(text, path='skip/mod.py')
    assert ids(violations) == [('unused-suppression', 1)]


def test_suppression_of_rule_not_selected_is_not_unused():
    text = '# review-check: allow-file no-bad-call -- ok\n'
    assert check(text) == []


# Parse and internal errors.


def test_parse_error_reported_once_and_text_rules_still_run():
    text = 'FORBIDDEN = (\n'
    violations = check(text, rules=(ForbiddenWord, BadCall, OtherPythonRule))
    assert ids(violations) == [
        ('no-forbidden-word', 1),
        ('parse-error', 1),
    ]
    assert violations[1].message.startswith('cannot parse file: ')


def test_python_310_syntax_is_a_parse_error():
    # The reported line depends on the running Python version.
    text = 'match x:\n    case 1:\n        pass\n'
    violations = check(text, rules=(BadCall,))
    assert [v.rule_id for v in violations] == ['parse-error']


def test_suppression_of_rule_that_could_not_parse_is_not_unused():
    text = 'x = (  # review-check: allow no-bad-call -- ok\n'
    assert ids(check(text, rules=(BadCall,))) == [('parse-error', 1)]


def test_internal_error_does_not_stop_other_rules():
    text = 'x = "FORBIDDEN"  # review-check: allow always-crashes -- ok\n'
    violations = check(text, rules=(Crashes, ForbiddenWord))
    assert ids(violations) == [
        ('internal-error', 1),
        ('no-forbidden-word', 1),
    ]
    assert violations[0].message == (
        'rule always-crashes crashed: RuntimeError: boom'
    )


# Line endings.


def test_crlf_file():
    text = (
        'x = 1\r\n'
        'y = "FORBIDDEN"  # review-check: allow no-forbidden-word -- ok\r\n'
        'FORBIDDEN = bad()\r\n'
    )
    ctx = FileContext('pkg/mod.py', text)
    assert ctx.lines[0] == 'x = 1'
    violations = check(text, rules=(ForbiddenWord, BadCall))
    assert ids(violations) == [
        ('no-forbidden-word', 3),
        ('no-bad-call', 3),
    ]
    crlf = check('a\r\nb\n', path='notes.txt', rules=(LineEndings,))
    assert [(v.line, v.message) for v in crlf] == [(1, 'CRLF')]


def test_file_without_trailing_newline():
    text = (
        'x = 1\ny = "FORBIDDEN"  # review-check: allow no-forbidden-word -- ok'
    )
    assert FileContext('pkg/mod.py', text).lines == [
        'x = 1',
        'y = "FORBIDDEN"  # review-check: allow no-forbidden-word -- ok',
    ]
    assert check(text) == []
    assert ids(check('x = "FORBIDDEN"')) == [('no-forbidden-word', 1)]
    missing = check('a\nb', path='notes.txt', rules=(LineEndings,))
    assert [(v.line, v.message) for v in missing] == [(2, 'no final newline')]


def test_empty_file():
    assert check('', rules=(ForbiddenWord, BadCall, LineEndings)) == []


# Encodings.


def test_node_column_counts_characters():
    violations = check('x = "\u00e9\u00e9"; bad()\n', rules=(BadCall,))
    assert [(v.line, v.col) for v in violations] == [(1, 11)]


def test_python_file_with_bom():
    text = (
        '\ufeffbad()  # review-check: allow no-bad-call -- ok\n' 'x = bad()\n'
    )
    violations = check(text, rules=(BadCall,))
    assert [(v.rule_id, v.line, v.col) for v in violations] == [
        ('no-bad-call', 2, 5)
    ]
    ctx = FileContext('pkg/mod.py', '\ufeff# comment\nbad()\n')
    assert [(c.col, c.own_line) for c in ctx.comments] == [(2, True)]
    ctx.rule = BadCall()
    node = ctx.tree.body[0]
    assert ctx.violation(node, 'm').col == 1
    assert FileContext('bin/tool', '\ufeff#!/usr/bin/env python\n').is_python


def test_hash_comment_file_with_bom():
    text = (
        '\ufeff# review-check: allow no-forbidden-word -- ok\n'
        'key: FORBIDDEN\n'
    )
    assert check(text, path='conf.yml') == []
    rst = '\ufeff.. review-check: allow no-forbidden-word -- ok\nFORBIDDEN\n'
    assert check(rst, path='doc/page.rst') == []


def test_python_coding_declaration_is_honored():
    text = b'# -*- coding: latin-1 -*-\nx = "caf\xe9"\n'.decode(
        'utf-8', 'surrogateescape'
    )
    assert check(text, rules=(BadCall,)) == []


# testing.check_snippet.


def test_check_snippet_runs_suppressions():
    text = (
        'x = "FORBIDDEN"\n'
        'y = 1  # review-check: allow no-forbidden-word -- ok\n'
    )
    assert ids(check_snippet(ForbiddenWord, 'pkg/mod.py', text)) == [
        ('no-forbidden-word', 1),
        ('unused-suppression', 2),
    ]


def test_check_snippet_requires_path_in_scope():
    with pytest.raises(AssertionError, match='does not apply'):
        check_snippet(ForbiddenWord, 'skip/mod.py', 'FORBIDDEN\n')


# File discovery and the command line.


def test_clean_repo(repo):
    repo.write('pkg/mod.py', 'x = 1\n', add=True)
    assert repo.run() == (0, '', 'All checks passed!\n')


def test_text_output_and_exit_status(repo):
    repo.write('pkg/b.py', 'x = bad()\n', add=True)
    repo.write('pkg/a.py', 'FORBIDDEN\nx = "FORBIDDEN"\n')
    code, out, err = repo.run()
    assert code == 1
    assert out == (
        'pkg/a.py:1:1: no-forbidden-word found FORBIDDEN\n'
        'pkg/a.py:2:6: no-forbidden-word found FORBIDDEN\n'
        'pkg/b.py:1:5: no-bad-call bad() called\n'
    )
    assert err == '3 violation(s) in 2 file(s)\n'


def test_json_output(repo):
    repo.write('pkg/a.py', 'FORBIDDEN\n')
    repo.write('pkg/b.py', 'x = 1\n')
    code, out, _ = repo.run('--format', 'json')
    assert code == 1
    assert json.loads(out) == {
        'violations': [
            {
                'path': 'pkg/a.py',
                'line': 1,
                'col': 1,
                'rule_id': 'no-forbidden-word',
                'message': 'found FORBIDDEN',
            }
        ],
        'files_checked': 2,
    }


def test_discovery_includes_tracked_and_untracked_but_not_ignored(repo):
    repo.write('.gitignore', 'ignored/\n', add=True)
    repo.write('tracked.py', 'FORBIDDEN\n', add=True)
    repo.write('untracked.py', 'FORBIDDEN\n')
    repo.write('ignored/mod.py', 'FORBIDDEN\n')
    repo.write('gone.py', 'FORBIDDEN\n', add=True)
    os.remove(os.path.join(repo.root, 'gone.py'))
    _, out, _ = repo.run()
    paths = [line.split(':')[0] for line in out.splitlines()]
    assert paths == ['tracked.py', 'untracked.py']


def test_paths_with_spaces_and_non_ascii_characters(repo):
    repo.write('dir with space/caf\u00e9.py', 'FORBIDDEN\n', add=True)
    repo.write('dir with space/\u00fc ntracked.py', 'FORBIDDEN\n')
    _, out, _ = repo.run()
    assert [line.split(':')[0] for line in out.splitlines()] == [
        'dir with space/caf\u00e9.py',
        'dir with space/\u00fc ntracked.py',
    ]
    _, out, _ = repo.run('dir with space/caf\u00e9.py')
    assert (
        out
        == 'dir with space/caf\u00e9.py:1:1: no-forbidden-word found FORBIDDEN\n'
    )


@pytest.mark.skipif(
    sys.platform != 'linux', reason='needs non-UTF-8 file names'
)
def test_undecodable_file_name_does_not_crash_output(repo):
    with open(os.path.join(os.fsencode(repo.root), b'caf\xe9.py'), 'w') as f:
        f.write('FORBIDDEN\n')
    buf = io.BytesIO()
    stdout = io.TextIOWrapper(buf, encoding='ascii')
    code, _, _ = repo.run(stdout=stdout)
    stdout.flush()
    assert code == 1
    assert buf.getvalue() == (
        b'caf\\udce9.py:1:1: no-forbidden-word found FORBIDDEN\n'
    )
    code, out, _ = repo.run('--format', 'json')
    assert json.loads(out)['violations'][0]['path'] == 'caf\udce9.py'


def test_symlinks_and_nested_repositories_are_skipped(repo):
    repo.write('real.py', 'FORBIDDEN\n', add=True)
    try:
        os.symlink('real.py', os.path.join(repo.root, 'link.py'))
    except (OSError, NotImplementedError):
        pytest.skip('cannot create symlinks')
    repo.git('add', 'link.py')
    nested = GitRepo(os.path.join(repo.root, 'nested'))
    nested.write('inner.py', 'FORBIDDEN\n')
    _, out, _ = repo.run('--format', 'json')
    result = json.loads(out)
    assert [v['path'] for v in result['violations']] == ['real.py']
    assert result['files_checked'] == 1


def test_global_excludes_and_binary_files(repo):
    repo.write('awscli/botocore/data/s3/x.py', 'FORBIDDEN\n')
    repo.write('awscli/botocore/vendored/x.py', 'FORBIDDEN\n')
    repo.write('awscli/botocore/x.py', 'FORBIDDEN\n')
    repo.write('blob.txt', b'FORBIDDEN\n\x00\n')
    repo.write('latin1.txt', b'caf\xe9 FORBIDDEN\n')
    code, out, _ = repo.run('--format', 'json')
    result = json.loads(out)
    assert [v['path'] for v in result['violations']] == [
        'awscli/botocore/x.py',
        'latin1.txt',
    ]
    assert result['violations'][1]['col'] == 6
    assert result['files_checked'] == 2


def test_rule_option(repo):
    repo.write(
        'a.py', 'FORBIDDEN = bad()  # review-check: allow no-bad-call -- ok\n'
    )
    code, out, _ = repo.run('--rule', 'no-bad-call')
    assert (code, out) == (0, '')
    code, out, _ = repo.run(
        '--rule', 'no-bad-call', '--rule', 'no-forbidden-word'
    )
    assert code == 1
    assert out == 'a.py:1:1: no-forbidden-word found FORBIDDEN\n'


def test_unused_suppression_ignores_rules_filtered_out(repo):
    repo.write('a.py', 'x = 1  # review-check: allow no-bad-call -- ok\n')
    assert repo.run('--rule', 'no-forbidden-word')[0] == 0
    code, out, _ = repo.run()
    assert code == 1
    assert 'unused-suppression' in out


def test_unknown_rule_is_a_usage_error(repo):
    code, out, err = repo.run('--rule', 'no-such-rule')
    assert (code, out) == (2, '')
    assert 'unknown rule id(s): no-such-rule' in err


def test_list(repo):
    code, out, _ = repo.run('--list')
    assert code == 0
    lines = out.splitlines()
    assert 'no-forbidden-word: No FORBIDDEN' in lines
    index = lines.index('no-forbidden-word: No FORBIDDEN')
    assert lines[index + 1] == '    source: https://example.invalid/review'
    assert 'bad-suppression: ' in out
    assert 'unused-suppression: ' in out
    assert 'parse-error: ' in out
    assert 'internal-error: ' in out


def test_paths_filter(repo):
    repo.write('a/one.py', 'FORBIDDEN\n')
    repo.write('a/two.py', 'FORBIDDEN\n')
    repo.write('ab/three.py', 'FORBIDDEN\n')
    repo.write('b/four.py', 'FORBIDDEN\n')

    def paths(*argv, cwd=None):
        out = repo.run(*argv, cwd=cwd)[1]
        return [line.split(':')[0] for line in out.splitlines()]

    assert paths('a') == ['a/one.py', 'a/two.py']
    assert paths(os.path.join('b', 'four.py'), 'a/one.py') == [
        'a/one.py',
        'b/four.py',
    ]
    subdir = os.path.join(repo.root, 'a')
    assert paths('two.py', cwd=subdir) == ['a/two.py']
    assert paths(cwd=subdir) == [
        'a/one.py',
        'a/two.py',
        'ab/three.py',
        'b/four.py',
    ]
    assert paths(os.pardir, cwd=subdir) == paths()


def test_bad_paths_are_usage_errors(repo, tmp_path):
    code, _, err = repo.run('missing')
    assert code == 2
    assert 'no such file or directory: missing' in err
    code, _, err = repo.run(str(tmp_path))
    assert code == 2
    assert 'outside the repository' in err


def test_root_found_from_subdirectory(repo):
    repo.write('a/b/c.py', 'FORBIDDEN\n')
    code, out, _ = repo.run(cwd=os.path.join(repo.root, 'a', 'b'))
    assert code == 1
    assert out.startswith('a/b/c.py:1:1: ')


def test_not_a_git_checkout(tmp_path):
    with pytest.raises(engine.UsageError, match='not a git checkout'):
        engine.find_root(str(tmp_path), None)


def test_not_a_git_checkout_falls_back(tmp_path, repo):
    root = engine.find_root(str(tmp_path / 'missing'), repo.root)
    assert root == os.path.realpath(repo.root)


def test_argparse_usage_error_exits_2(repo):
    with pytest.raises(SystemExit) as e:
        repo.run('--format', 'xml')
    assert e.value.code == 2


def test_entry_point_lists_rules():
    proc = subprocess.run(
        [
            sys.executable,
            os.path.join(REPO_ROOT, 'scripts', 'review-checks'),
            '--list',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert 'bad-suppression: ' in proc.stdout
