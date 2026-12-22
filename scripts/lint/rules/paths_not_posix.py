# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import re

from lint.astutil import ancestors, parent_map
from lint.core import AstRule, register
from lint.rules._shared_ast import dotted_name

PATH_FUNCS = frozenset(
    (
        'open',
        'os.path.expanduser',
        'os.path.join',
        'os.path.exists',
        'os.path.isfile',
        'os.path.isdir',
        'os.makedirs',
        'Path',
        'pathlib.Path',
        'expanduser',
    )
)
DOC_KEYWORDS = frozenset(('help_text', 'help', 'description'))
DOC_NAME_RE = re.compile(r'DESCRIPTION|SYNOPSIS|HELP|USAGE|EXAMPLE', re.I)


# A whole string that is a home-relative path, not prose mentioning one.
_BARE_HOME_PATH_RE = re.compile(r'~/\S*')


def _posix_literal(value):
    if value.startswith(('http://', 'https://')):
        return False
    return value.startswith('~/') or '/.aws/' in value


def _in_doc_context(node, parents):
    """The string is help/description text, not a path."""
    for anc in ancestors(node, parents):
        if isinstance(anc, ast.keyword) and anc.arg in DOC_KEYWORDS:
            return True
        if isinstance(anc, (ast.Assign, ast.AnnAssign)):
            targets = (
                anc.targets if isinstance(anc, ast.Assign) else [anc.target]
            )
            for t in targets:
                name = dotted_name(t)
                if name and DOC_NAME_RE.search(name.rsplit('.', 1)[-1]):
                    return True
            return False
        if isinstance(anc, ast.stmt):
            return False
    return False


@register
class PathsNotHardcodedPosix(AstRule):
    id = 'paths-not-hardcoded-posix'
    title = (
        "Build ~/.aws and home paths with os.path.join, not hard-coded "
        "'~/...' strings with '/'"
    )
    rationale = (
        "Hard-coded '~/...' paths give mixed separators on Windows. In PR "
        "10917 `return f'~/{self.skills_paths[0]}'` made the configure "
        'wizard list `~\\.claude\\skills` next to `~/.cline/skills`; in PR '
        '10985 the reviewer asked for `os.path.join(os.path.expanduser('
        '"~"), ".aws", ...)` "rather than hard coded path"; PR 11038 '
        "printed '~/.aws' while AWS_CONFIG_FILE pointed elsewhere. Only "
        'path arguments, f-string labels and names bound to a bare '
        "'~/...' string (PR 10985's `_SSO_CACHE_SHOWN = "
        "'~/.aws/sso/cache'`) are checked: prose and help text are not."
    )
    evidence_prs = (10917, 10985, 11038)
    scope = ('awscli/customizations/**/*.py',)
    diff_only = True
    diff_scope = 'lines'
    fix = (
        "use os.path.join(os.path.expanduser('~'), '.aws', ...) for paths "
        'and a shared collapse_home(os.path.join(...)) helper for labels'
    )

    def check(self, ctx):
        tree = ctx.tree
        parents = parent_map(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = dotted_name(node.func)
                if name not in PATH_FUNCS:
                    continue
                for arg in node.args:
                    if (
                        isinstance(arg, ast.Constant)
                        and isinstance(arg.value, str)
                        and _posix_literal(arg.value)
                    ):
                        yield ctx.violation(
                            arg,
                            f'hard-coded POSIX path {arg.value!r} passed '
                            f'to `{name}`',
                        )
            elif (
                isinstance(node, (ast.Assign, ast.AnnAssign))
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
                and _BARE_HOME_PATH_RE.fullmatch(node.value.value)
            ):
                targets = (
                    node.targets
                    if isinstance(node, ast.Assign)
                    else [node.target]
                )
                names = [t.id for t in targets if isinstance(t, ast.Name)]
                if not names or any(DOC_NAME_RE.search(n) for n in names):
                    continue
                yield ctx.violation(
                    node.value,
                    f'`{names[0]}` hard-codes the POSIX path '
                    f'{node.value.value!r}',
                )
            elif isinstance(node, ast.JoinedStr) and node.values:
                first = node.values[0]
                if not (
                    isinstance(first, ast.Constant)
                    and isinstance(first.value, str)
                    and first.value.startswith('~/')
                ):
                    continue
                if not any(
                    isinstance(v, ast.FormattedValue) for v in node.values
                ):
                    continue
                if _in_doc_context(node, parents):
                    continue
                yield ctx.violation(
                    node,
                    "f-string builds a '~/...' path label with '/' "
                    'separators',
                )
