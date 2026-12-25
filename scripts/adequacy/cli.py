# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Command line for the test adequacy check."""

import argparse
import ast
import os
import shutil
import sys
import tempfile

from adequacy import gitutil, runner, selection
from adequacy.classify import SourceIndex, classify, decide
from adequacy.report import RENDERERS, to_markdown

EXIT_OK, EXIT_FAIL, EXIT_ERROR = 0, 1, 2
_DOC_OWNERS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
_REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)


def is_shipped_source(path):
    """Files that change what customers run: everything under ``awscli/``
    (service models and other data included) except example and topic
    documentation."""
    if not path.startswith('awscli/'):
        return False
    if path.startswith('awscli/examples/') or path.endswith('.rst'):
        return False
    return True


def _code_ast(source):
    """``ast.dump`` of ``source`` without docstrings, or None if it does not
    parse."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    for node in ast.walk(tree):
        body = getattr(node, 'body', None)
        if (
            isinstance(node, _DOC_OWNERS)
            and body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            node.body = body[1:] or [ast.Pass()]
    return ast.dump(tree)


def behavior_changes(repo, merge_base, head_sha, source_paths):
    """Split shipped source paths into those that may change behavior and
    those whose only change is to comments, docstrings or formatting."""
    code, docs_only = [], []
    for path in source_paths:
        if not path.endswith('.py'):
            code.append(path)
            continue
        old = gitutil.read_blob(repo, merge_base, path)
        if head_sha:
            new = gitutil.read_blob(repo, head_sha, path)
        else:
            new = gitutil.read_worktree(repo, path)
        if old is None or new is None:
            code.append(path)
            continue
        old_ast, new_ast = _code_ast(old), _code_ast(new)
        if old_ast is not None and old_ast == new_ast:
            docs_only.append(path)
        else:
            code.append(path)
    return code, docs_only


def build_parser():
    parser = argparse.ArgumentParser(
        prog='scripts/adequacy/run.py',
        description='Check that the tests a change adds or modifies fail on '
        'the base source and pass on the head source.',
    )
    parser.add_argument('--base', required=True, help='Base ref.')
    parser.add_argument(
        '--head',
        default=None,
        help='Head ref (default: the working tree, uncommitted and untracked '
        'files included).',
    )
    parser.add_argument('--repo', default=None, help='Repository root.')
    parser.add_argument('--format', choices=sorted(RENDERERS), default='text')
    parser.add_argument(
        '--summary-file',
        default=None,
        help='Also append the markdown report here (e.g. '
        '$GITHUB_STEP_SUMMARY).',
    )
    parser.add_argument(
        '--python',
        default=sys.executable,
        help='Interpreter that runs pytest (default: this one).',
    )
    parser.add_argument(
        '--timeout', type=int, default=1800, help='Seconds per pytest run.'
    )
    parser.add_argument(
        '--keep-trees',
        action='store_true',
        help='Keep the temporary worktrees and logs for debugging.',
    )
    return parser


def _log(msg):
    print(f'[adequacy] {msg}', file=sys.stderr, flush=True)


def select_tests(repo, merge_base, head_sha, paths):
    selected, notes = [], []
    for path in paths:
        if not selection.is_test_file(path):
            continue
        if head_sha:
            head_src = gitutil.read_blob(repo, head_sha, path)
        else:
            head_src = gitutil.read_worktree(repo, path)
        if head_src is None:
            continue
        base_src = gitutil.read_blob(repo, merge_base, path)
        picked, file_notes = selection.diff_file(path, base_src, head_src)
        selected.extend(picked)
        notes.extend(file_notes)
    return selected, notes


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    extra = []
    if '--' in argv:
        index = argv.index('--')
        argv, extra = argv[:index], argv[index + 1 :]
    args = build_parser().parse_args(argv)
    try:
        return _run(args, extra)
    except (gitutil.GitError, runner.HarnessError) as e:
        print(f'error: {e}', file=sys.stderr)
        return EXIT_ERROR


def _run(args, extra):
    repo = gitutil.toplevel(args.repo or _REPO_ROOT)
    base_sha = gitutil.resolve(repo, args.base)
    head_sha = gitutil.resolve(repo, args.head) if args.head else None
    merge_base = gitutil.merge_base(repo, base_sha, head_sha or 'HEAD')
    paths = gitutil.changed_paths(repo, merge_base, head_sha)
    source_paths, docs_only = behavior_changes(
        repo,
        merge_base,
        head_sha,
        [p for p in paths if is_shipped_source(p)],
    )
    test_paths = [p for p in paths if selection.is_test_file(p)]
    selected, notes = select_tests(repo, merge_base, head_sha, paths)
    ctx = {
        'base_ref': args.base,
        'head_ref': args.head or 'working tree',
        'merge_base': merge_base,
        'source_paths': source_paths,
        'test_paths': test_paths,
        'docs_only_paths': docs_only,
        'notes': notes
        + [
            f'{p}: only comments, docstrings or formatting changed'
            for p in docs_only
        ],
        'runs': [],
    }
    keys = {(s.path, s.qualname) for s in selected}
    files = sorted({s.path for s in selected})
    _log(
        f'{len(source_paths)} shipped source file(s) changed; '
        f'{len(selected)} test function(s) selected in {len(files)} file(s)'
    )
    results = []
    if selected:
        results = _execute(
            args,
            extra,
            repo,
            merge_base,
            head_sha,
            ctx,
            selected,
            keys,
            files,
            bool(source_paths),
        )
    verdict = decide(results, source_paths, notes)
    sys.stdout.write(RENDERERS[args.format](ctx, results, verdict))
    if args.summary_file:
        with open(args.summary_file, 'a') as f:
            f.write(to_markdown(ctx, results, verdict))
    return EXIT_OK if verdict.ok else EXIT_FAIL


def _execute(
    args,
    extra,
    repo,
    merge_base,
    head_sha,
    ctx,
    selected,
    keys,
    files,
    run_base,
):
    workdir = tempfile.mkdtemp(prefix='aws-adequacy-')
    worktrees = []
    try:
        if head_sha:
            head_tree = os.path.join(workdir, 'head-tree')
            worktrees.append(head_tree)
            runner.make_head_tree(repo, head_sha, head_tree)
        else:
            head_tree = repo
        _log(f'running {len(files)} file(s) on head in {head_tree}')
        head = runner.run_pytest(
            'head',
            head_tree,
            files,
            keys,
            workdir,
            args.python,
            extra,
            args.timeout,
        )
        ctx['runs'].append(_run_info(head))
        base = None
        if run_base:
            passing = {
                nodeid.split('::')[0]
                for nodeid, rec in head.outcomes.items()
                if rec['status'] == 'passed' and nodeid in head.selected
            }
            base_files = [f for f in files if f in passing]
            base_tree = os.path.join(workdir, 'base-tree')
            if base_files:
                worktrees.append(base_tree)
                runner.make_base_tree(repo, merge_base, head_sha, base_tree)
                _log(
                    f'running {len(base_files)} file(s) on base source in '
                    f'{base_tree}'
                )
                base = runner.run_pytest(
                    'base',
                    base_tree,
                    base_files,
                    keys,
                    workdir,
                    args.python,
                    extra,
                    args.timeout,
                )
                ctx['runs'].append(_run_info(base))
            else:
                base = runner.RunResult('base', base_tree)
        index = SourceIndex(base.tree if base is not None else head_tree)
        return classify(selected, head, base, index)
    finally:
        if args.keep_trees:
            _log(f'kept {workdir}')
        else:
            for tree in worktrees:
                gitutil.remove_worktree(repo, tree)
            shutil.rmtree(workdir, ignore_errors=True)
            gitutil.prune_worktrees(repo)


def _run_info(run):
    return {
        'label': run.label,
        'selected': len(run.selected),
        'collected': run.collected_total,
        'duration': round(run.duration, 2),
        'awscli_file': run.awscli_file,
        'pytest_exit': run.returncode,
    }
