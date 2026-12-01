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
"""A command named in an ``aws amplifygen3`` help page is an inline literal.

Help text is reStructuredText. An inline literal (````aws amplifygen3 deploy````)
renders bold on macOS and Linux and in double quotes on Windows, so the
command stands out from the sentence on every platform. A command in single
or double quotes, or bare inside a sentence, renders as plain prose.

Help text is what the help system renders:

- a command's DESCRIPTION, SYNOPSIS and EXAMPLES, and any other name
  containing HELP;
- a ``help_text``, ``description``, ``summary``, ``synopsis`` or
  ``examples`` entry or keyword;
- what a function named for a description, examples, help or synopsis
  returns;
- a string constant that any of these names (``... + PSQL_NOTE``);
- the example files under ``awscli/examples/amplifygen3``.

Errors, hints and other messages are not help text. Neither are docstrings
or comments.

The scan finds two kinds of command reference:

- ``aws amplifygen3 <command>`` (or ``amplifygen3 <command>``) anywhere;
- a short name in quotes or backticks: a path of two or more command
  names (``"db report"``), or, in a group's DESCRIPTION, the name of one
  of its subcommands (``"token"`` in the ``db`` group).

A command is allowed outside an inline literal in two places. One is a
literal block (the indented lines after a line ending in ``::``), which
renders as a code sample. The other is a paragraph that holds only the
command, meant to be copied, such as a SYNOPSIS.

The same rules run twice. The source scan points at a file and line. The
page scan reads every page the help system renders, so it also catches help
the source scan's naming rules miss (a ``SUMMARY`` class attribute, a
command built from a variable).
"""

import ast
import functools
import inspect
import io
import pathlib
import re
import unittest

from docutils import nodes
from docutils.core import publish_doctree

import awscli
from awscli.clidocs import EXAMPLES_DIR
from awscli.customizations.amplifygen3.amplify_command import AmplifyCommand
from awscli.customizations.amplifygen3.logs.logs import LogsCommand
from awscli.customizations.amplifygen3.logs.logs import (
    _get_subcommands as logs_subcommands,
)
from awscli.testutils import BaseAWSHelpOutputTest

SOURCE_ROOT = pathlib.Path(awscli.__file__).parent.parent
PACKAGE = SOURCE_ROOT / 'awscli' / 'customizations' / 'amplifygen3'
EXAMPLES = pathlib.Path(EXAMPLES_DIR) / 'amplifygen3'

#: ``aws amplifygen3 <word>``, or ``amplifygen3 <word>``.
REFERENCE = re.compile(r'(?<![\w./-])(?:aws )?amplifygen3 [a-z][a-z0-9-]*')
#: Text in single quotes, double quotes or backticks, on one line.
QUOTED = re.compile(r"""(?<![\w`])(['"`])([a-z][a-z0-9 -]*[a-z0-9])\1""")
QUOTE_FORMS = {"'": 'single quotes', '"': 'double quotes', '`': 'backticks'}
HELP_NAME = re.compile(r'DESCRIPTION|SYNOPSIS|EXAMPLES|HELP|SUMMARY', re.I)
HELP_FUNCTION = re.compile(r'description|examples|help|synopsis', re.I)
HELP_KEYS = {'help_text', 'description', 'synopsis', 'examples', 'summary'}

#: Help text that names a command outside an inline literal on purpose,
#: keyed by (path from the source root, the quoted or matched text), with
#: the reason.
ALLOWED = {}


@functools.cache
def _command_tree():
    """Each command path's subcommand names, by path and by class.

    Also returns the paths reached without an alias (``integ`` for
    ``integration``), one per help page.
    """
    paths, children, pages = {}, {}, set()

    def walk(command_class, words, via_alias):
        # A typed integration command is a functools.partial of its class.
        cls = getattr(command_class, 'func', command_class)
        # The logs group fills its table on first use, which needs a session.
        entries = (
            logs_subcommands()
            if cls is LogsCommand
            else command_class(None).SUBCOMMANDS
        )
        key = (
            pathlib.Path(inspect.getsourcefile(cls)).resolve(),
            cls.__name__,
        )
        names = {e['name'] for e in entries}
        paths[tuple(words)] = names
        if not via_alias:
            pages.add(tuple(words))
        children.setdefault(key, set()).update(names)
        for entry in entries:
            walk(
                entry['command_class'],
                words + [entry['name']],
                via_alias or bool(entry.get('alias')),
            )

    walk(AmplifyCommand, [], False)
    return paths, children, pages


def _name(node):
    """The name a Name or Attribute node reads, else None."""
    return getattr(node, 'id', None) or getattr(node, 'attr', None)


