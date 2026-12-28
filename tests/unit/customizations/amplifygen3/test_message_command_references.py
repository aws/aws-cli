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
"""A command named inside a sentence of a message is in single quotes.

Errors, hints, warnings and next steps print as plain text, so quotes are
what marks a command: "Run 'aws amplifygen3 app list' to see your apps."
The quotes hold the full command, ``aws`` included, with its flags.

A message is any string in ``amplifygen3/`` that is not a docstring and
not help text. Help text is what the help system renders, and it marks a
command as an inline literal (````aws amplifygen3 deploy````) instead:

- a DESCRIPTION, SYNOPSIS or EXAMPLES, and any other name containing HELP;
- a ``help_text``, ``description``, ``summary``, ``synopsis`` or
  ``examples`` entry or keyword;
- what a function named for a description, examples, help or synopsis
  returns;
- a module's string constant that help text includes (``PSQL_NOTE``).

The scan reads each message as it prints. Literals joined by ``+`` are one
message, and a name bound once in its module to a string reads as that
string, so ``f"Restart it with {_STOP}"`` is checked with the command in
it. It finds two kinds of command reference:

- ``aws amplifygen3 <command>`` (or ``amplifygen3 <command>``), where
  ``<command>`` starts with a real command name;
- a short name in quotes or backticks: the end of a command path, two or
  more words long (``'local run'``).

A command needs no quotes on a line of its own, or after a label that
starts its line and two spaces ("Track it:  aws amplifygen3 deployment
list"): it is there to be copied. A string that is only a command, such as
a next step, is such a line, also after ``cd <dir> &&``.

The scan cannot read a command a message takes from an attribute. The
``db`` messages the local and cloud leaves share name the target's group
that way, so ``TestSharedDbMessages`` prints them for each target.
"""

import ast
import functools
import inspect
import pathlib
import re
import types
import unittest

import awscli
import awscli.customizations.amplifygen3 as amplifygen3
from awscli.customizations.amplifygen3.amplify_command import AmplifyCommand
from awscli.customizations.amplifygen3.backend._db import CloudDbTarget
from awscli.customizations.amplifygen3.backend_core import (
    db_commands_core,
    dbexec_core,
)
from awscli.customizations.amplifygen3.local.db._leaf import LocalDbTarget

PACKAGE = pathlib.Path(amplifygen3.__file__).parent


def _docstring_nodes(tree):
    """The docstring constant of each module, class and function in tree."""
    for node in ast.walk(tree):
        if isinstance(
            node,
            (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
        ):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
            ):
                yield body[0].value


SOURCE_ROOT = pathlib.Path(awscli.__file__).parent.parent

#: ``aws amplifygen3`` (or ``amplifygen3``) and the words after it.
REFERENCE = re.compile(
    r'(?<![\w./-])(?:aws )?amplifygen3((?: [a-z][a-z0-9-]*)+)'
)
#: Text in single quotes, double quotes or backticks, on one line.
QUOTED = re.compile(r"""(?<![\w`])(['"`])([a-z][a-z0-9 -]*[a-z0-9])\1""")
#: A sentence ends after the command: a period, ! or ?, not an ellipsis.
SENTENCE_END = re.compile(r'(?<!\.)[.!?](?!\.)(\s|$)')
#: The word in a help name (``DESCRIPTION``) or help function's name.
HELP_WORD = re.compile(r'DESCRIPTION|SYNOPSIS|EXAMPLES|HELP', re.I)
HELP_KEYS = {'help_text', 'description', 'synopsis', 'examples', 'summary'}
#: Before a command, an indent, which may follow text the scan cannot read
#: (that ends its line), or a ``cd`` into the directory to run it from: the
#: command still starts its line.
COMMAND_LINE_PREFIX = re.compile(r'(\{\}(?=\s{2})|\s)*(cd \S+ && )?')
#: The quote that closes a command: one no letter or digit follows, so the
#: apostrophe in "It's" is not one.
CLOSING_QUOTE = re.compile(r"'(?!\w)")
#: A label that starts its line and two spaces: "  Track it:  ".
LABEL = re.compile(r'\s*[^\s.!?:][^.!?:]*:\s{2,}')

