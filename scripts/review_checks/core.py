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
"""The rule API: violations, the Rule base class, the registry and the
per-file context handed to rules."""

import ast
import dataclasses
import functools
import io
import re
import tokenize
import warnings

RULE_ID_RE = re.compile(r'^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$')

# File suffixes whose comments start with '#' (Python is tokenized).
HASH_COMMENT_SUFFIXES = (
    '.yml',
    '.yaml',
    '.toml',
    '.cfg',
    '.ini',
    '.sh',
    '.bash',
)
RST_SUFFIXES = ('.rst',)

BOM = '\ufeff'
_HASH_COMMENT_RE = re.compile(r'(?:^\ufeff?|\s)#')
_RST_COMMENT_RE = re.compile(r'^\ufeff?\s*\.\.(?:\s|$)')


@dataclasses.dataclass(frozen=True)
class Violation:
    path: str
    line: int
    col: int
    rule_id: str
    message: str

    def sort_key(self):
        return (self.path, self.line, self.col, self.rule_id, self.message)

    def format_text(self):
        location = f'{self.path}:{self.line}:{self.col}'
        return f'{location}: {self.rule_id} {self.message}'


@functools.cache
def _glob_regex(pattern):
    """Translate a path glob to a regex.

    ``**/`` matches zero or more directories, a trailing ``**`` matches
    anything, and ``*``, ``?`` and ``[...]`` (or ``[!...]``) never match
    ``/``.
    """
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith('**/', i):
            out.append('(?:[^/]+/)*')
            i += 3
        elif pattern.startswith('**', i):
            out.append('.*')
            i += 2
        elif pattern[i] == '*':
            out.append('[^/]*')
            i += 1
        elif pattern[i] == '?':
            out.append('[^/]')
            i += 1
        elif pattern[i] == '[' and ']' in pattern[i + 2 :]:
            end = pattern.index(']', i + 2)
            body = re.sub(r'([\\\[&~|^])', r'\\\1', pattern[i + 1 : end])
            if body.startswith('!'):
                body = '^' + body[1:]
            out.append(f'(?!/)[{body}]')
            i = end + 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile(''.join(out) + r'\Z')


def glob_match(path, pattern):
    """Match a repo-relative ``/``-separated path against a glob."""
    return _glob_regex(pattern).match(path) is not None


def match_any(path, patterns):
    return any(glob_match(path, p) for p in patterns)


class Rule:
    """Base class for rules; subclasses set the attributes and ``check``."""

    #: Kebab-case identifier used in output and suppressions.
    id = None
    #: One-line summary.
    title = None
    #: One-sentence reason for the rule.
    why = None
    #: Review comment URL(s) the rule comes from.
    source = ()
    #: Repo-relative globs of the files the rule checks.
    scope = ()
    #: Globs removed from ``scope``.
    exclude = ()
    #: The rule uses ``ctx.tree``; files that do not parse are reported
    #: once as ``parse-error`` instead of being checked.
    python = False

    def applies_to(self, path):
        return match_any(path, self.scope) and not match_any(
            path, self.exclude
        )

    def check(self, ctx):
        """Yield ``Violation`` objects, built with ``ctx.violation``."""
        raise NotImplementedError


class RuleDefinitionError(Exception):
    pass


def _is_glob_tuple(value):
    return isinstance(value, tuple) and all(
        isinstance(v, str) and v for v in value
    )


def _globs(value):
    return value if _is_glob_tuple(value) else ()


class Registry:
    def __init__(self):
        self._rules = {}

    def register(self, cls):
        """Class decorator that validates and registers a rule."""
        problems = []
        if not isinstance(cls.id, str) or not RULE_ID_RE.match(cls.id):
            problems.append(f'id {cls.id!r} must be kebab-case')
        elif cls.id in self._rules and self._rules[cls.id] is not cls:
            problems.append(f'duplicate rule id {cls.id!r}')
        for attr in ('title', 'why'):
            if not isinstance(getattr(cls, attr), str) or not getattr(
                cls, attr
            ):
                problems.append(f'{attr} must be a non-empty string')
        for attr in ('source', 'scope'):
            if not getattr(cls, attr) or not _is_glob_tuple(
                getattr(cls, attr)
            ):
                problems.append(f'{attr} must be a non-empty tuple of strings')
        if not _is_glob_tuple(cls.exclude):
            problems.append('exclude must be a tuple of strings')
        for pattern in _globs(cls.scope) + _globs(cls.exclude):
            try:
                _glob_regex(pattern)
            except re.error as e:
                problems.append(f'bad glob {pattern!r}: {e}')
        if problems:
            raise RuleDefinitionError(
                f'{cls.__name__}: ' + '; '.join(problems)
            )
        self._rules[cls.id] = cls
        return cls

    def rules(self):
        return dict(self._rules)


