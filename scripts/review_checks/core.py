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
import dataclasses
import functools
import io
import re
import tokenize
import warnings

BOM = '\ufeff'
_TYPES_BY_SUFFIX = {
    '.py': 'python',
    '.rst': 'rst',
    '.json': 'json',
    '.yml': 'yaml',
    '.yaml': 'yaml',
    '.toml': 'toml',
    '.cfg': 'ini',
    '.ini': 'ini',
    '.sh': 'shell',
    '.md': 'markdown',
    '.txt': 'text',
    '.xml': 'xml',
    '.html': 'html',
}
_TYPES_BY_NAME = {'Dockerfile': 'dockerfile', 'Makefile': 'makefile'}
_HASH_COMMENT_TYPES = frozenset(
    ('yaml', 'toml', 'ini', 'shell', 'dockerfile', 'makefile')
)
_HASH_COMMENT_RE = re.compile(r'(?:^|\s)(#.*)')
_RST_COMMENT_RE = re.compile(r'^\s*(\.\.(?:\s.*)?)$')
_GLOB_PARTS = {'**/': '(?:[^/]+/)*', '**': '.*', '*': '[^/]*'}


@dataclasses.dataclass(frozen=True, order=True)
class Violation:
    path: str
    line: int
    col: int
    rule_id: str
    message: str

    def __str__(self):
        return (
            f'{self.path}:{self.line}:{self.col}: {self.rule_id} '
            f'{self.message}'
        )


@functools.cache
def _glob_regex(pattern):
    """``**/`` matches any number of directories, a trailing ``**``
    matches anything, and ``*`` matches within one directory."""
    parts = re.split(r'(\*\*/|\*\*|\*)', pattern)
    regex = ''.join(_GLOB_PARTS.get(p, re.escape(p)) for p in parts)
    return re.compile(regex + r'\Z')


def match_any(path, patterns):
    return any(_glob_regex(p).match(path) for p in patterns)


class Rule:
    """Base class for rules; subclasses set the attributes and ``check``."""

    #: Kebab-case identifier used in output and suppressions.
    id = None
    #: One-line summary shown by ``--list``.
    title = None
    #: Repo-relative globs of the files the rule checks.
    scope = ()
    #: Globs removed from ``scope``.
    exclude = ()

    def applies_to(self, path):
        return match_any(path, self.scope) and not match_any(
            path, self.exclude
        )

    def check(self, ctx):
        """Yield violations built with ``ctx.violation``."""
        raise NotImplementedError


_RULES = {}


def register(cls):
    """Class decorator that adds a rule to the registry."""
    if _RULES.get(cls.id, cls) is not cls:
        raise ValueError(f'duplicate rule id {cls.id!r}')
    _RULES[cls.id] = cls
    return cls


def registered_rules():
    return dict(_RULES)


class ParseFailure(Exception):
    def __init__(self, line, col, message):
        super().__init__(message)
        self.line = line
        self.col = col
        self.message = message


@dataclasses.dataclass(frozen=True)
class Comment:
    line: int
    text: str
    own_line: bool  # nothing but whitespace before it on its line


class FileContext:
    """What a rule sees for one file.

    ``path`` is repo-relative with ``/`` separators.  ``text`` keeps the
    original line endings; ``lines`` are split on ``\\n`` without them.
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

    @functools.cached_property
    def file_type(self):
        """``'python'``, ``'rst'``, ``'yaml'``, ... from the file name, or
        the shebang of a script without a suffix; None if unknown."""
        name = self.path.rsplit('/', 1)[-1]
        suffix = name[name.rfind('.') :] if '.' in name else ''
        if suffix:
            return _TYPES_BY_SUFFIX.get(suffix)
        if name in _TYPES_BY_NAME:
            return _TYPES_BY_NAME[name]
        first = self.lines[0].lstrip(BOM) if self.lines else ''
        if first.startswith('#!'):
            if 'python' in first:
                return 'python'
            if first.rstrip().endswith(('sh', 'bash')):
                return 'shell'
        return None

    @functools.cached_property
    def tree(self):
        """The ``ast.Module`` as Python 3.9 parses it.  If the file does not
        parse, the rule stops and the file gets one ``parse-error``."""
        source = self.text.encode('utf-8', 'surrogateescape')
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            try:
                return ast.parse(
                    source, filename=self.path, feature_version=(3, 9)
                )
            except SyntaxError as e:
                raise ParseFailure(e.lineno or 1, e.offset or 1, e.msg)
            except ValueError as e:
                raise ParseFailure(1, 1, str(e))

    @functools.cached_property
    def comments(self):
        """The file's comments, for file types that have them.  Python is
        tokenized, so ``#`` inside strings is not a comment."""
        if self.file_type == 'python':
            return self._python_comments()
        if self.file_type == 'rst':
            regex = _RST_COMMENT_RE
        elif self.file_type in _HASH_COMMENT_TYPES:
            regex = _HASH_COMMENT_RE
        else:
            return []
        result = []
        for lineno, line in enumerate(self.lines, 1):
            m = regex.search(line.lstrip(BOM))
            if m:
                text = m.group(1)
                own_line = not line.lstrip(BOM)[: m.start(1)].strip()
                result.append(Comment(lineno, text, own_line))
        return result

    def _python_comments(self):
        result = []
        readline = io.StringIO(self.text.lstrip(BOM)).readline
        try:
            for tok in tokenize.generate_tokens(readline):
                if tok.type == tokenize.COMMENT:
                    own_line = not tok.line[: tok.start[1]].strip()
                    result.append(Comment(tok.start[0], tok.string, own_line))
        except (tokenize.TokenError, SyntaxError):
            pass
        return result

    def violation(self, where, message, col=None):
        """A violation of the running rule at an AST node or a 1-based
        line; ``col`` is 1-based."""
        if isinstance(where, int):
            line, default_col = where, 1
        else:
            line, default_col = where.lineno, where.col_offset + 1
        return Violation(
            self.path, line, col or default_col, self.rule.id, message
        )