#: Lines that name a command without single quotes on purpose, keyed by
#: (path from the source root, the whole line), with the reason.
ALLOWED = {
    (
        'awscli/customizations/amplifygen3/local/init.py',
        'Frontend config (disabled for this --type; enable with '
        '`aws amplifygen3 local init --type fullstack`):',
    ): 'A comment that local init writes into amplify.jsonc, not a '
    'printed message.',
    (
        'awscli/customizations/amplifygen3/local/init.py',
        'Backend config (disabled for this --type; enable with '
        '`aws amplifygen3 local init --type fullstack`):',
    ): 'A comment that local init writes into amplify.jsonc, not a '
    'printed message.',
}


def _subcommand_entries(command_class):
    command = command_class(None)
    # The logs group fills its table on first use, which needs a session.
    return (
        command.SUBCOMMANDS
        or getattr(
            inspect.getmodule(command_class), '_get_subcommands', list
        )()
    )


@functools.cache
def _command_paths():
    """Every command path, as a tuple of words."""
    paths = set()

    def walk(command_class, words):
        paths.add(tuple(words))
        for entry in _subcommand_entries(command_class):
            walk(entry['command_class'], words + [entry['name']])

    walk(AmplifyCommand, [])
    return frozenset(paths)


def _command(words, paths):
    """The longest command path that *words* start with, or ``()``."""
    for length in range(len(words), 0, -1):
        if tuple(words[:length]) in paths:
            return tuple(words[:length])
    return ()


def _help_roots(tree, help_names=frozenset(), module=''):
    """Each expression in a help context.

    *help_names* are the ``module.NAME`` constants help text includes: a
    string *module* binds to one of them is help text too.
    """
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and f'{module}.{getattr(node.targets[0], "id", None)}'
            in help_names
            and _is_text(node.value)
        ):
            yield node.value
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value:
            targets = (
                node.targets if isinstance(node, ast.Assign) else [node.target]
            )
            if any(
                HELP_WORD.search(
                    getattr(t, 'id', None) or getattr(t, 'attr', '')
                )
                for t in targets
            ):
                yield node.value
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value in HELP_KEYS:
                    yield value
        elif isinstance(node, ast.keyword) and node.arg in HELP_KEYS:
            yield node.value
        elif isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) and HELP_WORD.search(node.name):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Return) and sub.value is not None:
                    yield sub.value


def _module(path):
    """The dotted name of the module at *path*."""
    parts = path.relative_to(SOURCE_ROOT).with_suffix('').parts
    return '.'.join(parts[:-1] if parts[-1] == '__init__' else parts)


def _imports(tree, module, is_package):
    """Each name a module imports: ``{local name: dotted origin}``.

    ``from m import X`` binds ``X`` to ``m.X``, which is a constant of ``m``
    or the module ``m.X``; ``import a.b as c`` binds ``c`` to ``a.b``.
    """
    package = module if is_package else module.rpartition('.')[0]
    names = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = node.module or ''
            if node.level:
                up = package.split('.')[
                    : len(package.split('.')) - node.level + 1
                ]
                base = '.'.join(up + ([node.module] if node.module else []))
            for alias in node.names:
                names[alias.asname or alias.name] = f'{base}.{alias.name}'
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    names[alias.asname] = alias.name
    return names


def _help_names(trees):
    """Each module constant help text includes, as ``module.NAME``.

    A name resolves through its module's imports, so a constant of one
    module is not taken for another's that shares its name.
    """
    found = set()
    for path, tree in trees.items():
        module = _module(path)
        imports = _imports(tree, module, path.name == '__init__.py')
        for root in _help_roots(tree):
            for node in ast.walk(root):
                if isinstance(node, ast.Name):
                    found.add(imports.get(node.id, f'{module}.{node.id}'))
                elif (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id in imports
                ):
                    found.add(f'{imports[node.value.id]}.{node.attr}')
    return frozenset(found)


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