_REGISTRY = Registry()
register = _REGISTRY.register
registered_rules = _REGISTRY.rules


class ParseFailure(Exception):
    def __init__(self, line, col, message):
        super().__init__(message)
        self.line = line
        self.col = col
        self.message = message


@dataclasses.dataclass(frozen=True)
class Comment:
    line: int
    col: int  # 1-based
    text: str
    own_line: bool  # nothing but whitespace before it on its line


class FileContext:
    """What a rule sees for one file.

    ``path`` is repo-relative with ``/`` separators.  ``text`` is the
    decoded contents with the original line endings, so text rules can
    look for ``\\r\\n`` or a missing final newline.  ``lines`` holds the
    lines without their endings, split on ``\\n`` so line numbers match
    git and ``ast``.
    """

    def __init__(self, path, text):
        self.path = path
        self.text = text
        self.rule = None

    @functools.cached_property
    def lines(self):
        parts = self.text.split('\n')
        if parts[-1] == '':
            parts.pop()
        return [p[:-1] if p.endswith('\r') else p for p in parts]

    @property
    def is_python(self):
        if self.path.endswith(('.py', '.pyi')):
            return True
        first = self.lines[0].lstrip(BOM) if self.lines else ''
        return first.startswith('#!') and 'python' in first

    @functools.cached_property
    def tree(self):
        """The parsed ``ast.Module``; raises ``ParseFailure``.

        The original bytes are parsed, so a BOM or a coding declaration
        is handled the way Python handles it.
        """
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            try:
                source = self.text.encode('utf-8', 'surrogateescape')
                return ast.parse(
                    source, filename=self.path, feature_version=(3, 9)
                )
            except SyntaxError as e:
                raise ParseFailure(e.lineno or 1, e.offset or 1, e.msg)
            except (ValueError, UnicodeError) as e:
                raise ParseFailure(1, 1, str(e))

    @functools.cached_property
    def comments(self):
        """The file's comments, in order, as ``Comment`` objects.

        Python uses ``tokenize`` so ``#`` inside strings is ignored.
        ``#`` formats take the first ``#`` at the start of a line or after
        whitespace.  reStructuredText comments are lines starting with
        ``..``.  Other formats have no comments.
        """
        if self.is_python:
            return self._python_comments()
        if self.path.endswith(RST_SUFFIXES):
            regex = _RST_COMMENT_RE
        elif self.path.endswith(HASH_COMMENT_SUFFIXES) or (
            self.lines and self.lines[0].lstrip(BOM).startswith('#!')
        ):
            regex = _HASH_COMMENT_RE
        else:
            return []
        result = []
        for lineno, line in enumerate(self.lines, 1):
            m = regex.search(line)
            if m:
                rest = line[m.start() :].lstrip().lstrip(BOM)
                start = len(line) - len(rest)
                result.append(
                    Comment(
                        lineno,
                        start + 1,
                        line[start:],
                        not line[:start].lstrip(BOM).strip(),
                    )
                )
        return result

    def _python_comments(self):
        result = []
        bom = int(self.text.startswith(BOM))
        readline = io.StringIO(self.text[bom:]).readline
        try:
            for tok in tokenize.generate_tokens(readline):
                if tok.type == tokenize.COMMENT:
                    line, col = tok.start
                    result.append(
                        Comment(
                            line,
                            col + 1 + (bom if line == 1 else 0),
                            tok.string,
                            not tok.line[:col].strip(),
                        )
                    )
        except (tokenize.TokenError, SyntaxError):
            pass
        return result

    def violation(self, where, message, col=None):
        """Build a violation of the running rule.

        ``where`` is an AST node or a 1-based line number; ``col`` is
        1-based, counts characters and defaults to the node's column (or 1).
        """
        if isinstance(where, int):
            line = where
            column = col or 1
        else:
            line = where.lineno
            column = col or self._char_col(line, where.col_offset)
        return Violation(self.path, line, column, self.rule.id, message)

    def _char_col(self, line, byte_offset):
        """Turn an ``ast`` column (UTF-8 bytes, after any BOM) into a
        1-based character column of ``lines``."""
        text = self.lines[line - 1] if 0 < line <= len(self.lines) else ''
        bom = int(line == 1 and text.startswith(BOM))
        data = text[bom:].encode('utf-8', 'surrogateescape')
        prefix = data[:byte_offset].decode('utf-8', 'surrogateescape')
        return bom + len(prefix) + 1
