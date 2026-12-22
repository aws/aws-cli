# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Rule authoring API: violations, rule base classes, file contexts and
the rule registry.

A rule is a class that subclasses one of the kinds below and is
decorated with ``@register``:

* ``AstRule``: Python files; ``check(ctx)`` may use ``ctx.tree``.
* ``RegexRule``: any text file; set ``pattern`` and ``message`` or
  override ``check(ctx)``.
* ``FileRule``: any file; ``check(ctx)`` reads ``ctx.text``.

``check`` yields ``Violation`` objects, normally built with
``ctx.violation(...)``.
"""

import ast
import functools
import io
import re
import tokenize
import warnings

KINDS = ('ast', 'regex', 'file')
SEVERITIES = ('error', 'warning')

# How a diff_only rule is scoped in --diff mode.
#   lines: keep violations on added lines only (new files: every line).
#   file: check every changed file in full; the rule itself may consult
#       ctx.is_added(line) for finer scoping.
#   new-vs-base: also run the rule on the merge-base version of the file
#       and report only violations whose ``key`` is new.  Catches, for
#       example, an import that became unused because its use was deleted.
DIFF_SCOPES = ('lines', 'file', 'new-vs-base')

# Non-Python file types whose comments start with '#'.
HASH_COMMENT_SUFFIXES = (
    '.yml',
    '.yaml',
    '.toml',
    '.cfg',
    '.ini',
    '.sh',
    '.txt',
    '.in',
)

_HASH_COMMENT_RE = re.compile(r'(?:^|\s)(#)')

RULE_ID_RE = re.compile(r'^[a-z][a-z0-9]*(-[a-zA-Z0-9]+)*$')


class Violation:
    __slots__ = (
        'rule',
        'path',
        'line',
        'col',
        'message',
        'fix',
        'severity',
        'key',
        'suppress_lines',
    )

    def __init__(
        self,
        rule,
        path,
        line,
        col,
        message,
        fix=None,
        severity='error',
        key=None,
    ):
        self.rule = rule
        self.path = path
        self.line = int(line)
        self.col = int(col)
        self.message = message
        self.fix = fix
        self.severity = severity
        # Stable identity used by diff_scope='new-vs-base'.  Must not
        # contain line numbers, since those shift between base and HEAD.
        self.key = key if key is not None else message
        # Extra lines whose suppression comments also cover this
        # violation (e.g. the first line of a multi-line statement).
        self.suppress_lines = ()

    def sort_key(self):
        return (self.path, self.line, self.col, self.rule, self.message)

    def as_dict(self):
        return {
            'path': self.path,
            'line': self.line,
            'col': self.col,
            'rule': self.rule,
            'severity': self.severity,
            'message': self.message,
            'fix': self.fix,
        }

    def format_text(self):
        msg = self.message
        if self.severity == 'warning':
            msg = f'warning: {msg}'
        if self.fix:
            msg = f'{msg} (fix: {self.fix})'
        return f'{self.path}:{self.line}:{self.col}: {self.rule} {msg}'

    def __repr__(self):
        return f'Violation({self.format_text()!r})'


@functools.cache
def _glob_regex(pattern):
    """Translate a path glob to a regex.

    ``**`` matches any number of path segments (including none), ``*``
    and ``?`` never match ``/``, and ``[...]`` is a character class.
    """
    out = []
    i = 0
    n = len(pattern)
    while i < n:
        c = pattern[i]
        if pattern.startswith('**/', i):
            out.append('(?:[^/]+/)*')
            i += 3
        elif pattern.startswith('**', i):
            out.append('.*')
            i += 2
        elif c == '*':
            out.append('[^/]*')
            i += 1
        elif c == '?':
            out.append('[^/]')
            i += 1
        elif c == '[':
            j = pattern.find(']', i + 1)
            if j == -1:
                out.append(re.escape(c))
                i += 1
            else:
                body = pattern[i + 1 : j].replace('\\', '\\\\')
                if body.startswith('!'):
                    body = '^' + body[1:]
                out.append(f'[{body}]')
                i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile('^' + ''.join(out) + r'\Z')


def glob_match(path, pattern):
    return _glob_regex(pattern).match(path) is not None


def match_any(path, patterns):
    return any(glob_match(path, p) for p in patterns)


# Paths no rule ever looks at: generated, vendored or build output, and
# the linter's own test fixtures.
GLOBAL_EXCLUDES = (
    '.git/**',
    '.pytest_cache/**',
    '.ruff_cache/**',
    '.mypy_cache/**',
    '.tox/**',
    '.nox/**',
    '.venv/**',
    'venv/**',
    'build/**',
    'dist/**',
    '**/__pycache__/**',
    '**/*.egg-info/**',
    'awscli/botocore/vendored/**',
    'tests/lint/fixtures/**',
)


class Rule:
    """Base class for all rules.  Subclasses set the class attributes."""

    #: Kebab-case identifier used in output and suppressions.
    id = None
    #: One-line summary.
    title = None
    #: Why the rule exists, citing the review evidence.
    rationale = None
    #: Pull request numbers where reviewers asked for this.
    evidence_prs = ()
    #: Globs (relative to the repo root) of files the rule checks.
    scope = ()
    #: Globs excluded from ``scope``.
    exclude = ()
    #: One of KINDS; set by the kind base classes.
    kind = None
    #: In --diff mode, only flag what the change introduced.
    diff_only = True
    #: One of DIFF_SCOPES; only meaningful when diff_only is true.
    diff_scope = 'lines'
    #: Default fix hint attached to violations.
    fix = None
    #: Default severity of violations ('error' or 'warning').
    severity = 'error'
    #: ruff/flake8 codes whose noqa comment (``noqa: CODE``) also
    #: suppresses this rule, for rules that port a ruff check.
    noqa_codes = ()

    def applies_to(self, path):
        return match_any(path, self.scope) and not match_any(
            path, self.exclude
        )

    def check(self, ctx):
        raise NotImplementedError

    @classmethod
    def describe(cls):
        return {
            'id': cls.id,
            'kind': cls.kind,
            'title': cls.title,
            'rationale': cls.rationale,
            'evidence_prs': list(cls.evidence_prs),
            'scope': list(cls.scope),
            'exclude': list(cls.exclude),
            'diff_only': cls.diff_only,
            'diff_scope': cls.diff_scope,
            'severity': cls.severity,
            'fix': cls.fix,
        }


class AstRule(Rule):
    kind = 'ast'


class FileRule(Rule):
    kind = 'file'


class RegexRule(Rule):
    """Flags every match of ``pattern`` on each line.

    Set ``pattern`` (a string or compiled regex) and ``message``; or
    override ``check``.  The message may use ``{match}``.
    """

    kind = 'regex'
    pattern = None
    message = None

    def check(self, ctx):
        regex = self.pattern
        if isinstance(regex, str):
            regex = re.compile(regex)
        for lineno, line in enumerate(ctx.lines, 1):
            for m in regex.finditer(line):
                yield ctx.violation(
                    lineno,
                    self.message.format(match=m.group(0)),
                    col=m.start() + 1,
                )


_REGISTRY = {}


class RuleDefinitionError(Exception):
    pass


def register(cls):
    """Class decorator that validates and registers a rule."""
    problems = []
    if not cls.id or not RULE_ID_RE.match(cls.id):
        problems.append(f'id {cls.id!r} must be kebab-case')
    if cls.kind not in KINDS:
        problems.append(f'kind {cls.kind!r} must be one of {KINDS}')
    if not cls.title:
        problems.append('title is required')
    if not cls.rationale:
        problems.append('rationale is required')
    if not isinstance(cls.evidence_prs, tuple):
        problems.append('evidence_prs must be a tuple of PR numbers')
    if not cls.scope or isinstance(cls.scope, str):
        problems.append('scope must be a non-empty tuple of globs')
    if isinstance(cls.exclude, str):
        problems.append('exclude must be a tuple of globs')
    if cls.diff_scope not in DIFF_SCOPES:
        problems.append(f'diff_scope must be one of {DIFF_SCOPES}')
    if cls.severity not in SEVERITIES:
        problems.append(f'severity must be one of {SEVERITIES}')
    if cls.id in _REGISTRY and _REGISTRY[cls.id] is not cls:
        problems.append(f'duplicate rule id {cls.id!r}')
    if problems:
        raise RuleDefinitionError(f'{cls.__name__}: ' + '; '.join(problems))
    _REGISTRY[cls.id] = cls
    return cls


def registered_rules():
    return dict(_REGISTRY)


class ParseFailure(Exception):
    def __init__(self, line, col, message):
        super().__init__(message)
        self.line = line
        self.col = col
        self.message = message


class FileContext:
    """Everything a rule may look at for one file.

    Attributes:
        path: repo-relative POSIX path.
        text: decoded file contents ('' for binary files).
        lines: the text split into lines (no line endings).
        tree: parsed ``ast.Module`` (Python files only; lazily parsed).
        status: 'A' (new), 'M', 'R' (renamed) or None in --all mode.
        old_path: pre-rename path for status 'R'.
        added_lines: set of added 1-based line numbers, or None in
            --all mode (meaning "treat every line as added").
        removed_lines: texts of lines the diff removed ([] in --all).
        diff_mode: True when running with --diff.
        root: absolute repo root, or None for in-memory snippets.
    """

    def __init__(
        self,
        path,
        text,
        status=None,
        old_path=None,
        added_lines=None,
        removed_lines=(),
        diff_mode=False,
        is_binary=False,
        root=None,
    ):
        self.path = path
        self.root = root
        self.text = text
        self.status = status
        self.old_path = old_path
        self.added_lines = added_lines
        self.removed_lines = list(removed_lines)
        self.diff_mode = diff_mode
        self.is_binary = is_binary
        self._rule = None

    @property
    def is_new(self):
        return self.status == 'A'

    def is_added(self, line):
        if self.added_lines is None:
            return True
        return line in self.added_lines

    @functools.cached_property
    def lines(self):
        """Lines split on '\\n' only (so numbering matches git), with one
        trailing '\\r' removed from each."""
        if not self.text:
            return []
        parts = self.text.split('\n')
        if parts[-1] == '':
            parts.pop()
        return [p[:-1] if p.endswith('\r') else p for p in parts]

    @functools.cached_property
    def tree(self):
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            try:
                return ast.parse(self.text, filename=self.path)
            except SyntaxError as e:
                raise ParseFailure(
                    e.lineno or 1, (e.offset or 0) or 1, e.msg
                ) from None
            except ValueError as e:
                raise ParseFailure(1, 1, str(e)) from None

    @functools.cached_property
    def comments(self):
        """Map line -> (col, comment text).  Python files use tokenize, so
        '#' inside strings is ignored.  Other files with '#' comments
        (HASH_COMMENT_SUFFIXES): from the first '#' that starts the line
        or follows whitespace.  Formats without '#' comments (md, rst, json) have none."""
        result = {}
        if self.path.endswith('.py'):
            try:
                tokens = tokenize.generate_tokens(
                    io.StringIO(self.text).readline
                )
                for tok in tokens:
                    if tok.type == tokenize.COMMENT:
                        result[tok.start[0]] = (tok.start[1], tok.string)
            except (tokenize.TokenError, SyntaxError, IndentationError):
                pass
            return result
        if not self.path.endswith(HASH_COMMENT_SUFFIXES):
            return result
        for lineno, line in enumerate(self.lines, 1):
            m = _HASH_COMMENT_RE.search(line)
            if m:
                result[lineno] = (m.start(1), line[m.start(1) :])
        return result

    def code_line_is_comment_only(self, line):
        if line < 1 or line > len(self.lines):
            return False
        return self.lines[line - 1].lstrip().startswith('#')

    def violation(
        self, where, message, col=None, fix=None, severity=None, key=None
    ):
        """Build a Violation for the rule currently being run.

        ``where`` is an AST node (line/col taken from it) or a 1-based
        line number.  ``col`` is 1-based.
        """
        rule = self._rule
        if isinstance(where, int):
            line = where
            column = col if col is not None else 1
        else:
            line = getattr(where, 'lineno', 1)
            column = (
                col if col is not None else getattr(where, 'col_offset', 0) + 1
            )
        return Violation(
            rule.id,
            self.path,
            line,
            column,
            message,
            fix=fix if fix is not None else rule.fix,
            severity=severity or rule.severity,
            key=key,
        )


class FileChange:
    """One entry of the change set: ``status`` is A, M, R, D or T."""

    __slots__ = ('path', 'status', 'old_path', 'added', 'removed')

    def __init__(self, path, status, old_path=None):
        self.path = path
        self.status = status
        self.old_path = old_path
        self.added = set()
        self.removed = []

    def __repr__(self):
        return f'FileChange({self.status} {self.path})'