def _chain(node):
    """The operands of a ``+`` chain in order, and its ``+`` nodes."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, left_adds = _chain(node.left)
        right, right_adds = _chain(node.right)
        return left + right, left_adds + right_adds + [node]
    return [node], []


def _bound_strings(tree):
    """Names bound exactly once in the module, to a string expression."""
    counts, values = {}, {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            counts[node.id] = counts.get(node.id, 0) + 1
        elif isinstance(node, ast.arg):
            counts[node.arg] = counts.get(node.arg, 0) + 1
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and _is_text(node.value)
        ):
            values[node.targets[0].id] = node.value
    return {
        name: value for name, value in values.items() if counts.get(name) == 1
    }


def _flatten(node, bound, seen=()):
    """The text *node* prints; a part the scan cannot read is ``{}``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return ''.join(
            v.value
            if isinstance(v, ast.Constant)
            else _flatten(v.value, bound, seen)
            for v in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return ''.join(_flatten(p, bound, seen) for p in _chain(node)[0])
    if isinstance(node, ast.Name) and node.id in bound and node.id not in seen:
        return _flatten(bound[node.id], bound, seen + (node.id,))
    return '{}'


def _messages(tree, help_names=frozenset(), module=''):
    """(line, text) for each message in a module."""
    skip = {id(n) for n in _docstring_nodes(tree)}
    for root in _help_roots(tree, help_names, module):
        skip.update(id(n) for n in ast.walk(root))
    # A literal inside an f-string or a ``+`` chain is read with the whole.
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            skip.update(id(v) for v in node.values)
        elif isinstance(node, ast.BinOp) and _is_text(node):
            operands, adds = _chain(node)
            skip.update(id(n) for n in operands + adds if n is not node)
    bound = _bound_strings(tree)
    for node in ast.walk(tree):
        if id(node) not in skip and _is_text(node):
            yield node.lineno, _flatten(node, bound)


def _form(line, start, end):
    """How the command at ``line[start:end]`` is written."""
    before = line[:start]
    if before.endswith('``'):
        return 'inline literal'
    if before.endswith('`'):
        return 'backticks'
    if before.endswith('"'):
        return 'double quotes'
    if before.endswith("'"):
        if not CLOSING_QUOTE.search(line[end:]):
            return 'an unclosed quote'
        return 'single quotes'
    alone = COMMAND_LINE_PREFIX.fullmatch(before) or LABEL.fullmatch(before)
    if alone and not SENTENCE_END.search(line[end:]):
        return 'own line'
    return 'in a sentence'


def _references(line, paths):
    """(match start, match end, command text, form) for each reference."""
    for match in REFERENCE.finditer(line):
        command = _command(match.group(1).split(), paths)
        if not command:
            # 'aws amplifygen3 collects ...': the CLI, not a command.
            continue
        end = match.start(1) + len(' ' + ' '.join(command))
        text = 'aws amplifygen3 ' + ' '.join(command)
        form = _form(line, match.start(), end)
        if not match.group(0).startswith('aws '):
            form = f'{form}, without aws'
        yield match.start(), end, text, form
    for match in QUOTED.finditer(line):
        words = tuple(match.group(2).split(' '))
        if len(words) > 1 and any(p[-len(words) :] == words for p in paths):
            yield (match.start(), match.end(), match.group(2), 'short name')


@functools.cache
def _trees():
    """Each module of the package, parsed, by path."""
    return {
        path: ast.parse(path.read_text(encoding='utf-8'), str(path))
        for path in sorted(PACKAGE.rglob('*.py'))
    }


@functools.cache
def find_unquoted_references():
    """Every command reference in a message sentence not in single quotes.

    Returns ``(path, line number, form, command, line)`` tuples: *path*
    relative to the source root, *command* the command as found, and *line*
    the whole line of the message it is on.
    """
    paths = _command_paths()
    help_names = _help_names(_trees())
    found = []
    for path, tree in _trees().items():
        # Forward slashes on every OS, to match the ALLOWED keys.
        relative = path.relative_to(SOURCE_ROOT).as_posix()
        for number, text in _messages(tree, help_names, _module(path)):
            for line in text.split('\n'):
                for _, _, command, form in _references(line, paths):
                    if form not in ('single quotes', 'own line'):
                        found.append((relative, number, form, command, line))
    return tuple(found)


class TestMessageCommandReferences(unittest.TestCase):
    def test_every_command_in_a_message_sentence_is_single_quoted(self):
        found = [
            f
            for f in find_unquoted_references()
            if (f[0], f[4].strip()) not in ALLOWED
        ]
        if found:
            self.fail(
                f'{len(found)} command references in messages are not in '
                "single quotes. Write each one as 'aws amplifygen3 "
                "<command> [flags]', the full command, or put a command "
                'meant to be copied on its own line:\n'
                + '\n'.join(
                    f'{path}:{number}: {form}: {command}: {line.strip()}'
                    for path, number, form, command, line in found
                )
            )

    def test_the_allow_list_has_no_stale_entries(self):
        found = {(f[0], f[4].strip()) for f in find_unquoted_references()}
        self.assertEqual(set(ALLOWED) - found, set())

    def test_the_scan_reads_messages(self):
        # A scan that reads nothing passes vacuously. Pin that it reads the
        # messages and the command tree it checks references against.
        count = sum(1 for tree in _trees().values() for _ in _messages(tree))
        self.assertGreater(count, 3000)
        paths = _command_paths()
        self.assertIn(('local', 'db', 'report'), paths)
        self.assertIn(('logs', 'get'), paths)


class TestScannerRules(unittest.TestCase):
    PATHS = {
        (),
        ('deploy',),
        ('rollback',),
        ('local',),
        ('local', 'run'),
        ('local', 'stop'),
        ('domain',),
        ('domain', 'edit'),
    }

    def forms(self, line):
        return [form for _, _, _, form in _references(line, self.PATHS)]

    def test_quoted_and_bare_commands_are_found(self):
        self.assertEqual(
            self.forms(
                'Run "aws amplifygen3 deploy", then `amplifygen3 '
                "rollback` or 'aws amplifygen3 local run' and "
                'aws amplifygen3 local stop.'
            ),
            [
                'double quotes',
                'backticks, without aws',
                'single quotes',
                'in a sentence',
            ],
        )

    def test_a_quoted_command_without_aws_is_found(self):
        self.assertEqual(
            self.forms("Run 'amplifygen3 local run' now."),
            ['single quotes, without aws'],
        )

    def test_a_line_to_copy_is_allowed(self):
        for line in (
            'aws amplifygen3 local run --port 4000',
            'aws amplifygen3 local stop   # stops the backend',
            'aws amplifygen3 domain edit --name {} ...',
            'Track it:  aws amplifygen3 deploy -e preview',
            '{}  aws amplifygen3 local run',
            'cd web && aws amplifygen3 deploy --prebuilt public',
        ):
            self.assertEqual(self.forms(line), ['own line'], line)

    def test_a_label_after_a_sentence_is_a_sentence(self):
        self.assertEqual(
            self.forms(
                'Check the name. To list them:  aws amplifygen3 local run'
            ),
            ['in a sentence'],
        )

    def test_a_label_with_one_space_is_a_sentence(self):
        self.assertEqual(
            self.forms('Check with: aws amplifygen3 local run'),
            ['in a sentence'],
        )

    def test_a_sentence_that_starts_with_a_command_is_found(self):
        self.assertEqual(
            self.forms(
                'amplifygen3 domain edit requires at least one of '
                '--env, --redirect-to.'
            ),
            ['in a sentence, without aws'],
        )

    def test_a_quote_that_does_not_close_is_found(self):
        for line in (
            "Run 'aws amplifygen3 local run now.",
            "Run 'aws amplifygen3 local run now. It's fine.",
        ):
            self.assertEqual(self.forms(line), ['an unclosed quote'], line)

    def test_text_the_scan_cannot_read_then_one_space_is_a_sentence(self):
        self.assertEqual(
            self.forms('{} aws amplifygen3 deploy'), ['in a sentence']
        )

    def test_a_short_name_in_quotes_is_found(self):
        self.assertEqual(
            self.forms("so 'local run' picks a free port"), ['short name']
        )
        self.assertEqual(self.forms("a 'deploy' block"), [])

    def test_the_cli_itself_is_not_a_command(self):
        self.assertEqual(
            self.forms('aws amplifygen3 collects usage data.'), []
        )

    def test_a_message_is_read_as_it_prints(self):
        tree = ast.parse(
            '_STOP = "aws amplifygen3 local stop"\n'
            'HINT = f"Restart it with {_STOP}, then {other}."\n'
            'NOTE = "Run " + _STOP + " first."\n'
            'DESCRIPTION = "help: aws amplifygen3 deploy"\n'
            'def f():\n'
            '    """aws amplifygen3 deploy in a docstring."""\n'
        )
        texts = [text for _, text in _messages(tree)]
        self.assertEqual(
            texts,
            [
                'aws amplifygen3 local stop',
                'Restart it with aws amplifygen3 local stop, then {}.',
                'Run aws amplifygen3 local stop first.',
            ],
        )

    def test_a_constant_that_help_includes_is_help(self):
        notes = ast.parse(
            'NOTE = "Like aws amplifygen3 local run does."\n'
            'OTHER = "Run aws amplifygen3 local run."\n'
        )
        leaf = ast.parse(
            'from .notes import NOTE\nDESCRIPTION = "Help." + NOTE\n'
        )
        # Another module's NOTE is a message: help includes notes.NOTE.
        other = ast.parse('NOTE = "Run aws amplifygen3 local run."\n')
        package = SOURCE_ROOT / 'awscli' / 'pkg'
        names = _help_names(
            {
                package / 'notes.py': notes,
                package / 'leaf.py': leaf,
                package / 'other.py': other,
            }
        )
        self.assertEqual(names, {'awscli.pkg.notes.NOTE'})
        self.assertEqual(
            [text for _, text in _messages(notes, names, 'awscli.pkg.notes')],
            ['Run aws amplifygen3 local run.'],
        )
        self.assertEqual(
            [text for _, text in _messages(other, names, 'awscli.pkg.other')],
            ['Run aws amplifygen3 local run.'],
        )

    def test_a_name_bound_twice_is_not_read(self):
        tree = ast.parse('A = "x"\nA = "y"\nB = f"{A}"\n')
        self.assertEqual(
            [text for _, text in _messages(tree)], ['x', 'y', '{}']
        )


class _Failed(Exception):
    """What the fake sink raises for ``out.error``: the resolution."""


class _Out:
    json_mode = True

    def error(self, kind, message, resolution=None, **kwargs):
        raise _Failed(resolution)


class _DbError(Exception):
    pass


class _Target:
    """A target that fails the way the tests below need."""

    error = _DbError

    def __init__(self, db_command):
        self.db_command = db_command

    def run_sql_results(self, sql):
        raise dbexec_core.ResultParseError('bad')

    def run_pg_dump(self, dump_args):
        raise _DbError('pg_dump: error: no matching tables were found')


class TestSharedDbMessages(unittest.TestCase):
    TARGETS = (
        (LocalDbTarget, 'aws amplifygen3 local db'),
        (CloudDbTarget, 'aws amplifygen3 db'),
    )

    def resolutions(self, run, args):
        for target_class, group in self.TARGETS:
            self.assertEqual(target_class.db_command, group)
            with self.subTest(group=group):
                with self.assertRaises(_Failed) as caught:
                    run(args, _Out(), lambda out: _Target(group))
                yield group, caught.exception.args[0]

    def test_an_unreadable_result_names_the_groups_connect_and_query(self):
        args = types.SimpleNamespace(sql='copy t to stdout', file=None)
        for group, resolution in self.resolutions(
            db_commands_core.run_query, args
        ):
            self.assertEqual(
                resolution,
                f"Run the SQL through '{group} connect'. COPY ... TO STDOUT "
                f"is not supported by '{group} query'.",
            )

    def test_a_missing_table_names_the_groups_query(self):
        args = types.SimpleNamespace(table='public.slots')
        for group, resolution in self.resolutions(
            db_commands_core.run_dump, args
        ):
            self.assertTrue(
                resolution.endswith(
                    f"To list them, run '{group} query \"select schemaname, "
                    "tablename from pg_tables where schemaname = 'public'\"'"
                ),
                resolution,
            )