def _flatten(node):
    """The text of a string expression; a non-literal part reads ``{}``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return ''.join(_flatten(v) for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _flatten(node.left) + _flatten(node.right)
    return '{}'


def _is_text(node):
    """True for a string literal, an f-string, or a ``+`` chain holding one."""
    if isinstance(node, ast.JoinedStr) or (
        isinstance(node, ast.Constant) and isinstance(node.value, str)
    ):
        return True
    return (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Add)
        and (_is_text(node.left) or _is_text(node.right))
    )


def _texts(node):
    """Each string expression under *node*, a ``+`` chain counting as one."""
    if _is_text(node):
        yield node
        return
    for child in ast.iter_child_nodes(node):
        yield from _texts(child)


def _help_roots(tree):
    """(expression, owning class name) for each help context in a module.

    The class name is set only for a DESCRIPTION assigned in a class body.
    """
    owners = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            owners.update(
                (id(statement), node.name) for statement in node.body
            )
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value:
            targets = (
                node.targets if isinstance(node, ast.Assign) else [node.target]
            )
            names = [_name(t) or '' for t in targets]
            if any(HELP_NAME.search(name) for name in names):
                owner = (
                    owners.get(id(node)) if 'DESCRIPTION' in names else None
                )
                yield node.value, owner
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value in HELP_KEYS:
                    yield value, None
        elif isinstance(node, ast.keyword) and node.arg in HELP_KEYS:
            yield node.value, None
        elif isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) and HELP_FUNCTION.search(node.name):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Return) and sub.value is not None:
                    yield sub.value, None


def _text_constants(trees):
    """Module-level string constants by name: (path, value) pairs."""
    constants = {}
    for path, tree in trees:
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and _is_text(node.value)
            ):
                constants.setdefault(node.targets[0].id, []).append(
                    (path, node.value)
                )
    return constants


@functools.cache
def _help_texts():
    """(path, first line, last line, owner, text) for each help text.

    A string constant that help text names (``... + PSQL_NOTE``) is help
    text too, wherever it is defined.

    For Python, the lines are those of the string expression: line breaks
    inside the text are not source lines. An example file is one text
    starting at line 1.
    """
    trees = [
        (path, ast.parse(path.read_text(encoding='utf-8'), str(path)))
        for path in sorted(PACKAGE.rglob('*.py'))
    ]
    constants = _text_constants(trees)
    pending = [
        (path, root, owner)
        for path, tree in trees
        for root, owner in _help_roots(tree)
    ]
    seen, texts = set(), []
    # The loop appends the constants each root names, so they are read too.
    for path, root, owner in pending:
        if id(root) in seen:
            continue
        seen.add(id(root))
        texts += [
            (path, node.lineno, node.end_lineno, owner, _flatten(node))
            for node in _texts(root)
        ]
        for sub in ast.walk(root):
            pending += [
                (where, value, None)
                for where, value in constants.get(_name(sub), ())
            ]
    for path in sorted(EXAMPLES.rglob('*.rst')):
        text = path.read_text(encoding='utf-8')
        texts.append((path, 1, text.count('\n') + 1, None, text))
    return tuple(texts)


@functools.cache
def _source_lines(path):
    return path.read_text(encoding='utf-8').split('\n')


def _prose_lines(text):
    """(line offset, line, alone) for each line of *text* outside a literal
    block. *alone* is True for a line that is a paragraph of its own."""
    lines = text.split('\n')
    block_indent = None
    for offset, line in enumerate(lines):
        indent = len(line) - len(line.lstrip())
        if block_indent is not None:
            if not line.strip() or indent > block_indent:
                continue
            block_indent = None
        neighbours = (
            lines[max(0, offset - 1) : offset] + lines[offset + 1 : offset + 2]
        )
        yield offset, line, not any(n.strip() for n in neighbours)
        if line.rstrip().endswith('::'):
            block_indent = indent


def _form(line, start, end, alone=True):
    """How the command at ``line[start:end]`` is written.

    *alone* says whether the line is a paragraph of its own.
    """
    before = line[:start]
    # An odd number of ``s before it: an inline literal is open, and may
    # close on a later line.
    if before.count('``') % 2:
        return 'inline literal'
    if before[-1:] in QUOTE_FORMS:
        return QUOTE_FORMS[before[-1:]]
    # A paragraph that is only the command (or a label, two spaces and the
    # command), with no sentence after it: a command to copy.
    first = not before.strip() or re.search(r':\s{2,}$', before)
    if alone and first and not re.search(r'[.!?](\s|$)', line[end:]):
        return 'own line'
    return 'in a sentence'


def _short_name(quoted, subcommands, paths):
    """True when *quoted* names a command without ``aws amplifygen3``."""
    words = tuple(quoted.split(' '))
    if len(words) == 1:
        return quoted in subcommands
    return any(path[-len(words) :] == words for path in paths)


def _unmarked(line, alone, subcommands, paths):
    """(match, form) for each command reference on *line* that is not an
    inline literal or a line to copy."""
    hits = list(REFERENCE.finditer(line))
    hits += [
        m
        for m in QUOTED.finditer(line)
        if not REFERENCE.match(m.group(2))
        and _short_name(m.group(2), subcommands, paths)
    ]
    for match in hits:
        # A quoted short name's form is read from its quote.
        group = match.lastindex or 0
        form = _form(line, match.start(group), match.end(group), alone)
        if form not in ('inline literal', 'own line'):
            yield match, form


def _context(line, match):
    return line[max(0, match.start() - 30) : match.end() + 30]


@functools.cache
def find_unmarked_references():
    """Every command reference in help prose that is not an inline literal.

    Returns ``(path, line, form, text, context)`` tuples: *path* relative to
    the source root, *text* the reference and *context* the text around it.
    """
    paths, children, _ = _command_tree()
    found = []
    for path, first, last, owner, text in _help_texts():
        # Forward slashes on every OS, to match the ALLOWED keys.
        relative = path.relative_to(SOURCE_ROOT).as_posix()
        subcommands = children.get((path.resolve(), owner), set())
        for offset, line, alone in _prose_lines(text):
            for match, form in _unmarked(line, alone, subcommands, paths):
                if (relative, match.group(0)) in ALLOWED:
                    continue
                found.append(
                    (
                        relative,
                        _line_number(
                            path, first, last, offset, match.group(0)
                        ),
                        form,
                        match.group(0),
                        _context(line, match),
                    )
                )
    return tuple(found)


def _line_number(path, first, last, offset, text):
    """The source line a reference is on.

    An example file's lines are the text's lines. In Python, the first line
    of the string expression that holds *text*, else where it starts (the
    text is split across two literals).
    """
    if path.suffix == '.rst':
        return first + offset
    lines = _source_lines(path)[first - 1 : last]
    return next(
        (first + i for i, line in enumerate(lines) if text in line), first
    )


class TestHelpCommandReferences(unittest.TestCase):
    def test_every_command_in_help_prose_is_an_inline_literal(self):
        found = find_unmarked_references()
        if found:
            self.fail(
                f'{len(found)} command references in help text are not '
                'inline literals. Write each one as ``aws amplifygen3 '
                '<command> [flags]``, the full command, or move a command '
                'meant to be copied into a paragraph of its own or a '
                'literal block:\n'
                + '\n'.join(
                    f'{path}:{line}: {form}: ...{context}...'
                    for path, line, form, _, context in found
                )
            )

    def test_the_allow_list_has_no_stale_entries(self):
        found = {
            (path, text) for path, _, _, text, _ in find_unmarked_references()
        }
        self.assertEqual(set(ALLOWED) - found, set())

    def test_the_scan_reads_help_text(self):
        # A scan that finds no help text passes vacuously. Pin that it reads
        # both sources and the command tree it checks short names against.
        suffixes = [text[0].suffix for text in _help_texts()]
        self.assertGreater(suffixes.count('.py'), 500)
        self.assertGreater(suffixes.count('.rst'), 30)
        paths, children, pages = _command_tree()
        self.assertIn(('local', 'db', 'report'), paths)
        self.assertIn(('integ', 'connect'), paths)
        self.assertNotIn(('integ', 'connect'), pages)
        self.assertIn(('logs', 'get'), paths)
        self.assertTrue(
            any({'token', 'report'} <= names for names in children.values())
        )


def _rst_warnings(rendered):
    """The reStructuredText warnings and errors of a rendered page.

    The terminal help prints each one inside the page as a "System Message".
    """
    doctree = publish_doctree(
        rendered,
        settings_overrides={
            'report_level': 2,
            'halt_level': 5,
            'warning_stream': io.StringIO(),
        },
    )
    return [
        m.astext().splitlines()[0]
        for m in getattr(doctree, 'findall', doctree.traverse)(
            nodes.system_message
        )
        if m['level'] >= 2
    ]


class TestRenderedHelpPages(BaseAWSHelpOutputTest):
    """The same rules over the reStructuredText of every help page, and one
    only a rendered page shows: it has no reStructuredText warning.

    All pages render in one test method: each ``setUp`` builds a CLI driver,
    and too many drivers in one pytest session segfault (see
    ``network/test_help_text.py``).
    """

    def test_every_command_on_a_rendered_page_is_an_inline_literal(self):
        paths, _, pages = _command_tree()
        allowed = {text for _, text in ALLOWED}
        found, warnings = [], []
        for path in sorted(pages):
            page = ' '.join(('aws', 'amplifygen3') + path)
            self.renderer.rendered_contents = ''
            self.driver.main(['amplifygen3', *path, 'help'])
            rendered = self.renderer.rendered_contents
            self.assertTrue(rendered, f'{page} help rendered nothing')
            warnings += [f'{page} help: {w}' for w in _rst_warnings(rendered)]
            for _, line, alone in _prose_lines(rendered):
                # The page's own link targets (.. _cli:aws amplifygen3 ...).
                if line.startswith('.. _'):
                    continue
                found += [
                    f'{page} help: {form}: ...{_context(line, m)}...'
                    for m, form in _unmarked(line, alone, paths[path], paths)
                    if m.group(0) not in allowed
                ]
        failures = []
        if found:
            failures.append(
                f'{len(found)} command references on rendered help pages '
                'are not inline literals. Write each one as ``aws '
                'amplifygen3 <command> [flags]``, the full command:\n'
                + '\n'.join(found)
            )
        if warnings:
            failures.append(
                f'{len(warnings)} reStructuredText warnings on rendered help '
                'pages, each printed in the page as a "System Message". A '
                'list item\'s second paragraph follows a blank line and is '
                'indented to the item\'s text:\n' + '\n'.join(warnings)
            )
        if failures:
            self.fail('\n\n'.join(failures))


def _form_of(line):
    match = REFERENCE.search(line)
    return _form(line, match.start(), match.end())


class TestScannerRules(unittest.TestCase):
    def test_quoted_and_bare_commands_are_found(self):
        self.assertEqual(
            _form_of('Run "aws amplifygen3 deploy".'), 'double quotes'
        )
        self.assertEqual(
            _form_of("Run 'aws amplifygen3 rollback'."), 'single quotes'
        )
        self.assertEqual(
            _form_of('Then aws amplifygen3 promote runs.'), 'in a sentence'
        )

    def test_an_inline_literal_and_a_line_to_copy_are_allowed(self):
        for line in (
            'Run ``aws amplifygen3 deploy --env prod``.',
            'aws amplifygen3 local run --port 4000',
            'Track it:  aws amplifygen3 deployment get --watch',
        ):
            self.assertIn(_form_of(line), ('inline literal', 'own line'), line)

    def test_a_sentence_that_starts_with_a_command_is_found(self):
        self.assertEqual(
            _form_of('aws amplifygen3 local run starts the stack. It waits.'),
            'in a sentence',
        )

    def test_a_literal_block_is_skipped(self):
        text = (
            'To preview::\n\n    $ aws amplifygen3 local run\n\n'
            'Then use aws amplifygen3 local stop.'
        )
        lines = [line for _, line, _ in _prose_lines(text)]
        self.assertNotIn('    $ aws amplifygen3 local run', lines)
        self.assertIn('Then use aws amplifygen3 local stop.', lines)

    def test_a_wrapped_line_that_starts_with_a_command_is_found(self):
        text = (
            'The output ends with the\n'
            'aws amplifygen3 deployment get --watch command that follows\n'
            'the rollout.'
        )
        found = [
            form
            for _, line, alone in _prose_lines(text)
            for _, form in _unmarked(line, alone, set(), {})
        ]
        self.assertEqual(found, ['in a sentence'])

    def test_a_command_inside_a_longer_inline_literal_is_marked(self):
        self.assertEqual(
            _form_of('Run ``CI=true aws amplifygen3 deploy --env prod``.'),
            'inline literal',
        )

    def test_every_help_context_is_read(self):
        tree = ast.parse(
            'class Group:\n'
            '    DESCRIPTION = "a"\n'
            '    SYNOPSIS = "b"\n'
            '    ARG_TABLE = [{"name": "x", "help_text": "c"}]\n'
            '    SUBCOMMANDS = [{"name": "y", "summary": "d"}]\n'
            'LEAF_HELP = "e"\n'
            'make(description="f")\n'
            'def connect_description():\n'
            '    """not help"""\n'
            '    return "g"\n'
            'def message():\n'
            '    return "h"\n'
        )
        read = {
            _flatten(text): owner
            for root, owner in _help_roots(tree)
            for text in _texts(root)
        }
        self.assertEqual(
            read,
            {
                'a': 'Group',
                'b': None,
                'c': None,
                'd': None,
                'e': None,
                'f': None,
                'g': None,
            },
        )

    def test_a_plus_chain_is_read_as_one_text(self):
        node = ast.parse("'Use ' + NOTE + '\"aws amplifygen3 db\".'").body[0]
        self.assertEqual(_flatten(node.value), 'Use {}"aws amplifygen3 db".')

    def test_a_short_name_is_a_command_path_or_a_subcommand(self):
        paths = {('local', 'db', 'report'), ('deploy',)}
        self.assertTrue(_short_name('db report', set(), paths))
        self.assertTrue(_short_name('token', {'token'}, paths))
        # One word outside its group's DESCRIPTION is a value, not a command.
        self.assertFalse(_short_name('enable', set(), paths))
        self.assertFalse(_short_name('report db', set(), paths))
